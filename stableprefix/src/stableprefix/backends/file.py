from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Sequence

from ..store import StoredBlock
from .base import check_append

_SAFE = re.compile(r"[^A-Za-z0-9._-]")


class FileBackend:
    """One JSON Lines file per session in ``directory``. Durable and dependency-free."""

    def __init__(self, directory: str | os.PathLike[str]) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, session_id: str) -> Path:
        return self.dir / (_SAFE.sub("_", session_id) + ".jsonl")

    def read_all(self, session_id: str) -> list[StoredBlock]:
        p = self._path(session_id)
        if not p.exists():
            return []
        with p.open(encoding="utf-8") as f:
            return [StoredBlock.from_record(json.loads(line)) for line in f if line.strip()]

    def append(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        todo = check_append(self.read_all(session_id), blocks)
        if not todo:
            return
        with self._path(session_id).open("a", encoding="utf-8") as f:
            for b in todo:
                f.write(json.dumps(b.to_record(), ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def replace(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        p = self._path(session_id)
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for b in blocks:
                f.write(json.dumps(b.to_record(), ensure_ascii=False) + "\n")
        os.replace(tmp, p)

    def delete(self, session_id: str) -> None:
        self._path(session_id).unlink(missing_ok=True)
