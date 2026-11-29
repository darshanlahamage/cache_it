"""Deterministic serialization and hashing.

The provider cache matches on exact bytes, so everything stableprefix stores
or compares goes through :func:`canonical_json` first: sorted keys, compact
separators, NFC-normalized strings. Two dicts that mean the same thing always
produce the same bytes.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any

GENESIS_HASH = "0" * 64


def _normalize(obj: Any) -> Any:
    if isinstance(obj, str):
        return unicodedata.normalize("NFC", obj)
    if isinstance(obj, dict):
        return {_normalize(k): _normalize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_normalize(v) for v in obj]
    return obj


def canonical_json(obj: Any) -> bytes:
    """Serialize ``obj`` to canonical UTF-8 JSON bytes."""
    return json.dumps(
        _normalize(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def normalize_text(text: str) -> str:
    """Normalize free text once, when it first enters the system.

    Converts Windows and old-Mac line endings to ``\\n`` and applies Unicode
    NFC, so later re-renders cannot drift.
    """
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def chain_hash(previous_hex: str, block: bytes) -> str:
    """``h[n] = sha256(h[n-1] || block[n])`` — the session store's prefix hash chain."""
    return hashlib.sha256(bytes.fromhex(previous_hex) + block).hexdigest()


def estimate_tokens(data: bytes) -> int:
    """Rough token estimate (about 4 bytes per token). Used only for warnings."""
    return max(1, len(data) // 4) if data else 0
