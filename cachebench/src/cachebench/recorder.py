"""Run-log recorder (METHOD §2).

Adapters route each provider request/response through :meth:`Recorder.record`,
either directly or via :meth:`Recorder.httpx_hooks`. The recorder hashes each
request section, normalizes usage, and attaches scenario context (run, turn,
the event that preceded this request).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ._shared.sections import split_request
from ._shared.usage import normalize_usage
from .clock import Clock
from .models import METHOD_VERSION, Event

_DEFAULT_APIS = {
    "anthropic": ("anthropic-messages", "anthropic"),
    "openai": ("openai-responses", "openai-responses"),
}


class Recorder:
    def __init__(self, path: str | Path | None, *, run_id: str, scenario_id: str, variant: str,
                 clock: Clock, target: tuple[str, str, str] | None = None) -> None:
        self.path = Path(path) if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("")
        self.records: list[dict[str, Any]] = []
        self.run_id, self.scenario_id, self.variant = run_id, scenario_id, variant
        self.clock = clock
        self.target = target
        self.turn_index = -1
        self.default_session: str | None = None
        # session_id -> (event log, agent types that have already seen it)
        self._pending_event: dict[str, tuple[dict[str, Any], set[str]]] = {}
        self._seq = 0
        self._rebase_next = False

    # ---- context set by the runner ------------------------------------
    def begin_turn(self, turn_index: int, session_id: str) -> None:
        self.turn_index = turn_index
        self.default_session = session_id

    def note_event(self, event: Event, session_id: str) -> None:
        """Attach this event to the next request of every agent in the session."""
        self._pending_event[session_id] = (event.as_log(), set())

    def mark_rebase(self) -> None:
        """Adapters call this just before a request that intentionally rewrites the prefix."""
        self._rebase_next = True

    # ---- recording ----------------------------------------------------
    def record(self, request: dict[str, Any], response: dict[str, Any], *, session_id: str | None = None,
               agent_type: str = "main", provider: str | None = None, surface: str | None = None,
               model: str | None = None, request_api: str | None = None, usage_api: str | None = None,
               ttft_ms: float | None = None, rebase: bool | None = None, route: str | None = None) -> dict[str, Any]:
        """Record one request/response. ``route`` names the region, endpoint or
        account that served it, so cache misses caused by routing can be told apart."""
        provider = provider or (self.target[0] if self.target else "anthropic")
        surface = surface or (self.target[1] if self.target else None)
        model = model or request.get("model") or (self.target[2] if self.target else None)
        req_api, use_api = _DEFAULT_APIS.get(provider, ("anthropic-messages", "anthropic"))
        if surface == "bedrock" and usage_api is None and "cacheReadInputTokens" in json.dumps(response.get("usage", {})):
            use_api = "bedrock-converse"
        req_api, use_api = request_api or req_api, usage_api or use_api
        session_id = session_id or self.default_session or "session"
        split = split_request(request, req_api)
        usage_raw = response.get("usage", {})
        u = normalize_usage(usage_raw, use_api)
        preceding = None
        pending = self._pending_event.get(session_id)
        if pending is not None and agent_type not in pending[1]:
            preceding = pending[0]
            pending[1].add(agent_type)
        is_rebase = self._rebase_next if rebase is None else rebase
        self._rebase_next = False
        now = self.clock.now()
        rec = {
            "method_version": METHOD_VERSION,
            "run_id": self.run_id, "scenario_id": self.scenario_id, "variant": self.variant,
            "session_id": session_id, "agent_type": agent_type, "seq": self._seq,
            "turn_index": self.turn_index,
            "provider": provider, "surface": surface, "model": model,
            "t_sent": datetime.fromtimestamp(now, timezone.utc).isoformat(), "t_sent_unix": now,
            "ttft_ms": ttft_ms,
            "preceding_event": preceding,
            "section_hashes": split.as_log(), "message_hashes": list(split.message_hashes),
            "usage_raw": usage_raw, "usage": u.as_dict(),
            "provider_miss_reason": (response.get("diagnostics") or {}).get("cache_miss_reason"),
            "tool_calls": [], "rebase": bool(is_rebase), "route": route,
            "n_blocks": _count_blocks(request),
        }
        self._seq += 1
        self.records.append(rec)
        if self.path:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def clear_event(self, session_id: str) -> None:
        self._pending_event.pop(session_id, None)

    # ---- capture helpers ----------------------------------------------
    def httpx_hooks(self, **record_kwargs: Any) -> dict[str, list[Callable[..., Any]]]:
        """Event hooks for an ``httpx.Client``: ``httpx.Client(event_hooks=rec.httpx_hooks())``.

        Records every JSON POST whose response has a ``usage`` object.
        """

        def on_response(response: Any) -> None:
            try:
                req = json.loads(response.request.content or b"{}")
                response.read()
                body = response.json()
            except Exception:  # not JSON, streaming, etc.
                return
            if isinstance(body, dict) and "usage" in body:
                self.record(req, body, **record_kwargs)

        return {"response": [on_response]}


def _count_blocks(request: dict[str, Any]) -> int:
    n = 0
    for m in request.get("messages", request.get("input", [])) or []:
        c = m.get("content") if isinstance(m, dict) else None
        n += len(c) if isinstance(c, list) else 1
    return n


def read_log(path: str | Path) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]
