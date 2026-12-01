"""Live tests run against real services. Each is skipped unless its env vars are set.

Local services (see README "Live tests"):
  LETHE_LIVE_QDRANT_URL=http://localhost:6333
  LETHE_LIVE_POSTGRES_DSN=postgresql://postgres:lethe@localhost:5432/postgres
Cloud services (real accounts; tests create and clean up their own data):
  LETHE_LIVE_PINECONE_API_KEY, LETHE_LIVE_PINECONE_HOST
  LETHE_LIVE_OPENAI_API_KEY
  LETHE_LIVE_LANGFUSE_URL, LETHE_LIVE_LANGFUSE_PUBLIC_KEY, LETHE_LIVE_LANGFUSE_SECRET_KEY
  LETHE_LIVE_MEM0_API_KEY
"""

from __future__ import annotations

import os
import time
import uuid

import pytest

from lethe.config import JobSettings, Settings, StoreConfig, TenantConfig
from lethe.engine import Lethe
from lethe.ledger import Ledger
from lethe.receipts import Signer, verify_receipt


def need(*names: str) -> dict[str, str]:
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        pytest.skip(f"live test: set {', '.join(missing)}")
    return {n: os.environ[n] for n in names}


@pytest.fixture
def unique() -> str:
    return uuid.uuid4().hex[:10]


@pytest.fixture
def live_engine():
    engines = []

    def _make(*stores: StoreConfig, **job_settings):
        tenant = TenantConfig(id="live", api_keys=["k"], stores=list(stores))
        signer = Signer.generate()
        settings = Settings(tenants=[tenant], jobs=JobSettings(**job_settings))
        engine = Lethe(settings, Ledger(os.environ.get("LETHE_LIVE_LEDGER_DSN", ":memory:")), signer)
        engines.append(engine)
        return engine, tenant, signer

    yield _make
    for e in engines:
        e.close()
        e.ledger.close()


def run_until_final(engine, job: dict, timeout: float = 400) -> dict:
    """Drive the job queue (as the background worker would) until the job finishes."""
    deadline = time.time() + timeout
    while job["status"] not in ("completed", "completed_with_exceptions", "partial", "failed"):
        assert time.time() < deadline, f"job still {job['status']} after {timeout}s"
        time.sleep(1)
        for j in engine.run_due_jobs():
            if j["id"] == job["id"]:
                job = j
    return job


def assert_receipt(engine, tenant, signer, job):
    receipt = engine.ledger.receipt_for_job(tenant.id, job["id"])
    assert verify_receipt(receipt, signer.public_key)[0]
    return receipt
