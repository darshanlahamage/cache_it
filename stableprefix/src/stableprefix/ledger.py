"""Capability ledger: tool, MCP, skill and subagent changes without
needlessly breaking the cache — and without hurting the agent.

The ledger records capability events for one session and, for each request,
decides how to express them:

1. **Native** positional change, where the support matrix confirms it for the
   target (Anthropic ``tool_addition`` / ``tool_removal``).
2. **Masking**, where supported (OpenAI ``allowed_tools``): every known tool
   stays declared; availability changes through ``tool_choice``.
3. **Note** at the end of the conversation, for additions only.
4. **Rebuild** the prefix: always correct, costs a cache miss.

Policy rules (see the design guide, section 5):

- A removal never leaves a stale tool at the top of the prompt. Without native
  removal or masking, it rebuilds. Removals for permission reasons always do.
- Too many pending notes trigger a rebuild (``max_pending_changes``).
- At a rebase point (the provider cache is already cold) everything is folded
  into a clean prefix for free.

The executor must always enforce :attr:`Plan.allowed_tools`; the prompt is not
a security boundary.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from .matrix import Entry, Target, lookup

Reason = Literal["user", "permission", "mcp_disconnect", "other"]


@dataclass
class Policy:
    rebuild_on_removal: bool = True
    """Rebuild when a tool is removed and neither native removal nor masking is
    available. Always applied to ``reason="permission"``, whatever this says."""

    max_pending_changes: int = 3
    """Rebuild once more than this many changes have been expressed as notes
    since the last rebuild. Set it from cachebench ``tools.churn`` results."""

    use_native: bool = True
    use_masking: bool = True
    note_prefix: str = "[harness]"


@dataclass
class Plan:
    tools: list[dict[str, Any]]
    """Tool array to send. Deterministically sorted; unchanged between rebuilds."""
    native_blocks: list[dict[str, Any]]
    """Provider-native change messages to append after the history."""
    notes: list[str]
    """Short notes to include in the next user turn (fallback for additions)."""
    allowed_tools: set[str]
    """What the executor must allow. Calls outside this set must be rejected."""
    tool_choice: dict[str, Any] | None
    """Set when masking is in use; send it as the request's ``tool_choice``."""
    rebuild: bool
    reason: str | None
    catalogs: dict[str, dict[str, str]]
    """Current skills/subagents. Render these into the session-context tier on
    rebuild; between rebuilds, changes arrive as notes."""
    beta_headers: list[str] = field(default_factory=list)


@dataclass
class _Change:
    kind: Literal["tool", "skill", "subagent"]
    op: Literal["add", "remove"]
    name: str
    payload: Any = None
    reason: Reason = "user"


def _tool_name(tool: dict[str, Any]) -> str:
    if "name" in tool:
        return str(tool["name"])
    return str(tool.get("function", {}).get("name"))


class CapabilityLedger:
    def __init__(self, target: Target | tuple[str, str, str], *, policy: Policy | None = None,
                 entry: Entry | None = None) -> None:
        self.target = Target.of(target)
        self.entry = entry or lookup(self.target)
        self.policy = policy or Policy()
        self.available: dict[str, dict[str, Any]] = {}
        self.deferred: dict[str, dict[str, Any]] = {}
        self.prefix_tools: dict[str, dict[str, Any]] = {}
        self.prefix_deferred: set[str] = set()
        self.prefix_deferred_defs: dict[str, dict[str, Any]] = {}
        self.catalogs: dict[str, dict[str, str]] = {"skill": {}, "subagent": {}}
        self.prefix_catalogs: dict[str, dict[str, str]] = {"skill": {}, "subagent": {}}
        self.pending: list[_Change] = []
        self.native_added: set[str] = set()
        """Tools added mid-session by a native block (not in prefix_tools)."""
        self.note_added: set[str] = set()
        """Tools announced only by a note since the last rebuild."""
        self.notes_since_rebuild = 0
        self.last_sent: float | None = None
        self._planned_once = False

    # ---- capability events -------------------------------------------
    def add_tools(self, tools: list[dict[str, Any]], *, deferred: bool = False) -> None:
        """Add tools. Before the first request, tools are simply part of the
        initial set. ``deferred=True`` declares them up front but hidden, so
        they can later be surfaced by reference (Anthropic ``defer_loading``)
        or by masking (OpenAI)."""
        for t in tools:
            name = _tool_name(t)
            if deferred:
                self.deferred[name] = copy.deepcopy(t)
                continue
            self.deferred.pop(name, None)
            self.available[name] = copy.deepcopy(t)
            if self._planned_once:
                self.pending.append(_Change("tool", "add", name, t))

    def enable_tool(self, name: str) -> None:
        """Surface a tool previously added with ``deferred=True``."""
        tool = self.deferred.pop(name)
        self.available[name] = tool
        if self._planned_once:
            self.pending.append(_Change("tool", "add", name, tool))

    def remove_tool(self, name: str, *, reason: Reason = "user") -> None:
        if name not in self.available:
            return
        del self.available[name]
        if self._planned_once:
            self.pending.append(_Change("tool", "remove", name, None, reason))

    def load_skill(self, name: str, description: str) -> None:
        self._catalog_add("skill", name, description)

    def unload_skill(self, name: str, *, reason: Reason = "user") -> None:
        self._catalog_remove("skill", name, reason)

    def register_subagent(self, name: str, description: str) -> None:
        self._catalog_add("subagent", name, description)

    def unregister_subagent(self, name: str, *, reason: Reason = "user") -> None:
        self._catalog_remove("subagent", name, reason)

    def _catalog_add(self, kind: str, name: str, desc: str) -> None:
        self.catalogs[kind][name] = desc
        if self._planned_once:
            self.pending.append(_Change(kind, "add", name, desc))  # type: ignore[arg-type]

    def _catalog_remove(self, kind: str, name: str, reason: Reason) -> None:
        if self.catalogs[kind].pop(name, None) is not None and self._planned_once:
            self.pending.append(_Change(kind, "remove", name, None, reason))  # type: ignore[arg-type]

    def listing(self, kind: Literal["skill", "subagent"]) -> dict[str, str]:
        """Current catalog, for implementing a ``list_skills`` / ``list_agents`` tool."""
        return dict(self.catalogs[kind])

    # ---- timing / rebase points ---------------------------------------
    def mark_sent(self, now: float | None = None) -> None:
        """Call after each request is sent (refreshes the cold-cache clock)."""
        self.last_sent = time.time() if now is None else now

    def is_cold(self, now: float | None = None) -> bool:
        """True when the provider cache has certainly expired."""
        if self.last_sent is None:
            return True
        life = self.entry.cache_lifetime_seconds()
        if life is None:
            return False
        now = time.time() if now is None else now
        return (now - self.last_sent) > life

    # ---- planning -----------------------------------------------------
    def _provider(self) -> str:
        return self.target.provider

    def _native(self, feature: str) -> bool:
        return self.policy.use_native and self._provider() == "anthropic" and self.entry.supports(f"tool_changes.{feature}")

    def _masking(self) -> bool:
        return self.policy.use_masking and self.entry.supports("tool_changes.masking")

    def _rebuild(self, reason: str) -> None:
        self.prefix_tools = copy.deepcopy(self.available)
        if self._masking():
            # Masking: keep deferred tools declared too, so enabling them later is free.
            for n, t in self.deferred.items():
                self.prefix_tools.setdefault(n, copy.deepcopy(t))
        self.prefix_deferred = set(self.deferred) if self._native("add_by_reference") else set()
        self.prefix_deferred_defs = {n: copy.deepcopy(self.deferred[n]) for n in self.prefix_deferred}
        self.prefix_catalogs = copy.deepcopy(self.catalogs)
        self.native_added.clear()
        self.note_added.clear()
        self.pending.clear()
        self.notes_since_rebuild = 0
        self._last_reason = reason

    def _render_tools(self) -> list[dict[str, Any]]:
        out = []
        for name in sorted(self.prefix_tools):
            out.append(copy.deepcopy(self.prefix_tools[name]))
        for name in sorted(self.prefix_deferred - set(self.prefix_tools)):
            t = copy.deepcopy(self.prefix_deferred_defs.get(name) or {})
            if t:
                t["defer_loading"] = True
                out.append(t)
        out.sort(key=_tool_name)
        return out

    @staticmethod
    def _addition_note(name: str, tool: dict[str, Any]) -> str:
        """A note that gives the model everything it needs to call the tool."""
        from .canonical import canonical_json
        desc = tool.get("description", "")
        schema = tool.get("input_schema") or tool.get("parameters") or tool.get("function", {}).get("parameters")
        text = f"Tool `{name}` is now available. {desc}".strip()
        if schema:
            text += " Input schema: " + canonical_json(schema).decode("utf-8")
        return text

    def _note(self, text: str) -> str:
        return f"{self.policy.note_prefix} {text}"

    def plan_next_request(self, now: float | None = None, *, force_rebase: bool = False) -> Plan:
        """Decide how to express pending changes in the next request.

        Keep the returned plan if the request has to be retried: planning
        consumes pending changes.
        """
        reason: str | None = None
        rebuild = False
        native_items: list[dict[str, Any]] = []
        notes: list[str] = []
        betas: set[str] = set()

        if not self._planned_once:
            self._planned_once = True
            self._rebuild("session start")
            rebuild, reason = True, "session start"
        elif self.pending and (force_rebase or self.is_cold(now)):
            self._rebuild("rebase point")
            rebuild, reason = True, "rebase point (cache already cold)"
        else:
            need_rebuild: str | None = None
            note_count = 0
            for ch in self.pending:
                if ch.kind == "tool" and ch.op == "add":
                    if ch.name in self.prefix_deferred and self._native("add_by_reference"):
                        native_items.append({"type": "tool_addition", "tool": {"type": "tool_reference", "name": ch.name}})
                        betas.update(self.entry.get("tool_changes.beta_headers", [])[:1])
                        self.native_added.add(ch.name)
                    elif ch.name in self.prefix_tools and self._masking():
                        pass  # declared already; allowed via tool_choice below
                    elif self._native("add_by_value"):
                        native_items.append({"type": "tool_addition",
                                             "tool": {"type": "tool_definition", "definition": copy.deepcopy(ch.payload)}})
                        betas.update(self.entry.get("tool_changes.beta_headers", []))
                        self.native_added.add(ch.name)
                    else:
                        notes.append(self._note(self._addition_note(ch.name, ch.payload or {})))
                        self.note_added.add(ch.name)
                        note_count += 1
                elif ch.kind == "tool" and ch.op == "remove":
                    in_prefix = ch.name in self.prefix_tools and ch.name not in self.prefix_deferred
                    if self._native("remove") and (in_prefix or ch.name in self.native_added
                                                   or ch.name in self.prefix_deferred):
                        native_items.append({"type": "tool_removal", "tool": {"type": "tool_reference", "name": ch.name}})
                        betas.update(self.entry.get("tool_changes.beta_headers", [])[:1])
                        self.native_added.discard(ch.name)
                    elif self._masking() and ch.name in self.prefix_tools:
                        pass  # masked out via tool_choice below
                    elif ch.name in self.note_added or ch.name in self.native_added:
                        # Announced mid-session (note, or native on a surface without native removal):
                        # the top of the prompt never listed it, so a removal note contradicts nothing there.
                        notes.append(self._note(f"Tool `{ch.name}` is no longer available. Do not call it."))
                        self.note_added.discard(ch.name)
                        self.native_added.discard(ch.name)
                        note_count += 1
                    elif not in_prefix:
                        pass  # deferred and never surfaced: the model never saw it
                    elif ch.reason == "permission" or self.policy.rebuild_on_removal:
                        need_rebuild = need_rebuild or f"tool `{ch.name}` removed ({ch.reason}) without native removal"
                    else:
                        notes.append(self._note(f"Tool `{ch.name}` is no longer available. Do not call it."))
                        note_count += 1
                else:  # skills / subagents
                    label = "Skill" if ch.kind == "skill" else "Subagent"
                    if ch.op == "add":
                        notes.append(self._note(f"{label} `{ch.name}` is now available: {ch.payload}"))
                        note_count += 1
                    elif ch.reason == "permission" or (self.policy.rebuild_on_removal and ch.name in self.prefix_catalogs[ch.kind]):
                        need_rebuild = need_rebuild or f"{ch.kind} `{ch.name}` removed ({ch.reason})"
                    else:
                        notes.append(self._note(f"{label} `{ch.name}` is no longer available."))
                        note_count += 1

            if need_rebuild is None and self.notes_since_rebuild + note_count > self.policy.max_pending_changes:
                need_rebuild = f"more than {self.policy.max_pending_changes} pending changes"
            if need_rebuild:
                self._rebuild(need_rebuild)
                rebuild, reason = True, need_rebuild
                native_items, notes, betas = [], [], set()
            else:
                self.notes_since_rebuild += note_count
                self.pending.clear()

        allowed = set(self.available)
        tool_choice = None
        if self._masking() and set(self.prefix_tools) != allowed:
            tool_choice = {"type": "allowed_tools", "mode": "auto",
                           "tools": [{"type": "function", "name": n} for n in sorted(allowed)]}
        native_blocks = [{"role": "system", "content": native_items}] if native_items else []
        return Plan(
            tools=self._render_tools(),
            native_blocks=native_blocks,
            notes=notes,
            allowed_tools=allowed,
            tool_choice=tool_choice,
            rebuild=rebuild,
            reason=reason,
            catalogs=copy.deepcopy(self.catalogs),
            beta_headers=sorted(betas),
        )

    # ---- persistence --------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "target": [self.target.provider, self.target.surface, self.target.model],
            "available": self.available, "deferred": self.deferred,
            "prefix_tools": self.prefix_tools, "prefix_deferred": sorted(self.prefix_deferred),
            "prefix_deferred_defs": self.prefix_deferred_defs,
            "catalogs": self.catalogs, "prefix_catalogs": self.prefix_catalogs,
            "pending": [vars(c) for c in self.pending],
            "native_added": sorted(self.native_added), "note_added": sorted(self.note_added),
            "notes_since_rebuild": self.notes_since_rebuild, "last_sent": self.last_sent,
            "planned_once": self._planned_once,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any], *, policy: Policy | None = None) -> "CapabilityLedger":
        led = cls(tuple(d["target"]), policy=policy)  # type: ignore[arg-type]
        led.available, led.deferred = d["available"], d["deferred"]
        led.prefix_tools, led.prefix_deferred = d["prefix_tools"], set(d["prefix_deferred"])
        led.prefix_deferred_defs = d.get("prefix_deferred_defs", {})
        led.catalogs, led.prefix_catalogs = d["catalogs"], d["prefix_catalogs"]
        led.pending = [_Change(**c) for c in d["pending"]]
        led.native_added, led.note_added = set(d.get("native_added", [])), set(d.get("note_added", []))
        led.notes_since_rebuild, led.last_sent = d["notes_since_rebuild"], d["last_sent"]
        led._planned_once = d["planned_once"]
        return led
