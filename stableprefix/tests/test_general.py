"""Tests for layout, params, context, warmth and routing."""

import threading
import time

import pytest

from stableprefix import (
    ContextManager, ContextPolicy, LayoutCheck, LayoutConfig, LayoutPlanner, ParamGuard, Segment, TTLAdvisor,
    clear_tool_results, fanout, keepalive_worth, param_changes, pick_endpoint, sharded_key, turn_message,
)
from stableprefix.context import break_even_requests
from stableprefix.params import ParamChangeError
from stableprefix.track import CacheTracker

T = ("anthropic", "anthropic-api", "claude-opus-5-5")


def _markers(req):
    out = []
    for i, t in enumerate(req.get("tools", [])):
        if "cache_control" in t:
            out.append(("tool", i))
    for i, b in enumerate(req.get("system", [])):
        if "cache_control" in b:
            out.append(("system", i))
    for mi, m in enumerate(req["messages"]):
        for bi, b in enumerate(m["content"]):
            if "cache_control" in b:
                out.append(("msg", mi, bi))
    return out


def test_layout_orders_scopes_and_places_breakpoints():
    p = LayoutPlanner(LayoutConfig())
    segs = [Segment("user", "Session notes", "session"), Segment("base", "Shared rules " * 50),
            Segment("tenant", "Acme policies", "tenant")]
    lay = p.build(model="m", tools=[{"name": "b"}, {"name": "a"}], segments=segs,
                  messages=[{"role": "user", "content": "hi"}])
    req = lay.request
    assert [t["name"] for t in req["tools"]] == ["a", "b"]
    assert req["system"][0]["text"].startswith("Shared rules")
    assert req["system"][2]["text"] == "Session notes"
    # global end, tenant end, session end, conversation tail = 4 breakpoints
    assert _markers(req) == [("system", 0), ("system", 1), ("system", 2), ("msg", 0, 0)]


def test_layout_respects_breakpoint_budget_and_minimum():
    p = LayoutPlanner(LayoutConfig(max_breakpoints=2, min_prefix_tokens=10_000))
    lay = p.build(model="m", segments=[Segment("a", "x"), Segment("b", "y", "tenant")],
                  messages=[{"role": "user", "content": "hi"}])
    # system prefixes are below the minimum, so only the tail is marked
    assert _markers(lay.request) == [("msg", 0, 0)]


def test_layout_anchor_after_many_blocks():
    p = LayoutPlanner(LayoutConfig())
    msgs = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}]
    p.build(model="m", segments=[Segment("s", "sys")], messages=msgs)
    big = msgs + [{"role": "user", "content": [{"type": "text", "text": f"chunk {i}"} for i in range(25)]}]
    lay = p.build(model="m", segments=[Segment("s", "sys")], messages=big)
    assert ("msg", 1, 0) in _markers(lay.request)          # anchor on the previous end
    assert any("anchor" in why for _, why in lay.breakpoints)


def test_layout_tool_runs_count_as_one_position():
    p = LayoutPlanner(LayoutConfig(collapse_tool_runs=True))
    msgs = [{"role": "assistant", "content": [{"type": "tool_use", "id": str(i), "name": "t", "input": {}}
                                              for i in range(30)]}]
    assert len(p._positions(msgs)) == 1


def test_ttl_order_validated():
    with pytest.raises(ValueError):
        LayoutPlanner(LayoutConfig(stable_ttl="5m", history_ttl="1h"))


def test_turn_message_is_deterministic():
    a = turn_message("hi", [("date", "2026-11-29"), ("memory", "likes tea")])
    b = turn_message("hi", [("date", "2026-11-29"), ("memory", "likes tea")])
    assert a == b and a["content"][0]["text"].startswith("<context>")


def test_param_changes_use_matrix_levels():
    prev = {"model": "m", "messages": [], "tool_choice": {"type": "auto"}}
    cur = dict(prev, tool_choice={"type": "tool", "name": "x"}, output_config={"effort": "high"})
    ch = {c.setting: c.invalidates_from for c in param_changes(prev, cur, T)}
    assert ch == {"tool_choice": "messages", "effort": "messages"}
    openai = param_changes({"reasoning": {"effort": "low"}}, {"reasoning": {"effort": "high"}},
                           ("openai", "openai-responses", "gpt-6"))
    assert openai[0].invalidates_from == "all"


def test_param_guard_raise_mode():
    g = ParamGuard(T, mode="raise")
    g.check({"thinking": {"type": "enabled", "budget_tokens": 1000}})
    with pytest.raises(ParamChangeError):
        g.check({"thinking": {"type": "enabled", "budget_tokens": 8000}})
    assert g.check({"thinking": {"type": "enabled", "budget_tokens": 8000}}, allow=True)


def test_layout_check_flags_param_change_and_history_rewrite():
    base = {"model": "m", "system": "s", "messages": [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]}
    nxt = {"model": "m", "system": "s", "tool_choice": {"type": "any"},
           "messages": [{"role": "user", "content": "b"}, {"role": "user", "content": "c"}]}
    rules = {f.rule for f in LayoutCheck(mode="collect").run(nxt, previous=base, target=T)}
    assert {"param-change", "history-rewrite"} <= rules


def _tool_turns(n, size=800):
    msgs = []
    for i in range(n):
        msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "read", "input": {}}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "x" * size}]})
    return msgs


def test_context_manager_watermarks_and_opportunistic_trim():
    m = ContextManager(ContextPolicy(high_watermark=2000, low_watermark=800, keep_recent=2))
    assert m.decide(1500).action == "none"
    assert m.decide(1500, cache_cold=True).action == "trim"
    d = m.decide(2410)
    msgs, removed, enough = m.apply(_tool_turns(10), d)
    assert enough and removed > 0
    # clearing keeps structure and pairing, oldest first
    assert msgs[1]["content"][0]["tool_use_id"] == "t0"
    assert msgs[-1]["content"][0]["content"] == "x" * 800
    # deterministic: same input gives same bytes
    assert clear_tool_results(_tool_turns(10), 800, keep_recent=2)[0] == msgs


def test_break_even():
    # rewriting 10k tokens to drop 5k: (1.25-0.1)*10000/(0.1*5000) = 23 requests
    assert round(break_even_requests(10_000, 5_000, 0.1, 1.25)) == 23


def test_ttl_advisor_moves_to_one_hour_for_long_gaps():
    a = TTLAdvisor.for_target(T, min_samples=3)
    assert a.recommend() == "5m"
    t = 0.0
    for gap in (60, 900, 1200, 60, 1500, 800):
        t += gap
        a.observe(t)
    assert a.recommend() == "1h"
    b = TTLAdvisor.for_target(T, min_samples=3)
    for i in range(8):
        b.observe(i * 30.0)
    assert b.recommend() == "5m"


def test_keepalive():
    assert keepalive_worth(0.5, 0.1, 1.25)
    assert not keepalive_worth(0.05, 0.1, 1.25)


def test_fanout_runs_first_alone():
    order, lock = [], threading.Lock()

    def call(task, first_token):
        with lock:
            order.append(("start", task))
        time.sleep(0.02)
        first_token.set()
        return task * 2

    assert fanout([1, 2, 3], call) == [2, 4, 6]
    assert order[0] == ("start", 1)


def test_rendezvous_is_sticky_and_minimal():
    eps = ["eu", "us", "asia"]
    homes = {s: pick_endpoint(s, eps) for s in (f"s{i}" for i in range(60))}
    down = homes["s0"]
    moved = {s: pick_endpoint(s, eps, healthy=[e for e in eps if e != down]) for s in homes}
    assert all(moved[s] == homes[s] for s in homes if homes[s] != down)
    assert sharded_key("k", "s1", 4) == sharded_key("k", "s1", 4)


def test_tracker_reports_lookback_and_source():
    tr = CacheTracker(T)
    sys_ = [{"type": "text", "text": "s" * 4000}]
    r1 = {"model": "claude-opus-5-5", "system": sys_, "messages": [{"role": "user", "content": "q"}]}
    tr.observe(r1, {"usage": {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 9000,
                              "input_tokens": 5, "output_tokens": 1}}, session_id="a", t_sent=0)
    r2 = dict(r1, messages=r1["messages"] + [{"role": "user", "content": [{"type": "text", "text": "c"}] * 25}])
    rec = tr.observe(r2, {"usage": {"cache_read_input_tokens": 1000, "cache_creation_input_tokens": 8200,
                                    "input_tokens": 5, "output_tokens": 1}}, session_id="a", t_sent=10)
    assert rec.miss.cause == "lookback" and rec.miss.source == "breakpoints"


def test_tracker_reports_routing_misses():
    tr = CacheTracker(T)
    r = {"model": "claude-opus-5-5", "system": [{"type": "text", "text": "s" * 4000}],
         "messages": [{"role": "user", "content": "q"}]}
    full = {"usage": {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 9000, "input_tokens": 5,
                      "output_tokens": 1}}
    tr.observe(r, full, session_id="a", t_sent=0, route="eu")
    rec = tr.observe(r, full, session_id="a", t_sent=5, route="us")
    assert rec.miss.cause == "routing" and rec.miss.source == "routing"
