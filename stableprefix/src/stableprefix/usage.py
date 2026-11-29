"""Normalize provider usage reports into four disjoint counts.

Every provider reports cache usage differently, and some include cached
tokens in "input" while others don't. Everything downstream works with:

- ``cache_read``: input tokens served from cache
- ``cache_write``: input tokens written to cache, per TTL tier
- ``uncached_input``: input tokens neither read from nor written to cache
- ``output``: output tokens

This is the same mapping as cachebench METHOD §2.1.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

USAGE_APIS = (
    "anthropic", "bedrock-converse", "openai-responses", "openai-chat",
    "gemini", "deepseek", "otel", "normalized",
)


@dataclass(frozen=True)
class Usage:
    cache_read: int = 0
    cache_write: dict[str, int] = field(default_factory=dict)
    uncached_input: int = 0
    output: int = 0

    @property
    def written(self) -> int:
        return sum(self.cache_write.values())

    @property
    def total_input(self) -> int:
        return self.cache_read + self.written + self.uncached_input

    @property
    def cached_prefix(self) -> int:
        """Tokens read from or written to cache (``P`` in METHOD §3.5)."""
        return self.cache_read + self.written

    def as_dict(self) -> dict[str, Any]:
        return {
            "cache_read": self.cache_read,
            "cache_write": dict(self.cache_write),
            "uncached_input": self.uncached_input,
            "output": self.output,
        }


def _g(d: Any, *path: str, default: int = 0) -> int:
    cur = d
    for p in path:
        if not isinstance(cur, dict) or cur.get(p) is None:
            return default
        cur = cur[p]
    try:
        return int(cur)
    except (TypeError, ValueError):
        return default


def normalize_usage(usage: dict[str, Any], api: str) -> Usage:
    """Convert a provider ``usage`` object into :class:`Usage`."""
    if api == "normalized":
        return Usage(
            int(usage.get("cache_read", 0)),
            {k: int(v) for k, v in (usage.get("cache_write") or {}).items()},
            int(usage.get("uncached_input", 0)),
            int(usage.get("output", 0)),
        )
    if api == "anthropic":
        r = _g(usage, "cache_read_input_tokens")
        cc = usage.get("cache_creation") or {}
        w5, w1 = _g(cc, "ephemeral_5m_input_tokens"), _g(cc, "ephemeral_1h_input_tokens")
        writes: dict[str, int] = {}
        if w5 or w1:
            if w5:
                writes["5m"] = w5
            if w1:
                writes["1h"] = w1
        elif _g(usage, "cache_creation_input_tokens"):
            writes["5m"] = _g(usage, "cache_creation_input_tokens")
        return Usage(r, writes, _g(usage, "input_tokens"), _g(usage, "output_tokens"))
    if api == "bedrock-converse":
        w = _g(usage, "cacheWriteInputTokens")
        return Usage(_g(usage, "cacheReadInputTokens"), {"5m": w} if w else {},
                     _g(usage, "inputTokens"), _g(usage, "outputTokens"))
    if api == "openai-responses":
        r = _g(usage, "input_tokens_details", "cached_tokens")
        w = _g(usage, "input_tokens_details", "cache_write_tokens") or _g(usage, "cache_write_tokens")
        total = _g(usage, "input_tokens")
        return Usage(r, {"default": w} if w else {}, max(0, total - r - w), _g(usage, "output_tokens"))
    if api == "openai-chat":
        r = _g(usage, "prompt_tokens_details", "cached_tokens")
        return Usage(r, {}, max(0, _g(usage, "prompt_tokens") - r), _g(usage, "completion_tokens"))
    if api == "gemini":
        r = _g(usage, "cachedContentTokenCount")
        return Usage(r, {}, max(0, _g(usage, "promptTokenCount") - r), _g(usage, "candidatesTokenCount"))
    if api == "deepseek":
        return Usage(_g(usage, "prompt_cache_hit_tokens"), {}, _g(usage, "prompt_cache_miss_tokens"),
                     _g(usage, "completion_tokens"))
    if api == "otel":
        r = _g(usage, "gen_ai.usage.cache_read.input_tokens")
        w = _g(usage, "gen_ai.usage.cache_write.input_tokens") or _g(usage, "gen_ai.usage.cache_creation.input_tokens")
        total = _g(usage, "gen_ai.usage.input_tokens")
        return Usage(r, {"default": w} if w else {}, max(0, total - r - w), _g(usage, "gen_ai.usage.output_tokens"))
    raise ValueError(f"unknown usage api {api!r}; expected one of {USAGE_APIS}")


@dataclass(frozen=True)
class Pricing:
    """Cache price multipliers relative to the base input price."""

    read: float
    write: dict[str, float]

    def write_multiplier(self, tier: str) -> float:
        if tier in self.write:
            return self.write[tier]
        if self.write:
            return next(iter(self.write.values()))
        return 1.0

    def input_cost(self, u: Usage) -> float:
        """Input cost in units of base-price input tokens (``C_i / p_in``)."""
        return self.read * u.cache_read + sum(self.write_multiplier(t) * n for t, n in u.cache_write.items()) + u.uncached_input

    @classmethod
    def from_entry(cls, entry: Any) -> "Pricing":
        r = entry.read_multiplier
        if r is None:
            raise ValueError(
                f"support matrix entry {entry.get('id')} has no read multiplier; pass an explicit Pricing")
        writes = entry.write_multipliers()
        if not writes:
            writes = {"default": 1.0}
        return cls(float(r), writes)
