"""Split a provider request into ordered sections.

A section is one part of the request whose bytes can change independently:
the model, each tool definition, the system prompt, other cache-relevant
parameters, the conversation history, and the new turn. Section hashes let
the layout check and the cache tracker say *which* part changed between two
requests, down to a single tool.

Cache markers (``cache_control``) are removed before hashing: moving a
breakpoint is not a content change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .canonical import canonical_json, estimate_tokens, sha256_hex

# Section kinds, in the order providers build the cached prefix.
KINDS = ("model", "tools", "system", "params", "history", "turn")

APIS = ("anthropic-messages", "openai-responses", "openai-chat")

_IGNORED_KEYS = {"cache_control"}
# Top-level request keys that never affect the cached prefix.
_NON_PREFIX_PARAMS = {
    "max_tokens", "max_output_tokens", "stream", "metadata", "temperature", "top_p", "top_k",
    "stop_sequences", "stop", "user", "store", "prompt_cache_key", "prompt_cache_retention",
    "prompt_cache_options", "diagnostics", "service_tier", "n", "seed",
}


def strip_cache_markers(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: strip_cache_markers(v) for k, v in obj.items() if k not in _IGNORED_KEYS}
    if isinstance(obj, list):
        return [strip_cache_markers(v) for v in obj]
    return obj


def _bytes(obj: Any) -> bytes:
    return canonical_json(strip_cache_markers(obj))


@dataclass(frozen=True)
class Section:
    name: str
    kind: str
    data: bytes = field(repr=False)

    @property
    def sha256(self) -> str:
        return sha256_hex(self.data)

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.data)


@dataclass(frozen=True)
class SplitRequest:
    sections: tuple[Section, ...]
    message_hashes: tuple[str, ...]
    """Hash of every message in order (history + turn). Used to check that
    history only grew by appending."""

    def by_kind(self, kind: str) -> list[Section]:
        return [s for s in self.sections if s.kind == kind]

    def tool_names(self) -> list[str]:
        return [s.name.split(":", 1)[1] for s in self.sections if s.kind == "tools"]

    def as_log(self) -> list[dict[str, Any]]:
        return [{"name": s.name, "kind": s.kind, "sha256": s.sha256, "tokens": s.tokens} for s in self.sections]


def _tool_name(tool: dict[str, Any]) -> str:
    if "name" in tool:
        return str(tool["name"])
    fn = tool.get("function")
    if isinstance(fn, dict) and "name" in fn:
        return str(fn["name"])
    return str(tool.get("type", "tool"))


def _params(request: dict[str, Any], skip: Iterable[str]) -> dict[str, Any]:
    skip = set(skip) | _NON_PREFIX_PARAMS
    return {k: v for k, v in request.items() if k not in skip}


def _split_messages(messages: list[Any]) -> tuple[list[Any], list[Any]]:
    if not messages:
        return [], []
    return messages[:-1], messages[-1:]


def split_request(request: dict[str, Any], api: str = "anthropic-messages") -> SplitRequest:
    """Split ``request`` (a provider request body as a dict) into sections."""
    if api not in APIS:
        raise ValueError(f"unsupported api {api!r}; expected one of {APIS}")
    sections: list[Section] = []
    model = request.get("model")
    sections.append(Section("model", "model", _bytes(model)))

    for tool in request.get("tools", []) or []:
        sections.append(Section(f"tool:{_tool_name(tool)}", "tools", _bytes(tool)))

    if api == "anthropic-messages":
        system = request.get("system")
        if system is not None:
            sections.append(Section("system", "system", _bytes(system)))
        params = _params(request, {"model", "tools", "system", "messages"})
        messages = list(request.get("messages", []) or [])
    elif api == "openai-responses":
        if request.get("instructions") is not None:
            sections.append(Section("system", "system", _bytes(request["instructions"])))
        params = _params(request, {"model", "tools", "instructions", "input"})
        raw = request.get("input", [])
        messages = [raw] if isinstance(raw, str) else list(raw or [])
    else:  # openai-chat
        msgs = list(request.get("messages", []) or [])
        lead = []
        while msgs and isinstance(msgs[0], dict) and msgs[0].get("role") in ("system", "developer"):
            lead.append(msgs.pop(0))
        if lead:
            sections.append(Section("system", "system", _bytes(lead)))
        params = _params(request, {"model", "tools", "messages"})
        messages = msgs

    if params:
        sections.append(Section("params", "params", _bytes(params)))
    history, turn = _split_messages(messages)
    sections.append(Section("history", "history", _bytes(history)))
    sections.append(Section("turn", "turn", _bytes(turn)))
    message_hashes = tuple(sha256_hex(_bytes(m)) for m in messages)
    return SplitRequest(tuple(sections), message_hashes)


def is_prefix(older: tuple[str, ...] | list[str], newer: tuple[str, ...] | list[str]) -> bool:
    older, newer = list(older), list(newer)
    return len(older) <= len(newer) and newer[: len(older)] == older


def first_changed_section(prev: SplitRequest, cur: SplitRequest) -> str | None:
    """Name of the first section, in request order, whose bytes changed.

    History counts as changed only if earlier messages were altered: appending
    new messages is the expected way for a conversation to grow.
    """
    prev_by_name = {s.name: s for s in prev.sections}
    cur_names = [s.name for s in cur.sections]
    for s in cur.sections:
        if s.kind == "turn":
            break
        if s.kind == "history":
            if not is_prefix(prev.message_hashes, cur.message_hashes):
                return "history"
            continue
        old = prev_by_name.get(s.name)
        if old is None or old.sha256 != s.sha256:
            return s.name
    # A section that existed before but was removed (e.g. a tool) is a change too.
    for s in prev.sections:
        if s.kind not in ("history", "turn") and s.name not in cur_names:
            return s.name
    return None


def count_blocks(request: dict[str, Any]) -> int:
    """Content blocks in the conversation part of a request (for the lookback rule)."""
    n = 0
    for m in request.get("messages", request.get("input", [])) or []:
        c = m.get("content") if isinstance(m, dict) else None
        n += len(c) if isinstance(c, list) else 1
    return n


def changed_kinds(prev: SplitRequest, cur: SplitRequest) -> set[str]:
    """All section kinds that changed between two requests (history by prefix rule)."""
    out: set[str] = set()
    for kind in ("model", "tools", "system", "params"):
        a = [(s.name, s.sha256) for s in prev.by_kind(kind)]
        b = [(s.name, s.sha256) for s in cur.by_kind(kind)]
        if a != b:
            out.add(kind)
    if not is_prefix(prev.message_hashes, cur.message_hashes):
        out.add("history")
    return out
