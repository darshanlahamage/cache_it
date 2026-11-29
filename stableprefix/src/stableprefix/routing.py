"""Cache affinity: keep each session on the cache that already holds its prefix.

Prompt caches are local. Anthropic caches are separate per organization (and
per workspace on the Claude API); in practice, different regions or endpoints
should be treated as separate caches. OpenAI keeps entries on individual
machines and routes by a prefix hash plus an optional ``prompt_cache_key``.

So a load balancer that spreads one conversation across regions, accounts or
deployments turns most requests into cold starts. Route by session instead:

- :func:`pick_endpoint` uses rendezvous hashing: a session always maps to the
  same endpoint, and when an endpoint goes down only its sessions move. When
  it comes back they move back, while their old cache may still be warm.
- :func:`cache_key` gives a stable ``prompt_cache_key`` for a shared prefix.
  :func:`sharded_key` spreads a very busy prefix over a few keys
  deterministically (OpenAI suggests roughly 15 requests per minute per key
  on older models).
- :func:`failover_cost` is what moving a session costs, to weigh against
  waiting for the original endpoint.
"""

from __future__ import annotations

import hashlib
from typing import Iterable, Sequence


def _score(key: str, endpoint: str) -> int:
    return int.from_bytes(hashlib.sha256(f"{key}\x00{endpoint}".encode()).digest()[:8], "big")


def pick_endpoint(session_key: str, endpoints: Sequence[str], healthy: Iterable[str] | None = None) -> str:
    """Rendezvous (highest random weight) choice of endpoint for a session."""
    pool = [e for e in endpoints if healthy is None or e in set(healthy)]
    if not pool:
        raise ValueError("no healthy endpoint")
    return max(pool, key=lambda e: _score(session_key, e))


def cache_key(*parts: str) -> str:
    """Stable key for a shared prefix, e.g. ``cache_key("support-agent", "v12", tenant_id)``."""
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:32]


def sharded_key(base: str, session_id: str, shards: int) -> str:
    """Spread one hot prefix over ``shards`` keys; a session always gets the same shard."""
    if shards <= 1:
        return base
    n = int.from_bytes(hashlib.sha256(session_id.encode()).digest()[:4], "big") % shards
    return f"{base}-{n}"


def failover_cost(prefix_tokens: int, read: float, write: float) -> float:
    """Extra input cost (base-token units) of serving the next request from a cold cache."""
    return (write - read) * prefix_tokens
