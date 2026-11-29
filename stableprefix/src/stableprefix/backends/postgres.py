from __future__ import annotations

from typing import Any, Sequence

from ..store import ConflictError, StoredBlock

DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    session_id TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    data       TEXT NOT NULL,
    hash       CHAR(64) NOT NULL,
    rv         TEXT NOT NULL DEFAULT '1',
    PRIMARY KEY (session_id, seq)
)
"""


class PostgresBackend:
    """Durable backend using one row per block, primary key ``(session_id, seq)``."""

    def __init__(self, dsn: str | None = None, *, conn: Any = None, table: str = "stableprefix_blocks",
                 create_table: bool = True) -> None:
        if conn is None:
            try:
                import psycopg  # type: ignore
            except ImportError as e:  # pragma: no cover
                raise ImportError("PostgresBackend needs `pip install stableprefix[postgres]`") from e
            conn = psycopg.connect(dsn, autocommit=True)
        if not table.replace("_", "").isalnum():
            raise ValueError("table name must be alphanumeric/underscore")
        self.conn = conn
        self.table = table
        if create_table:
            with self.conn.cursor() as cur:
                cur.execute(DDL.format(table=table))

    def read_all(self, session_id: str) -> list[StoredBlock]:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT seq, data, hash, rv FROM {self.table} WHERE session_id=%s ORDER BY seq", (session_id,))
            return [StoredBlock(r[0], r[1].encode("utf-8"), r[2], r[3]) for r in cur.fetchall()]

    def append(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        with self.conn.cursor() as cur:
            for b in blocks:
                cur.execute(
                    f"INSERT INTO {self.table} (session_id, seq, data, hash, rv) VALUES (%s,%s,%s,%s,%s) "
                    f"ON CONFLICT (session_id, seq) DO NOTHING",
                    (session_id, b.seq, b.data.decode("utf-8"), b.hash, b.renderer_version),
                )
                cur.execute(f"SELECT hash FROM {self.table} WHERE session_id=%s AND seq=%s", (session_id, b.seq))
                row = cur.fetchone()
                if row and row[0] != b.hash:
                    raise ConflictError(f"block {b.seq} already stored with a different hash")

    def replace(self, session_id: str, blocks: Sequence[StoredBlock]) -> None:
        with self.conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self.table} WHERE session_id=%s", (session_id,))
        self.append(session_id, blocks)

    def delete(self, session_id: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self.table} WHERE session_id=%s", (session_id,))
