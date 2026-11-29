"""Request settings that break the cache even when no text changed.

Some request settings are part of the cached prefix. Changing them between
two requests invalidates part of the cache, although every prompt byte is the
same. On Anthropic, for example, changing ``tool_choice``, the thinking
configuration or the effort setting invalidates the cached conversation
(messages), and toggling web search or the speed setting also invalidates the
system prompt. On OpenAI, changing the model, tools, ``reasoning.effort``,
``text.format`` and a few others stops the prefix from matching at all.

Typical harness code changes these per turn without noticing: force a tool
on one step, raise the thinking budget for a "hard" question, switch to a
structured-output schema for the final answer. Each switch, and each switch
back, costs a re-write of the conversation.

:func:`param_changes` lists what changed and what it invalidates, using the
support matrix. :class:`ParamGuard` pins a session's settings and reports
(or refuses) changes, so they become deliberate.

Choices when a change is reported:

- Decide the setting once per session (or per agent type) instead of per turn.
- Express a one-off need as text in the new turn ("use the search tool for
  this step") instead of a setting, when a hint is good enough.
- Run the different-settings step as a separate call (a side request or a
  subagent) so the main conversation's cache is untouched.
- Or accept the cost: the change is correct, just not free.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .matrix import Target, UnknownTarget, lookup

LEVELS = ("tools", "system", "messages")

# Fallback when the target has no matrix entry: assume the worst.
_DEFAULT_TABLE = {"tool_choice": "all", "thinking": "all", "effort": "all", "tools": "all", "model": "all"}

# Where each setting lives in a request body.
_PATHS = {
    "tool_choice": ("tool_choice",),
    "thinking": ("thinking",),
    "effort": ("output_config", "effort"),
    "speed": ("speed",),
    "model": ("model",),
    "parallel_tool_calls": ("parallel_tool_calls",),
    "text.format": ("text", "format"),
    "text.verbosity": ("text", "verbosity"),
    "reasoning.effort": ("reasoning", "effort"),
    "context_management": ("context_management",),
}


def _get(req: dict[str, Any], path: tuple[str, ...]) -> Any:
    cur: Any = req
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def _has_images(req: dict[str, Any]) -> bool:
    for m in req.get("messages", []) or []:
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "image" for b in c):
            return True
    return False


def _web_search(req: dict[str, Any]) -> bool:
    return any(str(t.get("type", "")).startswith("web_search") for t in req.get("tools", []) or [])


@dataclass(frozen=True)
class ParamChange:
    setting: str
    old: Any
    new: Any
    invalidates_from: str
    """First cache level lost: "tools", "system", "messages" or "all"."""

    def describe(self) -> str:
        return f"{self.setting}: {self.old!r} -> {self.new!r} invalidates the cache from {self.invalidates_from}"


def invalidation_table(target: Target | tuple[str, str, str] | None) -> dict[str, str]:
    if target is None:
        return dict(_DEFAULT_TABLE)
    try:
        table = lookup(target).invalidation_table()
    except UnknownTarget:
        return dict(_DEFAULT_TABLE)
    return table or dict(_DEFAULT_TABLE)


def param_changes(previous: dict[str, Any], current: dict[str, Any],
                  target: Target | tuple[str, str, str] | None = None) -> list[ParamChange]:
    """Settings that differ between two request bodies and break part of the cache."""
    table = invalidation_table(target)
    out: list[ParamChange] = []
    for setting, level in table.items():
        if setting in ("tool_definitions", "tools"):
            continue  # tool changes are the ledger's job and show up as section changes
        if setting == "images":
            a, b = _has_images(previous), _has_images(current)
        elif setting == "web_search_toggle":
            a, b = _web_search(previous), _web_search(current)
        elif setting == "citations_toggle":
            continue  # lives inside documents; not detectable from the top level
        else:
            path = _PATHS.get(setting, (setting,))
            a, b = _get(previous, path), _get(current, path)
        if a != b:
            out.append(ParamChange(setting, a, b, level))
    return out


class ParamChangeError(Exception):
    pass


class ParamGuard:
    """Pin a session's cache-relevant settings and report changes.

    ``mode="warn"`` returns the changes; ``mode="raise"`` refuses them unless
    the call passes ``allow=True``. Accepted changes become the new pinned values.
    """

    def __init__(self, target: Target | tuple[str, str, str] | None = None, mode: str = "warn") -> None:
        self.target = target
        self.mode = mode
        self._pinned: dict[str, Any] | None = None

    def check(self, request: dict[str, Any], *, allow: bool = False) -> list[ParamChange]:
        if self._pinned is None:
            self._pinned = request
            return []
        changes = param_changes(self._pinned, request, self.target)
        if changes and self.mode == "raise" and not allow:
            raise ParamChangeError("; ".join(c.describe() for c in changes))
        self._pinned = request
        return changes


def steer_text(tool_name: str) -> str:
    """A text alternative to forcing ``tool_choice`` for one step."""
    return f"Use the `{tool_name}` tool for this step."
