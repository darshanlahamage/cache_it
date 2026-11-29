from pathlib import Path

import pytest

from cachebench import SimClock, load_scenario, load_scenarios
from cachebench.scenario import CATEGORIES, ScenarioError, resolve_duration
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
    scs = load_scenarios([SCEN])
    ids = [s.id for s in scs]
    assert len(ids) == 22 and len(set(ids)) == 22
    # every source of cache breaks has at least one scenario
    assert {s.category for s in scs} == CATEGORIES - {"other"}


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


def _req(**kw):
    base = {"model": "claude-opus-5-5", "system": [{"type": "text", "text": "s " * 2000, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "q " * 800, "cache_control": {"type": "ephemeral"}}]}]}
    base.update(kw)
    return base


def test_sim_tool_choice_invalidates_messages_only():
    sim = SimulatedAnthropic(SimClock())
    sim.create(_req())
    u = sim.create(_req(tool_choice={"type": "any"}))["usage"]
    # system prefix still read, messages written again
    assert u["cache_read_input_tokens"] > 0 and u["cache_creation_input_tokens"] > 0
    assert sim.create(_req(tool_choice={"type": "any"}))["usage"]["cache_creation_input_tokens"] == 0


def test_sim_longer_ttl_costs_a_write():
    sim = SimulatedAnthropic(SimClock())
    sim.create(_req())
    one_h = {"type": "ephemeral", "ttl": "1h"}
    r = _req(system=[{"type": "text", "text": "s " * 2000, "cache_control": one_h}],
             messages=[{"role": "user", "content": [{"type": "text", "text": "q " * 800, "cache_control": one_h}]}])
    u = sim.create(r)["usage"]
    assert u["cache_read_input_tokens"] == 0 and "ephemeral_1h_input_tokens" in u["cache_creation"]


def test_scripted_model_steer_and_recall():
    m = ScriptedModel()
    tools = {"search_docs": {"name": "search_docs"}, "read_file": {"name": "read_file"}}
    steer = {"messages": [{"role": "user", "content": "Use the `search_docs` tool for this step.\nopen it"}]}
    assert m.respond(steer, tools)[0]["name"] == "search_docs"
    recall = {"system": "units = metric", "messages": [{"role": "user", "content": "<memory>\nunits = imperial\n</memory>"},
                                                       {"role": "user", "content": "Recall my units."}]}
    assert "imperial" in m.respond(recall, tools)[0]["text"]
