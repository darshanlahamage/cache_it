"""Support matrix lookup.

The matrix records which caching features each provider, surface and model
supports. Only a value of ``True`` counts as supported: ``False``,
``"conflicting"`` and ``None`` (unknown) are all treated as unsupported, so
correctness never depends on an unverified feature.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

_TTL_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd])$")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def ttl_seconds(ttl: str) -> float:
    m = _TTL_RE.match(ttl.strip())
    if not m:
        raise ValueError(f"unrecognized TTL {ttl!r}")
    return float(m.group(1)) * _UNITS[m.group(2)]


@lru_cache(maxsize=4)
def load_matrix(path: str | None = None) -> dict[str, Any]:
    """Load the matrix from ``path``, ``$CACHE_IT_MATRIX``, or the bundled copy."""
    path = path or os.environ.get("CACHE_IT_MATRIX")
    if path:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    package = (__package__ or "stableprefix").split(".")[0]
    with resources.files(package).joinpath("data/matrix.json").open(encoding="utf-8") as f:
        return json.load(f)


class UnknownTarget(LookupError):
    pass


@dataclass(frozen=True)
class Target:
    provider: str
    surface: str
    model: str

    @classmethod
    def of(cls, value: "Target | tuple[str, str, str]") -> "Target":
        return value if isinstance(value, Target) else cls(*value)


@dataclass(frozen=True)
class Entry:
    raw: dict[str, Any]

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def supports(self, dotted: str) -> bool:
        """True only when the matrix records the feature as confirmed supported."""
        return self.get(dotted) is True

    @property
    def read_multiplier(self) -> float | None:
        return self.get("prompt_cache.read_multiplier")

    @property
    def min_prefix_tokens(self) -> int | None:
        return self.get("prompt_cache.min_prefix_tokens")

    def write_multipliers(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for opt in self.get("prompt_cache.ttl_options", []) or []:
            if opt.get("write_multiplier") is not None:
                out[opt["ttl"]] = float(opt["write_multiplier"])
        return out

    def default_ttl(self) -> str | None:
        opts = self.get("prompt_cache.ttl_options", []) or []
        for opt in opts:
            if opt.get("default"):
                return opt["ttl"]
        return opts[0]["ttl"] if opts else None

    def cache_lifetime_seconds(self) -> float | None:
        """Measured expiry if probed, otherwise the default documented TTL."""
        measured = self.get("prompt_cache.measured_expiry_seconds")
        if measured:
            return float(measured)
        ttl = self.default_ttl()
        return ttl_seconds(ttl) if ttl else None


def lookup(target: "Target | tuple[str, str, str]", matrix: dict[str, Any] | None = None) -> Entry:
    t = Target.of(target)
    matrix = matrix or load_matrix()
    wildcard = None
    for e in matrix.get("entries", []):
        if e.get("provider") != t.provider or e.get("surface") != t.surface:
            continue
        models = e.get("models", [])
        if t.model in models:
            return Entry(e)
        if "*" in models:
            wildcard = Entry(e)
    if wildcard:
        return wildcard
    raise UnknownTarget(f"no support-matrix entry for {t.provider}/{t.surface}/{t.model}")
