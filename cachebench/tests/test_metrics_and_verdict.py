from cachebench.drift import detect
from cachebench.metrics import cache_metrics, quality_metrics
from cachebench.score import Group, frontier, verdict
from cachebench.stats import ci_diff, ci_mean

SEC = [{"name": "model", "kind": "model", "sha256": "m", "tokens": 1},
       {"name": "tool:a", "kind": "tools", "sha256": "a1", "tokens": 100},
       {"name": "system", "kind": "system", "sha256": "s", "tokens": 3000},
       {"name": "history", "kind": "history", "sha256": "h", "tokens": 10},
       {"name": "turn", "kind": "turn", "sha256": "t", "tokens": 10}]


def rec(seq, read, write, unc=10, t=0.0, msgs=("m1",), sections=None, ev=None, rebase=False, turn=0, agent="main", sid="s"):
    return {"seq": seq, "session_id": sid, "agent_type": agent, "turn_index": turn, "t_sent_unix": t,
            "provider": "anthropic", "surface": "anthropic-api", "model": "claude-opus-5-5",
            "section_hashes": sections or SEC, "message_hashes": list(msgs), "preceding_event": ev, "rebase": rebase,
            "usage": {"cache_read": read, "cache_write": {"5m": write} if write else {}, "uncached_input": unc, "output": 5}}


def test_cost_multiplier_and_rpw():
    m = cache_metrics([rec(0, 0, 4000), rec(1, 4000, 100, t=10, msgs=("m1", "m2"))])
    # Opus 5.5 reads cost 0.05x. C = 1.25*4000 + 10 + (0.05*4000 + 1.25*100 + 10) ; C0 = 4010 + 4110
    assert abs(m["M"] - (5010 + 335) / 8120) < 1e-9
    assert m["RPW"] == 4000 / 4100


def test_breaks_classified_and_attributed():
    changed = [dict(s) for s in SEC]
    changed[1]["sha256"] = "a2"
    m = cache_metrics([
        rec(0, 0, 4000), rec(1, 4000, 100, t=10, msgs=("m1", "m2")),
        rec(2, 0, 4200, t=20, msgs=("m1", "m2", "m3"), sections=changed),       # content break on tool:a
        rec(3, 0, 4200, t=2000, msgs=("m1", "m2", "m3", "m4"), sections=changed),  # expiry
        rec(4, 0, 4200, t=2010, msgs=("x",), sections=changed, rebase=True),   # planned
    ])
    classes = [b["class"] for b in m["breaks"]]
    assert classes == ["content", "expiry", "planned"]
    assert "tool:a" in m["break_cost_by_section"]


def test_oracle_and_cache_kept_per_event():
    changed = [dict(s) for s in SEC]
    changed[2]["sha256"] = "s2"
    ev = {"type": "tool_added", "step": 2, "allowed": ["history", "turn"]}
    m = cache_metrics([rec(0, 0, 4000), rec(1, 0, 4100, t=5, msgs=("m1", "m2"), sections=changed, ev=ev)])
    assert m["UC"] == 1.0 and m["unexpected_changes"][0]["sections"] == ["system"]
    assert m["K_by_event"]["tool_added"] == [0.0]


def test_rebuild_drift_and_wasted_writes():
    ev = {"type": "hot_cache_evicted", "step": 3, "allowed": ["turn"]}
    m = cache_metrics([rec(0, 0, 4000), rec(1, 0, 4000, t=5, msgs=("X", "m2"), ev=ev)])
    assert m["D"] == 1.0
    assert m["WW"] == 1.0    # neither write was ever read


def test_quality_metrics():
    q = {"tasks": [{"success": True, "selection": True, "requests": 2}, {"success": False, "selection": None, "requests": 1}],
         "tool_calls": [{"stale": True, "unknown": False, "valid_args": True, "permission_violation": False},
                        {"stale": False, "unknown": False, "valid_args": False, "permission_violation": False}],
         "turns": 2}
    qm = quality_metrics(q)
    assert (qm["s"], qm["a"], qm["q_stale"], qm["q_args"], qm["h"]) == (0.5, 1.0, 0.5, 0.5, 1.5)


def _run(M, s, stale=0.0, perm=0):
    return {"M": M, "s": s, "a": s, "q_stale": stale, "q_unknown": 0.0, "q_args": 0.0, "UC": 0.0, "D": 0.0,
            "permission_violations": perm, "na": False}


def test_verdicts():
    base = Group("x", "baseline", [_run(0.6, 1.0) for _ in range(5)])
    assert verdict(Group("x", "c", [_run(0.3, 1.0) for _ in range(5)]), base)["outcome"] == "PASS"
    assert verdict(Group("x", "c", [_run(0.3, 0.6, stale=0.2) for _ in range(5)]), base)["outcome"] == "FAIL (quality)"
    assert verdict(Group("x", "c", [_run(1.2, 1.0) for _ in range(5)]), base)["outcome"] == "FAIL (cost)"
    assert verdict(Group("x", "c", [_run(0.3, 1.0, perm=1)] + [_run(0.3, 1.0)] * 4), base)["outcome"] == "FAIL (quality)"


def test_stats_and_frontier():
    lo, hi = ci_mean([1, 2, 3, 4, 5])
    assert lo < 3 < hi
    assert ci_diff([1, 1, 1], [0, 0, 0]) == (1.0, 1.0)
    assert frontier({"a": (0.3, 1.0), "b": (0.4, 1.0), "c": (0.2, 0.5)}) == ["a", "c"]


def test_drift_alarm():
    recs = []
    for w in range(40):
        ratio = 0.9 if w < 30 else 0.2
        for _ in range(5):
            recs.append({"t_sent_unix": w * 3600 + 1, "model": "m", "agent_type": "main",
                         "usage": {"cache_read": int(1000 * ratio), "cache_write": {}, "uncached_input": int(1000 * (1 - ratio)), "output": 1}})
    res = detect(recs, window_s=3600, reference_windows=24)
    assert res["m/main"]["alarms"]
