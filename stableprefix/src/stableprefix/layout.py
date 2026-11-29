"""Request layout: order content by how often it changes, and place cache breakpoints.

The provider caches a request from the start up to a breakpoint. So the
layout decides how much of each request can be reused:

- Content that changes rarely goes first, content that changes often goes last.
  System text is split into *segments* with a scope: ``global`` (same for every
  user), ``tenant`` (same for one customer or workspace) and ``session``
  (same for one conversation). Segments are emitted in that order, so two
  tenants still share the global part of the cache.
- Breakpoints go at the end of each scope group (so a change in a later
  group keeps the earlier one cached), and on the last message (so the
  conversation itself is cached).
- An *anchor* breakpoint is kept at the previous request's last block when
  the conversation grew by many blocks since then. Anthropic only looks back
  20 blocks from a breakpoint for an earlier cache entry; without the anchor,
  a turn that adds many blocks (a pasted document split into parts, many
  parallel tool results) misses the whole conversation history.
- Breakpoints on a prefix below the model's minimum size are skipped: they
  cache nothing and use one of the four slots.

Content that changes every turn (date, retrieved snippets, memory, per-turn
instructions) does not belong in the system prompt at all. Put it in the new
user message with :func:`turn_message` and store that message in history
exactly as sent.

The planner only builds the request. It never stores anything: what you send
is what you must append to your session history.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Literal

from .canonical import canonical_json, estimate_tokens
from .matrix import Target, UnknownTarget, lookup

Scope = Literal["global", "tenant", "session"]
SCOPES: tuple[Scope, ...] = ("global", "tenant", "session")
_CACHEABLE = {"text", "image", "document", "tool_use", "tool_result", "search_result"}


@dataclass(frozen=True)
class Segment:
    """One piece of system text, with how widely it is shared."""

    name: str
    text: str
    scope: Scope = "global"


@dataclass
class LayoutConfig:
    max_breakpoints: int = 4
    lookback: int = 20
    """Blocks a breakpoint searches backwards for an earlier cache entry."""
    min_prefix_tokens: int = 0
    stable_ttl: str | None = None
    """TTL for breakpoints in tools/system, e.g. ``"1h"``. None = provider default."""
    history_ttl: str | None = None
    """TTL for breakpoints in messages."""
    sort_tools: bool = True
    collapse_tool_runs: bool = True
    """Count a run of tool_use (or tool_result) blocks as one lookback position, as the Claude API does."""

    @classmethod
    def for_target(cls, target: Target | tuple[str, str, str], **overrides: Any) -> "LayoutConfig":
        cfg = cls()
        try:
            e = lookup(target)
            cfg.max_breakpoints = e.max_breakpoints or cfg.max_breakpoints
            cfg.lookback = e.lookback_blocks or cfg.lookback
            cfg.min_prefix_tokens = e.min_prefix_tokens or 0
            cfg.collapse_tool_runs = Target.of(target).surface == "anthropic-api"
        except UnknownTarget:
            pass
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg


@dataclass
class Layout:
    request: dict[str, Any]
    breakpoints: list[tuple[str, str]] = field(default_factory=list)
    """(where, why) for each breakpoint placed, in request order."""


def turn_message(text: str, context: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Build a user message with per-turn context placed before the user's text.

    ``context`` is a list of ``(label, text)`` pairs such as
    ``[("date", "2026-11-29"), ("memory", "prefers metric units")]``. They are
    rendered in the given order with fixed formatting, so the same inputs
    always produce the same bytes. Store the returned message in history as is.
    """
    blocks: list[dict[str, Any]] = []
    if context:
        body = "\n".join(f"<{label}>\n{value}\n</{label}>" for label, value in context)
        blocks.append({"type": "text", "text": f"<context>\n{body}\n</context>"})
    blocks.append({"type": "text", "text": text})
    return {"role": "user", "content": blocks}


def _marker(ttl: str | None) -> dict[str, str]:
    return {"type": "ephemeral", "ttl": ttl} if ttl else {"type": "ephemeral"}


class LayoutPlanner:
    """Builds Anthropic Messages requests with a stable order and breakpoints.

    Keep one planner per session: it remembers where the previous request
    ended, to place the anchor breakpoint. Call :meth:`reset` after you rewrite
    history (compaction, clearing), since the old position no longer exists.
    """

    def __init__(self, config: LayoutConfig | None = None) -> None:
        self.cfg = config or LayoutConfig()
        if self.cfg.stable_ttl == "5m" and self.cfg.history_ttl == "1h":
            raise ValueError("1h breakpoints must come before 5m ones: history_ttl=1h needs stable_ttl=1h")
        self._prev_end: int | None = None   # index of the last block position in the previous request

    def reset(self) -> None:
        self._prev_end = None

    # ------------------------------------------------------------------
    def build(self, *, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
              segments: list[Segment] | None = None, params: dict[str, Any] | None = None) -> Layout:
        tools = copy.deepcopy(tools or [])
        if self.cfg.sort_tools:
            tools.sort(key=lambda t: str(t.get("name", "")))
        ordered = sorted(segments or [], key=lambda s: SCOPES.index(s.scope))
        system = [{"type": "text", "text": s.text} for s in ordered]
        msgs = copy.deepcopy(messages)
        for m in msgs:
            if isinstance(m.get("content"), str):
                m["content"] = [{"type": "text", "text": m["content"]}]

        # Candidate breakpoints with a priority (lower = more important).
        tokens = estimate_tokens(canonical_json({"model": model, "tools": tools}))
        cands: list[tuple[int, str, str, Any]] = []   # (priority, where, why, (kind, index...))
        if tools and not system:
            cands.append((2, "tools", "end of tools", ("tool", len(tools) - 1)))
        groups = [i for i, s in enumerate(ordered) if i == len(ordered) - 1 or ordered[i + 1].scope != s.scope]
        for gi, i in enumerate(groups):
            tokens_here = tokens + estimate_tokens(canonical_json(system[: i + 1]))
            if tokens_here < self.cfg.min_prefix_tokens:
                continue
            last = gi == len(groups) - 1
            cands.append((2 if last else 3, f"system[{i}]", f"end of {ordered[i].scope} segments", ("system", i)))

        positions = self._positions(msgs)
        if positions:
            end = len(positions) - 1
            cands.append((0, f"messages[{positions[end][0]}]", "conversation tail", ("msg", *positions[end])))
            prev = self._prev_end
            if prev is not None and prev < end and end - prev >= self.cfg.lookback // 2:
                cands.append((1, f"messages[{positions[prev][0]}]",
                              f"anchor: {end - prev} blocks added since last request", ("msg", *positions[prev])))
            self._prev_end = end

        chosen = sorted(cands, key=lambda c: c[0])[: self.cfg.max_breakpoints]
        out: list[tuple[str, str]] = []
        for _, where, why, loc in sorted(chosen, key=lambda c: self._order(c[3])):
            if loc[0] == "tool":
                tools[loc[1]]["cache_control"] = _marker(self.cfg.stable_ttl)
            elif loc[0] == "system":
                system[loc[1]]["cache_control"] = _marker(self.cfg.stable_ttl)
            else:
                msgs[loc[1]]["content"][loc[2]]["cache_control"] = _marker(self.cfg.history_ttl)
            out.append((where, why))

        req: dict[str, Any] = {"model": model}
        if tools:
            req["tools"] = tools
        if system:
            req["system"] = system
        req.update(params or {})
        req["messages"] = msgs
        return Layout(req, out)

    # ------------------------------------------------------------------
    @staticmethod
    def _order(loc: Any) -> tuple[int, int, int]:
        rank = {"tool": 0, "system": 1, "msg": 2}[loc[0]]
        return (rank, loc[1], loc[2] if len(loc) > 2 else 0)

    def _positions(self, msgs: list[dict[str, Any]]) -> list[tuple[int, int]]:
        """Lookback positions: the (message, block) of the last cacheable block of each position."""
        out: list[tuple[int, int]] = []
        for mi, m in enumerate(msgs):
            prev_type = None
            for bi, b in enumerate(m.get("content") or []):
                t = b.get("type") if isinstance(b, dict) else None
                if t not in _CACHEABLE:
                    continue
                run = self.cfg.collapse_tool_runs and t in ("tool_use", "tool_result") and t == prev_type
                if run and out:
                    out[-1] = (mi, bi)
                else:
                    out.append((mi, bi))
                prev_type = t
        return out
