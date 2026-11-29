"""Storage backends for :class:`stableprefix.store.SessionStore`.

``MemoryBackend`` and ``FileBackend`` have no dependencies. Redis, Firestore
and Postgres backends import their client libraries lazily; install the
matching extra (``stableprefix[redis]`` etc.).
"""

from .base import check_append
from .memory import MemoryBackend
from .file import FileBackend

__all__ = ["MemoryBackend", "FileBackend", "RedisBackend", "FirestoreBackend", "PostgresBackend", "check_append"]


def __getattr__(name: str):
    if name == "RedisBackend":
        from .redis import RedisBackend
        return RedisBackend
    if name == "FirestoreBackend":
        from .firestore import FirestoreBackend
        return FirestoreBackend
    if name == "PostgresBackend":
        from .postgres import PostgresBackend
        return PostgresBackend
    raise AttributeError(name)
