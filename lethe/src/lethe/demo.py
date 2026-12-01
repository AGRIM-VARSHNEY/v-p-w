"""End-to-end walkthrough: an AI app's data for two users, one asks to be forgotten."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

from .config import Settings, StoreConfig, TenantConfig
from .connectors import memory_store, reset_memory_stores
from .engine import Lethe
from .ledger import Ledger
from .receipts import Signer, verify_chain, verify_receipt


def _line(char: str = "-") -> None:
    print(char * 78)


DEMO_KEY = "demo-key"


def build_demo_app(workdir: str | None = None):
    """A Lethe server with sample data, for exploring the dashboard. Returns (app, api_key)."""
    from .app import create_app
    from .crypto import SecretBox

    reset_memory_stores()
    tmp = Path(workdir or tempfile.mkdtemp(prefix="lethe-dashboard-demo-"))
    db_path = tmp / "app.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS messages (id TEXT PRIMARY KEY, user_id TEXT, body TEXT)")
    fast = {"verify_attempts": 1, "verify_delay_seconds": 0}
    tenant = TenantConfig(
        id="acme-ai", name="Acme AI (demo)", api_keys=[DEMO_KEY],
        stores=[
            StoreConfig(name="doc-embeddings", type="memory", description="Vector store behind RAG search", **fast),
            StoreConfig(name="user-memory", type="memory", description="Long-term assistant memory", **fast),
            StoreConfig(name="llm-traces", type="memory", description="Prompt and answer traces", retention_days=30, **fast),
            StoreConfig(name="chat-messages", type="sqlite", description="App database", path=str(db_path),
                        table="messages", subject_column="user_id", **fast),
            StoreConfig(name="crm-notes", type="memory", description="Support notes", **fast),
            StoreConfig(name="nightly-backups", type="manual", expires_after_days=35,
                        note="database backups rotate out after 35 days"),
            StoreConfig(name="support-model-v3", type="manual", applies_to="tracked",
                        note="fine-tuned model v3 was trained on these conversations; it can't unlearn them"),
        ],
    )
    settings = Settings(database_path=str(tmp / "lethe.db"), signing_key_path=str(tmp / "signing.pem"),
                        tenants=[tenant])
    settings.jobs.retention_interval_hours = None
    app = create_app(settings, box=SecretBox.generate(), sleep=lambda s: None)
    engine = app.state.engine

    users = {"priya": 3, "rahul": 2, "meera": 4, "arjun": 2, "kabir": 1}
    for user, n in users.items():
        ids = [f"{user}-chunk-{i}" for i in range(n)]
        for rid in ids:
            memory_store("doc-embeddings")[rid] = {"subject_id": user}
        engine.track(tenant, user, "doc-embeddings", ids, kind="embedding")
        mids = [f"{user}-mem-{i}" for i in range(2)]
        for rid in mids:
            memory_store("user-memory")[rid] = {"subject_id": user}
        engine.track(tenant, user, "user-memory", mids, kind="memory")
        tids = [f"{user}-trace-{i}" for i in range(3)]
        for rid in tids:
            memory_store("llm-traces")[rid] = {"subject_id": user}
        engine.track(tenant, user, "llm-traces", tids, kind="trace")
        with sqlite3.connect(db_path) as db:
            db.executemany("INSERT OR REPLACE INTO messages VALUES (?, ?, ?)",
                           [(f"{user}-msg-{i}", user, "hello") for i in range(2)])
        engine.track(tenant, user, "chat-messages", [f"{user}-msg-{i}" for i in range(2)], kind="message")
        memory_store("crm-notes")[f"{user}-note"] = {"subject_id": user}
        engine.track(tenant, user, "crm-notes", [f"{user}-note"], kind="note")
    engine.track(tenant, "meera", "support-model-v3", ["dataset-2026-11#meera"], kind="training_example")
    memory_store("doc-embeddings")["orphan-chunk-91"] = {"subject_id": "meera"}  # a write nobody tracked

    engine.delete_subject(tenant, "arjun", requested_by="support (ticket #4512)", reason="account closed")
    engine.delete_subject(tenant, "meera", requested_by="meera (in-app request)", reason="right to erasure")
    engine.delete_subject(tenant, "kabir", requested_by="privacy@acme.example", reason="GDPR Art. 17 request")
    return app, DEMO_KEY


def serve_demo(port: int = 8090) -> None:
    import uvicorn

    app, key = build_demo_app()
    print(f"\nLethe dashboard demo: http://127.0.0.1:{port}/dashboard/   API key: {key}\n"
          "Try 'Find a user' with priya or rahul. Ctrl-C to stop.\n")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def run_demo() -> None:
    reset_memory_stores()
    tmp = Path(tempfile.mkdtemp(prefix="lethe-demo-"))
    db_path = tmp / "app.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, user_id TEXT, body TEXT)")

    fast = {"verify_attempts": 1, "verify_delay_seconds": 0}
    tenant = TenantConfig(
        id="acme-ai",
        api_keys=["demo"],
        stores=[
            StoreConfig(name="doc-embeddings", type="memory", description="vector store (RAG)", **fast),
            StoreConfig(name="user-memory", type="memory", description="long-term AI memory", **fast),
            StoreConfig(name="llm-traces", type="memory", description="prompt/answer traces", retention_days=30, **fast),
            StoreConfig(name="chat-messages", type="sqlite", description="app database", path=str(db_path),
                        table="messages", subject_column="user_id", **fast),
            StoreConfig(name="nightly-backups", type="manual", expires_after_days=35,
                        note="database backups rotate out after 35 days"),
            StoreConfig(name="support-model-v3", type="manual", applies_to="tracked",
                        note="fine-tuned model v3 was trained on these conversations; it can't unlearn them"),
        ],
    )
    settings = Settings(tenants=[tenant])
    ledger = Ledger(":memory:")
    signer = Signer.generate()
    lethe = Lethe(settings, ledger, signer, sleep=lambda s: None)

    # --- the app writes data and tracks it -------------------------------------
    emb, mem, traces = memory_store("doc-embeddings"), memory_store("user-memory"), memory_store("llm-traces")
    for user, n in (("priya", 3), ("rahul", 2)):
        ids = [f"{user}-chunk-{i}" for i in range(n)]
        for rid in ids:
            emb[rid] = {"subject_id": user}
        lethe.track(tenant, user, "doc-embeddings", ids, kind="embedding")
        mids = [f"{user}-mem-{i}" for i in range(2)]
        for rid in mids:
            mem[rid] = {"subject_id": user}
        lethe.track(tenant, user, "user-memory", mids, kind="memory")
        tids = [f"{user}-trace-{i}" for i in range(4)]
        for rid in tids:
            traces[rid] = {"subject_id": user}
        lethe.track(tenant, user, "llm-traces", tids, kind="trace")
        with sqlite3.connect(db_path) as db:
            for i in range(2):
                db.execute("INSERT INTO messages VALUES (?, ?, ?)", (f"{user}-msg-{i}", user, "hello"))
        lethe.track(tenant, user, "chat-messages", [f"{user}-msg-{i}" for i in range(2)], kind="message")
    lethe.track(tenant, "priya", "support-model-v3", ["dataset-2026-11#priya"], kind="training_example")

    # A code path that forgot to call track(): an extra embedding of Priya's data.
    emb["orphan-chunk-77"] = {"subject_id": "priya"}

    _line("=")
    print("Lethe demo: Priya asks the AI app to delete her data")
    _line("=")
    print("\nWhere Priya's data is, according to tracking, plus a live search of each store:\n")
    for s in lethe.subject_map(tenant, "priya", discover=True)["stores"]:
        extra = f", {s['untracked_copies']} untracked copy found" if s.get("untracked_copies") else ""
        print(f"  {s['store']:<18} {s['tracked_records']} tracked{extra}")

    job = lethe.delete_subject(tenant, "priya", requested_by="priya (in-app request)", reason="right to erasure")

    print(f"\nDeletion job {job['id']}: {job['status'].upper()}\n")
    print(f"  {'store':<18} {'proof':<10} {'deleted':>7} {'untracked':>9} {'verified':>8} {'remaining':>9}")
    for r in job["stores"]:
        if r["status"] == "exception":
            print(f"  {r['store']:<18} {'manual':<10} {'-':>7} {'-':>9} {'-':>8} {'-':>9}  (see exceptions)")
            continue
        print(f"  {r['store']:<18} {r['proof_level']:<10} {r['deleted']:>7} {r['untracked_found']:>9} "
              f"{r['verified_gone']:>8} {r['still_present']:>9}")
    print("\n  Honest exceptions on the receipt:")
    for e in job["exceptions"]:
        by = f" (gone by {e['expires_by']})" if e["expires_by"] else ""
        print(f"   - {e['store']}: {e['reason']}{by}")

    receipt = ledger.receipt_for_job(tenant.id, job["id"])
    print("\nSigned receipt (abridged):")
    abridged = {k: receipt[k] for k in ("receipt_id", "subject_ref", "status", "completed_at", "summary")}
    abridged["signature"] = {**receipt["signature"], "value": receipt["signature"]["value"][:24] + "..."}
    print("  " + json.dumps(abridged, indent=2).replace("\n", "\n  "))

    ok, reason = verify_receipt(receipt, signer.public_key_pem)
    print(f"\nVerify with the public key only:            {reason}")
    forged = json.loads(json.dumps(receipt))
    forged["summary"]["records_still_present"] = 0
    forged["status"] = "completed"
    forged["stores"][0]["still_present"] = 0
    forged["summary"]["records_deleted"] += 5
    ok2, reason2 = verify_receipt(forged, signer.public_key_pem)
    print(f"Verify an edited copy (5 deletions added):  {reason2}")

    print("\nRahul's data is untouched:")
    for s in lethe.subject_map(tenant, "rahul")["stores"]:
        if s["tracked_records"]:
            print(f"  {s['store']:<18} {s['tracked_records']} records")

    lethe.delete_subject(tenant, "rahul", reason="account closed")
    ok3, reason3 = verify_chain(ledger.receipts(tenant.id), signer.public_key)
    print(f"\nReceipt chain after a second deletion: {reason3}")

    print("\nCoverage report:")
    for s in lethe.coverage(tenant)["stores"]:
        warn = f"  ! {s['warnings'][0]}" if s["warnings"] else ""
        print(f"  {s['store']:<18} {s['proof_level']:<10}{warn}")
    _line("=")
    lethe.close()
    ledger.close()
