"""SQL tables: SQLite, or Postgres (including pgvector tables, e.g. on Supabase).

Options:
  table           table name (schema.table allowed)
  id_column       primary key column (default "id")
  subject_column  column holding the subject id, enables discovery (optional)
  path            SQLite file (type: sqlite)
  dsn_env         env var holding the Postgres connection string (type: postgres)
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..netguard import BlockedAddress
from .base import Capability, Connector, ConnectorError, Outcome, Presence, chunks

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
_BATCH = 500


def _ident(value: str, what: str) -> str:
    if not value or not _IDENT.match(value):
        raise ConnectorError(f"invalid {what}: {value!r}")
    return value


class SQLConnector(Connector):
    type = "sqlite"
    placeholder = "?"

    @property
    def capabilities(self):
        caps = {Capability.DELETE, Capability.VERIFY}
        if self.opt("subject_column"):
            caps |= {Capability.DISCOVER, Capability.DELETE_SUBJECT}
        return frozenset(caps)

    def connect(self) -> Any:
        return sqlite3.connect(self.opt("path", required=True))

    def check_config(self) -> None:
        self.table, self.id_col  # noqa: B018 - validates identifiers
        if self.opt("subject_column"):
            self.subject_col  # noqa: B018
        if self.type == "sqlite":
            self.opt("path", required=True)
        else:
            self.secret("dsn_env")

    @property
    def table(self) -> str:
        return _ident(self.opt("table", required=True), "table name")

    @property
    def id_col(self) -> str:
        return _ident(self.opt("id_column", "id"), "id column")

    @property
    def subject_col(self) -> str:
        return _ident(self.opt("subject_column", required=True), "subject column")

    def _run(self, sql: str, params: list) -> list[tuple]:
        try:
            conn = self.connect()
        except Exception as exc:  # driver-specific errors
            raise ConnectorError(f"{self.type} store '{self.name}': cannot connect: {exc}") from exc
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            rows = cur.fetchall() if cur.description else []
            conn.commit()
            return rows
        except Exception as exc:
            raise ConnectorError(f"{self.type} store '{self.name}': {exc}") from exc
        finally:
            conn.close()

    def _in(self, n: int) -> str:
        return ", ".join([self.placeholder] * n)

    def delete(self, record_ids):
        out: dict[str, Outcome] = {}
        for batch in chunks(list(record_ids), _BATCH):
            existing = {
                str(r[0])
                for r in self._run(
                    f"SELECT {self.id_col} FROM {self.table} WHERE CAST({self.id_col} AS TEXT) IN ({self._in(len(batch))})",
                    batch,
                )
            }
            if existing:
                self._run(
                    f"DELETE FROM {self.table} WHERE CAST({self.id_col} AS TEXT) IN ({self._in(len(existing))})",
                    sorted(existing),
                )
            for rid in batch:
                out[rid] = Outcome.DELETED if rid in existing else Outcome.NOT_FOUND
        return out

    def verify(self, record_ids):
        present: set[str] = set()
        for batch in chunks(list(record_ids), _BATCH):
            present |= {
                str(r[0])
                for r in self._run(
                    f"SELECT {self.id_col} FROM {self.table} WHERE CAST({self.id_col} AS TEXT) IN ({self._in(len(batch))})",
                    batch,
                )
            }
        return {rid: Presence.PRESENT if rid in present else Presence.GONE for rid in record_ids}

    def discover(self, subject_id):
        rows = self._run(
            f"SELECT {self.id_col} FROM {self.table} WHERE {self.subject_col} = {self.placeholder}", [subject_id]
        )
        return [str(r[0]) for r in rows]

    def delete_subject(self, subject_id):
        n = len(self.discover(subject_id))
        self._run(f"DELETE FROM {self.table} WHERE {self.subject_col} = {self.placeholder}", [subject_id])
        return n


class PostgresConnector(SQLConnector):
    """Requires `pip install psycopg[binary]`. Not yet tested against a live database."""

    type = "postgres"
    placeholder = "%s"

    def connect(self):
        try:
            import psycopg  # type: ignore
            from psycopg.conninfo import conninfo_to_dict
        except ImportError as exc:
            raise ConnectorError("postgres stores need the psycopg package: pip install 'psycopg[binary]'") from exc
        dsn = self.secret("dsn_env")
        if self.guard.enabled:
            params = conninfo_to_dict(dsn)
            hosts = [h for h in str(params.get("host") or "").split(",") if h]
            if not hosts or any(h.startswith("/") for h in hosts):
                raise ConnectorError(f"store '{self.name}': hosted tenants must connect to Postgres by hostname")
            for h in hosts:
                try:
                    self.guard.host(h, int(params.get("port") or 5432))
                except BlockedAddress as exc:
                    raise ConnectorError(f"store '{self.name}': {exc}") from exc
        return psycopg.connect(dsn, connect_timeout=15)
