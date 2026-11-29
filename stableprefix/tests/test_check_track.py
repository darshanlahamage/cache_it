import copy

import pytest

from stableprefix import CacheTracker, LayoutCheck, LayoutError

from conftest import req

TARGET = ("anthropic", "anthropic-api", "claude-opus-5-5")
BIG = "Rules. " * 3000


def test_volatile_datetime_flagged(tools):
    f = LayoutCheck(mode="collect").run(req(tools, system=BIG + " Today is 2026-11-29."))
    assert any(x.rule == "volatile-datetime" and x.section == "system" for x in f)


def test_volatile_id_and_unsorted(tools):
    f = LayoutCheck(mode="collect").run(req(list(reversed(tools)), system=BIG + " trace_8f2a9c1d77"))
    rules = {x.rule for x in f}
    assert {"volatile-id", "unsorted-tools"} <= rules


def test_drift_and_description_change(tools):
    prev = req(copy.deepcopy(tools), system=BIG)
    tools[1]["description"] = "Write a file. Agents: researcher"
    f = LayoutCheck(mode="collect").run(req(tools, system=BIG), previous=prev)
    rules = {x.rule for x in f}
    assert {"list-in-description", "stable-section-drift"} <= rules
    assert not any(x.rule == "stable-section-drift" for x in
                   LayoutCheck(mode="collect").run(req(tools, system=BIG), previous=prev, rebuild=True))


def test_key_order_drift(tools):
    prev = req(copy.deepcopy(tools), system=BIG)
    reordered = [dict(reversed(list(t.items()))) for t in tools]
    f = LayoutCheck(mode="collect").run(req(reordered, system=BIG), previous=prev)
    assert any(x.rule == "non-canonical-json" for x in f)


def test_below_minimum_and_raise(tools):
    with pytest.raises(LayoutError):
        LayoutCheck(mode="raise").run(req(tools, system="short"), target=TARGET)


def usage(read, write, unc=10):
    return {"usage": {"cache_read_input_tokens": read, "cache_creation_input_tokens": write, "input_tokens": unc, "output_tokens": 5}}


def test_tracker_attributes_content_miss_to_tool(tools):
    tr = CacheTracker(TARGET)
    tr.observe(req(tools, system=BIG), usage(0, 8000), session_id="s", t_sent=0)
    tr.observe(req(tools, system=BIG), usage(8000, 100), session_id="s", t_sent=10)
    tools[1]["description"] = "changed"
    r = tr.observe(req(tools, system=BIG), usage(0, 8200), session_id="s", t_sent=20)
    assert r.miss.cause == "content" and r.miss.section == "tool:write_file"
    assert r.miss.extra_cost > 0


def test_tracker_expiry_and_planned(tools):
    tr = CacheTracker(TARGET)
    tr.observe(req(tools, system=BIG), usage(0, 8000), session_id="s", t_sent=0)
    assert tr.observe(req(tools, system=BIG), usage(0, 8000), session_id="s", t_sent=1000).miss.cause == "expiry"
    assert tr.observe(req(tools, system=BIG + "x"), usage(0, 8000), session_id="s", t_sent=1001, rebuild=True).miss.cause == "planned"


def test_tracker_jsonl_sink(tools, tmp_path):
    path = tmp_path / "log.jsonl"
    tr = CacheTracker(TARGET, sink=f"jsonl:{path}")
    tr.observe(req(tools), usage(0, 10), session_id="s")
    assert path.read_text().count("\n") == 1
    assert tr.last_request("s")["model"] == "claude-opus-5-5"
