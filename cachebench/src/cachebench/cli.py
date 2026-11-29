"""Command line interface.

    cachebench run    --adapter mymod:Adapter --scenarios cachebench/scenarios --out runs/
    cachebench score  runs/
    cachebench check  --candidate runs/v2 --previous runs/v1
    cachebench drift  production.jsonl
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from ._shared.usage import Pricing
from .fuzz import variants as fuzz_variants
from .recorder import read_log
from .report import regression_markdown, to_markdown
from .runner import run_scenarios
from .scenario import load_scenarios
from .score import check_regression, score_dir


def _load_factory(spec: str) -> Any:
    if ":" not in spec:
        raise SystemExit("--adapter must look like module.path:ClassOrFactory")
    mod, attr = spec.split(":", 1)
    sys.path.insert(0, os.getcwd())
    obj = getattr(importlib.import_module(mod), attr)
    return obj


def _pricing(path: str | None) -> Pricing | None:
    if not path:
        return None
    d = json.loads(Path(path).read_text())
    return Pricing(float(d["read"]), {k: float(v) for k, v in d["write"].items()})


def cmd_run(a: argparse.Namespace) -> int:
    factory = _load_factory(a.adapter)
    scenarios = load_scenarios(a.scenarios)
    if a.only:
        scenarios = [s for s in scenarios if s.id in set(a.only)]
    if a.fuzz:
        extra = []
        for s in scenarios:
            extra += fuzz_variants(s, a.fuzz, seed=a.seed)
        scenarios += extra
    target = tuple(a.target.split("/")) if a.target else None
    if target and len(target) != 3:
        raise SystemExit("--target must be provider/surface/model")
    run_scenarios(factory, scenarios, variants=a.variants, runs=a.runs, out_dir=a.out, target=target,  # type: ignore[arg-type]
                  clock=a.clock, progress=(lambda m: print(m, file=sys.stderr)) if a.verbose else None)
    print(f"wrote runs to {a.out}")
    return 0


def cmd_score(a: argparse.Namespace) -> int:
    rep = score_dir(a.runs_dir, pricing=_pricing(a.pricing), output_price_ratio=a.output_price_ratio)
    out = Path(a.out or a.runs_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(rep, indent=2, default=str))
    md = to_markdown(rep)
    (out / "report.md").write_text(md)
    print(md)
    fails = [v.get("verdict", {}).get("outcome", "") for sc in rep["scenarios"].values() for v in sc.values()]
    return 1 if a.strict and any(f.startswith("FAIL") for f in fails) else 0


def cmd_check(a: argparse.Namespace) -> int:
    res = check_regression(a.candidate, a.previous, variant=a.variant, pricing=_pricing(a.pricing))
    print(regression_markdown(res))
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=2))
    return 1 if res["regressed"] else 0


def cmd_drift(a: argparse.Namespace) -> int:
    from .drift import detect
    res = detect(read_log(a.log), window_s=a.window, reference_windows=a.reference)
    print(json.dumps(res, indent=2))
    return 1 if any(v["alarms"] for v in res.values()) else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cachebench", description="Evaluate prompt caching in agent harnesses.")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run scenarios against a harness adapter")
    r.add_argument("--adapter", required=True, help="module:ClassOrFactory returning an adapter")
    r.add_argument("--scenarios", nargs="+", required=True, help="scenario files or directories")
    r.add_argument("--only", nargs="*", help="scenario ids to run")
    r.add_argument("--variants", nargs="+", default=["candidate", "baseline"])
    r.add_argument("--runs", type=int, default=5)
    r.add_argument("--out", default="runs")
    r.add_argument("--target", help="provider/surface/model, e.g. anthropic/anthropic-api/claude-opus-5-5")
    r.add_argument("--clock", choices=["sim", "real"], default="real",
                   help="'sim' makes idle events instant (simulated providers only)")
    r.add_argument("--fuzz", type=int, default=0, help="fuzzed variants per scenario (run once each)")
    r.add_argument("--seed", type=int, default=0)
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(fn=cmd_run)

    s = sub.add_parser("score", help="score a runs directory and write report.json / report.md")
    s.add_argument("runs_dir")
    s.add_argument("--out")
    s.add_argument("--pricing", help='JSON file {"read": 0.1, "write": {"5m": 1.25}} overriding the support matrix')
    s.add_argument("--output-price-ratio", type=float, default=5.0)
    s.add_argument("--strict", action="store_true", help="exit 1 if any scenario fails")
    s.set_defaults(fn=cmd_score)

    c = sub.add_parser("check", help="regression check: new runs vs previous runs (METHOD 5.4)")
    c.add_argument("--candidate", required=True)
    c.add_argument("--previous", required=True)
    c.add_argument("--variant", default="candidate")
    c.add_argument("--pricing")
    c.add_argument("--json")
    c.set_defaults(fn=cmd_check)

    d = sub.add_parser("drift", help="detect cache read-ratio drops in production logs")
    d.add_argument("log")
    d.add_argument("--window", type=float, default=3600.0, help="window length in seconds")
    d.add_argument("--reference", type=int, default=24, help="reference windows for the baseline")
    d.set_defaults(fn=cmd_drift)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
