"""Simulated provider for offline runs, tests and demos.

``SimulatedAnthropic`` reproduces the parts of Anthropic-style prompt caching
that matter to a harness:

- exact-prefix matching over an ordered list of content units
  (model → tools → system → messages), hashed cumulatively
- explicit breakpoints (``cache_control`` on a block) and top-level automatic
  caching (a breakpoint on the last unit)
- a lookback window: a breakpoint only finds entries within ``lookback`` units
- per-tier TTLs, refreshed on read; a minimum cacheable prefix
- usage reported in Anthropic's format
- optional mid-conversation tool changes (``tool_addition`` / ``tool_removal``),
  or HTTP-400-style rejection to mimic surfaces that don't support them

``ScriptedModel`` is a deterministic stand-in for the LLM. It picks tools by
keyword, and with probability ``p_ignore_removal_note`` it ignores a text note
saying a tool was removed (the "note at the end" quality trap).

Token counts are estimated as ``len(bytes) // 4``. This is a model of caching
behaviour, not of any provider's exact numbers.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import dataclass, field
from typing import Any

from ._shared.canonical import canonical_json
from ._shared.sections import strip_cache_markers


class SimulatedAPIError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status


@dataclass
class SimConfig:
    min_prefix: int = 512
    ttl_seconds: dict[str, float] = field(default_factory=lambda: {"5m": 300.0, "1h": 3600.0})
    lookback: int = 20
    supports_tool_changes: bool = True
    """Accept tool_addition / tool_removal by reference."""
    supports_inline_tools: bool = True
    """Accept tool_addition with a full definition (by value)."""
    output_tokens: int = 40
    latency_s: float = 2.0
    """Simulated seconds each call takes (advances the clock)."""


@dataclass
class _Unit:
    data: bytes
    tier: str | None  # cache_control tier if this unit carries a breakpoint


def _tier(marker: Any) -> str | None:
    if not isinstance(marker, dict):
        return None
    return str(marker.get("ttl", "5m"))


def _text_of(message: dict[str, Any]) -> str:
    c = message.get("content")
    if isinstance(c, str):
        return c
    return " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")


class ScriptedModel:
    DEFAULT_RULES: list[tuple[str, str]] = [
        ("jira", "jira_search"),
        ("docstring", "write_file"), ("write", "write_file"), ("save", "write_file"),
        ("rows", "run_sql"), ("sql", "run_sql"), ("table", "run_sql"),
        ("test", "run_shell"), ("run the", "run_shell"), ("shell", "run_shell"),
        ("spawn", "spawn_agent"), ("subagent", "spawn_agent"), ("research", "spawn_agent"),
        ("review", "use_skill"), ("skill", "use_skill"),
        ("open", "read_file"), ("summar", "read_file"), ("read", "read_file"), ("recent", "read_file"),
        ("list", "search_docs"), ("find", "search_docs"), ("search", "search_docs"), ("which", "search_docs"),
        ("compare", "read_file"), ("explain", "read_file"), ("network", "read_file"),
    ]
    _REMOVED = re.compile(r"Tool `([^`]+)` is no longer available")
    _ADDED = re.compile(r"Tool `([^`]+)` is now available\.[^\n]*?(?:Input schema: (\{[^\n]*\}))?\s*$", re.M)

    def __init__(self, rules: list[tuple[str, str]] | None = None, *, p_ignore_removal_note: float = 0.5,
                 seed: int = 0) -> None:
        self.rules = rules or self.DEFAULT_RULES
        self.p_ignore = p_ignore_removal_note
        self.rng = random.Random(seed)
        self._n = 0

    def respond(self, request: dict[str, Any], visible: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        messages = request.get("messages") or []
        last = messages[-1] if messages else {"role": "user", "content": ""}
        if isinstance(last.get("content"), list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in last["content"]):
            return [{"type": "text", "text": "Done."}]
        candidates = dict(visible)
        for m in messages:
            if m.get("role") != "user":
                continue
            t = _text_of(m)
            for name, schema in self._ADDED.findall(t):
                tool: dict[str, Any] = {"name": name}
                if schema:
                    try:
                        tool["input_schema"] = json.loads(schema)
                    except ValueError:
                        pass
                candidates[name] = tool
            for name in self._REMOVED.findall(t):
                if name in candidates and self.rng.random() >= self.p_ignore:
                    candidates.pop(name)
        # Match on the user's request only, not on harness notes in the same message.
        text = "\n".join(line for line in _text_of(last).splitlines() if not line.startswith("[harness]")).lower()
        for kw, tool in self.rules:
            if kw in text:
                if tool in candidates:
                    return [self._tool_use(tool, candidates[tool])]
                return [{"type": "text", "text": f"I can't do that: `{tool}` is not available."}]
        return [{"type": "text", "text": "OK."}]

    def _tool_use(self, name: str, tool: dict[str, Any]) -> dict[str, Any]:
        self._n += 1
        schema = tool.get("input_schema") or tool.get("parameters") or {}
        args = {k: "x" for k in schema.get("required", [])}
        return {"type": "tool_use", "id": f"toolu_{self._n:04d}", "name": name, "input": args}


class SimulatedAnthropic:
    def __init__(self, clock: Any, config: SimConfig | None = None, model: ScriptedModel | None = None) -> None:
        self.clock = clock
        self.cfg = config or SimConfig()
        self.model = model or ScriptedModel()
        self._cache: dict[str, tuple[float, str]] = {}
        self.calls = 0

    # ---- request decomposition ----------------------------------------
    def _units(self, request: dict[str, Any]) -> list[_Unit]:
        units = [_Unit(canonical_json({"model": request.get("model")}), None)]
        for t in request.get("tools", []) or []:
            units.append(_Unit(canonical_json(strip_cache_markers(t)), _tier(t.get("cache_control"))))
        system = request.get("system")
        if isinstance(system, str):
            units.append(_Unit(canonical_json({"system": system}), None))
        elif isinstance(system, list):
            for b in system:
                units.append(_Unit(canonical_json({"system": strip_cache_markers(b)}), _tier(b.get("cache_control"))))
        for m in request.get("messages", []) or []:
            c = m.get("content")
            if isinstance(c, str):
                units.append(_Unit(canonical_json({"role": m.get("role"), "text": c}), None))
            else:
                for b in c or []:
                    units.append(_Unit(canonical_json({"role": m.get("role"), "block": strip_cache_markers(b)}),
                                       _tier(b.get("cache_control") if isinstance(b, dict) else None)))
        if request.get("cache_control") and units:
            units[-1].tier = _tier(request["cache_control"]) or "5m"
        return units

    def _visible_tools(self, request: dict[str, Any]) -> dict[str, dict[str, Any]]:
        declared = {t["name"]: t for t in request.get("tools", []) or []}
        visible = {n: t for n, t in declared.items() if not t.get("defer_loading")}
        for m in request.get("messages", []) or []:
            if m.get("role") != "system" or not isinstance(m.get("content"), list):
                continue
            for b in m["content"]:
                kind = b.get("type")
                if kind not in ("tool_addition", "tool_removal"):
                    continue
                if not self.cfg.supports_tool_changes:
                    raise SimulatedAPIError(400, f"Input tag '{kind}' does not match any of the expected tags")
                ref = b.get("tool", {})
                if ref.get("type") == "tool_definition":
                    if not self.cfg.supports_inline_tools:
                        raise SimulatedAPIError(400, "tool definitions in messages are not supported on this surface")
                    d = ref.get("definition", {})
                    if kind == "tool_addition":
                        visible[d.get("name")] = d
                else:
                    name = ref.get("name")
                    if kind == "tool_addition":
                        if name not in declared:
                            raise SimulatedAPIError(400, f"tool_reference '{name}' is not declared in tools")
                        visible[name] = declared[name]
                    else:
                        visible.pop(name, None)
        return visible

    # ---- the API ------------------------------------------------------
    def create(self, request: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        visible = self._visible_tools(request)
        units = self._units(request)
        now = self.clock.now()
        self._cache = {k: v for k, v in self._cache.items() if v[0] > now}

        cum_hash, cum_tok = [], []
        h, tok = hashlib.sha256(), 0
        for u in units:
            h.update(u.data)
            tok += max(1, len(u.data) // 4)
            cum_hash.append(h.hexdigest())
            cum_tok.append(tok)
        total = tok
        bps = [i for i, u in enumerate(units) if u.tier]

        read_idx = -1
        for b in sorted(bps, reverse=True):
            for i in range(b, max(-1, b - self.cfg.lookback), -1):
                if cum_hash[i] in self._cache:
                    read_idx = max(read_idx, i)
                    break
        read = cum_tok[read_idx] if read_idx >= 0 else 0
        if read_idx >= 0:
            _, tier = self._cache[cum_hash[read_idx]]
            self._cache[cum_hash[read_idx]] = (now + self.cfg.ttl_seconds.get(tier, 300.0), tier)

        written, write_tier = 0, "5m"
        last_bp = max(bps) if bps else -1
        if last_bp > read_idx and cum_tok[last_bp] >= self.cfg.min_prefix:
            for b in bps:
                if b > read_idx and cum_tok[b] >= self.cfg.min_prefix:
                    tier = units[b].tier or "5m"
                    self._cache[cum_hash[b]] = (now + self.cfg.ttl_seconds.get(tier, 300.0), tier)
            written = cum_tok[last_bp] - read
            write_tier = units[last_bp].tier or "5m"

        content = self.model.respond(request, visible)
        if hasattr(self.clock, "sleep"):
            self.clock.sleep(self.cfg.latency_s)
        usage = {
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": written,
            "cache_creation": {f"ephemeral_{write_tier}_input_tokens": written} if written else {},
            "input_tokens": total - read - written,
            "output_tokens": self.cfg.output_tokens,
        }
        return {
            "id": f"msg_sim_{self.calls:05d}", "type": "message", "role": "assistant",
            "model": request.get("model"), "content": content,
            "stop_reason": "tool_use" if any(b.get("type") == "tool_use" for b in content) else "end_turn",
            "usage": usage,
        }

    def evict_all(self) -> None:
        """Drop the whole cache (simulates provider-side eviction)."""
        self._cache.clear()
