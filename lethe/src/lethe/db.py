"""A thin database layer so the ledger runs on SQLite (single server) or Postgres (hosted).

SQL is written once with `?` placeholders and portable syntax; this module
adapts placeholders and the few schema differences.
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Any, Iterable


class Database:
    def __init__(self, target: str):
        """`target` is a SQLite path (or ":memory:") or a postgres:// / postgresql:// URL."""
        self.target = target
        self.dialect = "postgres" if target.startswith(("postgres://", "postgresql://")) else "sqlite"
        self._lock = threading.RLock()
        self._conn: Any = None
        self._connect()

    def _connect(self) -> None:
        if self.dialect == "sqlite":
            self._conn = sqlite3.connect(self.target, check_same_thread=False)
            self._conn.row_factory = lambda cur, row: {d[0]: row[i] for i, d in enumerate(cur.description)}
            if self.target != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
        else:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as exc:
                raise RuntimeError("a Postgres database needs: pip install 'lethe[postgres]'") from exc
            # TODO(scale): a connection pool instead of one serialized connection.
            self._conn = psycopg.connect(self.target, autocommit=True, row_factory=dict_row)

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.dialect == "postgres" else sql

    def _run(self, fn):
        with self._lock:
            try:
                return fn()
            except Exception as exc:
                if self.dialect == "postgres" and type(exc).__name__ in ("OperationalError", "InterfaceError"):
                    self._connect()  # one reconnect after a dropped connection
                    return fn()
                raise

    def execute(self, sql: str, params: Iterable = ()) -> int:
        def go():
            cur = self._conn.execute(self._sql(sql), tuple(params))
            if self.dialect == "sqlite":
                self._conn.commit()
            return cur.rowcount

        return self._run(go)

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        if not rows:
            return

        def go():
            if self.dialect == "sqlite":
                self._conn.executemany(sql, rows)
                self._conn.commit()
            else:
                with self._conn.cursor() as cur:
                    cur.executemany(self._sql(sql), rows)

        self._run(go)

    def fetchall(self, sql: str, params: Iterable = ()) -> list[dict]:
        return self._run(lambda: list(self._conn.execute(self._sql(sql), tuple(params)).fetchall()))

    def fetchone(self, sql: str, params: Iterable = ()) -> dict | None:
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None

    def script(self, statements: list[str]) -> None:
        for stmt in statements:
            stmt = stmt.strip()
            if not stmt:
                continue
            if self.dialect == "postgres":
                stmt = stmt.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
            self.execute(stmt)

    def columns(self, table: str) -> set[str]:
        def go():
            cur = self._conn.execute(f"SELECT * FROM {table} WHERE 1=0")
            return {d[0] for d in cur.description}

        return self._run(go)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
