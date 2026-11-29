"""Production drift detection (METHOD §3.11): one-sided CUSUM on the cache
read ratio per time window, per (model, agent type)."""

from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any

from ._shared.usage import normalize_usage


def read_ratio_windows(records: list[dict[str, Any]], window_s: float) -> dict[tuple[str, str], list[dict[str, Any]]]:
    buckets: dict[tuple[str, str], dict[int, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        t = r.get("t_sent_unix")
        if t is None:
            continue
        buckets[(r.get("model"), r.get("agent_type", "main"))][int(t // window_s)].append(r)
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, wins in buckets.items():
        series = []
        for w in sorted(wins):
            R = T = 0
            sections: dict[str, int] = defaultdict(int)
            for r in wins[w]:
                u = normalize_usage(r["usage"], "normalized")
                R += u.cache_read
                T += u.total_input
                miss = r.get("miss") or {}
                if miss.get("section"):
                    sections[miss["section"]] += 1
            series.append({"window": w, "start": w * window_s, "rho": (R / T) if T else None,
                           "requests": len(wins[w]), "top_break_sections": sorted(sections, key=lambda s: -sections[s])[:3]})
        out[key] = series
    return out


def cusum(series: list[dict[str, Any]], reference_windows: int = 24, k_sigma: float = 0.5,
          h_sigma: float = 5.0) -> list[dict[str, Any]]:
    vals = [s["rho"] for s in series if s["rho"] is not None]
    ref = vals[:reference_windows]
    if len(ref) < 3:
        return []
    mu0 = statistics.fmean(ref)
    sigma = statistics.pstdev(ref) or 0.01
    k, h = k_sigma * sigma, h_sigma * sigma
    S = 0.0
    alarms = []
    for s in series[len(ref):]:
        if s["rho"] is None:
            continue
        S = max(0.0, S + (mu0 - s["rho"] - k))
        if S > h:
            alarms.append({**s, "cusum": S, "reference_mean": mu0})
            S = 0.0
    return alarms


def detect(records: list[dict[str, Any]], *, window_s: float = 3600.0, reference_windows: int = 24) -> dict[str, Any]:
    out = {}
    for (model, agent), series in read_ratio_windows(records, window_s).items():
        out[f"{model}/{agent}"] = {"windows": len(series), "alarms": cusum(series, reference_windows)}
    return out
