"""SQLite storage for security events and canary tokens.

Events never contain the matched text, only what was found and what was done,
so the firewall's own database can't become a second copy of sensitive data.

TODO(prod): move to Postgres for the hosted multi-tenant version.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import Counter
from dataclasses import dataclass

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    ts REAL NOT NULL,
    tenant_id TEXT NOT NULL,
    end_user TEXT,
    route TEXT NOT NULL,
    direction TEXT NOT NULL,
    decision TEXT NOT NULL,
    findings TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_tenant_ts ON events (tenant_id, ts);
CREATE TABLE IF NOT EXISTS canaries (
    token TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT,
    label TEXT,
    created_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class CanaryRecord:
    token: str
    tenant_id: str
    kind: str  # "system" | "data"
    scope: str | None
    label: str | None
    created_at: float


class Store:
    def __init__(self, path: str = ":memory:"):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # events ---------------------------------------------------------------

    def record_event(
        self,
        *,
        request_id: str,
        tenant_id: str,
        end_user: str | None,
        route: str,
        direction: str,
        decision: str,
        findings: list[dict],
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (request_id, ts, tenant_id, end_user, route, direction, decision, findings)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (request_id, time.time(), tenant_id, end_user, route, direction, decision, json.dumps(findings)),
            )
            self._conn.commit()

    def recent_events(self, tenant_id: str | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM events"
        args: list = []
        if tenant_id:
            sql += " WHERE tenant_id = ?"
            args.append(tenant_id)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [{**dict(r), "findings": json.loads(r["findings"])} for r in rows]

    def stats(self, tenant_id: str | None = None, since: float | None = None) -> dict:
        sql = "SELECT decision, direction, findings FROM events WHERE 1=1"
        args: list = []
        if tenant_id:
            sql += " AND tenant_id = ?"
            args.append(tenant_id)
        if since:
            sql += " AND ts >= ?"
            args.append(since)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        decisions: Counter[str] = Counter()
        categories: Counter[str] = Counter()
        for r in rows:
            decisions[f"{r['direction']}:{r['decision']}"] += 1
            for f in json.loads(r["findings"]):
                categories[f"{f['category']}:{f['action']}"] += 1
        return {"events": len(rows), "decisions": dict(decisions), "findings": dict(categories)}

    # canaries -------------------------------------------------------------

    def add_canary(self, rec: CanaryRecord) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO canaries (token, tenant_id, kind, scope, label, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (rec.token, rec.tenant_id, rec.kind, rec.scope, rec.label, rec.created_at),
            )
            self._conn.commit()

    def all_canaries(self) -> list[CanaryRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM canaries").fetchall()
        return [CanaryRecord(**dict(r)) for r in rows]
