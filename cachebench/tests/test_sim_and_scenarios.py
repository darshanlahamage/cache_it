from pathlib import Path

import pytest

from cachebench import SimClock, load_scenario, load_scenarios
from cachebench.scenario import ScenarioError, resolve_duration
from cachebench.sim import ScriptedModel, SimConfig, SimulatedAnthropic, SimulatedAPIError

SCEN = Path(__file__).resolve().parents[1] / "scenarios"
BIG = "Guidance. " * 400
TOOL = {"name": "read_file", "description": "Read.", "input_schema": {"type": "object", "properties": {}, "required": ["path"]}}


def req(messages, tools=None, system=BIG):
    tools = tools if tools is not None else [dict(TOOL, cache_control={"type": "ephemeral"})]
    msgs = [dict(m) for m in messages]
    last = dict(msgs[-1])
    last["content"] = [{"type": "text", "text": last["content"], "cache_control": {"type": "ephemeral"}}]
    msgs[-1] = last
    return {"model": "m", "tools": tools, "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": msgs}


def test_all_scenarios_load():
    ids = [s.id for s in load_scenarios([SCEN])]
    assert len(ids) == 15 and len(set(ids)) == 15


def test_bad_event_type(tmp_path):
    p = tmp_path / "x.yaml"
    p.write_text("id: x\nsteps:\n  - event: {type: nope}\n")
    with pytest.raises(ScenarioError):
        load_scenario(p)


def test_duration():
    assert resolve_duration("1.5 * provider_ttl", 300) == 450
    assert resolve_duration(12, None) == 12


def test_sim_prefix_cache_hits_and_expires():
    clock = SimClock()
    sim = SimulatedAnthropic(clock, SimConfig(latency_s=0))
    u1 = sim.create(req([{"role": "user", "content": "open a"}]))["usage"]
    u2 = sim.create(req([{"role": "user", "content": "open a"}]))["usage"]
    assert u1["cache_read_input_tokens"] == 0 and u1["cache_creation_input_tokens"] > 0
    assert u2["cache_read_input_tokens"] == u1["cache_creation_input_tokens"]
    clock.advance(301)
    assert sim.create(req([{"role": "user", "content": "open a"}]))["usage"]["cache_read_input_tokens"] == 0


def test_sim_tool_change_invalidates_everything():
    sim = SimulatedAnthropic(SimClock(), SimConfig(latency_s=0))
    sim.create(req([{"role": "user", "content": "x"}]))
    tools = [dict(TOOL), dict(TOOL, name="write_file", cache_control={"type": "ephemeral"})]
    assert sim.create(req([{"role": "user", "content": "x"}], tools=tools))["usage"]["cache_read_input_tokens"] == 0


def test_sim_min_prefix():
    sim = SimulatedAnthropic(SimClock(), SimConfig(latency_s=0))
    u = sim.create(req([{"role": "user", "content": "x"}], system="short"))["usage"]
    assert u["cache_creation_input_tokens"] == 0 and u["cache_read_input_tokens"] == 0


def test_sim_rejects_unsupported_tool_changes():
    sim = SimulatedAnthropic(SimClock(), SimConfig(supports_tool_changes=False))
    r = req([{"role": "user", "content": "x"}])
    r["messages"].insert(0, {"role": "system", "content": [{"type": "tool_removal", "tool": {"type": "tool_reference", "name": "read_file"}}]})
    with pytest.raises(SimulatedAPIError):
        sim.create(r)


def test_scripted_model_ignores_harness_notes_for_matching():
    m = ScriptedModel(p_ignore_removal_note=0.0)
    out = m.respond({"messages": [{"role": "user", "content": "[harness] Tool `run_sql` is no longer available. Do not call it.\n\nOpen the file."}]},
                    {"read_file": TOOL, "run_sql": {"name": "run_sql"}})
    assert out[0]["name"] == "read_file"
