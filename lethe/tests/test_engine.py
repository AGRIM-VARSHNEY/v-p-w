from __future__ import annotations

import json
import sqlite3

import pytest

from lethe.connectors import memory_store
from lethe.engine import UnknownStore
from lethe.receipts import verify_chain, verify_receipt
from lethe.util import DAY, now, subject_ref

from .conftest import store
from .fakes import FakePinecone, FakeWebhookBackend


def seed(engine, tenant, store_name, subject, ids, tagged=True, track=True):
    data = memory_store(store_name)
    for rid in ids:
        data[rid] = {"subject_id": subject} if tagged else {}
    if track:
        engine.track(tenant, subject, store_name, ids)


def test_full_deletion_finds_untracked_copies_and_spares_others(make_engine):
    engine, tenant = make_engine(store("vectors"), store("memory"))
    seed(engine, tenant, "vectors", "priya", ["p1", "p2"])
    seed(engine, tenant, "vectors", "priya", ["p-orphan"], track=False)  # app forgot to track this one
    seed(engine, tenant, "memory", "priya", ["m1"])
    seed(engine, tenant, "vectors", "rahul", ["r1"])

    job = engine.delete_subject(tenant, "priya", reason="user request")

    assert job["status"] == "completed"
    vec = next(s for s in job["stores"] if s["store"] == "vectors")
    assert (vec["tracked"], vec["untracked_found"], vec["deleted"], vec["verified_gone"]) == (2, 1, 3, 3)
    assert set(memory_store("vectors")) == {"r1"}
    assert memory_store("memory") == {}
    assert engine.subject_map(tenant, "priya")["total_tracked_records"] == 0
    assert engine.subject_map(tenant, "rahul")["total_tracked_records"] == 1


def test_receipt_is_signed_and_contains_no_ids_or_raw_subject(make_engine, signer):
    engine, tenant = make_engine(store("vectors"))
    seed(engine, tenant, "vectors", "priya@example.com", ["doc-secret-123"])
    job = engine.delete_subject(tenant, "priya@example.com")
    receipt = engine.ledger.receipt_for_job(tenant.id, job["id"])
    assert verify_receipt(receipt, signer.public_key)[0]
    text = json.dumps(receipt)
    assert "doc-secret-123" not in text and "priya@example.com" not in text
    assert receipt["subject_ref"] == subject_ref(tenant.id, "priya@example.com")


def test_dry_run_changes_nothing(make_engine):
    engine, tenant = make_engine(store("vectors"))
    seed(engine, tenant, "vectors", "priya", ["p1", "p2"])
    job = engine.delete_subject(tenant, "priya", dry_run=True)
    assert job["status"] == "dry_run" and job["receipt_id"] is None
    assert job["stores"][0]["would_delete"] == 2
    assert set(memory_store("vectors")) == {"p1", "p2"}


def test_manual_stores_appear_as_exceptions(make_engine):
    engine, tenant = make_engine(
        store("vectors"),
        store("backups", "manual", note="backups rotate", expires_after_days=35),
        store("finetune", "manual", note="model trained on it", applies_to="tracked"),
    )
    seed(engine, tenant, "vectors", "priya", ["p1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed_with_exceptions"
    assert [e["store"] for e in job["exceptions"]] == ["backups"]  # finetune only if tracked
    assert job["exceptions"][0]["expires_by"] is not None

    engine.track(tenant, "rahul", "finetune", ["example-9"])
    seed(engine, tenant, "vectors", "rahul", ["r1"])
    job = engine.delete_subject(tenant, "rahul")
    assert {e["store"] for e in job["exceptions"]} == {"backups", "finetune"}


def test_outage_is_retried_until_it_completes(make_engine, cloud, monkeypatch, clock):
    monkeypatch.setenv("PC_KEY", "pc-key")
    fake = FakePinecone()
    cloud.add("pc.test", fake)
    engine, tenant = make_engine(store("vectors"), store("pc", "pinecone", url="https://pc.test", api_key_env="PC_KEY"))
    seed(engine, tenant, "vectors", "priya", ["p1"])
    fake.vectors["v1"] = {}
    engine.track(tenant, "priya", "pc", ["v1"])

    cloud.fail_hosts.add("pc.test")
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "retrying" and job["receipt_id"] is None  # not final: no receipt yet
    pc = next(s for s in job["stores"] if s["store"] == "pc")
    assert pc["status"] == "failed" and "503" in pc["errors"][0]
    assert "v1" in fake.vectors
    assert engine.subject_map(tenant, "priya")["total_tracked_records"] == 1  # still owed

    cloud.fail_hosts.clear()
    assert engine.run_due_jobs() == []  # backoff not over yet
    clock.advance(31)
    [job] = engine.run_due_jobs()
    assert job["status"] == "completed" and job["attempts"] == 2
    assert fake.vectors == {}
    vectors = next(s for s in job["stores"] if s["store"] == "vectors")
    assert vectors["deleted"] == 1 and vectors.get("attempts") == 1  # done on pass 1, not re-run


def test_eventual_consistency_is_retried(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("PC_KEY", "pc-key")
    fake = FakePinecone(lag=2)
    cloud.add("pc.test", fake)
    engine, tenant = make_engine(
        store("pc", "pinecone", url="https://pc.test", api_key_env="PC_KEY", verify_attempts=4, verify_delay_seconds=1.5)
    )
    fake.vectors["v1"] = {}
    engine.track(tenant, "priya", "pc", ["v1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed"
    assert engine.sleeps == [1.5, 1.5]

    # With a single attempt and no retries, the lag shows up as "still present".
    engine2, tenant2 = make_engine(store("pc", "pinecone", url="https://pc.test", api_key_env="PC_KEY"),
                                   tenant_id="acme2", max_attempts=1)
    fake.vectors["v2"] = {}
    engine2.track(tenant2, "priya", "pc", ["v2"])
    job = engine2.delete_subject(tenant2, "priya")
    assert job["status"] == "partial"
    assert job["summary"]["records_still_present"] == 1


def test_unverifiable_store_is_flagged(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("WH_SECRET", "whsec")
    backend = FakeWebhookBackend()
    cloud.add("app.test", backend)
    engine, tenant = make_engine(
        store("crm", "webhook", url="https://app.test/lethe", signing_key_env="WH_SECRET", capabilities=["delete"])
    )
    backend.rows["c1"] = "priya"
    engine.track(tenant, "priya", "crm", ["c1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed_with_exceptions"
    assert job["stores"][0]["status"] == "unverified"
    assert job["stores"][0]["proof_level"] == "unverified"
    assert "can't be re-checked" in job["exceptions"][0]["reason"]


def test_store_that_claims_deletion_but_keeps_data_is_caught(make_engine, cloud, monkeypatch, clock, signer):
    monkeypatch.setenv("WH_SECRET", "whsec")
    backend = FakeWebhookBackend()
    backend.lie = True  # answers "deleted" but keeps the rows
    cloud.add("app.test", backend)
    engine, tenant = make_engine(
        store("crm", "webhook", url="https://app.test/lethe", signing_key_env="WH_SECRET",
              capabilities=["delete", "verify", "discover"]),
        max_attempts=3, retry_backoff_seconds=[10, 100],
    )
    backend.rows.update({"c1": "priya", "c2": "priya"})
    engine.track(tenant, "priya", "crm", ["c1"])
    job = engine.delete_subject(tenant, "priya")
    s = job["stores"][0]
    assert job["status"] == "retrying"
    assert s["deleted"] == 2 and s["still_present"] == 2 and s["verified_gone"] == 0

    # Retries follow the backoff schedule, then the job ends honestly as partial.
    assert job["next_run_at"] == clock() + 10
    clock.advance(10)
    [job] = engine.run_due_jobs()
    assert job["status"] == "retrying" and job["next_run_at"] == clock() + 100
    clock.advance(100)
    [job] = engine.run_due_jobs()
    assert job["status"] == "partial" and job["attempts"] == 3
    receipt = engine.ledger.receipt_for_job(tenant.id, job["id"])
    assert receipt["status"] == "partial" and receipt["summary"]["records_still_present"] == 2
    assert engine.subject_map(tenant, "priya")["total_tracked_records"] == 1  # not marked as deleted
    assert engine.ledger.subject_enc(job["id"]) is None  # subject id erased once final


def test_tracking_into_unknown_store_rejected(make_engine):
    engine, tenant = make_engine(store("vectors"))
    with pytest.raises(UnknownStore):
        engine.track(tenant, "priya", "vectorz", ["p1"])


def test_records_in_removed_store_are_reported(make_engine):
    engine, tenant = make_engine(store("vectors"), store("old"), max_attempts=1)
    seed(engine, tenant, "old", "priya", ["o1"])
    tenant.stores = [s for s in tenant.stores if s.name != "old"]
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "failed"
    assert any(s["store"] == "old" and "not configured" in s["errors"][0] for s in job["stores"])


def test_retracking_after_deletion_reactivates(make_engine):
    engine, tenant = make_engine(store("vectors"))
    seed(engine, tenant, "vectors", "priya", ["p1"])
    engine.delete_subject(tenant, "priya")
    seed(engine, tenant, "vectors", "priya", ["p1"])  # user came back, same id reused
    assert engine.subject_map(tenant, "priya")["total_tracked_records"] == 1


def test_receipt_chain_across_jobs(make_engine, signer):
    engine, tenant = make_engine(store("vectors"))
    for user in ("a", "b", "c"):
        seed(engine, tenant, "vectors", user, [f"{user}1"])
        engine.delete_subject(tenant, user)
    receipts = engine.ledger.receipts(tenant.id)
    assert [r["sequence"] for r in receipts] == [1, 2, 3]
    assert verify_chain(receipts, signer.public_key)[0]
    assert not verify_chain([receipts[0], receipts[2]], signer.public_key)[0]


def test_retention_deletes_only_expired(make_engine):
    engine, tenant = make_engine(store("traces", retention_days=30), store("vectors"))
    seed(engine, tenant, "traces", "priya", ["t1", "t2"])
    seed(engine, tenant, "vectors", "priya", ["p1"])
    assert engine.run_retention(tenant)["summary"]["records_deleted"] == 0
    job = engine.run_retention(tenant, at=now() + 31 * DAY)
    assert job["summary"]["records_verified_gone"] == 2
    assert set(memory_store("traces")) == set()
    assert set(memory_store("vectors")) == {"p1"}


def test_sql_store(make_engine, tmp_path):
    db = tmp_path / "app.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, user_id TEXT, body TEXT)")
        c.executemany("INSERT INTO messages VALUES (?, ?, ?)", [(1, "priya", "x"), (2, "priya", "y"), (3, "rahul", "z")])
    engine, tenant = make_engine(store("msgs", "sqlite", path=str(db), table="messages", subject_column="user_id"))
    engine.track(tenant, "priya", "msgs", ["1"])  # row 2 was never tracked
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed"
    assert job["stores"][0]["untracked_found"] == 1
    with sqlite3.connect(db) as c:
        assert [r[0] for r in c.execute("SELECT id FROM messages")] == [3]


def test_sql_rejects_unsafe_identifiers(make_engine, tmp_path):
    engine, tenant = make_engine(store("msgs", "sqlite", path=str(tmp_path / "x.db"), table="messages; DROP TABLE x"))
    engine.track(tenant, "priya", "msgs", ["1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["stores"][0]["status"] == "failed"
    assert "invalid table name" in job["stores"][0]["errors"][0]


def test_coverage_warnings(make_engine, tmp_path, monkeypatch):
    engine, tenant = make_engine(
        store("vectors"),
        store("msgs", "sqlite", path=str(tmp_path / "x.db"), table="messages"),
        store("pc", "pinecone", url="https://pc.test", api_key_env="MISSING_ENV_VAR_X"),
        store("backups", "manual", note="rotates"),
        store("traces", retention_days=1),
    )
    seed(engine, tenant, "traces", "priya", ["t1"])
    later = now() + 2 * DAY
    monkeypatch.setattr("lethe.ledger.now", lambda: later)
    report = {s["store"]: s for s in engine.coverage(tenant)["stores"]}
    assert report["vectors"]["proof_level"] == "proven"
    assert report["msgs"]["proof_level"] == "verified"
    assert any("never tracked" in w for w in report["msgs"]["warnings"])
    assert any("MISSING_ENV_VAR_X" in w for w in report["pc"]["warnings"])
    assert report["pc"]["proof_level"] is None
    assert report["backups"]["proof_level"] == "manual"
    assert any("past their retention" in w for w in report["traces"]["warnings"])
