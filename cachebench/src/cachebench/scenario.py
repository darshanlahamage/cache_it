"""Load and validate scenario files (YAML or JSON)."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import yaml

from .models import Event, Scenario, Step, Turn

EVENT_TYPES = {
    "tool_added", "tool_removed", "tool_updated", "mcp_connected", "mcp_disconnected",
    "skill_loaded", "skill_unloaded", "subagent_registered", "subagent_fanout",
    "permission_downgrade", "idle", "hot_cache_evicted", "process_restart", "pod_switch",
    "compaction", "model_fallback", "retry",
    "memory_updated", "files_attached", "new_session", "region_outage", "region_restored",
}
# The sources of cache breaks a harness has to handle (docs/design-guide.md §2).
CATEGORIES = {
    "layout", "context", "params", "dynamic", "capability", "session", "lifetime", "routing", "breakpoints",
    "sharing", "other",
}
SECTION_KINDS = {"model", "tools", "system", "params", "history", "turn"}
_DURATION = re.compile(r"^\s*([\d.]+)\s*\*\s*provider_ttl\s*$")


class ScenarioError(ValueError):
    pass


def _load_file(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)


def _resolve_tool(ref: Any, base: Path) -> dict[str, Any]:
    """A tool reference may be an inline dict, a fixture path, or a bare name."""
    if isinstance(ref, dict):
        return copy.deepcopy(ref)
    if isinstance(ref, str):
        p = base / ref
        if p.suffix == ".json" and p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
        return {"name": ref}
    raise ScenarioError(f"bad tool reference {ref!r}")


def resolve_duration(value: Any, provider_ttl: float | None) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    m = _DURATION.match(str(value))
    if m:
        if provider_ttl is None:
            raise ScenarioError("duration uses provider_ttl but the target's TTL is unknown")
        return float(m.group(1)) * provider_ttl
    try:
        return float(value)
    except ValueError as e:
        raise ScenarioError(f"bad duration {value!r}") from e


def load_scenario(path: str | Path) -> Scenario:
    path = Path(path)
    raw = _load_file(path)
    base = path.parent
    for key in ("id", "steps"):
        if key not in raw:
            raise ScenarioError(f"{path}: missing '{key}'")
    setup = dict(raw.get("setup") or {})
    sp = setup.get("system_prompt")
    if isinstance(sp, str) and (base / sp).exists():
        setup["system_prompt"] = (base / sp).read_text(encoding="utf-8")
    setup["tools"] = [_resolve_tool(t, base) for t in setup.get("tools", [])]

    steps: list[Step] = []
    for i, s in enumerate(raw["steps"]):
        if "turn" in s:
            steps.append(Turn(str(s["turn"]), dict(s.get("expect") or {}), i, s.get("agent_type", "main")))
        elif "event" in s:
            ev = dict(s["event"])
            etype = ev.pop("type", None)
            if etype not in EVENT_TYPES:
                raise ScenarioError(f"{path}: step {i}: unknown event type {etype!r}")
            if "tool" in ev:
                ev["tool"] = _resolve_tool(ev["tool"], base)
            if "tools" in ev:
                ev["tools"] = [_resolve_tool(t, base) for t in ev["tools"]]
            exp = s.get("expected_changes") or {}
            allowed = exp.get("allowed")
            if allowed is not None:
                bad = set(allowed) - SECTION_KINDS
                if bad:
                    raise ScenarioError(f"{path}: step {i}: unknown section kinds {sorted(bad)}")
            steps.append(Event(etype, ev, allowed, i, bool(exp.get("rebase_expected", False))))
        else:
            raise ScenarioError(f"{path}: step {i} has neither 'turn' nor 'event'")
    category = str(raw.get("category", "other"))
    if category not in CATEGORIES:
        raise ScenarioError(f"{path}: unknown category {category!r}; expected one of {sorted(CATEGORIES)}")
    return Scenario(str(raw["id"]), int(raw.get("version", 1)), str(raw.get("description", "")).strip(),
                    setup, steps, dict(raw.get("checks") or {}), path, category=category)


def load_scenarios(paths: list[str | Path]) -> list[Scenario]:
    out: list[Scenario] = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            out.extend(load_scenario(f) for f in sorted(p.glob("*.y*ml")) + sorted(p.glob("*.json")))
        else:
            out.append(load_scenario(p))
    return out


def tool_name(tool: dict[str, Any]) -> str:
    return str(tool.get("name") or tool.get("function", {}).get("name"))


class Timeline:
    """Which tools are available at each point in a scenario."""

    def __init__(self, setup_tools: list[dict[str, Any]]) -> None:
        self.available: dict[str, dict[str, Any]] = {tool_name(t): t for t in setup_tools}
        self.ever: dict[str, dict[str, Any]] = dict(self.available)
        self.permission_removed: set[str] = set()

    def apply(self, ev: Event) -> None:
        p = ev.params
        tools = p.get("tools") or ([p["tool"]] if "tool" in p else [])
        if ev.type in ("tool_added", "mcp_connected", "tool_updated"):
            for t in tools:
                n = tool_name(t)
                self.available[n] = t
                self.ever[n] = t
                self.permission_removed.discard(n)
        elif ev.type in ("tool_removed", "mcp_disconnected", "permission_downgrade"):
            for t in tools:
                n = tool_name(t)
                self.available.pop(n, None)
                if ev.type == "permission_downgrade":
                    self.permission_removed.add(n)
