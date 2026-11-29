from __future__ import annotations

from typing import Any, Sequence

from ..store import ConflictError, StoredBlock


class FirestoreBackend:
    """Durable backend: ``{collection}/{session_id}/blocks/{seq:08d}``.

    Each block document is created with ``create()``, which fails if it
    already exists; an identical existing block is treated as a retry.
    """

    def __init__(self, collection: str = "stableprefix_sessions", client: Any = None) -> None:
        if client is None:
            try:
                from google.cloud import firestore  # type: ignore
            except ImportError as e:  # pragma: no cover
                raise ImportError("FirestoreBackend needs `pip install stableprefix[firestore]`") from e
            client = firestore.Client()
        self.db = client
        self.collection = collection

    def _blocks(self, session_id: str) -> Any:
        return self.db.collection(self.collection).document(session_id).collection("blocks")

    def read_all(self, session_id: str) -> list[StoredBlock]:
        docs = self._blocks(session_id).order_by("seq").stream()
        return [StoredBlock.from_record(d.to_dict()) for d in docs]

    def append(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        col = self._blocks(session_id)
        for b in blocks:
            ref = col.document(f"{b.seq:08d}")
            try:
                ref.create(b.to_record())
            except Exception as e:  # AlreadyExists
                snap = ref.get()
                if not snap.exists:
                    raise
                if snap.to_dict().get("hash") != b.hash:
                    raise ConflictError(f"block {b.seq} already stored with a different hash") from e

    def replace(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        self.delete(session_id)
        col = self._blocks(session_id)
        batch = self.db.batch()
        for b in blocks:
            batch.set(col.document(f"{b.seq:08d}"), b.to_record())
        batch.commit()

    def delete(self, session_id: str) -> None:
        for d in self._blocks(session_id).stream():
            d.reference.delete()
