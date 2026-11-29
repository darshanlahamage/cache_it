from __future__ import annotations

from typing import Sequence

from ..store import ConflictError, StoredBlock


def check_append(existing: Sequence[StoredBlock], blocks: Sequence[StoredBlock]) -> list[StoredBlock]:
    """Shared idempotency rule. Returns the blocks that still need writing.

    - same ``seq`` and same hash already stored → skipped (retry-safe)
    - same ``seq`` with a different hash → :class:`ConflictError`
    - a gap in sequence numbers → :class:`ConflictError`
    """
    by_seq = {b.seq: b for b in existing}
    todo: list[StoredBlock] = []
    expected = len(existing)
    for b in blocks:
        old = by_seq.get(b.seq)
        if old is not None:
            if old.hash != b.hash:
                raise ConflictError(f"block {b.seq} already stored with a different hash")
            continue
        if b.seq != expected:
            raise ConflictError(f"expected seq {expected}, got {b.seq}")
        todo.append(b)
        expected += 1
    return todo
