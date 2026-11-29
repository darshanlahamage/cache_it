"""Per-run metrics (METHOD §3 and §4).

Every function here works on the run log (list of request records) and the
quality file of a single run. Aggregation across runs lives in ``score.py``.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from ._shared.matrix import Entry, UnknownTarget, lookup
from ._shared.usage import Pricing, normalize_usage
from .stats import slope

BREAK_MIN_TOKENS = 1000
BREAK_MIN_SHARE = 0.05
REBUILD_EVENTS = {"hot_cache_evicted", "process_restart", "pod_switch"}
STABLE_KINDS = ("model", "tools", "system", "params")


class _Targets:
    """Caches matrix entries and pricing per (provider, surface, model)."""

    def __init__(self, pricing_override: Pricing | None = None) -> None:
        self.override = pricing_override
        self._e: dict[tuple[str, str, str], Entry | None] = {}

    def entry(self, r: dict[str, Any]) -> Entry | None:
        key = (r.get("provider"), r.get("surface"), r.get("model"))
        if key not in self._e:
            try:
                self._e[key] = lookup(key)  # type: ignore[arg-type]
            except UnknownTarget:
                self._e[key] = None
        return self._e[key]

    def pricing(self, r: dict[str, Any]) -> Pricing:
        if self.override:
            return self.override
        e = self.entry(r)
        if e is None:
            raise ValueError(f"no support-matrix entry for {r.get('provider')}/{r.get('surface')}/{r.get('model')}; "
                             "pass --pricing")
        return Pricing.from_entry(e)

    def lifetime(self, r: dict[str, Any]) -> float | None:
        e = self.entry(r)
        return e.cache_lifetime_seconds() if e else None

    def lookback(self, r: dict[str, Any]) -> int:
        e = self.entry(r)
        return (e.lookback_blocks or 0) if e else 0

    def min_prefix(self, r: dict[str, Any]) -> int:
        e = self.entry(r)
        return (e.min_prefix_tokens or 0) if e else 0


def _usage(r: dict[str, Any]):
    return normalize_usage(r["usage"], "normalized")


def _kind_of(name: str, rec: dict[str, Any]) -> str:
    for s in rec["section_hashes"]:
        if s["name"] == name:
            return s.get("kind") or ("tools" if name.startswith("tool:") else name)
    return "tools" if name.startswith("tool:") else name


def _is_prefix(a: list[str], b: list[str]) -> bool:
    return len(a) <= len(b) and b[: len(a)] == a


def first_changed(prev: dict[str, Any], cur: dict[str, Any]) -> str | None:
    pmap = {s["name"]: s["sha256"] for s in prev["section_hashes"]}
    cur_names = []
    for s in cur["section_hashes"]:
        kind = s.get("kind", "")
        cur_names.append(s["name"])
        if kind == "turn":
            break
        if kind == "history":
            if not _is_prefix(prev["message_hashes"], cur["message_hashes"]):
                return "history"
            continue
        if pmap.get(s["name"]) != s["sha256"]:
            return s["name"]
    for s in prev["section_hashes"]:
        if s.get("kind") not in ("history", "turn") and s["name"] not in cur_names:
            return s["name"]
    return None


def changed_kinds(prev: dict[str, Any], cur: dict[str, Any]) -> set[str]:
    out = set()
    for kind in STABLE_KINDS:
        a = [(s["name"], s["sha256"]) for s in prev["section_hashes"] if s.get("kind") == kind]
        b = [(s["name"], s["sha256"]) for s in cur["section_hashes"] if s.get("kind") == kind]
        if a != b:
            out.add(kind)
    if not _is_prefix(prev["message_hashes"], cur["message_hashes"]):
        out.add("history")
    return out


def _groups(records: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    g: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in sorted(records, key=lambda r: r["seq"]):
        g[(r["session_id"], r["agent_type"])].append(r)
    return g


def cache_metrics(records: list[dict[str, Any]], *, pricing: Pricing | None = None,
                  output_price_ratio: float = 5.0) -> dict[str, Any]:
    t = _Targets(pricing)
    C = C0 = R = W = O = 0.0
    per_turn_c: dict[int, float] = defaultdict(float)
    per_turn_c0: dict[int, float] = defaultdict(float)
    for r in records:
        u = _usage(r)
        c = t.pricing(r).input_cost(u)
        C += c
        C0 += u.total_input
        R += u.cache_read
        W += u.written
        O += u.output
        per_turn_c[r["turn_index"]] += c
        per_turn_c0[r["turn_index"]] += u.total_input

    breaks: list[dict[str, Any]] = []
    k_by_event: dict[str, list[float]] = defaultdict(list)
    events_checked = events_unexpected = 0
    unexpected: list[dict[str, Any]] = []
    rebuild_events = rebuild_drift = 0
    first_writes: dict[str, float] = defaultdict(float)
    all_writes: dict[str, float] = defaultdict(float)
    wasted = 0.0

    for (sid, agent), recs in _groups(records).items():
        if recs:
            all_w = sum(_usage(x).written for x in recs)
            all_writes[agent] += all_w
            first_writes[agent] += _usage(recs[0]).written
        life = t.lifetime(recs[0]) if recs else None
        for i, cur in enumerate(recs):
            uc = _usage(cur)
            # wasted writes
            if uc.written:
                used = False
                for j in range(i + 1, len(recs)):
                    gap = recs[j]["t_sent_unix"] - recs[j - 1]["t_sent_unix"]
                    if life is not None and gap > life:
                        break
                    if _usage(recs[j]).cache_read > uc.cache_read:
                        used = True
                        break
                if not used:
                    wasted += uc.written
            if i == 0:
                continue
            prev = recs[i - 1]
            up = _usage(prev)
            p_prefix = up.cached_prefix
            ev = cur.get("preceding_event")
            # cache kept per event (3.5)
            if ev and p_prefix > 0:
                k_by_event[ev["type"]].append(min(1.0, uc.cache_read / p_prefix))
            # byte-diff oracle (3.7) and rebuild drift (3.8)
            if ev and not cur.get("rebase"):
                kinds = changed_kinds(prev, cur)
                if ev.get("allowed") is not None:
                    events_checked += 1
                    bad = kinds - set(ev["allowed"]) - {"turn"}
                    if bad:
                        events_unexpected += 1
                        unexpected.append({"event": ev["type"], "step": ev.get("step"), "sections": sorted(bad)})
                if ev["type"] in REBUILD_EVENTS:
                    rebuild_events += 1
                    if kinds:
                        rebuild_drift += 1
            # breaks (3.6)
            lost = p_prefix - uc.cache_read
            if lost > max(BREAK_MIN_SHARE * p_prefix, BREAK_MIN_TOKENS) and uc.total_input >= t.min_prefix(cur):
                changed = first_changed(prev, cur)
                gap = cur["t_sent_unix"] - prev["t_sent_unix"]
                if cur.get("rebase"):
                    cls = "planned"
                elif changed and ev and ev.get("allowed") is not None and _kind_of(changed, cur) in ev["allowed"]:
                    cls = "expected"
                elif changed is None and life is not None and gap > life:
                    cls = "expiry"
                elif changed is None and cur.get("route") != prev.get("route"):
                    cls = "routing"
                elif changed is None and t.lookback(cur) and \
                        cur.get("n_blocks", 0) - prev.get("n_blocks", 0) >= t.lookback(cur):
                    cls = "lookback"
                elif changed is not None:
                    cls = "content"
                else:
                    cls = "provider"
                pr = t.pricing(cur)
                a = min(p_prefix, uc.total_input)
                tier = next(iter(uc.cache_write), "5m")
                ideal = pr.read * a + pr.write_multiplier(tier) * max(0, uc.cached_prefix - a) + uc.uncached_input
                breaks.append({"seq": cur["seq"], "class": cls, "section": changed, "lost_tokens": lost,
                               "extra_cost": max(0.0, pr.input_cost(uc) - ideal), "event": ev["type"] if ev else None})

    by_class: dict[str, int] = defaultdict(int)
    cost_by_section: dict[str, float] = defaultdict(float)
    for b in breaks:
        by_class[b["class"]] += 1
        if b["class"] in ("content", "expected") and b["section"]:
            cost_by_section[b["section"]] += b["extra_cost"]
        elif b["class"] in ("expiry", "routing", "lookback", "provider"):
            cost_by_section[f"({b['class']})"] += b["extra_cost"]
    n = len(records) or 1
    turns = sorted(per_turn_c)
    m_t = {k: (per_turn_c[k] / per_turn_c0[k] if per_turn_c0[k] else None) for k in turns}
    xs = [k for k in turns if k >= 3 and m_t[k] is not None]
    return {
        "requests": len(records),
        "input_cost": C, "caching_off_cost": C0,
        "output_tokens": O, "total_cost": C + output_price_ratio * O,
        "M": (C / C0) if C0 else None,
        "RPW": (R / W) if W else None,
        "K_by_event": {k: sorted(v) for k, v in k_by_event.items()},
        "breaks": breaks,
        "breaks_per_100": {k: 100.0 * v / n for k, v in by_class.items()},
        "break_cost_by_section": dict(cost_by_section),
        "UC": (events_unexpected / events_checked) if events_checked else 0.0,
        "unexpected_changes": unexpected,
        "D": (rebuild_drift / rebuild_events) if rebuild_events else 0.0,
        "CS": {a: (first_writes[a] / all_writes[a]) if all_writes[a] else 0.0 for a in all_writes},
        "WW": (wasted / W) if W else 0.0,
        "M_by_turn": m_t,
        "M_slope": slope(xs, [m_t[k] for k in xs]) if len(xs) >= 2 else None,
    }


def quality_metrics(q: dict[str, Any]) -> dict[str, Any]:
    tasks = [t for t in q["tasks"] if t["success"] is not None]
    sel = [t["selection"] for t in q["tasks"] if t["selection"] is not None]
    calls = q["tool_calls"]
    nc = len(calls)
    requests = sum(t["requests"] for t in q["tasks"])
    return {
        "tasks": len(tasks), "successes": sum(1 for t in tasks if t["success"]),
        "s": (sum(1 for t in tasks if t["success"]) / len(tasks)) if tasks else None,
        "a": (sum(1 for x in sel if x) / len(sel)) if sel else None,
        "q_stale": (sum(c["stale"] for c in calls) / nc) if nc else 0.0,
        "q_unknown": (sum(c["unknown"] for c in calls) / nc) if nc else 0.0,
        "q_args": (sum(not c["valid_args"] for c in calls) / nc) if nc else 0.0,
        "permission_violations": sum(c["permission_violation"] for c in calls),
        "h": (requests / q["turns"]) if q.get("turns") else None,
        "na": q.get("na", False), "unsupported": q.get("unsupported", []),
        "category": q.get("category", "other"),
    }


def run_metrics(records: list[dict[str, Any]], quality: dict[str, Any], *, pricing: Pricing | None = None,
                output_price_ratio: float = 5.0) -> dict[str, Any]:
    out = cache_metrics(records, pricing=pricing, output_price_ratio=output_price_ratio)
    out.update(quality_metrics(quality))
    out["CPS"] = (out["total_cost"] / out["successes"]) if out["successes"] else None
    return out
