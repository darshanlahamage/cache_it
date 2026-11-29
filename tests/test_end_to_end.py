"""End to end: toy harness x simulated provider x cachebench x stableprefix."""

import shutil
import subprocess
import sys
from pathlib import Path

from cachebench import load_scenarios, run_scenarios, score_dir
from cachebench.score import check_regression

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.toy_harness.harness import factory  # noqa: E402

TARGET = ("anthropic", "anthropic-api", "claude-opus-5-5")


def _run(tmp, ids, variants, runs=3):
    sc = [s for s in load_scenarios([ROOT / "cachebench" / "scenarios"]) if s.id in ids]
    run_scenarios(factory, sc, variants=variants, runs=runs, out_dir=tmp, target=TARGET, clock="sim")
    return score_dir(tmp)


def test_notes_fail_quality_stableprefix_passes(tmp_path):
    rep = _run(tmp_path, {"tools.remove", "store.rebuild"}, ["baseline", "notes", "stableprefix", "naive"])
    tr = rep["scenarios"]["tools.remove"]
    assert tr["notes"]["verdict"]["outcome"] == "FAIL (quality)"
    assert tr["stableprefix"]["verdict"]["outcome"] == "PASS"
    assert tr["stableprefix"]["summary"]["M"]["mean"] < tr["baseline"]["summary"]["M"]["mean"]
    sr = rep["scenarios"]["store.rebuild"]
    assert sr["naive"]["summary"]["D"]["mean"] > 0        # inexact rebuild detected
    assert sr["stableprefix"]["summary"]["D"]["mean"] == 0


def test_regression_check_flags_new_break_source(tmp_path):
    good, bad = tmp_path / "v1", tmp_path / "v2"
    _run(good, {"tools.add"}, ["stableprefix"])
    _run(bad, {"tools.add"}, ["naive"])
    shutil.move(str(good / "stableprefix"), str(good / "candidate"))
    shutil.move(str(bad / "naive"), str(bad / "candidate"))
    res = check_regression(bad, good)
    assert res["regressed"] and any("new cache-break source" in f for f in res["scenarios"]["tools.add"]["findings"])
    assert not check_regression(good, good)["regressed"]


def test_cli_roundtrip(tmp_path):
    out = tmp_path / "runs"
    cmd = [sys.executable, "-m", "cachebench", "run", "--adapter", "examples.toy_harness.harness:factory",
           "--scenarios", str(ROOT / "cachebench/scenarios/tools.add.yaml"), "--variants", "baseline", "stableprefix",
           "--runs", "2", "--out", str(out), "--target", "anthropic/anthropic-api/claude-opus-5-5", "--clock", "sim"]
    subprocess.run(cmd, check=True, cwd=ROOT, capture_output=True)
    r = subprocess.run([sys.executable, "-m", "cachebench", "score", str(out)], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0 and "tools.add" in r.stdout and (out / "report.json").exists()


def test_every_source_has_a_scenario_stableprefix_handles(tmp_path):
    ids = {"context.window", "memory.update", "params.tool_choice", "routing.regions", "ttl.gaps",
           "breakpoints.lookback", "sharing.tenants"}
    rep = _run(tmp_path, ids, ["baseline", "naive", "stableprefix"], runs=2)
    for sc in ids:
        sp, nv = rep["scenarios"][sc]["stableprefix"], rep["scenarios"][sc]["naive"]
        assert sp["verdict"]["outcome"] == "PASS", sc
        assert sp["summary"]["M"]["mean"] < nv["summary"]["M"]["mean"], sc
        assert sp["summary"]["s"]["mean"] in (None, 1.0), sc
    # naive's misses are attributed to the right cause
    breaks = rep["scenarios"]["routing.regions"]["naive"]["summary"]["break_cost_by_section"]
    assert any(k in breaks for k in ("(routing)", "(expiry)"))
    assert "history" in rep["scenarios"]["context.window"]["naive"]["summary"]["break_cost_by_section"]
    assert "(lookback)" in rep["scenarios"]["breakpoints.lookback"]["naive"]["summary"]["break_cost_by_section"]
    assert set(rep["categories"]) >= {"context", "dynamic", "params", "routing", "lifetime", "breakpoints", "sharing"}
