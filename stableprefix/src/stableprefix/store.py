"""Session store: byte-exact, verifiable session history.

Each message is stored as the canonical bytes that were sent, together with a
chained hash ``h[n] = sha256(h[n-1] || block[n])``. Loading a session
recomputes the chain and verifies it, so a rebuild that would not reproduce
the exact bytes previously sent is caught *before* it reaches the provider.

Writes go to the durable backend first, then the hot backend. Appends are
idempotent by ``(session_id, seq)``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Literal, Protocol, Sequence

from .canonical import GENESIS_HASH, canonical_json, chain_hash

log = logging.getLogger("stableprefix.store")


@dataclass(frozen=True)
class StoredBlock:
    seq: int
    data: bytes
    hash: str
    renderer_version: str = "1"

    def decode(self) -> Any:
        return json.loads(self.data.decode("utf-8"))

    def to_record(self) -> dict[str, Any]:
        return {"seq": self.seq, "data": self.data.decode("utf-8"), "hash": self.hash, "rv": self.renderer_version}

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> "StoredBlock":
        return cls(int(rec["seq"]), rec["data"].encode("utf-8"), rec["hash"], rec.get("rv", "1"))


class Backend(Protocol):
    """Minimal storage interface. Implementations must keep blocks ordered by ``seq``."""

    def read_all(self, session_id: str) -> list[StoredBlock]: ...

    def append(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        """Append blocks. Re-appending an identical ``(seq, hash)`` must be a no-op;
        a different hash at an existing ``seq`` must raise :class:`ConflictError`."""

    def replace(self, session_id: str, blocks: Sequence[StoredBlock]) -> None: ...

    def delete(self, session_id: str) -> None: ...


class StoreError(Exception):
    pass


class ConflictError(StoreError):
    """A different block already exists at this sequence number."""


class RebuildDriftError(StoreError):
    """Stored blocks don't reproduce their recorded hash chain."""


def verify_chain(blocks: Sequence[StoredBlock]) -> int | None:
    """Return the index of the first block whose hash doesn't verify, or ``None``."""
    h = GENESIS_HASH
    for i, b in enumerate(blocks):
        if b.seq != i:
            return i
        h = chain_hash(h, b.data)
        if h != b.hash:
            return i
    return None


@dataclass
class LoadInfo:
    source: Literal["hot", "durable", "empty"]
    verified: bool
    blocks: int
    head_hash: str


class SessionStore:
    def __init__(
        self,
        durable: Backend,
        hot: Backend | None = None,
        *,
        on_drift: Literal["raise", "log_and_rerender"] = "raise",
        renderer_version: str = "1",
    ) -> None:
        self.durable = durable
        self.hot = hot
        self.on_drift = on_drift
        self.renderer_version = renderer_version
        self.last_load: LoadInfo | None = None

    # ---- reading -------------------------------------------------------
    def load_blocks(self, session_id: str) -> list[StoredBlock]:
        if self.hot is not None:
            hot_blocks = self.hot.read_all(session_id)
            if hot_blocks and verify_chain(hot_blocks) is None:
                self.last_load = LoadInfo("hot", True, len(hot_blocks), hot_blocks[-1].hash)
                return hot_blocks
            if hot_blocks:
                log.warning("hot copy of session %s failed verification; reloading from durable", session_id)
        blocks = self.durable.read_all(session_id)
        if not blocks:
            self.last_load = LoadInfo("empty", True, 0, GENESIS_HASH)
            return []
        bad = verify_chain(blocks)
        if bad is not None:
            msg = f"session {session_id}: hash chain breaks at block {bad} of {len(blocks)}"
            if self.on_drift == "raise":
                raise RebuildDriftError(msg)
            log.warning("%s; returning blocks for re-render", msg)
            self.last_load = LoadInfo("durable", False, len(blocks), blocks[-1].hash)
            return blocks
        if self.hot is not None:
            self.hot.replace(session_id, blocks)
        self.last_load = LoadInfo("durable", True, len(blocks), blocks[-1].hash)
        return blocks

    def load(self, session_id: str) -> list[Any]:
        """Load decoded message blocks, verified and byte-exact."""
        return [b.decode() for b in self.load_blocks(session_id)]

    def head_hash(self, session_id: str) -> str:
        blocks = self.load_blocks(session_id)
        return blocks[-1].hash if blocks else GENESIS_HASH

    # ---- writing -------------------------------------------------------
    def append(self, session_id: str, messages: Sequence[Any]) -> list[StoredBlock]:
        """Append messages (dicts in your provider's message format)."""
        existing = self.load_blocks(session_id)
        seq = len(existing)
        h = existing[-1].hash if existing else GENESIS_HASH
        new: list[StoredBlock] = []
        for m in messages:
            data = canonical_json(m)
            h = chain_hash(h, data)
            new.append(StoredBlock(seq, data, h, self.renderer_version))
            seq += 1
        if new:
            self.durable.append(session_id, new)  # durable first
            if self.hot is not None:
                self.hot.append(session_id, new)
        return new

    def rewrite(self, session_id: str, messages: Sequence[Any], *, renderer_version: str | None = None) -> None:
        """Replace the whole history. Use only at a rebase point (compaction,
        renderer upgrade, post-expiry cleanup), when the provider cache is
        already cold."""
        rv = renderer_version or self.renderer_version
        h = GENESIS_HASH
        blocks = []
        for i, m in enumerate(messages):
            data = canonical_json(m)
            h = chain_hash(h, data)
            blocks.append(StoredBlock(i, data, h, rv))
        self.durable.replace(session_id, blocks)
        if self.hot is not None:
            self.hot.replace(session_id, blocks)

    def delete(self, session_id: str) -> None:
        """Purge a session from every backend (e.g. for a deletion request)."""
        self.durable.delete(session_id)
        if self.hot is not None:
            self.hot.delete(session_id)
