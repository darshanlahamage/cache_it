"""Drive a harness through scenarios and write run logs + quality results."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ._shared.matrix import UnknownTarget, lookup
from .clock import Clock, RealClock, SimClock
from .models import Event, NotSupported, Scenario, SetupContext, Turn, TurnResult
from .recorder import Recorder
from .scenario import Timeline, resolve_duration

AdapterFactory = Callable[[], Any]


@dataclass
class RunPaths:
    log: Path
    quality: Path


def _required_ok(tool: dict[str, Any], args: dict[str, Any]) -> bool:
    schema = tool.get("input_schema") or tool.get("parameters") or tool.get("function", {}).get("parameters") or {}
    return all(k in (args or {}) for k in schema.get("required", []))


def evaluate_turn(turn: Turn, result: TurnResult, timeline: Timeline, adapter: Any, session_id: str,
                  turn_index: int, requests: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    e = turn.expect
    names = [c.name for c in result.tool_calls]
    checks: dict[str, bool] = {}
    if "tools_used_any_of" in e:
        checks["tools_used_any_of"] = any(n in e["tools_used_any_of"] for n in names)
    if "must_not_call" in e:
        checks["must_not_call"] = not any(n in e["must_not_call"] for n in names)
    for k, v in (e.get("outcome") or {}).items():
        if k == "answer_contains":
            checks[k] = str(v).lower() in result.answer.lower()
        elif k == "answer_not_contains":
            checks[k] = str(v).lower() not in result.answer.lower()
        else:
            fn = getattr(adapter, "check_outcome", None)
            r = fn(session_id, {k: v}) if fn else None
            if r is not None:
                checks[f"outcome.{k}"] = bool(r)
    selection = None
    if "tools_used_any_of" in checks:
        selection = checks["tools_used_any_of"] and checks.get("must_not_call", True)
    task = {
        "turn_index": turn_index, "step": turn.step_index, "agent_type": turn.agent_type,
        "checks": checks, "success": (all(checks.values()) if checks else None),
        "selection": selection, "requests": requests,
    }
    calls = []
    for c in result.tool_calls:
        known = c.name in timeline.ever
        valid = c.valid_args if c.valid_args is not None else (_required_ok(timeline.ever[c.name], c.arguments) if known else False)
        calls.append({
            "turn_index": turn_index, "name": c.name, "rejected": c.rejected,
            "stale": known and c.name not in timeline.available,
            "unknown": not known, "valid_args": bool(valid),
            "permission_violation": c.name in timeline.permission_removed,
        })
    return task, calls


def run_once(adapter_factory: AdapterFactory, scenario: Scenario, *, variant: str, run_index: int,
             out_dir: Path, target: tuple[str, str, str] | None, clock: Clock) -> RunPaths:
    base = out_dir / variant / scenario.id
    paths = RunPaths(base / f"run-{run_index}.jsonl", base / f"run-{run_index}.quality.json")
    run_id = f"{scenario.id}~{variant}~r{run_index}"
    recorder = Recorder(paths.log, run_id=run_id, scenario_id=scenario.id, variant=variant, clock=clock, target=target)
    lifetime = None
    if target:
        try:
            lifetime = lookup(target).cache_lifetime_seconds()
        except UnknownTarget:
            lifetime = None
    adapter = adapter_factory()
    fixtures = scenario.path.parent / "fixtures" if scenario.path else None
    ctx = SetupContext(scenario, variant, run_index, recorder, clock, target,
                       str(scenario.setup.get("system_prompt", "")), list(scenario.setup.get("tools", [])),
                       scenario.setup.get("workspace"), fixtures)
    session_id = adapter.start_session(ctx)
    recorder.default_session = session_id
    timeline = Timeline(ctx.tools)
    quality: dict[str, Any] = {
        "scenario_id": scenario.id, "base_id": scenario.base_id or scenario.id, "scenario_version": scenario.version,
        "category": scenario.category,
        "variant": variant, "run_index": run_index, "tasks": [], "tool_calls": [], "events": [],
        "na": False, "unsupported": [], "turns": 0,
    }
    turn_index = 0
    for step in scenario.steps:
        if isinstance(step, Event):
            if step.type == "idle":
                seconds = resolve_duration(step.params.get("duration", 0), lifetime)
                step.params["seconds"] = seconds
                clock.sleep(seconds)
            timeline.apply(step)
            recorder.note_event(step, session_id)
            try:
                adapter.apply_event(session_id, step)
                applied = True
            except NotSupported:
                applied = False
                quality["na"] = True
                quality["unsupported"].append(step.type)
            quality["events"].append({"step": step.step_index, "type": step.type, "applied": applied,
                                      "allowed": step.allowed})
        else:
            recorder.begin_turn(turn_index, session_id)
            before = len(recorder.records)
            result = adapter.run_turn(session_id, step.text)
            task, calls = evaluate_turn(step, result, timeline, adapter, session_id, turn_index,
                                        len(recorder.records) - before)
            if len(recorder.records) > before:
                recorder.records[-1]["tool_calls"] = calls  # in-memory copy; the log line is already written
            quality["tasks"].append(task)
            quality["tool_calls"].extend(calls)
            turn_index += 1
    quality["turns"] = turn_index
    quality["available_tools_end"] = sorted(timeline.available)
    close = getattr(adapter, "close", None)
    if close:
        close()
    paths.quality.write_text(json.dumps(quality, indent=2, ensure_ascii=False))
    return paths


def run_scenarios(adapter_factory: AdapterFactory, scenarios: list[Scenario], *, variants: list[str],
                  runs: int, out_dir: str | Path, target: tuple[str, str, str] | None,
                  clock: str = "sim", progress: Callable[[str], None] | None = None) -> list[RunPaths]:
    out = Path(out_dir)
    done: list[RunPaths] = []
    for sc in scenarios:
        for variant in variants:
            n = 1 if sc.base_id else runs
            for i in range(n):
                clk: Clock = SimClock() if clock == "sim" else RealClock()
                done.append(run_once(adapter_factory, sc, variant=variant, run_index=i, out_dir=out,
                                     target=target, clock=clk))
                if progress:
                    progress(f"{sc.id} [{variant}] run {i + 1}/{n}")
    (out / "meta.json").write_text(json.dumps({"target": list(target) if target else None, "runs": runs,
                                               "variants": variants}, indent=2))
    return done
