"""A small agent harness with four caching strategies, plus a cachebench adapter.

It runs against cachebench's simulated provider, so the whole benchmark runs
offline in seconds. The strategies differ only in how they handle the cache:

- ``baseline``      correctness reference: every capability change rebuilds
                    the request (METHOD §1). Always correct, often expensive.
- ``naive``         common real-world mistakes: a timestamp in the system
                    prompt, tool lists rewritten in place, agent/skill lists
                    inside tool descriptions, inexact session rebuilds, and
                    subagent tasks inside the subagent's system prompt.
- ``notes``         keeps the prefix stable but announces removals with a
                    note at the end of the conversation (the quality trap).
- ``stableprefix``  uses the stableprefix library: exact session store,
                    capability ledger (native tool changes where supported),
                    layout check.

The variant name chooses the strategy; ``candidate`` means ``stableprefix``.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from typing import Any

from cachebench import Event, SetupContext, ToolCall, TurnResult
from cachebench.sim import ScriptedModel, SimConfig, SimulatedAnthropic

from stableprefix import CapabilityLedger, LayoutCheck, Policy, SessionStore
from stableprefix.backends import MemoryBackend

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
        self.model_id = self.original_model = TARGET[2]
        self.provider = SimulatedAnthropic(self.clock, SimConfig(),
                                           ScriptedModel(seed=setup.run_index, p_ignore_removal_note=0.5))
        self.system_text = setup.system_prompt
        self.tools: dict[str, dict[str, Any]] = {t["name"]: copy.deepcopy(t) for t in setup.tools}
        self.tool_order = [t["name"] for t in setup.tools]          # naive keeps insertion order
        self.skills: dict[str, str] = {}
        self.agents: dict[str, str] = {}
        self.workspace = dict(WORKSPACE)
        self.writes_this_turn: list[str] = []
        self.sid = f"{setup.scenario.id}-{setup.variant}-{setup.run_index}"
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

    def _system(self) -> list[dict[str, Any]]:
        text = self.system_text
        if self.strategy == "naive":
            now = datetime.fromtimestamp(self.clock.now(), timezone.utc).strftime("%Y-%m-%d %H:%M")
            text += f"\nCurrent time: {now} UTC."
        elif self.strategy == "baseline" and (self.skills or self.agents):
            text += self._catalog_text(self.skills, self.agents)
        elif self.strategy in ("stableprefix", "notes") and (self.plan.catalogs["skill"] or self.plan.catalogs["subagent"]) \
                and self._catalog_snapshot is not None:
            text += self._catalog_text(*self._catalog_snapshot)
        return [{"type": "text", "text": text, "cache_control": _ephemeral()}]

    @staticmethod
    def _catalog_text(skills: dict[str, str], agents: dict[str, str]) -> str:
        lines = ["", "Available skills: " + ", ".join(f"{k} ({v})" for k, v in sorted(skills.items()))] if skills else [""]
        if agents:
            lines.append("Available subagents: " + ", ".join(f"{k} ({v})" for k, v in sorted(agents.items())))
        return "\n".join(lines)

    def _request(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        tools = self._tool_list()
        if tools:
            tools[-1]["cache_control"] = _ephemeral()
        req: dict[str, Any] = {"model": self.model_id, "max_tokens": 1024, "tools": tools,
                               "system": self._system(), "messages": _with_breakpoint(messages)}
        if self.strategy in ("stableprefix", "notes") and self.plan.tool_choice:
            req["tool_choice"] = self.plan.tool_choice
        return req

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
        elif self.strategy == "baseline" and self.pending_rebuild:
            if self.last_request is not None:
                self.rec.mark_rebase()
            self.pending_rebuild = False

        self._append([{"role": "user", "content": prefix_note + user_message}])
        calls: list[ToolCall] = []
        answer = ""
        for _ in range(MAX_STEPS):
            req = self._request(self._history())
            if self.strategy in ("stableprefix", "notes") and self.last_request is not None:
                self.check.run(req, previous=self.last_request, rebuild=self.plan.rebuild)
            resp = self.provider.create(req)
            self.rec.record(req, resp, session_id=self.sid)
            self.last_request = req
            if self.strategy in ("stableprefix", "notes"):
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
        elif t == "compaction":
            history = self._history()
            summary = {"role": "user", "content": f"Summary of the conversation so far ({len(history)} messages): "
                                                  "the user asked about rate limits and quotas; documents were read and compared."}
            if self.strategy == "naive":
                self.hot, self.event_store = [summary], [self._to_event(summary)]
            else:
                self.store.rewrite(self.sid, [summary])
            self.rec.mark_rebase()
        elif t == "model_fallback":
            self.model_id = self.original_model if p.get("model") == "original" else p["model"]
            if self.strategy != "naive":
                self.rec.mark_rebase()
        elif t == "retry":
            if self.last_request is not None:
                req = self.last_request if self.strategy != "naive" else self._request(self._history()[:-1] or self._history())
                resp = self.provider.create(req)
                self.rec.record(req, resp, session_id=self.sid)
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
            resp = self.provider.create(req)
            self.rec.record(req, resp, session_id=f"{self.sid}:sub{i}", agent_type=agent)

    def check_outcome(self, session_id: str, outcome: dict[str, Any]) -> bool | None:
        if "file_unchanged" in outcome:
            return len(self.writes_this_turn) == 0
        return None


def factory() -> ToyHarness:
    return ToyHarness()
