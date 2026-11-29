from __future__ import annotations

import threading
from typing import Sequence

from ..store import StoredBlock
from .base import check_append


class MemoryBackend:
    """In-process backend. Useful as a hot cache in a single process, and in tests."""

    def __init__(self) -> None:
        self._data: dict[str, list[StoredBlock]] = {}
        self._lock = threading.Lock()

    def read_all(self, session_id: str) -> list[StoredBlock]:
        with self._lock:
            return list(self._data.get(session_id, []))

    def append(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        with self._lock:
            cur = self._data.setdefault(session_id, [])
            cur.extend(check_append(cur, blocks))

    def replace(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        with self._lock:
            self._data[session_id] = list(blocks)

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._data.pop(session_id, None)

    def evict(self, session_id: str) -> None:
        """Simulate a hot-cache eviction (same as delete)."""
        self.delete(session_id)
