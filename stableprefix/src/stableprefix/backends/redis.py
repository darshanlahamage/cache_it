from __future__ import annotations

import json
from typing import Any, Sequence

from ..store import StoredBlock
from .base import check_append


class RedisBackend:
    """Redis list per session. Intended as the hot cache.

    Set ``ttl_seconds`` at least as long as the longest provider cache TTL you
    use, so the hot copy doesn't expire while the provider cache is still warm.
    """

    def __init__(self, client: Any = None, *, url: str | None = None, ttl_seconds: int | None = None,
                 prefix: str = "stableprefix:session:") -> None:
        if client is None:
            try:
                import redis  # type: ignore
            except ImportError as e:  # pragma: no cover
                raise ImportError("RedisBackend needs `pip install stableprefix[redis]`") from e
            client = redis.Redis.from_url(url or "redis://localhost:6379/0")
        self.r = client
        self.ttl = ttl_seconds
        self.prefix = prefix

    def _key(self, session_id: str) -> str:
        return self.prefix + session_id

    def read_all(self, session_id: str) -> list[StoredBlock]:
        raw = self.r.lrange(self._key(session_id), 0, -1)
        return [StoredBlock.from_record(json.loads(x)) for x in raw]

    def append(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        todo = check_append(self.read_all(session_id), blocks)
        if not todo:
            return
        key = self._key(session_id)
        pipe = self.r.pipeline()
        for b in todo:
            pipe.rpush(key, json.dumps(b.to_record(), ensure_ascii=False))
        if self.ttl:
            pipe.expire(key, self.ttl)
        pipe.execute()

    def replace(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        key = self._key(session_id)
        pipe = self.r.pipeline()
        pipe.delete(key)
        for b in blocks:
            pipe.rpush(key, json.dumps(b.to_record(), ensure_ascii=False))
        if self.ttl and blocks:
            pipe.expire(key, self.ttl)
        pipe.execute()

    def delete(self, session_id: str) -> None:
        self.r.delete(self._key(session_id))
