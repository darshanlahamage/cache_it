"""Layout check: catch cache-breaking content before a request is sent.

Rules on the request alone look for volatile content (dates, IDs) in the
stable sections (tools, system prompt), unsorted tools, and a prefix too
short to cache. Rules that compare with the previous request look for
changes nobody planned: a stable section that changed, a tool serialized
differently, a cache-relevant setting that changed (``param-change``), and
history that was edited instead of appended to (``history-rewrite``, the
sliding-window mistake). Pass ``rebuild=True`` for a request that rewrites
the prefix on purpose.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from .canonical import canonical_json
from .matrix import Target, UnknownTarget, lookup
from .params import param_changes
from .sections import SplitRequest, is_prefix, split_request, strip_cache_markers

Severity = Literal["warning", "error"]

_DATE = re.compile(
    r"\b(?:19|20)\d\d-[01]\d-[0-3]\d(?:[T ][0-2]\d:[0-5]\d(?::[0-5]\d)?)?"
    r"|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.? \d{1,2},? (?:19|20)\d\d\b"
    r"|\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]* (?:19|20)\d\d\b"
    r"|\b[0-2]?\d:[0-5]\d:[0-5]\d\b"
)
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_PREFIXED_ID = re.compile(r"\b(?:req|request|trace|span|run|msg|call|sess|session)[_-][A-Za-z0-9]{8,}\b")
_LONG_HEX = re.compile(r"\b[0-9a-f]{24,}\b")


@dataclass(frozen=True)
class Finding:
    rule: str
    section: str
    message: str
    severity: Severity = "warning"


class LayoutError(Exception):
    def __init__(self, findings: list[Finding]):
        self.findings = findings
        super().__init__("; ".join(f"[{f.rule}] {f.section}: {f.message}" for f in findings))


def _text(section_bytes: bytes) -> str:
    return section_bytes.decode("utf-8", "replace")


class LayoutCheck:
    def __init__(self, mode: Literal["warn", "raise", "collect"] = "warn", *, api: str = "anthropic-messages",
                 disabled: set[str] | None = None, logger: Any = None) -> None:
        self.mode = mode
        self.api = api
        self.disabled = disabled or set()
        import logging
        self.log = logger or logging.getLogger("stableprefix.check")

    def run(self, request: dict[str, Any], *, previous: dict[str, Any] | None = None,
            target: Target | tuple[str, str, str] | None = None, rebuild: bool = False) -> list[Finding]:
        cur = split_request(request, self.api)
        prev = split_request(previous, self.api) if previous is not None else None
        findings: list[Finding] = []

        for s in cur.sections:
            if s.kind not in ("tools", "system"):
                continue
            text = _text(s.data)
            if _DATE.search(text):
                findings.append(Finding("volatile-datetime", s.name, "date or time in a stable section; move it to the new turn", "error"))
            if _UUID.search(text) or _PREFIXED_ID.search(text) or _LONG_HEX.search(text):
                findings.append(Finding("volatile-id", s.name, "ID-like value in a stable section", "error"))

        names = cur.tool_names()
        if names != sorted(names):
            findings.append(Finding("unsorted-tools", "tools", "tool order differs from canonical (sorted by name) order"))

        if prev is not None:
            # Same content, different raw serialization: key order or formatting drifted.
            prev_tools = {self._name(t): t for t in (previous or {}).get("tools", []) or []}
            for t in request.get("tools", []) or []:
                old = prev_tools.get(self._name(t))
                if old is None:
                    continue
                same_content = canonical_json(strip_cache_markers(old)) == canonical_json(strip_cache_markers(t))
                raw_old = json.dumps(strip_cache_markers(old), ensure_ascii=False)
                raw_new = json.dumps(strip_cache_markers(t), ensure_ascii=False)
                if same_content and raw_old != raw_new:
                    findings.append(Finding("non-canonical-json", f"tool:{self._name(t)}",
                                            "same tool serialized differently than last request; use canonical_json", "error"))
            prev_desc = {self._name(t): t.get("description") for t in (previous or {}).get("tools", []) or []}
            for t in request.get("tools", []) or []:
                n = self._name(t)
                if n in prev_desc and prev_desc[n] != t.get("description"):
                    findings.append(Finding("list-in-description", f"tool:{n}",
                                            "description changed while the name stayed the same; move dynamic lists out of descriptions"))
            if not rebuild:
                findings.extend(self._drift(prev, cur))
                if not is_prefix(prev.message_hashes, cur.message_hashes):
                    findings.append(Finding("history-rewrite", "history",
                                            "earlier messages changed; trim in batches (see stableprefix.context)", "error"))
                for c in param_changes(previous or {}, request, target):
                    findings.append(Finding("param-change", c.setting, c.describe()))

        if target is not None:
            try:
                entry = lookup(target)
                minimum = entry.min_prefix_tokens
            except UnknownTarget:
                minimum = None
            if minimum:
                stable = sum(s.tokens for s in cur.sections if s.kind in ("model", "tools", "system"))
                total = stable + sum(s.tokens for s in cur.sections if s.kind in ("params", "history"))
                if total < minimum:
                    findings.append(Finding("below-minimum", "request",
                                            f"cacheable prefix ~{total} tokens is below the model minimum {minimum}; nothing will be cached"))

        findings = [f for f in findings if f.rule not in self.disabled]
        if findings:
            if self.mode == "raise":
                raise LayoutError(findings)
            if self.mode == "warn":
                for f in findings:
                    self.log.warning("[%s] %s: %s", f.rule, f.section, f.message)
        return findings

    @staticmethod
    def _name(t: dict[str, Any]) -> str:
        return str(t.get("name") or t.get("function", {}).get("name"))

    @staticmethod
    def _drift(prev: SplitRequest, cur: SplitRequest) -> list[Finding]:
        out = []
        pmap = {s.name: s.sha256 for s in prev.sections if s.kind in ("model", "tools", "system")}
        cmap = {s.name: s.sha256 for s in cur.sections if s.kind in ("model", "tools", "system")}
        for name in sorted(set(pmap) | set(cmap)):
            if pmap.get(name) != cmap.get(name):
                out.append(Finding("stable-section-drift", name, "stable section changed without a planned rebuild", "error"))
        return out
