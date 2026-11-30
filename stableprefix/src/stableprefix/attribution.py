"""One definition of a cache miss, shared by the live tracker and cachebench.

Both :class:`stableprefix.CacheTracker` (production) and cachebench (offline
scoring) use these functions, so a miss is detected, classified and priced the
same way in both places (cachebench METHOD §3.6).
"""

from __future__ import annotations

from typing import Any

from .usage import Pricing, Usage

MIN_TOKENS = 1000
MIN_SHARE = 0.05

# cause -> source of misses, for causes that are not about a changed section
_SOURCE_BY_CAUSE = {"planned": "planned", "expected": "expected", "expiry": "lifetime", "routing": "routing",
                    "lookback": "breakpoints", "provider": "provider"}
# section kind -> source, for content misses
_SOURCE_BY_KIND = {"model": "model", "tools": "capability", "system": "layout", "params": "params",
                   "history": "history-rewrite"}


def is_miss(prev_prefix: int, cache_read: int) -> bool:
    """True when the request read noticeably less than the previous request's cached prefix."""
    return prev_prefix - cache_read > max(MIN_SHARE * prev_prefix, MIN_TOKENS)


def classify(*, rebase: bool, changed: str | None, changed_kind: str | None = None,
             allowed: list[str] | None = None, gap: float = 0.0, lifetime: float | None = None,
             route_changed: bool = False, blocks_added: int = 0, lookback: int | None = None) -> str:
    """Cause of a miss: planned, expected, expiry, routing, lookback, content or provider."""
    if rebase:
        return "planned"
    if changed is not None:
        return "expected" if allowed is not None and changed_kind in allowed else "content"
    if lifetime is not None and gap > lifetime:
        return "expiry"
    if route_changed:
        return "routing"
    if lookback and blocks_added >= lookback:
        return "lookback"
    return "provider"


def source_of(cause: str, changed_kind: str | None = None) -> str:
    if cause in ("content", "expected") and changed_kind:
        return _SOURCE_BY_KIND.get(changed_kind, changed_kind)
    return _SOURCE_BY_CAUSE.get(cause, cause)


def kind_of(section: str | None, sections: list[Any]) -> str | None:
    """Kind of a named section; ``sections`` holds objects or dicts with ``name`` and ``kind``."""
    if section is None:
        return None
    for s in sections:
        name, kind = (s.get("name"), s.get("kind")) if isinstance(s, dict) else (s.name, s.kind)
        if name == section:
            return kind
    return "tools" if section.startswith("tool:") else section


def miss_cost(pricing: Pricing, prev_prefix: int, u: Usage) -> float:
    """Extra input cost (base-token units) compared with reading the whole previous prefix."""
    a = min(prev_prefix, u.total_input)
    tier = next(iter(u.cache_write), "5m")
    ideal = pricing.read * a + pricing.write_multiplier(tier) * max(0, u.cached_prefix - a) + u.uncached_input
    return max(0.0, pricing.input_cost(u) - ideal)
