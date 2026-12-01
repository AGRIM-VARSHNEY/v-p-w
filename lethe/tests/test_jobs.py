"""The job queue: async deletions, background verification, retries, alerts, worker."""

from __future__ import annotations

import email
import json
import socket
import time

import httpx
import pytest

from lethe.config import NotifyConfig, Settings, SMTPSettings
from lethe.connectors import memory_store, verify_webhook_signature
from lethe.notify import Notifier
from lethe.worker import Worker

from .conftest import store
from .fakes import FakePinecone


def seed(engine, tenant, name, subject, ids):
    for rid in ids:
        memory_store(name)[rid] = {"subject_id": subject}
    engine.track(tenant, subject, name, ids)


def test_queued_deletion_runs_later_and_keeps_subject_encrypted(make_engine, clock):
    engine, tenant = make_engine(store("vectors"))
    seed(engine, tenant, "vectors", "priya@example.com", ["p1"])
    job = engine.delete_subject(tenant, "priya@example.com", wait=False)
    assert job["status"] == "queued" and "p1" in memory_store("vectors")

    raw = engine.ledger.db.fetchone("SELECT subject_enc, result FROM jobs WHERE id = ?", (job["id"],))
    assert "priya@example.com" not in raw["subject_enc"] and "priya@example.com" not in raw["result"]
    assert engine.box.decrypt(raw["subject_enc"]) == "priya@example.com"

    [done] = engine.run_due_jobs()
    assert done["status"] == "completed" and memory_store("vectors") == {}
    assert engine.ledger.subject_enc(job["id"]) is None


def test_slow_store_is_verified_in_the_background(make_engine, cloud, clock, monkeypatch):
    monkeypatch.setenv("PC_KEY", "pc-key")
    pc = FakePinecone(lag=3)  # deleted vectors stay visible for 3 more fetches
    cloud.add("pc.test", pc)
    engine, tenant = make_engine(
        store("pc", "pinecone", url="https://pc.test", api_key_env="PC_KEY", verify_window_seconds=600),
        verify_poll_seconds=20,
    )
    pc.vectors.update({"a": {}, "b": {}})
    engine.track(tenant, "priya", "pc", ["a", "b"])

    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "verifying" and job["receipt_id"] is None
    assert job["stores"][0]["still_present"] == 2
    assert "_state" not in job  # pending record ids never leave the server

    statuses = []
    for _ in range(5):
        clock.advance(20)
        for j in engine.run_due_jobs():
            statuses.append(j["status"])
            job = j
    assert statuses[-1] == "completed" and "verifying" in statuses
    s = job["stores"][0]
    assert s["verified_gone"] == 2 and s["still_present"] == 0
    assert job["attempts"] == 1  # one deletion pass; the rest were re-checks
    assert engine.ledger.receipt_for_job(tenant.id, job["id"])["status"] == "completed"


def test_verify_window_expiry_leads_to_a_retry(make_engine, cloud, clock, monkeypatch):
    monkeypatch.setenv("PC_KEY", "pc-key")
    pc = FakePinecone(lag=1000)  # never catches up
    cloud.add("pc.test", pc)
    engine, tenant = make_engine(
        store("pc", "pinecone", url="https://pc.test", api_key_env="PC_KEY", verify_window_seconds=60),
        verify_poll_seconds=30, max_attempts=2, retry_backoff_seconds=[50],
    )
    pc.vectors["a"] = {}
    engine.track(tenant, "priya", "pc", ["a"])
    assert engine.delete_subject(tenant, "priya")["status"] == "verifying"
    clock.advance(30)
    assert engine.run_due_jobs()[0]["status"] == "verifying"
    clock.advance(30)  # window over
    job = engine.run_due_jobs()[0]
    assert job["status"] == "retrying" and "still present after waiting" in job["stores"][0]["errors"][0]
    clock.advance(50)
    job = engine.run_due_jobs()[0]
    assert job["attempts"] == 2


def test_a_job_is_never_run_twice(make_engine):
    engine, tenant = make_engine(store("vectors"))
    seed(engine, tenant, "vectors", "priya", ["p1"])
    job = engine.delete_subject(tenant, "priya", wait=False)
    assert engine.ledger.claim(job["id"], "queued") is True
    assert engine.ledger.claim(job["id"], "queued") is False
    assert engine.run_job(job["id"], tenant.id, "queued") is None


def test_crashed_worker_jobs_are_requeued(make_engine, clock):
    engine, tenant = make_engine(store("vectors"))
    seed(engine, tenant, "vectors", "priya", ["p1"])
    job = engine.delete_subject(tenant, "priya", wait=False)
    engine.ledger.claim(job["id"], "queued")  # a worker took it, then died
    engine.ledger.db.execute("UPDATE jobs SET claimed_at = 0 WHERE id = ?", (job["id"],))
    worker = Worker(engine, lambda: [])
    out = worker.run_once(at=time.time())
    assert out["requeued"] == 1
    assert [j["status"] for j in out["jobs"]] == ["completed"]


def test_scheduled_retention_runs_once_per_interval(make_engine, clock):
    engine, tenant = make_engine(store("traces", retention_days=1), retention_interval_hours=24)
    assert len(engine.run_scheduled_retention([tenant.id], at=clock())) == 1
    assert engine.run_scheduled_retention([tenant.id], at=clock.advance(3600)) == []
    assert len(engine.run_scheduled_retention([tenant.id], at=clock.advance(24 * 3600))) == 1


# --- alerts ---------------------------------------------------------------


class WebhookSink:
    def __init__(self, secret: str):
        self.secret = secret
        self.received: list[dict] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert verify_webhook_signature(self.secret, req.headers["x-lethe-timestamp"], req.content,
                                        req.headers["x-lethe-signature"])
        self.received.append({"event": req.headers["x-lethe-event"], "body": json.loads(req.content)})
        return httpx.Response(204)


@pytest.fixture
def smtp_server():
    aiosmtpd = pytest.importorskip("aiosmtpd.controller")
    messages: list[email.message.Message] = []

    class Handler:
        async def handle_DATA(self, server, session, envelope):
            messages.append(email.message_from_bytes(envelope.content))
            return "250 OK"

    with socket.socket() as s:  # pick a free port
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    controller = aiosmtpd.Controller(Handler(), hostname="127.0.0.1", port=port)
    controller.start()
    try:
        yield port, messages
    finally:
        controller.stop()


def test_alerts_by_webhook_and_real_smtp(make_engine, cloud, monkeypatch, smtp_server, clock):
    port, inbox = smtp_server
    monkeypatch.setenv("HOOK_SECRET", "hooksecret")
    sink = WebhookSink("hooksecret")
    cloud.add("hooks.test", sink)
    settings = Settings(smtp=SMTPSettings(host="127.0.0.1", port=port, from_addr="lethe@example.com",
                                          starttls=False))
    notifier = Notifier(settings, transport=cloud.transport)
    notify = NotifyConfig(webhook_url="https://hooks.test/lethe", webhook_signing_key_env="HOOK_SECRET",
                          email_to=["privacy@example.com"])
    engine, tenant = make_engine(store("vectors"), store("backups", "manual", note="backups rotate",
                                                         expires_after_days=35),
                                 notifier=notifier, notify=notify)
    seed(engine, tenant, "vectors", "priya@example.com", ["p1"])
    job = engine.delete_subject(tenant, "priya@example.com")

    assert job["status"] == "completed_with_exceptions"
    assert [n["ok"] for n in job["notifications"]] == [True, True]
    [hook] = sink.received
    assert hook["event"] == "deletion.completed_with_exceptions"
    assert hook["body"]["receipt"]["receipt_id"] == job["receipt_id"]
    [mail] = inbox
    assert "Deletion completed, with exceptions" in mail["Subject"]
    body = mail.get_payload()[0].get_payload()
    assert "backups rotate" in body
    attachment = mail.get_payload()[1]
    assert attachment.get_filename() == f"{job['receipt_id']}.json"
    # Alerts never carry the raw user id.
    assert "priya@example.com" not in json.dumps(hook) and "priya@example.com" not in mail.as_string()


def test_alerts_respect_event_filter_and_survive_failures(make_engine, cloud, monkeypatch):
    cloud.fail_hosts.add("hooks.test")
    notifier = Notifier(Settings(), transport=cloud.transport)
    engine, tenant = make_engine(store("vectors"), notifier=notifier,
                                 notify=NotifyConfig(webhook_url="https://hooks.test/x", events=["partial", "failed"]))
    seed(engine, tenant, "vectors", "a", ["a1"])
    assert "notifications" not in engine.delete_subject(tenant, "a")  # completed isn't in the filter

    engine2, tenant2 = make_engine(store("vectors"), tenant_id="acme2", notifier=notifier,
                                   notify=NotifyConfig(webhook_url="https://hooks.test/x"))
    seed(engine2, tenant2, "vectors", "b", ["b1"])
    job = engine2.delete_subject(tenant2, "b")
    assert job["status"] == "completed"  # a broken webhook never breaks the deletion
    assert job["notifications"] == [{"channel": "webhook", "ok": False, "status_code": 503}]


def test_background_worker_thread(make_engine):
    engine, tenant = make_engine(store("vectors"), worker_poll_seconds=0.05)
    seed(engine, tenant, "vectors", "priya", ["p1"])
    engine.clock = time.time
    job = engine.delete_subject(tenant, "priya", wait=False)
    worker = Worker(engine, lambda: [])
    worker.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            if engine.ledger.get_job(tenant.id, job["id"])["status"] == "completed":
                break
            time.sleep(0.05)
    finally:
        worker.stop()
    assert engine.ledger.get_job(tenant.id, job["id"])["status"] == "completed"
