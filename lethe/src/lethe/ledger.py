"""The ledger: where each subject's data was written, plus deletion jobs and receipts.

Rows hold a pseudonymous subject reference and the record's id in its store,
never the data itself.

TODO(prod): Postgres for the hosted version.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import defaultdict
from dataclasses import dataclass

from .util import now

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    store TEXT NOT NULL,
    record_id TEXT NOT NULL,
    kind TEXT,
    created_at REAL NOT NULL,
    expires_at REAL,
    deleted_at REAL,
    deletion_job TEXT,
    UNIQUE (tenant_id, store, record_id)
);
CREATE INDEX IF NOT EXISTS records_subject ON records (tenant_id, subject_ref);
CREATE INDEX IF NOT EXISTS records_expiry ON records (tenant_id, expires_at);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject_ref TEXT,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    completed_at REAL,
    requested_by TEXT,
    reason TEXT,
    result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_tenant ON jobs (tenant_id, created_at);

CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    hash TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (tenant_id, seq)
);
"""


@dataclass(frozen=True)
class Record:
    store: str
    record_id: str
    kind: str | None
    created_at: float
    expires_at: float | None


class Ledger:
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

    # records --------------------------------------------------------------

    def track(
        self,
        tenant_id: str,
        subject_ref: str,
        store: str,
        record_ids: list[str],
        kind: str | None = None,
        expires_at: float | None = None,
    ) -> int:
        ts = now()
        rows = [(tenant_id, subject_ref, store, rid, kind, ts, expires_at) for rid in record_ids]
        with self._lock:
            # A record id that is written again (re-embedded, re-uploaded) is
            # active again and belongs to whoever wrote it last.
            self._conn.executemany(
                """
                INSERT INTO records (tenant_id, subject_ref, store, record_id, kind, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant_id, store, record_id) DO UPDATE SET
                    subject_ref = excluded.subject_ref,
                    kind = excluded.kind,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at,
                    deleted_at = NULL,
                    deletion_job = NULL
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def active_records(self, tenant_id: str, subject_ref: str) -> dict[str, list[Record]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT store, record_id, kind, created_at, expires_at FROM records"
                " WHERE tenant_id = ? AND subject_ref = ? AND deleted_at IS NULL ORDER BY id",
                (tenant_id, subject_ref),
            ).fetchall()
        out: dict[str, list[Record]] = defaultdict(list)
        for r in rows:
            out[r["store"]].append(Record(r["store"], r["record_id"], r["kind"], r["created_at"], r["expires_at"]))
        return dict(out)

    def expired_records(self, tenant_id: str, at: float) -> dict[str, list[Record]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT store, record_id, kind, created_at, expires_at FROM records"
                " WHERE tenant_id = ? AND deleted_at IS NULL AND expires_at IS NOT NULL AND expires_at <= ?",
                (tenant_id, at),
            ).fetchall()
        out: dict[str, list[Record]] = defaultdict(list)
        for r in rows:
            out[r["store"]].append(Record(r["store"], r["record_id"], r["kind"], r["created_at"], r["expires_at"]))
        return dict(out)

    def mark_deleted(self, tenant_id: str, store: str, record_ids: list[str], job_id: str) -> None:
        if not record_ids:
            return
        ts = now()
        with self._lock:
            self._conn.executemany(
                "UPDATE records SET deleted_at = ?, deletion_job = ? WHERE tenant_id = ? AND store = ? AND record_id = ?",
                [(ts, job_id, tenant_id, store, rid) for rid in record_ids],
            )
            self._conn.commit()

    def store_stats(self, tenant_id: str) -> dict[str, dict]:
        t = now()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT store,
                       SUM(deleted_at IS NULL) AS active,
                       SUM(deleted_at IS NOT NULL) AS deleted,
                       SUM(deleted_at IS NULL AND expires_at IS NOT NULL AND expires_at <= ?) AS overdue,
                       MIN(CASE WHEN deleted_at IS NULL THEN created_at END) AS oldest_active,
                       MAX(created_at) AS last_tracked
                FROM records WHERE tenant_id = ? GROUP BY store
                """,
                (t, tenant_id),
            ).fetchall()
        return {r["store"]: dict(r) for r in rows}

    # jobs -----------------------------------------------------------------

    def save_job(self, job: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO jobs (id, tenant_id, kind, subject_ref, status, created_at, completed_at,
                                             requested_by, reason, result)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["id"],
                    job["tenant_id"],
                    job["kind"],
                    job.get("subject_ref"),
                    job["status"],
                    job["created_at"],
                    job.get("completed_at"),
                    job.get("requested_by"),
                    job.get("reason"),
                    json.dumps(job),
                ),
            )
            self._conn.commit()

    def get_job(self, tenant_id: str, job_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT result FROM jobs WHERE tenant_id = ? AND id = ?", (tenant_id, job_id)
            ).fetchone()
        return json.loads(row["result"]) if row else None

    def list_jobs(self, tenant_id: str, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT result FROM jobs WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?", (tenant_id, limit)
            ).fetchall()
        return [json.loads(r["result"]) for r in rows]

    # receipts -------------------------------------------------------------

    def last_receipt(self, tenant_id: str) -> tuple[int, str] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT seq, hash FROM receipts WHERE tenant_id = ? ORDER BY seq DESC LIMIT 1", (tenant_id,)
            ).fetchone()
        return (row["seq"], row["hash"]) if row else None

    def save_receipt(self, tenant_id: str, job_id: str, seq: int, receipt_hash: str, receipt: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO receipts (id, tenant_id, job_id, seq, hash, body, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (receipt["receipt_id"], tenant_id, job_id, seq, receipt_hash, json.dumps(receipt), now()),
            )
            self._conn.commit()

    def receipt_for_job(self, tenant_id: str, job_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM receipts WHERE tenant_id = ? AND job_id = ?", (tenant_id, job_id)
            ).fetchone()
        return json.loads(row["body"]) if row else None

    def receipts(self, tenant_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT body FROM receipts WHERE tenant_id = ? ORDER BY seq", (tenant_id,)
            ).fetchall()
        return [json.loads(r["body"]) for r in rows]
