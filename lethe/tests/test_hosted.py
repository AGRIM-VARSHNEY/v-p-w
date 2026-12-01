"""Hosted mode: tenants, keys and secrets managed through the API, isolation, and SSRF protection."""

from __future__ import annotations

import json
import socket

import pytest
from fastapi.testclient import TestClient

from lethe.app import create_app
from lethe.config import HostedSettings, Settings, StoreConfig, TenantConfig
from lethe.connectors import ConnectorError, build_connector
from lethe.crypto import SecretBox
from lethe.netguard import BlockedAddress, NetGuard, check_url

from .conftest import store
from .fakes import FakeQdrant

ADMIN = {"x-lethe-admin-key": "admin-secret"}


def make_api(cloud, signer, db_target, *, allow_private=True, file_tenants=()):
    settings = Settings(
        database_url=db_target if db_target.startswith("postgres") else None,
        database_path=db_target,
        admin_key="admin-secret",
        tenants=list(file_tenants),
        hosted=HostedSettings(allow_private_network=allow_private),
    )
    app = create_app(settings, transport=cloud.transport, signer=signer, box=SecretBox.generate(),
                     sleep=lambda s: None, start_worker=False)
    return TestClient(app)


@pytest.fixture
def api(cloud, signer, db_target):
    with make_api(cloud, signer, db_target) as client:
        yield client


def new_tenant(api, tenant_id: str) -> dict:
    r = api.post("/admin/tenants", headers=ADMIN, json={"id": tenant_id, "name": tenant_id.title()})
    assert r.status_code == 201, r.text
    return {"x-lethe-key": r.json()["api_key"]}


# --- admin & keys ------------------------------------------------------------------


def test_admin_api_needs_the_admin_key(api):
    assert api.get("/admin/tenants").status_code == 401
    assert api.get("/admin/tenants", headers={"x-lethe-admin-key": "nope"}).status_code == 401


def test_admin_api_off_without_a_key(cloud, signer, db_target, monkeypatch):
    monkeypatch.delenv("LETHE_ADMIN_KEY", raising=False)
    settings = Settings(database_path=":memory:")
    with TestClient(create_app(settings, signer=signer, box=SecretBox.generate(), start_worker=False)) as client:
        assert client.get("/admin/tenants", headers=ADMIN).status_code == 404


def test_tenant_keys_are_stored_hashed_and_can_be_revoked(api):
    h = new_tenant(api, "acme")
    key = h["x-lethe-key"]
    assert key.startswith("lk_") and len(key) > 40
    assert api.get("/v1/me", headers=h).json() == {"tenant_id": "acme", "name": "Acme", "hosted": True}

    db = api.app.state.registry.ledger.db
    dump = json.dumps(db.fetchall("SELECT * FROM api_keys"))
    assert key not in dump  # only the hash is kept

    second = api.post("/admin/tenants/acme/keys", headers=ADMIN, json={"label": "ci"}).json()
    keys = api.get("/admin/tenants/acme/keys", headers=ADMIN).json()["keys"]
    assert [k["label"] for k in keys] == ["initial", "ci"]
    assert api.delete(f"/admin/tenants/acme/keys/{key[:12]}", headers=ADMIN).status_code == 200
    assert api.get("/v1/me", headers=h).status_code == 401
    assert api.get("/v1/me", headers={"x-lethe-key": second["api_key"]}).status_code == 200


def test_disabling_a_tenant_locks_it_out(api):
    h = new_tenant(api, "acme")
    api.patch("/admin/tenants/acme", headers=ADMIN, json={"disabled": True})
    assert api.get("/v1/me", headers=h).status_code == 401
    assert api.post("/admin/tenants", headers=ADMIN, json={"id": "acme"}).status_code == 409


def test_invalid_tenant_ids_rejected(api):
    assert api.post("/admin/tenants", headers=ADMIN, json={"id": "Bad Id!"}).status_code == 422


# --- self-service config & secrets ------------------------------------------------------


def test_full_hosted_flow_with_encrypted_secret(api, cloud):
    q = FakeQdrant(api_key="qdrant-key-1")
    cloud.add("qdrant.test", q)
    h = new_tenant(api, "acme")

    assert api.put("/v1/config/secrets/qdrant", headers=h, json={"value": "qdrant-key-1"}).status_code == 200
    r = api.put("/v1/config/stores/vectors", headers=h, json={
        "type": "qdrant", "url": "https://qdrant.test", "collection": "docs", "api_key_secret": "qdrant",
        "subject_field": "user", "verify_attempts": 1})
    assert r.status_code == 200, r.text

    config = api.get("/v1/config", headers=h).json()
    assert config["editable"] is True and config["stores"][0]["api_key_secret"] == "qdrant"
    assert "qdrant-key-1" not in json.dumps(config)  # secret values are never returned
    raw = json.dumps(api.app.state.registry.ledger.db.fetchall("SELECT * FROM secrets"))
    assert "qdrant-key-1" not in raw  # and are encrypted at rest

    q.points.update({"1": {"user": "priya"}, "2": {"user": "priya"}, "3": {"user": "rahul"}})
    api.post("/v1/track", headers=h, json={"subject_id": "priya", "store": "vectors", "record_ids": ["1"]})
    job = api.post("/v1/deletions", headers=h, json={"subject_id": "priya"}).json()["job"]
    assert job["status"] == "completed", job
    assert set(q.points) == {"3"}

    # Rotating the secret takes effect without restarting.
    q.api_key = "qdrant-key-2"
    api.put("/v1/config/secrets/qdrant", headers=h, json={"value": "qdrant-key-2"})
    q.points["4"] = {"user": "rahul"}
    job = api.post("/v1/deletions", headers=h, json={"subject_id": "rahul"}).json()["job"]
    assert job["status"] == "completed", job


@pytest.mark.parametrize("body,needle", [
    ({"type": "sqlite", "path": "/etc/passwd", "table": "x"}, "not available"),
    ({"type": "memory"}, "not available"),
    ({"type": "qdrant", "url": "https://q.example.com", "collection": "c", "api_key_env": "LETHE_MASTER_KEY"},
     "not allowed"),
    ({"type": "postgres", "dsn_env": "DATABASE_URL", "table": "t"}, "not allowed"),
    ({"type": "webhook", "url": "https://x.example.com", "capabilities": ["delete", "teleport"]}, "capability"),
    ({"type": "nope"}, "not available"),
])
def test_hosted_store_rules(api, body, needle):
    h = new_tenant(api, "acme")
    r = api.put("/v1/config/stores/s1", headers=h, json=body)
    assert r.status_code == 422 and needle in r.text, r.text


def test_config_file_tenants_are_read_only(cloud, signer, db_target):
    file_tenant = TenantConfig(id="filed", api_keys=["file-key"], stores=[store("vectors")])
    with make_api(cloud, signer, db_target, file_tenants=[file_tenant]) as api:
        h = {"x-lethe-key": "file-key"}
        assert api.get("/v1/config", headers=h).json()["editable"] is False
        r = api.put("/v1/config/stores/x", headers=h, json={"type": "manual"})
        assert r.status_code == 409


def test_tenants_are_isolated(api):
    a, b = new_tenant(api, "tenant-a"), new_tenant(api, "tenant-b")
    for h in (a, b):
        api.put("/v1/config/stores/backups", headers=h, json={"type": "manual", "note": "rotates"})
        api.post("/v1/track", headers=h, json={"subject_id": "same-user", "store": "backups", "record_ids": ["r1"]})
    job_b = api.post("/v1/deletions", headers=b, json={"subject_id": "same-user"}).json()["job"]
    assert api.get(f"/v1/deletions/{job_b['id']}", headers=a).status_code == 404
    assert api.get(f"/v1/deletions/{job_b['id']}/receipt", headers=a).status_code == 404
    assert api.get("/v1/receipts", headers=a).json()["receipts"] == []
    api.put("/v1/config/secrets/k", headers=b, json={"value": "b-only"})
    assert api.get("/v1/config/secrets", headers=a).json()["secrets"] == []
    # Same user id, different tenants: different subject references.
    map_a = api.post("/v1/subjects/map", headers=a, json={"subject_id": "same-user"}).json()
    map_b = api.post("/v1/subjects/map", headers=b, json={"subject_id": "same-user"}).json()
    assert map_a["subject_ref"] != map_b["subject_ref"]


# --- SSRF protection ----------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://example.com/x",            # not https
    "https://127.0.0.1:6333",          # loopback
    "https://10.1.2.3",                # private
    "https://169.254.169.254/latest",  # cloud metadata
    "https://[::1]:8080",              # IPv6 loopback
    "https://[::ffff:10.0.0.1]",       # IPv4-mapped private
])
def test_blocked_urls(url):
    with pytest.raises(BlockedAddress):
        check_url(url)


def test_public_ip_allowed():
    check_url("https://8.8.8.8/x")


def test_hostname_resolving_to_private_is_blocked(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.7", 443))])
    with pytest.raises(BlockedAddress, match="non-public"):
        check_url("https://innocent.example.com")


def test_ssrf_blocked_at_config_time_and_at_connection_time(cloud, signer, db_target, monkeypatch):
    with make_api(cloud, signer, db_target, allow_private=False) as api:
        h = new_tenant(api, "acme")
        r = api.put("/v1/config/stores/s", headers=h, json={
            "type": "qdrant", "url": "https://169.254.169.254", "collection": "c"})
        assert r.status_code == 422 and "non-public" in r.text
        r = api.put("/v1/config/notify", headers=h, json={"webhook_url": "https://127.0.0.1/hook"})
        assert r.status_code == 422

        # DNS that looks public when the store is saved, then points inward later.
        answers = iter([("93.184.216.34", 443), ("10.0.0.9", 443)])
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", next(answers))])
        r = api.put("/v1/config/stores/s", headers=h, json={
            "type": "qdrant", "url": "https://rebind.example.com", "collection": "c", "verify_attempts": 1})
        assert r.status_code == 200, r.text
        api.post("/v1/track", headers=h, json={"subject_id": "u", "store": "s", "record_ids": ["1"]})
        job = api.post("/v1/deletions", headers=h, json={"subject_id": "u"}).json()["job"]
        assert job["stores"][0]["status"] == "failed"
        assert "non-public" in job["stores"][0]["errors"][0]
        assert not [c for c in cloud.calls if c[0] == "rebind.example.com"]  # never contacted


def test_separate_worker_process_runs_hosted_tenant_jobs(cloud, signer, tmp_path):
    """API server and `lethe worker` are separate processes sharing one database.
    (Regression: the standalone worker couldn't see tenants created through the admin API.)"""
    from lethe.runtime import build_runtime

    db = str(tmp_path / "shared.db")
    settings = Settings(database_path=db, admin_key="admin-secret", hosted=HostedSettings(allow_private_network=True))
    box = SecretBox.generate()
    api_side = build_runtime(settings, transport=cloud.transport, signer=signer, box=box)
    worker_side = build_runtime(settings, transport=cloud.transport, signer=signer, box=box)
    try:
        q = FakeQdrant(api_key="k1")
        cloud.add("qdrant.test", q)
        tenant, _ = api_side.registry.create_tenant("acme")
        api_side.registry.put_secret("acme", "qk", "k1")
        api_side.registry.put_store("acme", StoreConfig(name="v", type="qdrant", url="https://qdrant.test",
                                                        collection="docs", api_key_secret="qk",
                                                        subject_field="user", verify_attempts=1))
        q.points["1"] = {"user": "priya"}
        tenant = api_side.registry.by_id("acme")
        job = api_side.engine.delete_subject(tenant, "priya", wait=False)
        out = worker_side.worker.run_once()
        assert [j["status"] for j in out["jobs"]] == ["completed"]
        assert q.points == {}
        assert api_side.ledger.get_job("acme", job["id"])["status"] == "completed"
    finally:
        api_side.close()
        worker_side.close()


def test_postgres_dsn_host_is_checked_for_hosted_tenants():
    cfg = StoreConfig(name="pg", type="postgres", dsn_secret="dsn", table="t")
    conn = build_connector(cfg, secrets=lambda name: "postgresql://u:p@localhost:5432/db", guard=NetGuard(True))
    with pytest.raises(ConnectorError, match="non-public"):
        conn.connect()
    socket_dsn = build_connector(cfg, secrets=lambda name: "postgresql://u:p@/db?host=/var/run/postgresql",
                                 guard=NetGuard(True))
    with pytest.raises(ConnectorError, match="by hostname"):
        socket_dsn.connect()
