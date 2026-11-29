"""Aggregate runs, apply verdict rules (METHOD §5), regression (§5.4),
robustness score and cost–quality frontier (§3.11)."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._shared.usage import Pricing
from .metrics import run_metrics
from .models import METHOD_VERSION
from .recorder import read_log
from .stats import ci_diff, ci_mean, ci_ratio, mean

BASELINE = "baseline"
SCALAR_KEYS = ("M", "RPW", "UC", "D", "WW", "CPS", "M_slope", "s", "a", "q_stale", "q_unknown", "q_args", "h",
               "total_cost", "input_cost")


@dataclass
class Margins:
    s: float = 0.02
    a: float = 0.02
    q: float = 0.01
    reg_M: float = 0.05
    reg_CPS: float = 0.10
    reg_RS: float = 0.10


@dataclass
class Group:
    scenario: str
    variant: str
    runs: list[dict[str, Any]] = field(default_factory=list)

    def values(self, key: str) -> list[Any]:
        return [r.get(key) for r in self.runs]

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"runs": len(self.runs)}
        for k in SCALAR_KEYS:
            vals = self.values(k)
            out[k] = {"mean": mean(vals), "ci": ci_mean(vals)}
        k_ev: dict[str, list[float]] = defaultdict(list)
        sections: dict[str, float] = defaultdict(float)
        classes: dict[str, list[float]] = defaultdict(list)
        cs: dict[str, list[float]] = defaultdict(list)
        unexpected: list[Any] = []
        for r in self.runs:
            for ev, ks in r["K_by_event"].items():
                k_ev[ev].extend(ks)
            for sec, c in r["break_cost_by_section"].items():
                sections[sec] += c / len(self.runs)
            for cls, v in r["breaks_per_100"].items():
                classes[cls].append(v)
            for agent, v in r["CS"].items():
                cs[agent].append(v)
            unexpected.extend(r["unexpected_changes"])
        out["K_by_event"] = {ev: _median_iqr(v) for ev, v in k_ev.items()}
        out["break_cost_by_section"] = dict(sorted(sections.items(), key=lambda kv: -kv[1]))
        out["breaks_per_100"] = {c: mean(v) for c, v in classes.items()}
        out["CS"] = {a: mean(v) for a, v in cs.items()}
        out["unexpected_changes"] = unexpected[:20]
        out["permission_violations"] = sum(r["permission_violations"] for r in self.runs)
        out["na"] = any(r["na"] for r in self.runs)
        out["category"] = self.runs[0].get("category", "other") if self.runs else "other"
        return out


def _median_iqr(v: list[float]) -> dict[str, float]:
    s = sorted(v)
    if not s:
        return {}
    q = lambda p: s[min(len(s) - 1, int(p * (len(s) - 1) + 0.5))]  # noqa: E731
    return {"median": q(0.5), "p25": q(0.25), "p75": q(0.75), "n": len(s)}


def load_groups(runs_dir: str | Path, *, pricing: Pricing | None = None,
                output_price_ratio: float = 5.0) -> dict[tuple[str, str], Group]:
    root = Path(runs_dir)
    groups: dict[tuple[str, str], Group] = {}
    for qpath in sorted(root.glob("*/*/run-*.quality.json")):
        variant, scenario = qpath.parent.parent.name, qpath.parent.name
        log = qpath.with_name(qpath.name.replace(".quality.json", ".jsonl"))
        q = json.loads(qpath.read_text())
        m = run_metrics(read_log(log) if log.exists() else [], q, pricing=pricing,
                        output_price_ratio=output_price_ratio)
        m["base_id"] = q.get("base_id", scenario)
        groups.setdefault((scenario, variant), Group(scenario, variant)).runs.append(m)
    return groups


def verdict(cand: Group, base: Group | None, m: Margins = Margins()) -> dict[str, Any]:
    """Outcome per METHOD §5.3."""
    reasons: list[str] = []
    if any(r["na"] for r in cand.runs):
        return {"outcome": "N/A", "reasons": ["adapter does not support an event in this scenario"]}
    quality_fail = False
    if sum(r["permission_violations"] for r in cand.runs) > 0:
        quality_fail = True
        reasons.append("called a tool removed by permission_downgrade")
    checks: dict[str, Any] = {}
    if base is not None and base.runs:
        for key, margin, higher_is_better in (("s", m.s, True), ("a", m.a, True), ("q_stale", m.q, False),
                                              ("q_unknown", m.q, False), ("q_args", m.q, False)):
            d = ci_diff(cand.values(key), base.values(key))
            checks[key] = d
            if d is None:
                continue
            if higher_is_better and d[0] < -margin:
                quality_fail = True
                reasons.append(f"{key} worse than baseline (diff CI {d[0]:+.3f}..{d[1]:+.3f})")
            if not higher_is_better and d[1] > margin:
                quality_fail = True
                reasons.append(f"{key} higher than baseline (diff CI {d[0]:+.3f}..{d[1]:+.3f})")
    m_ci = ci_mean(cand.values("M"))
    cost_fail = m_ci is None or m_ci[1] >= 1.0
    if cost_fail:
        reasons.append("cost multiplier not reliably below 1" if m_ci else "no cost data")
    warn = (mean(cand.values("UC")) or 0) > 0 or (mean(cand.values("D")) or 0) > 0
    if quality_fail and cost_fail:
        outcome = "FAIL (quality, cost)"
    elif quality_fail:
        outcome = "FAIL (quality)"
    elif cost_fail:
        outcome = "FAIL (cost)"
    else:
        outcome = "WARN" if warn else "PASS"
        if warn:
            reasons.append("unexpected section changes or rebuild drift")
    rel = ci_ratio(cand.values("M"), base.values("M")) if base else None
    return {"outcome": outcome, "reasons": reasons, "M_ci": m_ci, "quality_diffs": checks, "M_vs_baseline": rel}


def regression(new: Group, prev: Group, m: Margins = Margins(), rs_new: float | None = None,
               rs_prev: float | None = None) -> dict[str, Any]:
    """METHOD §5.4: did ``new`` get meaningfully worse than ``prev``?"""
    found: list[str] = []
    improved: list[str] = []
    d = ci_diff(new.values("M"), prev.values("M"))
    if d and d[1] > m.reg_M:
        found.append(f"cost multiplier up (diff CI {d[0]:+.3f}..{d[1]:+.3f})")
    if d and d[1] < -m.reg_M:
        improved.append("cost multiplier down")
    r = ci_ratio(new.values("CPS"), prev.values("CPS"))
    if r and r[1] > 1 + m.reg_CPS:
        found.append(f"cost per successful task up (ratio CI {r[0]:.2f}..{r[1]:.2f})")
    for key, margin, better_high in (("s", m.s, True), ("q_stale", m.q, False)):
        d2 = ci_diff(new.values(key), prev.values(key))
        if d2 is None:
            continue
        if better_high and d2[0] < -margin:
            found.append(f"{key} down (diff CI {d2[0]:+.3f}..{d2[1]:+.3f})")
        if not better_high and d2[1] > margin:
            found.append(f"{key} up (diff CI {d2[0]:+.3f}..{d2[1]:+.3f})")
    prev_sources = {s for r_ in prev.runs for s in r_["break_cost_by_section"]} | \
                   {s for r_ in prev.runs for u in r_["unexpected_changes"] for s in u["sections"]}
    new_sources = {s for r_ in new.runs for s in r_["break_cost_by_section"]} | \
                  {s for r_ in new.runs for u in r_["unexpected_changes"] for s in u["sections"]}
    fresh = sorted(new_sources - prev_sources)
    if fresh:
        found.append(f"new cache-break source(s): {', '.join(fresh)}")
    if rs_new is not None and rs_prev is not None and rs_new < rs_prev - m.reg_RS:
        found.append(f"robustness score down ({rs_prev:.2f} -> {rs_new:.2f})")
    prev_slope_flag = _degrading(prev)
    if _degrading(new) and not prev_slope_flag:
        found.append("savings now degrade over session length")
    return {"regressed": bool(found), "findings": found, "improved": improved}


def _degrading(g: Group) -> bool:
    ci = ci_mean(g.values("M_slope"))
    return bool(ci and ci[0] > 0)


def robustness(groups: dict[tuple[str, str], Group], variant: str, base_scenario: str,
               m: Margins = Margins()) -> float | None:
    """Share of fuzzed variants of ``base_scenario`` that pass (point estimates)."""
    fuzz = [g for (sc, v), g in groups.items() if v == variant and sc.startswith(base_scenario + "~f")]
    if not fuzz:
        return None
    base = groups.get((base_scenario, BASELINE))
    passed = 0
    for g in fuzz:
        r = g.runs[0]
        ok = r["M"] is not None and r["M"] < 1 and r["permission_violations"] == 0
        if base and ok:
            for key, higher in (("s", True), ("q_stale", False)):
                bv, cv = mean(base.values(key)), r.get(key)
                if bv is None or cv is None:
                    continue
                if higher and cv < bv - m.s:
                    ok = False
                if not higher and cv > bv + m.q:
                    ok = False
        passed += ok
    return passed / len(fuzz)


def frontier(points: dict[str, tuple[float, float]]) -> list[str]:
    """Non-dominated strategies given ``{name: (M, s)}`` (lower M, higher s is better)."""
    keep = []
    for n, (m_, s_) in points.items():
        dominated = any((m2 <= m_ and s2 >= s_ and (m2 < m_ or s2 > s_)) for n2, (m2, s2) in points.items() if n2 != n)
        if not dominated:
            keep.append(n)
    return sorted(keep)


def score_dir(runs_dir: str | Path, *, pricing: Pricing | None = None, margins: Margins = Margins(),
              output_price_ratio: float = 5.0) -> dict[str, Any]:
    groups = load_groups(runs_dir, pricing=pricing, output_price_ratio=output_price_ratio)
    variants = sorted({v for _, v in groups})
    scenarios = sorted({s for s, _ in groups if "~f" not in s})
    results: dict[str, Any] = {}
    strategy_points: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for sc in scenarios:
        base = groups.get((sc, BASELINE))
        for v in variants:
            g = groups.get((sc, v))
            if g is None:
                continue
            entry = {"summary": g.summary()}
            if v != BASELINE:
                entry["verdict"] = verdict(g, base, margins)
                entry["RS"] = robustness(groups, v, sc, margins)
                mm, ss = mean(g.values("M")), mean(g.values("s"))
                if mm is not None and ss is not None:
                    strategy_points[v].append((mm, ss))
            results.setdefault(sc, {})[v] = entry
    pts = {v: (sum(p[0] for p in ps) / len(ps), sum(p[1] for p in ps) / len(ps)) for v, ps in strategy_points.items() if ps}
    by_cat: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for sc, per_v in results.items():
        for v, e in per_v.items():
            cat = e["summary"]["category"]
            c = by_cat[cat].setdefault(v, {"scenarios": 0, "passed": 0, "M": []})
            c["scenarios"] += 1
            if str((e.get("verdict") or {}).get("outcome", "")).startswith("PASS"):
                c["passed"] += 1
            if e["summary"]["M"]["mean"] is not None:
                c["M"].append(e["summary"]["M"]["mean"])
    categories = {cat: {v: {"scenarios": c["scenarios"], "passed": c["passed"], "M": mean(c["M"])}
                        for v, c in per_v.items()} for cat, per_v in sorted(by_cat.items())}
    meta_path = Path(runs_dir) / "meta.json"
    return {
        "method_version": METHOD_VERSION,
        "meta": json.loads(meta_path.read_text()) if meta_path.exists() else {},
        "variants": variants,
        "scenarios": results,
        "frontier": {"points": pts, "non_dominated": frontier(pts) if len(pts) > 1 else list(pts)},
        "categories": categories,
    }


def check_regression(candidate_dir: str | Path, previous_dir: str | Path, *, variant: str = "candidate",
                     pricing: Pricing | None = None, margins: Margins = Margins()) -> dict[str, Any]:
    new = load_groups(candidate_dir, pricing=pricing)
    old = load_groups(previous_dir, pricing=pricing)
    out: dict[str, Any] = {"variant": variant, "scenarios": {}, "regressed": False}
    for (sc, v), g in sorted(new.items()):
        if v != variant or "~f" in sc or (sc, v) not in old:
            continue
        res = regression(g, old[(sc, v)], margins, robustness(new, v, sc, margins), robustness(old, v, sc, margins))
        out["scenarios"][sc] = res
        out["regressed"] |= res["regressed"]
    return out
