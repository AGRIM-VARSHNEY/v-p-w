"""The ledger: where each subject's data was written, plus jobs, receipts and tenants.

Rows hold a pseudonymous subject reference and the record's id in its store,
never the data itself. Runs on SQLite or Postgres (see db.py).
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass

from .db import Database
from .util import now

_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT NOT NULL,
        subject_ref TEXT NOT NULL,
        store TEXT NOT NULL,
        record_id TEXT NOT NULL,
        kind TEXT,
        created_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION,
        deleted_at DOUBLE PRECISION,
        deletion_job TEXT,
        UNIQUE (tenant_id, store, record_id)
    )""",
    "CREATE INDEX IF NOT EXISTS records_subject ON records (tenant_id, subject_ref)",
    "CREATE INDEX IF NOT EXISTS records_expiry ON records (tenant_id, expires_at)",
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        subject_ref TEXT,
        status TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        completed_at DOUBLE PRECISION,
        requested_by TEXT,
        reason TEXT,
        result TEXT NOT NULL,
        next_run_at DOUBLE PRECISION,
        claimed_at DOUBLE PRECISION,
        subject_enc TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS jobs_tenant ON jobs (tenant_id, created_at)",
    "CREATE INDEX IF NOT EXISTS jobs_due ON jobs (status, next_run_at)",
    """
    CREATE TABLE IF NOT EXISTS receipts (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        job_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        hash TEXT NOT NULL,
        body TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        UNIQUE (tenant_id, seq)
    )""",
    "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    # Hosted mode: tenants, their API keys (hashed), stores and secrets (encrypted).
    """
    CREATE TABLE IF NOT EXISTS tenants (
        id TEXT PRIMARY KEY,
        name TEXT,
        config TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0
    )""",
    """
    CREATE TABLE IF NOT EXISTS api_keys (
        key_hash TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        label TEXT,
        prefix TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        revoked_at DOUBLE PRECISION
    )""",
    """
    CREATE TABLE IF NOT EXISTS secrets (
        tenant_id TEXT NOT NULL,
        name TEXT NOT NULL,
        value_enc TEXT NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (tenant_id, name)
    )""",
]

PENDING_STATUSES = ("queued", "verifying", "retrying")


@dataclass(frozen=True)
class Record:
    store: str
    record_id: str
    kind: str | None
    created_at: float
    expires_at: float | None


def _records(rows: list[dict]) -> dict[str, list[Record]]:
    out: dict[str, list[Record]] = defaultdict(list)
    for r in rows:
        out[r["store"]].append(Record(r["store"], r["record_id"], r["kind"], r["created_at"], r["expires_at"]))
    return dict(out)


class Ledger:
    def __init__(self, target: str = ":memory:"):
        self.db = Database(target)
        self.db.script(_SCHEMA)
        # Databases created by v0.1 lack the queue columns.
        existing = self.db.columns("jobs")
        for col, typ in (("next_run_at", "DOUBLE PRECISION"), ("claimed_at", "DOUBLE PRECISION"),
                         ("subject_enc", "TEXT")):
            if col not in existing:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")

    def close(self) -> None:
        self.db.close()

    # records --------------------------------------------------------------

    def track(self, tenant_id: str, subject_ref: str, store: str, record_ids: list[str],
              kind: str | None = None, expires_at: float | None = None) -> int:
        ts = now()
        # A record id written again (re-embedded, re-uploaded) is active again
        # and belongs to whoever wrote it last.
        self.db.executemany(
            """
            INSERT INTO records (tenant_id, subject_ref, store, record_id, kind, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (tenant_id, store, record_id) DO UPDATE SET
                subject_ref = excluded.subject_ref, kind = excluded.kind, created_at = excluded.created_at,
                expires_at = excluded.expires_at, deleted_at = NULL, deletion_job = NULL
            """,
            [(tenant_id, subject_ref, store, rid, kind, ts, expires_at) for rid in record_ids],
        )
        return len(record_ids)

    def active_records(self, tenant_id: str, subject_ref: str) -> dict[str, list[Record]]:
        return _records(self.db.fetchall(
            "SELECT store, record_id, kind, created_at, expires_at FROM records"
            " WHERE tenant_id = ? AND subject_ref = ? AND deleted_at IS NULL ORDER BY id",
            (tenant_id, subject_ref),
        ))

    def expired_records(self, tenant_id: str, at: float) -> dict[str, list[Record]]:
        return _records(self.db.fetchall(
            "SELECT store, record_id, kind, created_at, expires_at FROM records"
            " WHERE tenant_id = ? AND deleted_at IS NULL AND expires_at IS NOT NULL AND expires_at <= ? ORDER BY id",
            (tenant_id, at),
        ))

    def mark_deleted(self, tenant_id: str, store: str, record_ids: list[str], job_id: str) -> None:
        ts = now()
        self.db.executemany(
            "UPDATE records SET deleted_at = ?, deletion_job = ? WHERE tenant_id = ? AND store = ? AND record_id = ?"
            " AND deleted_at IS NULL",
            [(ts, job_id, tenant_id, store, rid) for rid in record_ids],
        )

    def store_stats(self, tenant_id: str) -> dict[str, dict]:
        rows = self.db.fetchall(
            """
            SELECT store,
                   SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END) AS active,
                   SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS deleted,
                   SUM(CASE WHEN deleted_at IS NULL AND expires_at IS NOT NULL AND expires_at <= ? THEN 1 ELSE 0 END)
                       AS overdue,
                   MIN(CASE WHEN deleted_at IS NULL THEN created_at END) AS oldest_active,
                   MAX(created_at) AS last_tracked
            FROM records WHERE tenant_id = ? GROUP BY store
            """,
            (now(), tenant_id),
        )
        return {r["store"]: r for r in rows}

    # jobs -----------------------------------------------------------------

    def save_job(self, job: dict, *, next_run_at: float | None = None, subject_enc: str | None = None) -> None:
        """Insert or update a job. `subject_enc` is only written on insert; see clear_subject."""
        self.db.execute(
            """
            INSERT INTO jobs (id, tenant_id, kind, subject_ref, status, created_at, completed_at, requested_by,
                              reason, result, next_run_at, claimed_at, subject_enc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            ON CONFLICT (id) DO UPDATE SET
                status = excluded.status, completed_at = excluded.completed_at, result = excluded.result,
                next_run_at = excluded.next_run_at, claimed_at = NULL
            """,
            (job["id"], job["tenant_id"], job["kind"], job.get("subject_ref"), job["status"], job["created_at"],
             job.get("completed_at"), job.get("requested_by"), job.get("reason"), json.dumps(job), next_run_at,
             subject_enc),
        )

    def get_job(self, tenant_id: str, job_id: str) -> dict | None:
        row = self.db.fetchone("SELECT result FROM jobs WHERE tenant_id = ? AND id = ?", (tenant_id, job_id))
        return json.loads(row["result"]) if row else None

    def list_jobs(self, tenant_id: str, limit: int = 50, kind: str | None = None) -> list[dict]:
        sql = "SELECT result FROM jobs WHERE tenant_id = ?"
        args: list = [tenant_id]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        rows = self.db.fetchall(sql + " ORDER BY created_at DESC LIMIT ?", (*args, limit))
        return [json.loads(r["result"]) for r in rows]

    def due_jobs(self, at: float, limit: int = 20) -> list[dict]:
        return self.db.fetchall(
            "SELECT id, tenant_id, status FROM jobs WHERE status IN (?, ?, ?) AND next_run_at <= ?"
            " ORDER BY next_run_at LIMIT ?",
            (*PENDING_STATUSES, at, limit),
        )

    def claim(self, job_id: str, expected_status: str) -> bool:
        """Atomically take a job, so two workers never run the same one."""
        return self.db.execute(
            "UPDATE jobs SET status = 'running', claimed_at = ? WHERE id = ? AND status = ?",
            (now(), job_id, expected_status),
        ) == 1

    def release(self, job_id: str, status: str, next_run_at: float) -> None:
        self.db.execute(
            "UPDATE jobs SET status = ?, claimed_at = NULL, next_run_at = ? WHERE id = ?",
            (status, next_run_at, job_id),
        )

    def requeue_stale(self, older_than: float, due_at: float | None = None) -> int:
        """Jobs left 'running' by a crashed worker go back in the queue, due immediately."""
        return self.db.execute(
            "UPDATE jobs SET status = 'retrying', claimed_at = NULL, next_run_at = ?"
            " WHERE status = 'running' AND claimed_at < ?",
            (due_at if due_at is not None else now(), older_than),
        )

    def subject_enc(self, job_id: str) -> str | None:
        row = self.db.fetchone("SELECT subject_enc FROM jobs WHERE id = ?", (job_id,))
        return row["subject_enc"] if row else None

    def clear_subject(self, job_id: str) -> None:
        self.db.execute("UPDATE jobs SET subject_enc = NULL WHERE id = ?", (job_id,))

    # receipts -------------------------------------------------------------

    def last_receipt(self, tenant_id: str) -> tuple[int, str] | None:
        row = self.db.fetchone(
            "SELECT seq, hash FROM receipts WHERE tenant_id = ? ORDER BY seq DESC LIMIT 1", (tenant_id,)
        )
        return (row["seq"], row["hash"]) if row else None

    def save_receipt(self, tenant_id: str, job_id: str, seq: int, receipt_hash: str, receipt: dict) -> None:
        self.db.execute(
            "INSERT INTO receipts (id, tenant_id, job_id, seq, hash, body, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (receipt["receipt_id"], tenant_id, job_id, seq, receipt_hash, json.dumps(receipt), now()),
        )

    def receipt_for_job(self, tenant_id: str, job_id: str) -> dict | None:
        row = self.db.fetchone("SELECT body FROM receipts WHERE tenant_id = ? AND job_id = ?", (tenant_id, job_id))
        return json.loads(row["body"]) if row else None

    def receipts(self, tenant_id: str) -> list[dict]:
        rows = self.db.fetchall("SELECT body FROM receipts WHERE tenant_id = ? ORDER BY seq", (tenant_id,))
        return [json.loads(r["body"]) for r in rows]

    # hosted tenants --------------------------------------------------------

    def insert_tenant(self, tenant_id: str, name: str | None, config: dict) -> bool:
        return self.db.execute(
            "INSERT INTO tenants (id, name, config, created_at, disabled) VALUES (?, ?, ?, ?, 0)"
            " ON CONFLICT (id) DO NOTHING",
            (tenant_id, name, json.dumps(config), now()),
        ) == 1

    def get_tenant_row(self, tenant_id: str) -> dict | None:
        return self.db.fetchone("SELECT * FROM tenants WHERE id = ?", (tenant_id,))

    def list_tenant_rows(self) -> list[dict]:
        return self.db.fetchall("SELECT * FROM tenants ORDER BY created_at")

    def update_tenant(self, tenant_id: str, *, name: str | None = None, config: dict | None = None,
                      disabled: bool | None = None) -> None:
        if name is not None:
            self.db.execute("UPDATE tenants SET name = ? WHERE id = ?", (name, tenant_id))
        if config is not None:
            self.db.execute("UPDATE tenants SET config = ? WHERE id = ?", (json.dumps(config), tenant_id))
        if disabled is not None:
            self.db.execute("UPDATE tenants SET disabled = ? WHERE id = ?", (1 if disabled else 0, tenant_id))

    def insert_api_key(self, key_hash: str, tenant_id: str, prefix: str, label: str | None) -> None:
        self.db.execute(
            "INSERT INTO api_keys (key_hash, tenant_id, label, prefix, created_at) VALUES (?, ?, ?, ?, ?)",
            (key_hash, tenant_id, label, prefix, now()),
        )

    def tenant_for_key_hash(self, key_hash: str) -> str | None:
        row = self.db.fetchone(
            "SELECT k.tenant_id FROM api_keys k JOIN tenants t ON t.id = k.tenant_id"
            " WHERE k.key_hash = ? AND k.revoked_at IS NULL AND t.disabled = 0",
            (key_hash,),
        )
        return row["tenant_id"] if row else None

    def list_api_keys(self, tenant_id: str) -> list[dict]:
        return self.db.fetchall(
            "SELECT prefix, label, created_at, revoked_at FROM api_keys WHERE tenant_id = ? ORDER BY created_at",
            (tenant_id,),
        )

    def revoke_api_key(self, tenant_id: str, prefix: str) -> int:
        return self.db.execute(
            "UPDATE api_keys SET revoked_at = ? WHERE tenant_id = ? AND prefix = ? AND revoked_at IS NULL",
            (now(), tenant_id, prefix),
        )

    def put_secret(self, tenant_id: str, name: str, value_enc: str) -> None:
        self.db.execute(
            "INSERT INTO secrets (tenant_id, name, value_enc, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (tenant_id, name) DO UPDATE SET value_enc = excluded.value_enc, updated_at = excluded.updated_at",
            (tenant_id, name, value_enc, now()),
        )

    def get_secret(self, tenant_id: str, name: str) -> str | None:
        row = self.db.fetchone("SELECT value_enc FROM secrets WHERE tenant_id = ? AND name = ?", (tenant_id, name))
        return row["value_enc"] if row else None

    def list_secrets(self, tenant_id: str) -> list[dict]:
        return self.db.fetchall("SELECT name, updated_at FROM secrets WHERE tenant_id = ? ORDER BY name", (tenant_id,))

    def delete_secret(self, tenant_id: str, name: str) -> int:
        return self.db.execute("DELETE FROM secrets WHERE tenant_id = ? AND name = ?", (tenant_id, name))

    def secrets_version(self, tenant_id: str) -> float:
        row = self.db.fetchone(
            "SELECT MAX(updated_at) AS v, COUNT(*) AS n FROM secrets WHERE tenant_id = ?", (tenant_id,)
        )
        return float(row["v"] or 0) + float(row["n"] or 0) / 1e6 if row else 0.0

    # key/value --------------------------------------------------------------

    def kv_get(self, key: str) -> str | None:
        row = self.db.fetchone("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
