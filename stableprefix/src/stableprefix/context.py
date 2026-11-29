"""Context management that does not keep breaking the cache.

Long agent sessions outgrow the context window, or get expensive because old
tool results are re-sent on every request. Harnesses then drop or shorten old
content. Any change to old content is a rewrite: everything after the first
changed message is no longer cached and is written again.

That makes *how often* you trim as important as *what* you trim:

- A sliding window (drop the oldest message each turn) changes the start of
  history on every request, so the conversation is never read from cache.
- Clearing one old tool result per turn has the same problem.

The fix is to trim in batches with two thresholds. When the context passes the
high watermark, trim down to the low watermark in one go. Between the two, the
history only grows, so every request reads the cache. And when the cache is
already cold anyway (the user was idle past the TTL, the model changed, the
session was restored), trimming is nearly free, so do pending trimming then.

:class:`ContextManager` makes that decision. :func:`clear_tool_results`
replaces old tool results with a fixed placeholder, oldest first, leaving
the message structure (and tool_use / tool_result pairing) intact. If
clearing is not enough, the decision says so and the harness summarizes
(compacts) instead.

After any trim, call ``LayoutPlanner.reset()`` and rewrite the session store
(``SessionStore.rewrite``), and mark the request as a planned rebuild in
your tracker.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Literal

from .canonical import canonical_json, estimate_tokens

PLACEHOLDER = "[older tool result removed to save context]"


@dataclass
class ContextPolicy:
    high_watermark: int
    """Trim when the context is above this many tokens."""
    low_watermark: int
    """Trim down to this many tokens."""
    keep_recent: int = 4
    """Never touch the last N messages."""
    opportunistic_from: int | None = None
    """When the cache is cold, trim if above this. Defaults to halfway between the watermarks."""
    placeholder: str = PLACEHOLDER

    def __post_init__(self) -> None:
        if self.low_watermark >= self.high_watermark:
            raise ValueError("low_watermark must be below high_watermark")
        if self.opportunistic_from is None:
            self.opportunistic_from = (self.low_watermark + self.high_watermark) // 2


@dataclass(frozen=True)
class ContextDecision:
    action: Literal["none", "trim"]
    reason: str
    target_tokens: int | None = None


def message_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(canonical_json(m)) for m in messages)


def break_even_requests(rewritten_tokens: int, removed_tokens: int, read: float, write: float) -> float:
    """Requests after which a trim pays for itself.

    A trim re-writes ``rewritten_tokens`` once (costing ``write`` instead of
    ``read`` per token) and then saves reading ``removed_tokens`` on every
    later request.
    """
    if removed_tokens <= 0 or read <= 0:
        return float("inf")
    return (write - read) * rewritten_tokens / (read * removed_tokens)


class ContextManager:
    def __init__(self, policy: ContextPolicy) -> None:
        self.policy = policy

    def decide(self, context_tokens: int, *, cache_cold: bool = False) -> ContextDecision:
        p = self.policy
        if context_tokens > p.high_watermark:
            return ContextDecision("trim", f"context {context_tokens} above high watermark {p.high_watermark}",
                                   p.low_watermark)
        if cache_cold and context_tokens > (p.opportunistic_from or 0):
            return ContextDecision("trim", "cache is cold anyway; trimming now costs almost nothing", p.low_watermark)
        return ContextDecision("none", "below watermark; keep history append-only")

    def apply(self, messages: list[dict[str, Any]], decision: ContextDecision) -> tuple[list[dict[str, Any]], int, bool]:
        """Apply a trim decision. Returns (messages, tokens removed, enough).

        ``enough`` is False when clearing tool results could not reach the
        target: summarize (compact) the history instead.
        """
        if decision.action != "trim" or decision.target_tokens is None:
            return messages, 0, True
        return clear_tool_results(messages, decision.target_tokens, keep_recent=self.policy.keep_recent,
                                  placeholder=self.policy.placeholder)


def clear_tool_results(messages: list[dict[str, Any]], target_tokens: int, *, keep_recent: int = 4,
                       placeholder: str = PLACEHOLDER) -> tuple[list[dict[str, Any]], int, bool]:
    """Replace the oldest tool results with ``placeholder`` until history fits ``target_tokens``."""
    msgs = copy.deepcopy(messages)
    total = message_tokens(msgs)
    before = total
    limit = max(0, len(msgs) - keep_recent)
    for m in msgs[:limit]:
        if total <= target_tokens:
            break
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("content") != placeholder:
                old = estimate_tokens(canonical_json(b))
                b["content"] = placeholder
                total -= old - estimate_tokens(canonical_json(b))
    return msgs, before - total, total <= target_tokens
