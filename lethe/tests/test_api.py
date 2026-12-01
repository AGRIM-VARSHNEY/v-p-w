from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from lethe.app import create_app
from lethe.client import LetheClient
from lethe.config import Settings, TenantConfig
from lethe.connectors import memory_store
from lethe.crypto import SecretBox

from .conftest import store

KEY = "tenant-key"


@pytest.fixture
def api(signer):
    tenant = TenantConfig(id="acme", api_keys=[KEY], stores=[store("vectors"), store("traces", retention_days=30),
                                                             store("backups", "manual", note="rotates in 35 days",
                                                                   expires_after_days=35)])
    app = create_app(Settings(database_path=":memory:", tenants=[tenant]), signer=signer, sleep=lambda s: None,
                     box=SecretBox.generate(), start_worker=False)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def lethe(api):
    return LetheClient("http://testserver", KEY, http=api)


def test_auth_required(api):
    assert api.post("/v1/track", json={"subject_id": "a", "store": "vectors", "record_ids": ["1"]}).status_code == 401
    assert api.get("/v1/coverage", headers={"x-lethe-key": "wrong"}).status_code == 401


def test_full_flow_with_client(api, lethe, signer):
    vec = memory_store("vectors")
    vec.update({"p1": {"subject_id": "priya"}, "p2": {"subject_id": "priya"}, "r1": {"subject_id": "rahul"}})
    assert lethe.track("priya", "vectors", ["p1"], kind="embedding") == 1
    lethe.track("rahul", "vectors", ["r1"])

    data_map = lethe.data_map("priya", discover=True)
    v = next(s for s in data_map["stores"] if s["store"] == "vectors")
    assert v["tracked_records"] == 1 and v["untracked_copies"] == 1

    result = lethe.delete("priya", reason="user request")
    job, receipt = result["job"], result["receipt"]
    assert job["status"] == "completed_with_exceptions"  # backups listed honestly
    assert set(vec) == {"r1"}
    assert lethe.receipt(job["id"]) == receipt

    # Anyone can verify, with or without knowing who the subject is.
    check = api.post("/v1/receipts/verify", json={"receipt": receipt, "subject_id": "priya"}).json()
    assert check == {"valid": True, "reason": "valid", "subject_matches": True}
    assert api.post("/v1/receipts/verify", json={"receipt": receipt, "subject_id": "rahul"}).json()["subject_matches"] is False
    receipt["summary"]["records_deleted"] = 99
    assert api.post("/v1/receipts/verify", json={"receipt": receipt}).json()["valid"] is False

    pk = api.get("/v1/public-key").json()
    assert pk["key_id"] == signer.key_id and "BEGIN PUBLIC KEY" in pk["public_key_pem"]


def test_unknown_store_is_422(lethe):
    with pytest.raises(Exception, match="422"):
        lethe.track("priya", "vectorz", ["1"])


def test_dry_run_has_no_receipt(api, lethe):
    memory_store("vectors")["p1"] = {"subject_id": "priya"}
    lethe.track("priya", "vectors", ["p1"])
    result = lethe.delete("priya", dry_run=True)
    assert result["receipt"] is None
    assert api.get(f"/v1/deletions/{result['job']['id']}/receipt", headers={"x-lethe-key": KEY}).status_code == 404
    assert "p1" in memory_store("vectors")


def test_receipts_chain_and_job_listing(api, lethe):
    for user in ("a", "b"):
        memory_store("vectors")[user] = {"subject_id": user}
        lethe.track(user, "vectors", [user])
        lethe.delete(user)
    h = {"x-lethe-key": KEY}
    data = api.get("/v1/receipts", headers=h).json()
    assert len(data["receipts"]) == 2 and data["chain_valid"] is True
    assert len(api.get("/v1/deletions", headers=h).json()["jobs"]) == 2


def test_coverage_and_retention(lethe):
    report = lethe.coverage()
    assert {s["store"] for s in report["stores"]} == {"vectors", "traces", "backups"}
    assert lethe.run_retention()["kind"] == "retention"


def test_subject_ids_never_in_urls(api):
    paths = {r.path for r in api.app.routes}
    assert not any("subject" in p and "{" in p for p in paths)
