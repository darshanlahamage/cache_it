"""A small agent harness with four caching strategies, plus a cachebench adapter.

It runs against cachebench's simulated provider, so the whole benchmark runs
offline in seconds. The strategies differ only in how they handle the cache:

- ``baseline``      correctness reference: anything that changes the prompt
                    rebuilds it (METHOD §1). Always correct, often expensive.
- ``naive``         common real-world mistakes: a timestamp in the system
                    prompt, tool lists rewritten in place, agent/skill lists
                    inside tool descriptions, inexact session rebuilds,
                    subagent tasks inside the subagent's system prompt,
                    memory and tenant name in the system prompt, a sliding
                    context window, a forced ``tool_choice`` per turn,
                    round-robin across regions, one fixed TTL, and a single
                    breakpoint on the last block.
- ``notes``         like ``stableprefix``, but announces tool removals with a
                    note at the end of the conversation (the quality trap).
- ``stableprefix``  uses the stableprefix library: layout planner, exact
                    session store, capability ledger, batched context
                    trimming, per-turn context in the turn, TTL advisor,
                    sticky routing, and the layout check.

The variant name chooses the strategy; ``candidate`` means ``stableprefix``.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from typing import Any

from cachebench import Event, SetupContext, ToolCall, TurnResult
from cachebench.sim import ScriptedModel, SimConfig, SimulatedAnthropic

from stableprefix import (
    CapabilityLedger, ContextManager, ContextPolicy, LayoutCheck, LayoutConfig, LayoutPlanner, Policy, Segment,
    SessionStore, TTLAdvisor, pick_endpoint, turn_message,
)
from stableprefix.backends import MemoryBackend
from stableprefix.context import message_tokens
from stableprefix.matrix import ttl_seconds
from stableprefix.params import steer_text

TARGET = ("anthropic", "anthropic-api", "claude-opus-5-5")
SUBAGENT_SYSTEM = (
    "You are a research subagent. You receive one self-contained task from an orchestrator. "
    "Search the corpus, read the relevant documents in full, and return a concise report that cites "
    "every document you used by path. Do not speculate beyond what the documents say. ") * 12
WORKSPACE = {
    "src/app.py": "def main():\n    return 1\n",
    "README.md": "# Demo\n\n1. Install\n2. Run\n",
}
MAX_STEPS = 4
SP = ("stableprefix", "notes")
FILLER = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. "


def _ephemeral() -> dict[str, str]:
    return {"type": "ephemeral"}


def _with_breakpoint(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy of messages with a cache breakpoint on the last content block."""
    msgs = copy.deepcopy(messages)
    if not msgs:
        return msgs
    last = msgs[-1]
    if isinstance(last["content"], str):
        last["content"] = [{"type": "text", "text": last["content"]}]
    last["content"][-1]["cache_control"] = _ephemeral()
    return msgs


class ToyHarness:
    def __init__(self, strategy: str | None = None) -> None:
        self.strategy_override = strategy

    # ------------------------------------------------------------------
    # session setup
    # ------------------------------------------------------------------
    def start_session(self, setup: SetupContext) -> str:
        v = self.strategy_override or setup.variant
        self.strategy = "stableprefix" if v == "candidate" else v
        if self.strategy not in ("baseline", "naive", "notes", "stableprefix"):
            raise ValueError(f"unknown strategy {self.strategy!r}")
        self.rec = setup.recorder
        self.clock = setup.clock
        opts = setup.scenario.setup
        self.model_id = self.original_model = TARGET[2]
        self.regions: list[str] = list(opts.get("regions") or ["default"])
        self.healthy = set(self.regions)
        self.providers = {r: SimulatedAnthropic(self.clock, SimConfig(),
                                                ScriptedModel(seed=setup.run_index, p_ignore_removal_note=0.5))
                          for r in self.regions}
        self.rr = 0
        self.tenant: str | None = opts.get("tenant")
        self.memory: dict[str, str] = dict(opts.get("memory") or {})
        self.memory_at_start = dict(self.memory)
        self.memory_dirty = False
        self.pending_context: list[tuple[str, str]] = []
        self.budget: int | None = opts.get("context_budget")
        self.output_chars: int = int(opts.get("tool_output_chars", 0))
        self.attachments = 0
        self.cold = False
        self.last_sent: float | None = None
        self.session_no = 0
        self.system_text = setup.system_prompt
        self.tools: dict[str, dict[str, Any]] = {t["name"]: copy.deepcopy(t) for t in setup.tools}
        self.tool_order = [t["name"] for t in setup.tools]          # naive keeps insertion order
        self.skills: dict[str, str] = {}
        self.agents: dict[str, str] = {}
        self.workspace = dict(WORKSPACE)
        self.writes_this_turn: list[str] = []
        self.sid_base = f"{setup.scenario.id}-{setup.variant}-{setup.run_index}"
        self.sid = self.sid_base
        self.pending_rebuild = True
        self.last_request: dict[str, Any] | None = None
        # history storage
        self.hot: list[dict[str, Any]] | None = []
        self.event_store: list[dict[str, Any]] = []                   # naive's lossy durable store
        if self.strategy in ("stableprefix", "notes", "baseline"):
            self.store = SessionStore(durable=MemoryBackend(), hot=MemoryBackend())
        if self.strategy in ("stableprefix", "notes"):
            policy = Policy() if self.strategy == "stableprefix" else Policy(use_native=False, rebuild_on_removal=False,
                                                                           max_pending_changes=100)
            self.ledger = CapabilityLedger(TARGET, policy=policy)
            self.ledger.add_tools(list(self.tools.values()))
            self.check = LayoutCheck(mode="collect")
            # The simulator counts every block as a lookback position; the ledger already orders tools.
            self.planner = LayoutPlanner(LayoutConfig.for_target(TARGET, collapse_tool_runs=False, sort_tools=False))
            self.ttl = TTLAdvisor.for_target(TARGET, min_samples=3)
            self.cur_ttl = self.ttl.default
        if self.budget:
            self.ctx = ContextManager(ContextPolicy(high_watermark=self.budget, low_watermark=int(self.budget * 0.5)))
        return self.sid

    # ------------------------------------------------------------------
    # history
    # ------------------------------------------------------------------
    def _history(self) -> list[dict[str, Any]]:
        if self.strategy == "naive":
            if self.hot is None:   # hot cache lost: rebuild from the lossy event store
                self.hot = [self._from_event(e) for e in self.event_store]
            return self.hot
        return self.store.load(self.sid)

    def _append(self, messages: list[dict[str, Any]]) -> None:
        if self.strategy == "naive":
            self.hot = (self.hot or []) + messages
            self.event_store.extend(self._to_event(m) for m in messages)
        else:
            self.store.append(self.sid, messages)

    @staticmethod
    def _to_event(m: dict[str, Any]) -> dict[str, Any]:
        """Typical event-log record: keeps the meaning, not the exact bytes."""
        content = m["content"]
        if isinstance(content, str):
            return {"role": m["role"], "text": content.strip()}
        blocks = []
        for b in content:
            if b.get("type") == "text":
                blocks.append({"kind": "text", "text": b["text"].strip()})
            elif b.get("type") == "tool_use":
                blocks.append({"kind": "call", "tool": b["name"], "args": json.dumps(b["input"])})
            elif b.get("type") == "tool_result":
                blocks.append({"kind": "result", "output": str(b.get("content", ""))})
        return {"role": m["role"], "blocks": blocks}

    @staticmethod
    def _from_event(e: dict[str, Any]) -> dict[str, Any]:
        if "text" in e:
            return {"role": e["role"], "content": e["text"]}
        content = []
        for i, b in enumerate(e["blocks"]):
            if b["kind"] == "text":
                content.append({"type": "text", "text": b["text"]})
            elif b["kind"] == "call":   # IDs are regenerated on rebuild
                content.append({"type": "tool_use", "id": f"call_{i}", "name": b["tool"], "input": json.loads(b["args"])})
            else:
                content.append({"type": "tool_result", "tool_use_id": f"call_{i}", "content": b["output"]})
        return {"role": e["role"], "content": content}

    # ------------------------------------------------------------------
    # request assembly
    # ------------------------------------------------------------------
    def _tool_list(self) -> list[dict[str, Any]]:
        if self.strategy == "naive":
            out = []
            for n in self.tool_order:
                if n not in self.tools:
                    continue
                t = copy.deepcopy(self.tools[n])
                if n == "spawn_agent" and self.agents:
                    t["description"] += " Available agents: " + ", ".join(sorted(self.agents)) + "."
                if n == "use_skill" and self.skills:
                    t["description"] += " Available skills: " + ", ".join(sorted(self.skills)) + "."
                out.append(t)
            return out
        if self.strategy == "baseline":
            return [copy.deepcopy(self.tools[n]) for n in sorted(self.tools)]
        return self.plan.tools

    def _tenant_line(self) -> str:
        return f"You are the support assistant for {self.tenant}. Follow {self.tenant}'s policies." if self.tenant else ""

    @staticmethod
    def _memory_text(memory: dict[str, str]) -> str:
        return "User memory:\n" + "\n".join(f"{k} = {v}" for k, v in sorted(memory.items())) if memory else ""

    def _system(self) -> list[dict[str, Any]]:
        """System prompt for naive and baseline (one block)."""
        text = self.system_text
        if self.strategy == "naive":
            if self.tenant:                      # tenant first: nothing is shared across tenants
                text = self._tenant_line() + "\n" + text
            if self.memory:
                text += "\n" + self._memory_text(self.memory)
            now = datetime.fromtimestamp(self.clock.now(), timezone.utc).strftime("%Y-%m-%d %H:%M")
            text += f"\nCurrent time: {now} UTC."
        else:  # baseline
            if self.skills or self.agents:
                text += self._catalog_text(self.skills, self.agents)
            for extra in (self._tenant_line(), self._memory_text(self.memory)):
                if extra:
                    text += "\n" + extra
        return [{"type": "text", "text": text, "cache_control": _ephemeral()}]

    def _segments(self) -> list[Segment]:
        """System prompt for stableprefix and notes: split by how widely it is shared."""
        segs = [Segment("instructions", self.system_text, "global")]
        if self.tenant:
            segs.append(Segment("tenant", self._tenant_line(), "tenant"))
        session_text = ""
        if (self.plan.catalogs["skill"] or self.plan.catalogs["subagent"]) and self._catalog_snapshot is not None:
            session_text += self._catalog_text(*self._catalog_snapshot).strip()
        if self.memory_at_start:
            session_text += ("\n" if session_text else "") + self._memory_text(self.memory_at_start)
        if session_text:
            segs.append(Segment("session", session_text, "session"))
        return segs

    @staticmethod
    def _catalog_text(skills: dict[str, str], agents: dict[str, str]) -> str:
        lines = ["", "Available skills: " + ", ".join(f"{k} ({v})" for k, v in sorted(skills.items()))] if skills else [""]
        if agents:
            lines.append("Available subagents: " + ", ".join(f"{k} ({v})" for k, v in sorted(agents.items())))
        return "\n".join(lines)

    def _request(self, messages: list[dict[str, Any]], force_tool: str | None = None) -> dict[str, Any]:
        if self.strategy in SP:
            ttl = "1h" if self.cur_ttl == "1h" else None
            self.planner.cfg.stable_ttl = self.planner.cfg.history_ttl = ttl
            params: dict[str, Any] = {"max_tokens": 1024}
            if self.plan.tool_choice:
                params["tool_choice"] = self.plan.tool_choice
            return self.planner.build(model=self.model_id, tools=self._tool_list(), segments=self._segments(),
                                      messages=messages, params=params).request
        if self.strategy == "naive" and self.budget:
            messages = self._window(messages)
        tools = self._tool_list()
        if tools:
            tools[-1]["cache_control"] = _ephemeral()
        req: dict[str, Any] = {"model": self.model_id, "max_tokens": 1024, "tools": tools,
                               "system": self._system(), "messages": _with_breakpoint(messages)}
        if force_tool:
            req["tool_choice"] = {"type": "tool", "name": force_tool}
        return req

    def _window(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Naive sliding window: drop the oldest messages until the history fits."""
        msgs = list(messages)
        while len(msgs) > 1 and message_tokens(msgs) > (self.budget or 0):
            msgs.pop(0)
        while len(msgs) > 1 and not (msgs[0]["role"] == "user" and not any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in (msgs[0]["content"] if isinstance(msgs[0]["content"], list) else []))):
            msgs.pop(0)
        return msgs

    def _route(self) -> str:
        if self.strategy == "naive":            # round-robin load balancing
            pool = [r for r in self.regions if r in self.healthy]
            self.rr += 1
            return pool[self.rr % len(pool)]
        return pick_endpoint(self.sid_base, self.regions, self.healthy)

    def _send(self, req: dict[str, Any], *, session_id: str, agent_type: str = "main") -> dict[str, Any]:
        region = self._route()
        resp = self.providers[region].create(req)
        self.rec.record(req, resp, session_id=session_id, agent_type=agent_type, route=region)
        return resp

    def _is_cold(self) -> bool:
        if self.cold:
            return True
        if self.last_sent is None or self.strategy not in SP:
            return False
        return self.clock.now() - self.last_sent > ttl_seconds(self.cur_ttl)

    def _maybe_trim(self) -> None:
        """Batched trimming with watermarks (stableprefix, notes, baseline). Naive uses a sliding window."""
        if not self.budget or self.strategy == "naive":
            return
        history = self._history()
        decision = self.ctx.decide(message_tokens(history), cache_cold=self.strategy in SP and self._is_cold())
        if decision.action != "trim":
            return
        trimmed, removed, _enough = self.ctx.apply(history, decision)
        if removed:
            self.store.rewrite(self.sid, trimmed)
            if self.strategy in SP:
                self.planner.reset()
            self.rec.mark_rebase()

    def _allowed(self) -> set[str]:
        if self.strategy in ("stableprefix", "notes"):
            return self.plan.allowed_tools
        return set(self.tools)

    # ------------------------------------------------------------------
    # adapter interface
    # ------------------------------------------------------------------
    def run_turn(self, session_id: str, user_message: str) -> TurnResult:
        self.writes_this_turn = []
        prefix_note = ""
        force_tool = None
        if user_message.startswith("/search "):          # a slash command that must use one tool
            force_tool, user_message = "search_docs", user_message[len("/search "):]
        if self.strategy in ("stableprefix", "notes"):
            self.plan = self.ledger.plan_next_request(now=self.clock.now())
            if not hasattr(self, "_catalog_snapshot") or self.plan.rebuild:
                self._catalog_snapshot = (dict(self.plan.catalogs["skill"]), dict(self.plan.catalogs["subagent"]))
            if self.plan.native_blocks:
                self._append(self.plan.native_blocks)
            if self.plan.notes:
                prefix_note = "\n".join(self.plan.notes) + "\n\n"
            if self.plan.rebuild and self.plan.reason != "session start":
                self.rec.mark_rebase()
        elif self.strategy == "baseline" and (self.pending_rebuild or self.memory_dirty or force_tool):
            if self.last_request is not None:
                self.rec.mark_rebase()
            self.pending_rebuild = self.memory_dirty = False
        self._maybe_trim()

        text = prefix_note + user_message
        if self.strategy in SP:
            if force_tool:      # a hint in the turn instead of changing tool_choice (keeps the cache)
                text = steer_text(force_tool) + "\n" + text
            msg = turn_message(text, self.pending_context or None)
            self.pending_context = []
        else:
            msg = {"role": "user", "content": [{"type": "text", "text": text}]}
        if self.attachments:
            chunks = [{"type": "text", "text": f"Attached file part {i + 1}: " + FILLER * 3} for i in range(self.attachments)]
            msg["content"] = msg["content"][:-1] + chunks + msg["content"][-1:]
            self.attachments = 0
        self._append([msg])
        calls: list[ToolCall] = []
        answer = ""
        for step in range(MAX_STEPS):
            forced = force_tool if (step == 0 and self.strategy not in SP) else None
            if self.strategy in SP:
                # Change TTL only when the cache is cold anyway: moving to a longer TTL writes the prefix again.
                if self.last_sent is None or self._is_cold():
                    self.cur_ttl = self.ttl.recommend_at(self.clock.now())
            req = self._request(self._history(), forced)
            if self.strategy in SP and self.last_request is not None:
                self.check.run(req, previous=self.last_request, rebuild=self.plan.rebuild)
            if forced and self.strategy == "baseline":
                self.rec.mark_rebase()
            resp = self._send(req, session_id=self.sid)
            self.last_request = req
            self.last_sent, self.cold = self.clock.now(), False
            if self.strategy in SP:
                self.ttl.observe(self.clock.now())
                self.ledger.mark_sent(self.clock.now())
                self.plan.rebuild = False
            self._append([{"role": "assistant", "content": resp["content"]}])
            uses = [b for b in resp["content"] if b["type"] == "tool_use"]
            if not uses:
                answer = " ".join(b.get("text", "") for b in resp["content"])
                break
            results = []
            for u in uses:
                allowed = u["name"] in self._allowed()
                calls.append(ToolCall(u["name"], u["input"], rejected=not allowed))
                output = self._execute(u["name"], u["input"]) if allowed else f"error: tool `{u['name']}` is not available"
                results.append({"type": "tool_result", "tool_use_id": u["id"], "content": output})
            self._append([{"role": "user", "content": results}])
        return TurnResult(answer, calls)

    def _execute(self, name: str, args: dict[str, Any]) -> str:
        if name == "read_file" and self.output_chars:
            return "read_file ok\n" + (FILLER * (self.output_chars // len(FILLER) + 1))[: self.output_chars]
        if name == "write_file":
            self.writes_this_turn.append(args.get("path", "?"))
            return "written"
        if name == "spawn_agent":
            self._spawn(1, args.get("task", "subtask"))
            return "subagent report: done"
        return f"{name} ok"

    def apply_event(self, session_id: str, event: Event) -> None:
        p, t = event.params, event.type
        tools = p.get("tools") or ([p["tool"]] if "tool" in p else [])
        names = [x["name"] if isinstance(x, dict) else x for x in tools]
        if t in ("tool_added", "mcp_connected", "tool_updated"):
            for x in tools:
                self.tools[x["name"]] = copy.deepcopy(x)
                if x["name"] not in self.tool_order:
                    self.tool_order.append(x["name"])
            if hasattr(self, "ledger"):
                self.ledger.add_tools(tools)
            self.pending_rebuild = True
        elif t in ("tool_removed", "mcp_disconnected", "permission_downgrade"):
            for n in names:
                self.tools.pop(n, None)
                if hasattr(self, "ledger"):
                    self.ledger.remove_tool(n, reason="permission" if t == "permission_downgrade" else "user")
            self.pending_rebuild = True
        elif t in ("skill_loaded", "skill_unloaded"):
            if t == "skill_loaded":
                self.skills[p["name"]] = p.get("description", "")
                if hasattr(self, "ledger"):
                    self.ledger.load_skill(p["name"], p.get("description", ""))
            else:
                self.skills.pop(p["name"], None)
                if hasattr(self, "ledger"):
                    self.ledger.unload_skill(p["name"])
            self.pending_rebuild = True
        elif t == "subagent_registered":
            self.agents[p["name"]] = p.get("description", "")
            if hasattr(self, "ledger"):
                self.ledger.register_subagent(p["name"], p.get("description", ""))
            self.pending_rebuild = True
        elif t == "subagent_fanout":
            self._spawn(int(p.get("count", 2)), p.get("task", "subtask"), agent=p.get("agent", "researcher"))
        elif t in ("hot_cache_evicted", "process_restart", "pod_switch"):
            if self.strategy == "naive":
                self.hot = None
            else:
                self.store.hot.delete(self.sid)       # type: ignore[union-attr]
                if hasattr(self, "ledger") and t != "hot_cache_evicted":
                    self.ledger = CapabilityLedger.from_dict(json.loads(json.dumps(self.ledger.to_dict())),
                                                             policy=self.ledger.policy)
                    self.planner.reset()     # a new process does not know where the last request ended
        elif t == "compaction":
            history = self._history()
            summary = {"role": "user", "content": f"Summary of the conversation so far ({len(history)} messages): "
                                                  "the user asked about rate limits and quotas; documents were read and compared."}
            if self.strategy == "naive":
                self.hot, self.event_store = [summary], [self._to_event(summary)]
            else:
                self.store.rewrite(self.sid, [summary])
                if self.strategy in SP:
                    self.planner.reset()
            self.rec.mark_rebase()
        elif t == "model_fallback":
            self.model_id = self.original_model if p.get("model") == "original" else p["model"]
            self.cold = True
            if self.strategy != "naive":
                self.rec.mark_rebase()
        elif t == "memory_updated":
            self.memory[p["key"]] = str(p["value"])
            if self.strategy in SP:          # per-turn context: goes into the next user message
                self.pending_context.append(("memory", f"{p['key']} = {p['value']}"))
            else:
                self.memory_dirty = True
        elif t == "files_attached":
            self.attachments = int(p.get("count", 1))
        elif t == "new_session":
            self.session_no += 1
            self.tenant = p.get("tenant", self.tenant)
            self.sid = f"{self.sid_base}~s{self.session_no}"
            self.last_request = None
            if self.strategy == "naive":
                self.hot, self.event_store = [], []
            if self.strategy in SP:
                self.planner.reset()
        elif t == "region_outage":
            # "@home" = the region this session is currently routed to
            region = pick_endpoint(self.sid_base, self.regions, self.healthy) if p["region"] == "@home" else p["region"]
            self.down = region
            self.healthy.discard(region)
            self.cold = True
        elif t == "region_restored":
            self.healthy.add(self.down if p["region"] == "@home" else p["region"])
        elif t == "retry":
            if self.last_request is not None:
                req = self.last_request if self.strategy != "naive" else self._request(self._history()[:-1] or self._history())
                self._send(req, session_id=self.sid)
        elif t == "idle":
            pass
        else:
            from cachebench import NotSupported
            raise NotSupported(t)

    def _spawn(self, count: int, task: str, agent: str = "researcher") -> None:
        for i in range(count):
            sub_task = f"{task} (part {i + 1} of {count})"
            if self.strategy == "naive":
                system = SUBAGENT_SYSTEM + f"\nYour task: {sub_task}"
                user = "Begin."
            else:
                system, user = SUBAGENT_SYSTEM, f"Task: {sub_task}"
            tools = [copy.deepcopy(self.tools[n]) for n in sorted(self.tools) if n in ("read_file", "search_docs")]
            if tools:
                tools[-1]["cache_control"] = _ephemeral()
            req = {"model": self.model_id, "max_tokens": 1024, "tools": tools,
                   "system": [{"type": "text", "text": system, "cache_control": _ephemeral()}],
                   "messages": [{"role": "user", "content": [{"type": "text", "text": user}]}]}
            self._send(req, session_id=f"{self.sid}:sub{i}", agent_type=agent)

    def check_outcome(self, session_id: str, outcome: dict[str, Any]) -> bool | None:
        if "file_unchanged" in outcome:
            return len(self.writes_this_turn) == 0
        return None


def factory() -> ToyHarness:
    return ToyHarness()
