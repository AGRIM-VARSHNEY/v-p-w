"""Each connector against its fake service, through the full deletion flow."""

from __future__ import annotations

from .conftest import store
from .fakes import FakeLangfuse, FakeMem0, FakeOpenAI, FakePinecone, FakeQdrant, FakeWebhookBackend


def test_qdrant(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("QD_KEY", "qk")
    q = FakeQdrant(api_key="qk")
    cloud.add("qdrant.test", q)
    engine, tenant = make_engine(
        store("vec", "qdrant", url="https://qdrant.test", collection="docs", api_key_env="QD_KEY", subject_field="user")
    )
    for i in range(1, 6):
        q.points[str(i)] = {"user": "priya"}
    q.points["9"] = {"user": "rahul"}
    q.points["a1b2c3d4-0000-0000-0000-000000000001"] = {"user": "priya"}
    q.points["0f0e0d0c-0b0a-0908-0706-050403020100"] = {"user": "priya"}
    # Tracked the way LangChain writes UUIDs (no dashes); Qdrant reports them dashed.
    engine.track(tenant, "priya", "vec", ["1", "2", "0f0e0d0c0b0a09080706050403020100"])
    # 3, 4, 5 and the first UUID were never tracked

    job = engine.delete_subject(tenant, "priya")
    s = job["stores"][0]
    assert job["status"] == "completed"
    assert (s["tracked"], s["untracked_found"], s["verified_gone"]) == (3, 4, 7)
    assert engine.subject_map(tenant, "priya")["total_tracked_records"] == 0  # dash-less id marked deleted too
    assert set(q.points) == {"9"}


def test_pinecone_prefix_discovery(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("PC_KEY", "pc-key")
    pc = FakePinecone()
    cloud.add("pc.test", pc)
    engine, tenant = make_engine(
        store("pc", "pinecone", url="https://pc.test", api_key_env="PC_KEY", namespace="prod", id_prefix="{subject_id}#")
    )
    for i in range(5):
        pc.vectors[f"priya#chunk{i}"] = {}
    pc.vectors["rahul#chunk0"] = {}
    engine.track(tenant, "priya", "pc", ["priya#chunk0"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed"
    assert job["stores"][0]["untracked_found"] == 4
    assert set(pc.vectors) == {"rahul#chunk0"}


def test_openai_files_with_vector_store(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("OPENAI_KEY", "sk-test")
    oa = FakeOpenAI()
    cloud.add("api.openai.test", oa)
    oa.files |= {"file-1", "file-2"}
    oa.vector_store_files["vs_1"] = {"file-1"}
    engine, tenant = make_engine(
        store("uploads", "openai_files", url="https://api.openai.test/v1", api_key_env="OPENAI_KEY", vector_store_id="vs_1")
    )
    engine.track(tenant, "priya", "uploads", ["file-1", "file-2", "file-gone"])
    job = engine.delete_subject(tenant, "priya")
    s = job["stores"][0]
    assert job["status"] == "completed"
    assert (s["deleted"], s["already_gone"], s["verified_gone"]) == (2, 1, 3)
    assert oa.files == set() and oa.vector_store_files["vs_1"] == set()
    assert s["proof_level"] == "verified"


def test_langfuse_traces(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("LF_PUB", "pk-lf")
    monkeypatch.setenv("LF_SEC", "sk-lf")
    lf = FakeLangfuse()
    cloud.add("lf.test", lf)
    engine, tenant = make_engine(
        store("traces", "langfuse", url="https://lf.test", public_key_env="LF_PUB", secret_key_env="LF_SEC")
    )
    for i in range(5):
        lf.traces[f"t{i}"] = "priya"
    lf.traces["t-r"] = "rahul"
    engine.track(tenant, "priya", "traces", ["t0"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed"
    assert job["stores"][0]["untracked_found"] == 4
    assert lf.traces == {"t-r": "rahul"}


def test_mem0(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("M0", "m0-key")
    m0 = FakeMem0()
    cloud.add("mem0.test", m0)
    engine, tenant = make_engine(store("memory", "mem0", url="https://mem0.test", api_key_env="M0"))
    m0.memories.update({"m1": "priya", "m2": "priya", "m3": "rahul"})
    engine.track(tenant, "priya", "memory", ["m1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed"
    assert m0.memories == {"m3": "rahul"}


def test_webhook_signed_requests(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("WH", "whsec")
    backend = FakeWebhookBackend()
    cloud.add("app.test", backend)
    engine, tenant = make_engine(
        store("crm", "webhook", url="https://app.test/lethe", signing_key_env="WH",
              capabilities=["delete", "verify", "discover", "delete_subject"])
    )
    backend.rows.update({"c1": "priya", "c2": "priya", "c3": "rahul"})
    engine.track(tenant, "priya", "crm", ["c1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "completed"
    assert backend.rows == {"c3": "rahul"}
    assert backend.rejected == 0


def test_webhook_wrong_secret_is_rejected(make_engine, cloud, monkeypatch):
    monkeypatch.setenv("WH", "not-the-secret")
    backend = FakeWebhookBackend()
    cloud.add("app.test", backend)
    engine, tenant = make_engine(store("crm", "webhook", url="https://app.test/lethe", signing_key_env="WH"),
                                 max_attempts=1)
    backend.rows["c1"] = "priya"
    engine.track(tenant, "priya", "crm", ["c1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "failed"
    assert backend.rejected == 1 and backend.rows == {"c1": "priya"}


def test_missing_secret_env_fails_clearly(make_engine, cloud):
    cloud.add("mem0.test", FakeMem0())
    engine, tenant = make_engine(store("memory", "mem0", url="https://mem0.test", api_key_env="NOT_SET_ANYWHERE"))
    engine.track(tenant, "priya", "memory", ["m1"])
    job = engine.delete_subject(tenant, "priya")
    assert "NOT_SET_ANYWHERE" in job["stores"][0]["errors"][0]
