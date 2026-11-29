"""Probe a provider surface for prompt-caching behaviour.

Each probe sends a few small requests and reports what actually happened, so
support-matrix entries can be backed by evidence instead of documentation
alone. Costs are a few cents per probe.

Usage:

    # Claude API
    ANTHROPIC_API_KEY=... python probe.py --surface anthropic-api --model claude-opus-5-5 all

    # Claude on Vertex AI (Google-managed)
    VERTEX_TOKEN=$(gcloud auth print-access-token) python probe.py --surface vertex \\
        --project my-project --region global --model claude-opus-5-5 tool_change_ref tool_removal

    # Claude on Amazon Bedrock (needs boto3 and AWS credentials)
    python probe.py --surface bedrock --region us-east-1 --model <bedrock model id> top_level_cache

Output is JSON, ready to paste into a matrix entry's ``sources`` (kind "probe").
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import date
from typing import Any, Callable

ANTHROPIC_VERSION = "2023-06-01"
BETA_REF = "mid-conversation-tool-changes-2026-07-01"
BETA_VALUE = "inline-tools-2026-09-15"


class ProbeHTTPError(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status, self.body = status, body


# ---------------------------------------------------------------------------
# transports: send(body, betas) -> response dict, or raise ProbeHTTPError
# ---------------------------------------------------------------------------
def _post(url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ProbeHTTPError(e.code, e.read().decode("utf-8", "replace")) from None


def anthropic_api(model: str, key: str) -> Callable[[dict[str, Any], list[str]], dict[str, Any]]:
    def send(body: dict[str, Any], betas: list[str]) -> dict[str, Any]:
        h = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
        if betas:
            h["anthropic-beta"] = ",".join(betas)
        return _post("https://api.anthropic.com/v1/messages", h, {"model": model, **body})
    return send


def vertex(model: str, project: str, region: str, token: str) -> Callable[[dict[str, Any], list[str]], dict[str, Any]]:
    host = "aiplatform.googleapis.com" if region == "global" else f"{region}-aiplatform.googleapis.com"
    url = f"https://{host}/v1/projects/{project}/locations/{region}/publishers/anthropic/models/{model}:rawPredict"

    def send(body: dict[str, Any], betas: list[str]) -> dict[str, Any]:
        h = {"authorization": f"Bearer {token}"}
        if betas:
            h["anthropic-beta"] = ",".join(betas)
        return _post(url, h, {"anthropic_version": "vertex-2023-10-16", **body})
    return send


def bedrock(model: str, region: str) -> Callable[[dict[str, Any], list[str]], dict[str, Any]]:
    try:
        import boto3  # type: ignore
        from botocore.exceptions import ClientError  # type: ignore
    except ImportError:
        sys.exit("the bedrock surface needs `pip install boto3`")
    client = boto3.client("bedrock-runtime", region_name=region)

    def send(body: dict[str, Any], betas: list[str]) -> dict[str, Any]:
        payload = {"anthropic_version": "bedrock-2023-05-31", **body}
        if betas:
            payload["anthropic_beta"] = betas
        try:
            r = client.invoke_model(modelId=model, body=json.dumps(payload))
        except ClientError as e:
            raise ProbeHTTPError(e.response["ResponseMetadata"]["HTTPStatusCode"], str(e)) from None
        return json.loads(r["body"].read())
    return send


# ---------------------------------------------------------------------------
# request helpers
# ---------------------------------------------------------------------------
def filler(tokens: int, salt: str) -> str:
    """Deterministic text of roughly ``tokens`` tokens, unique per probe run."""
    words = max(1, int(tokens * 0.75))
    return f"[probe {salt}] " + " ".join(f"word{i % 97}" for i in range(words))


TOOL_A = {"name": "probe_lookup", "description": "Look up a value by key.",
          "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}
TOOL_B = {"name": "probe_extra", "description": "An extra tool added mid-conversation.",
          "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}


def base_body(system_tokens: int, salt: str, tools: list[dict[str, Any]] | None = None,
              messages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    tools = [dict(t) for t in (tools or [TOOL_A])]
    msgs = messages or [{"role": "user", "content": [{"type": "text", "text": "Reply with the single word: ok"}]}]
    msgs = json.loads(json.dumps(msgs))
    msgs[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return {"max_tokens": 5,
            "system": [{"type": "text", "text": filler(system_tokens, salt), "cache_control": {"type": "ephemeral"}}],
            "tools": tools, "messages": msgs}


def usage(r: dict[str, Any]) -> dict[str, int]:
    u = r.get("usage", {})
    return {"read": int(u.get("cache_read_input_tokens") or 0), "write": int(u.get("cache_creation_input_tokens") or 0),
            "uncached": int(u.get("input_tokens") or 0)}


def attempt(send: Callable[..., dict[str, Any]], body: dict[str, Any], betas: list[str] | None = None) -> dict[str, Any]:
    try:
        r = send(body, betas or [])
        return {"accepted": True, "usage": usage(r), "response": r}
    except ProbeHTTPError as e:
        return {"accepted": False, "status": e.status, "error": e.body[:500]}


# ---------------------------------------------------------------------------
# probes
# ---------------------------------------------------------------------------
def probe_min_prefix(send: Any, sizes: tuple[int, ...] = (256, 512, 1024, 2048, 4096)) -> dict[str, Any]:
    salt = uuid.uuid4().hex[:8]
    results = []
    for n in sizes:
        b = base_body(n, f"{salt}-{n}")
        first, second = attempt(send, b), attempt(send, b)
        hit = bool(second.get("accepted") and second["usage"]["read"] > 0)
        results.append({"approx_system_tokens": n, "hit": hit,
                        "input_tokens": first.get("usage", {}) and sum(first["usage"].values())})
        if hit:
            break
    hits = [r for r in results if r["hit"]]
    return {"probe": "min_prefix", "smallest_hit_at_approx_tokens": hits[0]["approx_system_tokens"] if hits else None,
            "steps": results}


def probe_top_level_cache(send: Any) -> dict[str, Any]:
    b = base_body(2048, uuid.uuid4().hex[:8])
    b["cache_control"] = {"type": "ephemeral"}
    r = attempt(send, b)
    r.pop("response", None)
    return {"probe": "top_level_cache", **r}


def _tool_change(send: Any, block: dict[str, Any], betas: list[str], tools: list[dict[str, Any]]) -> dict[str, Any]:
    salt = uuid.uuid4().hex[:8]
    msgs = [{"role": "user", "content": [{"type": "text", "text": "Reply with the single word: ok"}]}]
    first = attempt(send, base_body(2048, salt, tools, msgs), betas)
    if not first["accepted"]:
        return {"accepted": False, "stage": "setup", **{k: v for k, v in first.items() if k != "response"}}
    reply = first["response"].get("content") or [{"type": "text", "text": "ok"}]
    msgs2 = msgs + [{"role": "assistant", "content": reply},
                    {"role": "system", "content": [block]},
                    {"role": "user", "content": [{"type": "text", "text": "Reply with the single word: ok"}]}]
    second = attempt(send, base_body(2048, salt, tools, msgs2), betas)
    out = {k: v for k, v in second.items() if k != "response"}
    if second["accepted"]:
        out["cache_kept"] = second["usage"]["read"] >= int(0.9 * (first["usage"]["read"] + first["usage"]["write"]))
    return out


def probe_tool_change_ref(send: Any) -> dict[str, Any]:
    tools = [TOOL_A, dict(TOOL_B, defer_loading=True)]
    block = {"type": "tool_addition", "tool": {"type": "tool_reference", "name": TOOL_B["name"]}}
    return {"probe": "tool_change_ref", **_tool_change(send, block, [BETA_REF], tools)}


def probe_tool_change_value(send: Any) -> dict[str, Any]:
    block = {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": TOOL_B}}
    return {"probe": "tool_change_value", **_tool_change(send, block, [BETA_REF, BETA_VALUE], [TOOL_A])}


def probe_tool_removal(send: Any) -> dict[str, Any]:
    block = {"type": "tool_removal", "tool": {"type": "tool_reference", "name": TOOL_A["name"]}}
    return {"probe": "tool_removal", **_tool_change(send, block, [BETA_REF], [TOOL_A, TOOL_B])}


def probe_diagnostics(send: Any) -> dict[str, Any]:
    salt = uuid.uuid4().hex[:8]
    b1 = base_body(2048, salt)
    b1["diagnostics"] = {"previous_message_id": None}
    first = attempt(send, b1)
    if not first["accepted"]:
        return {"probe": "diagnostics", "accepted": False, **{k: v for k, v in first.items() if k != "response"}}
    b2 = base_body(2048, salt + "x")      # different prefix: should report a miss reason
    b2["diagnostics"] = {"previous_message_id": first["response"].get("id")}
    second = attempt(send, b2)
    diag = (second.get("response") or {}).get("diagnostics")
    return {"probe": "diagnostics", "accepted": second["accepted"], "miss_reason_returned": bool(diag),
            "diagnostics": diag}


def probe_expiry_curve(send: Any, gaps: tuple[float, ...] = (240, 300, 330, 360, 600)) -> dict[str, Any]:
    points = []
    for gap in gaps:
        b = base_body(2048, uuid.uuid4().hex[:8])
        attempt(send, b)
        time.sleep(gap)
        second = attempt(send, b)
        points.append({"gap_s": gap, "hit": bool(second.get("accepted") and second["usage"]["read"] > 0)})
    return {"probe": "expiry_curve", "points": points}


PROBES: dict[str, Callable[[Any], dict[str, Any]]] = {
    "min_prefix": probe_min_prefix,
    "top_level_cache": probe_top_level_cache,
    "tool_change_ref": probe_tool_change_ref,
    "tool_change_value": probe_tool_change_value,
    "tool_removal": probe_tool_removal,
    "diagnostics": probe_diagnostics,
    "expiry_curve": probe_expiry_curve,
}
QUICK = ["min_prefix", "top_level_cache", "tool_change_ref", "tool_change_value", "tool_removal", "diagnostics"]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--surface", required=True, choices=["anthropic-api", "vertex", "bedrock"])
    p.add_argument("--model", required=True)
    p.add_argument("--project")
    p.add_argument("--region", default="global")
    p.add_argument("probes", nargs="+", help=f"probe names, or 'all' (= {', '.join(QUICK)}; expiry_curve is slow and opt-in)")
    a = p.parse_args(argv)
    if a.surface == "anthropic-api":
        send = anthropic_api(a.model, os.environ.get("ANTHROPIC_API_KEY") or sys.exit("set ANTHROPIC_API_KEY"))
    elif a.surface == "vertex":
        send = vertex(a.model, a.project or sys.exit("--project is required"), a.region,
                      os.environ.get("VERTEX_TOKEN") or sys.exit("set VERTEX_TOKEN"))
    else:
        send = bedrock(a.model, a.region)
    names = QUICK if a.probes == ["all"] else a.probes
    results = []
    for n in names:
        if n not in PROBES:
            sys.exit(f"unknown probe {n!r}; choose from {', '.join(PROBES)}")
        results.append(PROBES[n](send))
    print(json.dumps({"surface": a.surface, "model": a.model, "region": a.region,
                      "checked_on": date.today().isoformat(), "kind": "probe", "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
