"""Live tests against services that can run locally (Qdrant, Postgres + pgvector)."""

from __future__ import annotations

import uuid

import httpx
import pytest

from lethe.config import StoreConfig

from .conftest import assert_receipt, need

pytestmark = pytest.mark.live


# --- Qdrant -------------------------------------------------------------------


@pytest.fixture
def qdrant(unique):
    env = need("LETHE_LIVE_QDRANT_URL")
    url = env["LETHE_LIVE_QDRANT_URL"].rstrip("/")
    name = f"lethe_live_{unique}"
    with httpx.Client(base_url=url, timeout=30) as c:
        c.put(f"/collections/{name}", json={"vectors": {"size": 4, "distance": "Cosine"}}).raise_for_status()
        yield c, url, name
        c.delete(f"/collections/{name}")


def qdrant_ids(c: httpx.Client, name: str) -> set[str]:
    res = c.post(f"/collections/{name}/points/scroll", json={"limit": 1000, "with_payload": False}).json()
    return {str(p["id"]) for p in res["result"]["points"]}


def test_qdrant_live(qdrant, live_engine):
    c, url, name = qdrant
    uid = str(uuid.uuid4())
    points = [
        {"id": 1, "vector": [0.1, 0.2, 0.3, 0.4], "payload": {"user_id": "priya", "text": "a"}},
        {"id": 2, "vector": [0.2, 0.1, 0.3, 0.4], "payload": {"user_id": "priya", "text": "b"}},
        {"id": 3, "vector": [0.3, 0.2, 0.1, 0.4], "payload": {"user_id": "priya", "text": "untracked"}},
        {"id": uid, "vector": [0.4, 0.3, 0.2, 0.1], "payload": {"user_id": "priya", "text": "untracked uuid"}},
        {"id": 10, "vector": [0.9, 0.1, 0.1, 0.1], "payload": {"user_id": "rahul", "text": "keep"}},
    ]
    c.put(f"/collections/{name}/points", params={"wait": "true"}, json={"points": points}).raise_for_status()

    engine, tenant, signer = live_engine(
        StoreConfig(name="vec", type="qdrant", url=url, collection=name, subject_field="user_id", verify_attempts=2,
                    verify_delay_seconds=0.5)
    )
    engine.track(tenant, "priya", "vec", ["1", "2", "999"])  # 999 never existed

    preview = engine.subject_map(tenant, "priya", discover=True)["stores"][0]
    assert preview["found_in_store"] == 4 and preview["untracked_copies"] == 2

    job = engine.delete_subject(tenant, "priya")
    s = job["stores"][0]
    assert job["status"] == "completed", job
    assert (s["deleted"], s["already_gone"], s["untracked_found"], s["still_present"]) == (4, 1, 2, 0)
    assert qdrant_ids(c, name) == {"10"}
    assert_receipt(engine, tenant, signer, job)

    # Coverage sees a correctly configured store.
    cov = engine.coverage(tenant)["stores"][0]
    assert cov["proof_level"] == "proven" and not [w for w in cov["warnings"] if "missing" in w]


def test_qdrant_wrong_collection_fails_cleanly(qdrant, live_engine):
    _, url, _ = qdrant
    engine, tenant, _ = live_engine(StoreConfig(name="vec", type="qdrant", url=url, collection="does_not_exist_x",
                                                subject_field="user_id", verify_attempts=1), max_attempts=1)
    engine.track(tenant, "priya", "vec", ["1"])
    job = engine.delete_subject(tenant, "priya")
    assert job["status"] == "failed"
    assert "404" in job["stores"][0]["errors"][0]


def test_langchain_and_qdrant_client_autotracked_live(qdrant, live_engine):
    """A RAG app writes through LangChain and qdrant-client with no track() calls;
    Lethe still deletes everything of one user from the real Qdrant server."""
    pytest.importorskip("langchain_qdrant")
    from langchain_core.documents import Document
    from langchain_core.embeddings import DeterministicFakeEmbedding
    from langchain_qdrant import QdrantVectorStore
    from qdrant_client import QdrantClient, models

    from lethe.autotrack import Tracker, track_langchain, track_qdrant

    c, url, name = qdrant
    engine, tenant, signer = live_engine(
        StoreConfig(name="docs", type="qdrant", url=url, collection=name,
                    subject_field="metadata.user_id", verify_attempts=2, verify_delay_seconds=0.5)
    )
    tracker = Tracker.for_engine(engine, tenant)  # background thread, like a real app

    # LangChain (embedding size must match the collection: 4)
    vs = track_langchain(QdrantVectorStore(QdrantClient(url=url), name, DeterministicFakeEmbedding(size=4)),
                         tracker, store="docs", subject_field="user_id")
    vs.add_documents([Document("Priya's contract", metadata={"user_id": "priya"}),
                      Document("Priya's invoice", metadata={"user_id": "priya"}),
                      Document("Rahul's notes", metadata={"user_id": "rahul"})])
    # and qdrant-client directly, with LangChain's payload layout
    raw = track_qdrant(QdrantClient(url=url), tracker, store="docs", subject_field="metadata.user_id")
    raw.upsert(name, [models.PointStruct(id=str(uuid.uuid4()), vector=[0.1, 0.2, 0.3, 0.4],
                                         payload={"page_content": "x", "metadata": {"user_id": "priya"}})])
    assert tracker.flush()

    assert engine.subject_map(tenant, "priya")["total_tracked_records"] == 3
    job = engine.delete_subject(tenant, "priya")
    s = job["stores"][0]
    assert job["status"] == "completed", job
    assert s["tracked"] == 3 and s["untracked_found"] == 0 and s["verified_gone"] == 3
    left = c.post(f"/collections/{name}/points/scroll", json={"limit": 100, "with_payload": True}).json()
    assert [p["payload"]["metadata"]["user_id"] for p in left["result"]["points"]] == ["rahul"]
    tracker.close()


# --- Postgres + pgvector --------------------------------------------------------


@pytest.fixture
def pg_table(unique, monkeypatch):
    env = need("LETHE_LIVE_POSTGRES_DSN")
    psycopg = pytest.importorskip("psycopg")
    dsn = env["LETHE_LIVE_POSTGRES_DSN"]
    monkeypatch.setenv("LETHE_TEST_DSN", dsn)
    table = f"chunks_{unique}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(f"CREATE TABLE {table} (id bigserial PRIMARY KEY, user_id text, content text, embedding vector(3))")
        conn.execute(
            f"INSERT INTO {table} (user_id, content, embedding) VALUES"
            " ('priya','a','[1,2,3]'), ('priya','b','[2,3,4]'), ('priya','untracked','[3,4,5]'), ('rahul','keep','[1,1,1]')"
        )
        yield conn, table
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def test_postgres_pgvector_live(pg_table, live_engine):
    conn, table = pg_table
    engine, tenant, signer = live_engine(
        StoreConfig(name="chunks", type="postgres", dsn_env="LETHE_TEST_DSN", table=table, subject_column="user_id",
                    verify_attempts=1)
    )
    engine.track(tenant, "priya", "chunks", ["1", "2"])
    job = engine.delete_subject(tenant, "priya")
    s = job["stores"][0]
    assert job["status"] == "completed", job
    assert (s["deleted"], s["untracked_found"], s["verified_gone"]) == (3, 1, 3)
    rows = conn.execute(f"SELECT user_id FROM {table}").fetchall()
    assert rows == [("rahul",)]
    assert_receipt(engine, tenant, signer, job)


def test_postgres_schema_qualified_table(pg_table, live_engine):
    conn, table = pg_table
    engine, tenant, _ = live_engine(
        StoreConfig(name="chunks", type="postgres", dsn_env="LETHE_TEST_DSN", table=f"public.{table}",
                    subject_column="user_id", verify_attempts=1)
    )
    job = engine.delete_subject(tenant, "rahul")
    assert job["status"] == "completed" and job["stores"][0]["untracked_found"] == 1
