"""Cache tracker: per-request cache accounting and miss attribution.

For every request/response pair the tracker normalizes usage, hashes each
section, compares with the previous request of the same session and agent,
classifies any cache miss, attributes it to the first changed section (down
to a single tool), and computes what the miss cost.

Records follow the cachebench run-log format, so production logs can be
scored by cachebench directly.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .matrix import Entry, Target, lookup
from .sections import SplitRequest, first_changed_section, split_request
from .usage import Pricing, Usage, normalize_usage

_API_FOR_PROVIDER = {
    "anthropic": ("anthropic-messages", "anthropic"),
    "openai": ("openai-responses", "openai-responses"),
}
MISS_MIN_TOKENS = 1000
MISS_MIN_SHARE = 0.05


_SOURCE_BY_KIND = {"model": "model", "tools": "capability", "system": "layout", "params": "params",
                   "history": "history-rewrite"}


@dataclass
class Miss:
    cause: str            # planned | expiry | content | lookback | provider
    section: str | None   # first changed section for content misses
    lost_tokens: int
    extra_cost: float     # in base-input-token units
    source: str = ""
    """Best guess at the source: model, capability, layout, params, history-rewrite,
    lifetime, breakpoints, routing-or-provider, planned."""


def count_blocks(request: dict[str, Any]) -> int:
    """Content blocks in the conversation (for the lookback check)."""
    n = 0
    for m in request.get("messages", request.get("input", [])) or []:
        c = m.get("content") if isinstance(m, dict) else None
        n += len(c) if isinstance(c, list) else 1
    return n


@dataclass
class Record:
    data: dict[str, Any]
    miss: Miss | None = None
    usage: Usage = field(default_factory=Usage)


class CacheTracker:
    def __init__(self, target: Target | tuple[str, str, str], *, request_api: str | None = None,
                 usage_api: str | None = None, sink: str | Callable[[dict[str, Any]], None] | None = None,
                 pricing: Pricing | None = None, entry: Entry | None = None) -> None:
        self.target = Target.of(target)
        self.entry = entry or lookup(self.target)
        default_req, default_usage = _API_FOR_PROVIDER.get(self.target.provider, ("anthropic-messages", "anthropic"))
        if self.target.surface == "bedrock" and usage_api is None:
            default_usage = "anthropic"
        self.request_api = request_api or default_req
        self.usage_api = usage_api or default_usage
        self.pricing = pricing or Pricing.from_entry(self.entry)
        self._sink = self._make_sink(sink)
        self._prev: dict[tuple[str, str], tuple[SplitRequest, Usage, float, dict[str, Any]]] = {}
        self.lookback = self.entry.lookback_blocks
        self._seq: dict[str, int] = {}

    @staticmethod
    def _make_sink(sink: Any) -> Callable[[dict[str, Any]], None] | None:
        if sink is None or callable(sink):
            return sink
        if isinstance(sink, str) and sink.startswith("jsonl:"):
            path = sink[len("jsonl:"):]

            def write(rec: dict[str, Any]) -> None:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return write
        if sink == "otel":
            try:
                from opentelemetry import trace  # type: ignore
            except ImportError as e:  # pragma: no cover
                raise ImportError("sink='otel' needs `pip install stableprefix[otel]`") from e

            def emit(rec: dict[str, Any]) -> None:
                span = trace.get_current_span()
                u = rec["usage"]
                span.set_attribute("gen_ai.usage.cache_read.input_tokens", u["cache_read"])
                span.set_attribute("gen_ai.usage.cache_write.input_tokens", sum(u["cache_write"].values()))
                if rec.get("miss"):
                    span.set_attribute("stableprefix.miss.cause", rec["miss"]["cause"])
                    span.set_attribute("stableprefix.miss.section", rec["miss"]["section"] or "")
                    span.set_attribute("stableprefix.miss.extra_cost_tokens", rec["miss"]["extra_cost"])
            return emit
        raise ValueError(f"unknown sink {sink!r}")

    def last_request(self, session_id: str, agent_type: str = "main") -> dict[str, Any] | None:
        prev = self._prev.get((session_id, agent_type))
        return prev[3] if prev else None

    def observe(self, request: dict[str, Any], response: dict[str, Any], *, session_id: str,
                agent_type: str = "main", preceding_event: dict[str, Any] | None = None,
                rebuild: bool = False, t_sent: float | None = None, ttft_ms: float | None = None) -> Record:
        """Record one request/response. ``response`` may be the full response
        or just its ``usage`` object."""
        t_sent = time.time() if t_sent is None else t_sent
        usage_raw = response.get("usage", response)
        u = normalize_usage(usage_raw, self.usage_api)
        split = split_request(request, self.request_api)
        key = (session_id, agent_type)
        seq = self._seq.get(session_id, 0)
        self._seq[session_id] = seq + 1

        miss = None
        prev = self._prev.get(key)
        if prev is not None:
            miss = self._classify(prev, split, u, t_sent, rebuild, count_blocks(request) - count_blocks(prev[3]))
        self._prev[key] = (split, u, t_sent, request)

        rec = {
            "session_id": session_id, "agent_type": agent_type, "seq": seq,
            "provider": self.target.provider, "surface": self.target.surface, "model": self.target.model,
            "t_sent": datetime.fromtimestamp(t_sent, timezone.utc).isoformat(),
            "t_sent_unix": t_sent, "ttft_ms": ttft_ms,
            "preceding_event": preceding_event,
            "section_hashes": split.as_log(), "message_hashes": list(split.message_hashes),
            "usage_raw": usage_raw, "usage": u.as_dict(),
            "provider_miss_reason": (response.get("diagnostics") or {}).get("cache_miss_reason") if isinstance(response, dict) else None,
            "rebase": rebuild, "n_blocks": count_blocks(request),
            "miss": vars(miss) if miss else None,
        }
        if self._sink:
            self._sink(rec)
        return Record(rec, miss, u)

    def _classify(self, prev: tuple[SplitRequest, Usage, float, dict[str, Any]], cur: SplitRequest, u: Usage,
                  t_sent: float, rebuild: bool, blocks_added: int = 0) -> Miss | None:
        p_split, p_usage, p_time, _ = prev
        p_prefix = p_usage.cached_prefix
        lost = p_prefix - u.cache_read
        if lost <= max(MISS_MIN_SHARE * p_prefix, MISS_MIN_TOKENS):
            return None
        changed = first_changed_section(p_split, cur)
        life = self.entry.cache_lifetime_seconds()
        if rebuild:
            cause = "planned"
        elif changed is not None:
            cause = "content"
        elif life is not None and (t_sent - p_time) > life:
            cause = "expiry"
        elif self.lookback and blocks_added >= self.lookback:
            cause = "lookback"
        else:
            cause = "provider"
        source = {"planned": "planned", "expiry": "lifetime", "lookback": "breakpoints",
                  "provider": "routing-or-provider"}.get(cause, "")
        if cause == "content":
            kind = next((s.kind for s in cur.sections if s.name == changed), None) or (
                "tools" if (changed or "").startswith("tool:") else changed or "")
            source = _SOURCE_BY_KIND.get(kind, kind)
        a = min(p_prefix, u.total_input)
        tier = next(iter(u.cache_write), "5m")
        ideal = self.pricing.read * a + self.pricing.write_multiplier(tier) * max(0, u.cached_prefix - a) + u.uncached_input
        extra = self.pricing.input_cost(u) - ideal
        return Miss(cause, changed if cause == "content" else None, lost, round(max(0.0, extra), 2), source)
