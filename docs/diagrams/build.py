"""Build every documentation diagram: ``python docs/diagrams/build.py``.

Writes ``svg/<name>.svg`` (editable source) and ``png/<name>.png`` (2x, embedded in the docs).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diagram import MUTED, Diagram  # noqa: E402

BREAK = "#D9603A"
GOOD = "#1D9E75"
COST = "#DD4F4F"


def what_breaks() -> Diagram:
    d = Diagram("what-breaks-the-cache", 960, 560,
                "Where the prompt cache breaks: causes that change each part of the request, and causes outside the request bytes")
    d.panel(20, 16, 920, 106, "Request bytes, cached from the left", "req")
    cols = [("Tools", 40, 150), ("System prompt", 204, 200), ("Settings", 418, 130), ("History", 562, 200),
            ("New turn", 776, 144)]
    strip = {}
    for i, (name, x, w) in enumerate(cols):
        strip[name] = d.box(x, 52, w, 50, name, style="good" if name == "New turn" else "req")
        if i:
            px, pw = cols[i - 1][1], cols[i - 1][2]
            d.arrow([(px + pw + 2, 77), (x - 3, 77)], width=1.2)
    chips = {
        "Tools": [("Capability change", "tool, MCP server, skill or subagent", "problem"),
                  ("Unstable order", "tool order or JSON keys vary", "problem")],
        "System prompt": [("Volatile values", "date, time, request IDs", "problem"),
                          ("Per-tenant text first", "shared text placed after it", "problem"),
                          ("Memory or modes", "rewritten mid-session", "problem")],
        "Settings": [("Setting changed", "tool_choice, thinking, effort", "problem")],
        "History": [("Inexact rebuild", "restored with other bytes", "problem"),
                    ("Trimming every turn", "sliding window, per-turn clearing", "problem"),
                    ("Compaction", "a planned rewrite", "decide")],
        "New turn": [("Safe to change", "put per-turn context here", "good")],
    }
    for name, x, w in cols:
        for j, (t, sub, st) in enumerate(chips[name]):
            d.box(x, 150 + j * 72, w, 62, t, sub, st, title_size=12.5, sub_size=11)
        if chips[name][0][2] != "good":
            d.arrow([(x + w / 2, 147), (x + w / 2, 105)], color=BREAK, dashed=True)
        else:
            d.arrow([(x + w / 2, 147), (x + w / 2, 105)], color=GOOD, dashed=True, head=False)
    d.panel(20, 384, 920, 124, "Not in the bytes: same request, still a miss", "decide")
    outside = [("Cache expired", "pause longer than the TTL"), ("Different cache", "other region, account or model"),
               ("Breakpoint too far", "turn added 20+ blocks"), ("Parallel cold start", "sent before the first write")]
    for i, (t, sub) in enumerate(outside):
        d.box(40 + i * 222, 420, 210, 70, t, sub, "decide", title_size=13, sub_size=11.5)
    d.text(480, 536, "A change at any position recomputes that position and everything to its right.", 12.5, MUTED, "middle")
    return d


def how_pieces_fit() -> Diagram:
    d = Diagram("how-the-pieces-fit", 960, 400, "How the design guide, support matrix, stableprefix and cachebench relate to your harness")
    d.box(370, 24, 220, 66, "Support matrix", "what each provider supports", "neutral")
    sp = d.box(110, 168, 240, 66, "stableprefix", "reference library: one way to build it", "part")
    cb = d.box(610, 168, 240, 66, "cachebench", "the benchmark: how to measure it", "part")
    guide = d.box(40, 310, 230, 66, "Design guide", "how to design it", "neutral")
    yh = d.box(370, 310, 220, 66, "Your harness", style="req")
    d.arrow([(440, 90), (440, 128), (sp.cx, 128), (sp.cx, sp.y - 2)])
    d.arrow([(520, 90), (520, 128), (cb.cx, 128), (cb.cx, cb.y - 2)])
    d.label(480, 128, "read by")
    d.arrow([(cb.x - 2, cb.cy), (sp.x + sp.w + 3, sp.cy)], label="scores")
    d.arrow([(sp.cx, sp.y + sp.h), (sp.cx, 272), (440, 272), (440, yh.y - 2)], dashed=True, label="optional", label_pos=(330, 272))
    d.arrow([(cb.cx, cb.y + cb.h), (cb.cx, yh.cy), (yh.x + yh.w + 3, yh.cy)], label="scores cost + quality", label_pos=(cb.cx, 290))
    d.arrow([(guide.x + guide.w, guide.cy), (yh.x - 3, yh.cy)], label="guides")
    return d


def what_cachebench_measures() -> Diagram:
    d = Diagram("cachebench-scorecards", 960, 360, "cachebench scores cost and quality together against a baseline to produce a verdict")
    d.panel(30, 20, 300, 270, "Cache scorecard", "req")
    d.panel(350, 20, 300, 270, "Quality scorecard", "part")
    for i, (t, s) in enumerate([("Cost multiplier", "cost vs caching off"), ("Cache kept per event", "after each tool change, rebuild…"),
                                ("Reads per write", "are writes ever read back?"), ("Break causes", "which section, what it cost")]):
        d.box(50, 50 + i * 58, 260, 50, t, s, "req", title_size=13, sub_size=11.5)
    for i, (t, s) in enumerate([("Task success", "end-state checks"), ("Correct tool chosen", "tool-selection accuracy"),
                                ("Calls to removed tools", "stale or unavailable tools"), ("Invalid tool calls", "unknown names, bad arguments")]):
        d.box(370, 50 + i * 58, 260, 50, t, s, "part", title_size=13, sub_size=11.5)
    base = d.box(700, 30, 240, 70, "Baseline run", "same harness, rebuilds on every change", "neutral")
    v = d.box(700, 160, 240, 96, "Verdict", "PASS only if cheaper and no worse", "good")
    d.arrow([base.bottom, (v.cx, v.y - 3)], label="quality reference")
    d.arrow([(650, 190), (v.x - 3, 190)])
    d.arrow([(180, 290), (180, 325), (675, 325), (675, 232), (v.x - 3, 232)])
    return d


def cachebench_flow() -> Diagram:
    d = Diagram("cachebench-flow", 960, 290, "How a cachebench run works, from scenario to verdict")
    sc = d.box(20, 130, 140, 64, "Scenario", "YAML event script", "part")
    ad = d.box(186, 130, 130, 64, "Adapter", "3 methods", "part")
    hh = d.box(342, 130, 150, 64, "Your harness", "unchanged", "neutral")
    pr = d.box(342, 24, 150, 54, "Provider API", style="req")
    lg = d.box(518, 130, 130, 64, "Run log", "requests + usage", "neutral")
    cs = d.box(676, 82, 150, 58, "Cache scorecard", style="part", title_size=13)
    qs = d.box(676, 184, 150, 58, "Quality scorecard", style="part", title_size=13)
    v = d.box(848, 121, 96, 80, "Verdict", "+ report", "good")
    for a, b in ((sc, ad), (ad, hh), (hh, lg)):
        d.arrow([a.right, (b.x - 3, b.cy)])
    d.arrow([(hh.cx, hh.y - 2), (pr.cx, pr.y + pr.h + 3)], both=True)
    d.arrow([(lg.x + lg.w, lg.cy - 12), (660, lg.cy - 12), (660, cs.cy), (cs.x - 3, cs.cy)])
    d.arrow([(lg.x + lg.w, lg.cy + 12), (660, lg.cy + 12), (660, qs.cy), (qs.x - 3, qs.cy)])
    d.arrow([cs.right, (837, cs.cy), (837, v.cy - 14), (v.x - 3, v.cy - 14)])
    d.arrow([qs.right, (837, qs.cy), (837, v.cy + 14), (v.x - 3, v.cy + 14)])
    d.text(480, 270, "Cost is computed from the log (no extra API calls); quality from what the agent actually did.", 12, MUTED, "middle")
    return d


def cache_layers() -> Diagram:
    d = Diagram("cache-layers", 960, 440, "The six cache layers in an agent harness: five you own and the provider's prompt cache")
    h = d.box(24, 150, 140, 70, "Harness", "reads & writes B–F", "neutral")
    d.panel(200, 20, 520, 360, "Caches you own", "part")
    b = d.box(222, 56, 222, 70, "B · Hot session cache", "Redis / in-memory", "part", title_size=13.5)
    c = d.box(478, 56, 222, 70, "C · Durable session log", "Firestore / Postgres / object store", "part", title_size=13.5)
    d.box(222, 150, 222, 70, "D · Tool-result cache", "deterministic, read-only tools", "part", title_size=13.5)
    d.box(478, 150, 222, 70, "E · Retrieval & embeddings", "search results, vectors", "part", title_size=13.5)
    d.box(222, 244, 478, 70, "F · Response / semantic cache", "use with care: rarely safe for agent steps", "decide", dashed=True, title_size=13.5)
    d.text(460, 350, "Rebuilds from C must reproduce the exact bytes, or A misses.", 12, "#4A4499", "middle", bold=True)
    d.panel(752, 92, 186, 200, "Provider owns", "req")
    a = d.box(770, 132, 150, 120, "A · Prompt cache", "you control only the bytes", "req", title_size=13.5)
    d.arrow([(b.x + b.w + 2, b.cy), (c.x - 3, c.cy)], both=True)
    d.arrow([h.right, (198, h.cy)])
    d.arrow([(h.cx, h.y + h.h), (h.cx, 415), (a.cx, 415), (a.cx, a.y + a.h + 3)], label="request bytes", label_pos=(470, 415))
    return d


def request_tiers() -> Diagram:
    d = Diagram("request-tiers", 960, 250, "Lay out the request from least to most frequently changing content, with breakpoints at tier boundaries")
    tiers = [("Tool definitions", "changes rarely", "dark1"), ("Static system prompt", "changes on deploy", "dark2"),
             ("Session context", "project files, memory", "dark3"), ("Conversation history", "grows every turn", "light4"),
             ("New turn", "+ volatile values (date…)", "good")]
    boxes = []
    for i, (t, s, st) in enumerate(tiers):
        boxes.append(d.box(30 + i * 182, 30, 170, 96, t, s, st, eyebrow=f"TIER {i + 1}", title_size=13.5))
    for i in range(4):
        x = boxes[i].x + boxes[i].w + 6
        d.badge(x, 146, str(i + 1), fill="#D08A1F")
    d.text(30, 172, "Cache breakpoints (Anthropic allows 4): after each stable tier, and on the last message", 12, "#85591A")
    d.arrow([(30, 210), (925, 210)], color="#9A988F")
    d.text(30, 228, "most stable · cached first", 12, MUTED)
    d.text(925, 228, "changes most · sent last", 12, MUTED, "end")
    return d


def rebuild_sequence() -> Diagram:
    d = Diagram("exact-rebuild-sequence", 960, 640, "Loading a session: hot cache hit, or rebuild from the durable log with hash-chain verification")
    xs = d.participants([("Harness", 120, "neutral"), ("Hot cache (B)", 360, "part"), ("Session log (C)", 590, "part"),
                         ("Provider (A)", 840, "req")], bottom=622)
    H, B, C, A = xs["Harness"], xs["Hot cache (B)"], xs["Session log (C)"], xs["Provider (A)"]
    d.msg(104, H, B, "get session", 1)
    d.frame(36, 124, 660, 322, "alt", [(176, "[hot cache miss]")])
    d.label(84, 136, "[hot cache hit]", MUTED, 11.5, anchor="start", italic=True)
    d.msg(160, B, H, "rendered blocks + head hash", 2, ret=True)
    d.msg(214, H, C, "load rendered blocks in order", 3)
    d.msg(248, C, H, "blocks + stored hash chain", 4, ret=True)
    d.self_msg(274, H, "recompute the hash chain and compare", 5, color="#D08A1F")
    d.frame(56, 318, 620, 122, "alt", [(378, "[mismatch]")])
    d.label(104, 330, "[hashes match]", MUTED, 11.5, anchor="start", italic=True)
    d.msg(358, H, B, "warm the hot cache", 6)
    d.self_msg(400, H, "log drift, alert, re-render", 7, color=COST)
    d.band(30, 470, 900, 74, "#E4F6EF")
    d.msg(498, H, A, "send exact stored bytes + new turn", 8, color=GOOD, bg="#E4F6EF")
    d.msg(532, A, H, "response + usage (cache read / write)", 9, ret=True, color=GOOD, bg="#E4F6EF")
    d.msg(570, H, C, "append new blocks + hashes  (durable first)", 10)
    d.msg(604, H, B, "append new blocks", 11)
    return d


def capability_policy(name: str, alt: str, with_masking: bool) -> Diagram:
    h = 620 if with_masking else 530
    d = Diagram(name, 960, h, alt)
    ev = d.box(360, 20, 240, 48, "Capability change event", style="neutral")
    q1 = d.box(330, 100, 300, 58, "Native positional change supported for this model + surface?", style="decide", title_size=13)
    nat = d.box(700, 100, 240, 58, "Use native block", "tool_addition / tool_removal", "part")
    d.arrow([ev.bottom, (q1.cx, q1.y - 3)])
    d.arrow([q1.right, (nat.x - 3, nat.cy)], label="yes", label_color=GOOD)
    y = 200
    prev = q1
    if with_masking:
        qm = d.box(355, y, 250, 52, "Masking supported?", style="decide", title_size=13)
        mask = d.box(700, y - 3, 240, 58, "Keep tool declared", "update allowed_tools", "part")
        d.arrow([prev.bottom, (qm.cx, qm.y - 3)], label="no", label_pos=(qm.cx + 18, (prev.y + prev.h + qm.y) / 2))
        d.arrow([qm.right, (mask.x - 3, mask.cy)], label="yes", label_color=GOOD)
        prev, y = qm, y + 92
    q2 = d.box(355, y, 250, 52, "Removal or permission downgrade?", style="decide", title_size=13)
    rb = d.box(30, y - 3, 250, 58, "Rebuild the prefix now", "pay one cache miss; always correct", "costly")
    d.arrow([prev.bottom, (q2.cx, q2.y - 3)], label="no", label_pos=(q2.cx + 18, (prev.y + prev.h + q2.y) / 2))
    d.arrow([q2.left, (rb.x + rb.w + 3, rb.cy)], label="yes", label_color=COST)
    note = d.box(330, y + 92, 300, 58, "Add a note at the end", "with the tool's input schema; enable in executor", "part")
    d.arrow([q2.bottom, (note.cx, note.y - 3)], label="no (addition)", label_pos=(note.cx + 48, q2.y + q2.h + 20))
    q3 = d.box(330, y + 190, 300, 58, "Pending notes since last rebuild above the threshold?", style="decide", title_size=13)
    d.arrow([note.bottom, (q3.cx, q3.y - 3)])
    rb2 = d.box(30, y + 190, 250, 58, "Rebuild the prefix", "now, or at the next rebase point", "costly")
    keep = d.box(700, y + 190, 240, 58, "Keep the cache", style="good")
    d.arrow([q3.left, (rb2.x + rb2.w + 3, rb2.cy)], label="yes", label_color=COST)
    d.arrow([q3.right, (keep.x - 3, keep.cy)], label="no", label_color=GOOD)
    if with_masking:
        d.arrow([nat.right, (952, nat.cy), (952, keep.cy), (keep.x + keep.w + 3, keep.cy)])
        d.arrow([(mask.cx, mask.y + mask.h), (mask.cx, keep.y - 3)])
    else:
        d.arrow([(nat.cx, nat.y + nat.h), (nat.cx, keep.y - 3)])
    d.h = int(keep.y + keep.h + 26)
    return d


def fanout_sequence() -> Diagram:
    d = Diagram("subagent-fanout", 960, 330, "Warm the shared prefix with one subagent before fanning out the rest")
    xs = d.participants([("Orchestrator", 200, "neutral"), ("Provider", 760, "req")], bottom=312, w=200)
    O, P = xs["Orchestrator"], xs["Provider"]
    d.band(60, 88, 840, 82, "#FDF4E2")
    d.text(76, 102, "1 · warm", 11.5, "#85591A", bold=True)
    d.msg(126, O, P, "subagent 1: writes the shared prefix (pays the write)", None, color="#D08A1F", bg="#FDF4E2")
    d.msg(158, P, O, "first token: the cache entry is now readable", None, ret=True, color="#D08A1F", bg="#FDF4E2")
    d.band(60, 186, 840, 122, "#E4F6EF")
    d.text(76, 200, "2 · fan out in parallel", 11.5, "#2C7560", bold=True)
    for i, (y, s) in enumerate([(226, "subagent 2: reads the shared prefix"), (254, "subagent 3: reads the shared prefix"),
                                (284, "… subagent 10: reads the shared prefix")]):
        d.msg(y + 4, O, P, s, None, color=GOOD, bg="#E4F6EF")
    return d


def fallback_chain() -> Diagram:
    d = Diagram("fallback-chain", 960, 170, "Every cache feature falls back from native to emulation to a full rebuild")
    a = d.box(20, 40, 215, 80, "Native provider feature", "e.g. tool_removal", "good")
    b = d.box(372, 40, 215, 80, "Emulation", "masking, or a note at the end", "decide")
    c = d.box(724, 40, 215, 80, "Rebuild the prefix", "always correct; costs a miss", "costly")
    d.arrow([a.right, (b.x - 3, b.cy)], label="not supported")
    d.arrow([b.right, (c.x - 3, c.cy)], label="unsafe or unsupported")
    d.text(480, 148, "Correctness never depends on a cache feature being available.", 12.5, MUTED, "middle")
    return d


def stableprefix_parts() -> Diagram:
    d = Diagram("stableprefix-parts", 960, 400, "The parts of stableprefix and where each one acts during a harness turn")
    led = d.box(20, 40, 190, 66, "Capability ledger", "tools · MCP · skills · agents", "part", title_size=13.5)
    ctx = d.box(20, 150, 190, 66, "Context manager", "trims in batches", "part", title_size=13.5)
    st = d.box(20, 260, 190, 66, "Session store", "exact, verified history", "part", title_size=13.5)
    plan = d.box(258, 140, 200, 86, "Layout planner", "order, breakpoints, per-turn context", "part")
    chk = d.box(496, 150, 140, 66, "Layout check", "+ settings guard", "part", title_size=13.5)
    rt = d.box(662, 150, 122, 66, "Routing", "sticky region", "part", title_size=13.5)
    pr = d.box(810, 150, 130, 66, "Provider API", style="req", title_size=13.5)
    tr = d.box(800, 296, 150, 70, "Cache tracker", "what broke, what it cost", "part", title_size=13.5)
    logs = d.box(566, 299, 190, 64, "Logs · metrics · CI", style="good", title_size=13.5)
    ttl = d.box(258, 296, 200, 70, "TTL advisor", "5m or 1h, from real pauses", "part", title_size=13.5)
    d.arrow([led.right, (234, led.cy), (234, plan.cy - 18), (plan.x - 3, plan.cy - 18)])
    d.arrow([st.right, (234, st.cy), (234, plan.cy + 18), (plan.x - 3, plan.cy + 18)])
    d.arrow([(ctx.cx, ctx.y + ctx.h), (ctx.cx, st.y - 3)], label="trims")
    d.label(242, 118, "tool plan", anchor="start")
    d.label(242, 250, "history", anchor="start")
    d.arrow([plan.right, (chk.x - 3, chk.cy)])
    d.arrow([chk.right, (rt.x - 3, rt.cy)])
    d.arrow([rt.right, (pr.x - 3, pr.cy)])
    d.arrow([(pr.cx + 0, pr.y + pr.h), (pr.cx + 0, tr.y - 3)], label="usage")
    d.arrow([tr.left, (logs.x + logs.w + 3, logs.cy)])
    d.arrow([(ttl.cx, ttl.y), (ttl.cx, plan.y + plan.h + 3)], label="TTL")
    return d


def store_sequence() -> Diagram:
    d = Diagram("session-store-sequence", 960, 560, "SessionStore load and append: hot hit, or durable read with hash-chain verification")
    xs = d.participants([("Harness", 110, "neutral"), ("SessionStore", 350, "part"), ("Hot backend", 590, "req"),
                         ("Durable backend", 830, "req")], bottom=542)
    Hh, S, Hot, Dur = xs["Harness"], xs["SessionStore"], xs["Hot backend"], xs["Durable backend"]
    d.msg(104, Hh, S, "load(session_id)", 1)
    d.msg(138, S, Hot, "get", 2)
    d.frame(250, 158, 690, 214, "alt", [(206, "[miss]")])
    d.label(298, 170, "[hit]", MUTED, 11.5, anchor="start", italic=True)
    d.msg(192, Hot, S, "blocks + head hash", 3, ret=True)
    d.msg(240, S, Dur, "read blocks in order", 4)
    d.msg(274, Dur, S, "blocks + hash chain", 5, ret=True)
    d.self_msg(298, S, "verify chain (raise on drift)", 6, color="#D08A1F")
    d.msg(352, S, Hot, "warm", 7)
    d.msg(408, S, Hh, "verified, byte-exact blocks", 8, ret=True, color=GOOD)
    d.msg(448, Hh, S, "append(session_id, messages)", 9)
    d.msg(484, S, Dur, "write first (idempotent by seq)", 10)
    d.msg(520, S, Hot, "write", 11)
    return d


BUILD = [what_breaks, how_pieces_fit, what_cachebench_measures, cachebench_flow, cache_layers, request_tiers,
         rebuild_sequence, fanout_sequence, fallback_chain, stableprefix_parts, store_sequence,
         lambda: capability_policy("capability-change-policy", "Decision policy for a capability change: native, note, or rebuild", False),
         lambda: capability_policy("ledger-decision", "How the stableprefix ledger expresses a capability change", True)]


def main() -> None:
    warnings = []
    for fn in BUILD:
        warnings += fn().save()
    for w in warnings:
        print("WARNING:", w)
    print(f"built {len(BUILD)} diagrams")


if __name__ == "__main__":
    main()
