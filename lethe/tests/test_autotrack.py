"""Automatic tracking, tested with the real SDKs where they can run offline."""

from __future__ import annotations

import json
import time

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from lethe.autotrack import (SubjectMiddleware, Tracker, current_subject, track_langchain, track_openai_files,
                             track_pinecone, track_qdrant)
from lethe.connectors import memory_store

from .conftest import store


class Recorder:
    def __init__(self, fail_times: int = 0):
        self.batches: list[list[dict]] = []
        self.fail_times = fail_times

    def __call__(self, items: list[dict]) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("lethe unreachable")
        self.batches.append(items)

    def ids_for(self, subject: str) -> set[str]:
        return {r for b in self.batches for it in b if it["subject_id"] == subject for r in it["record_ids"]}


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


@pytest.fixture
def tracker(rec) -> Tracker:
    return Tracker(rec, background=False)


def test_qdrant_client_local_mode(tracker, rec):
    qdrant_client = pytest.importorskip("qdrant_client")
    from qdrant_client import models

    client = track_qdrant(qdrant_client.QdrantClient(":memory:"), tracker, store="vec", subject_field="user_id")
    client.create_collection("docs", vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE))
    client.upsert("docs", [models.PointStruct(id=1, vector=[1, 0], payload={"user_id": "priya"}),
                           models.PointStruct(id=2, vector=[0, 1], payload={"user_id": "rahul"})])
    client.upsert("docs", models.Batch(ids=[3, 4], vectors=[[1, 1], [0.5, 1]],
                                       payloads=[{"user_id": "priya"}, {"user_id": "priya"}]))
    client.upload_points("docs", iter([models.PointStruct(id=5, vector=[1, 0.5], payload={"user_id": "rahul"})]),
                         wait=True)
    assert rec.ids_for("priya") == {"1", "3", "4"}
    assert rec.ids_for("rahul") == {"2", "5"}
    assert client.count("docs").count == 5  # the writes themselves went through
    track_qdrant(client, tracker, store="vec")  # wrapping twice is a no-op
    client.upsert("docs", [models.PointStruct(id=6, vector=[1, 0], payload={"user_id": "x"})])
    assert sum(len(it["record_ids"]) for b in rec.batches for it in b) == 6


def test_langchain_inmemory_vectorstore(tracker, rec):
    pytest.importorskip("langchain_core")
    from langchain_core.documents import Document
    from langchain_core.embeddings import DeterministicFakeEmbedding
    from langchain_core.vectorstores import InMemoryVectorStore

    vs = track_langchain(InMemoryVectorStore(DeterministicFakeEmbedding(size=8)), tracker, store="vec")
    ids = vs.add_documents([Document("a", metadata={"subject_id": "priya"}),
                            Document("b", metadata={"subject_id": "rahul"})])
    more = vs.add_texts(["c"], metadatas=[{"subject_id": "priya"}])
    assert rec.ids_for("priya") == {ids[0], more[0]}
    assert rec.ids_for("rahul") == {ids[1]}
    # add_documents and add_texts call each other internally: each write is tracked once.
    assert sum(len(it["record_ids"]) for b in rec.batches for it in b) == 3


def test_openai_file_uploads_use_the_request_subject(tracker, rec):
    openai = pytest.importorskip("openai")

    def fake_openai(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "file-abc", "object": "file", "bytes": 3, "created_at": 0,
                                         "filename": "x.txt", "purpose": "user_data", "status": "processed"})

    client = track_openai_files(openai.OpenAI(api_key="sk-test", base_url="https://openai.test/v1",
                                              http_client=httpx.Client(transport=httpx.MockTransport(fake_openai))),
                                tracker, store="uploads")
    client.files.create(file=("x.txt", b"abc"), purpose="user_data")  # no subject: not tracked, counted
    assert rec.batches == [] and tracker.stats["writes_without_subject"] == 1
    with tracker.subject("priya"):
        assert current_subject() == "priya"
        client.files.create(file=("x.txt", b"abc"), purpose="user_data")
    assert current_subject() is None
    assert rec.ids_for("priya") == {"file-abc"}


def test_pinecone_style_index(tracker, rec):
    class Index:
        def __init__(self):
            self.saved = []

        def upsert(self, vectors, namespace=None, **kwargs):
            self.saved += list(vectors)
            return {"upserted_count": len(vectors)}

    idx = track_pinecone(Index(), tracker, store="pc", namespace="prod")
    idx.upsert([("priya#1", [0.1], {"subject_id": "priya"}),
                {"id": "rahul#1", "values": [0.2], "metadata": {"subject_id": "rahul"}}], namespace="prod")
    idx.upsert([("priya#9", [0.1], {"subject_id": "priya"})], namespace="staging")  # other namespace: ignored
    assert rec.ids_for("priya") == {"priya#1"} and rec.ids_for("rahul") == {"rahul#1"}
    assert len(idx.saved) == 3


def test_decorator_for_custom_writes(tracker, rec):
    class Note:
        def __init__(self, id):
            self.id = id

    @tracker.tracks("crm", ids=lambda note: [note.id], subject=lambda *a, **kw: kw["user_id"], kind="note")
    def save_note(*, user_id: str, text: str) -> Note:
        return Note(f"note-{len(text)}")

    assert save_note(user_id="priya", text="hello").id == "note-5"
    assert rec.batches == [[{"subject_id": "priya", "store": "crm", "kind": "note", "record_ids": ["note-5"]}]]


def test_middleware_sets_subject_per_request(tracker, rec):
    app = FastAPI()
    app.add_middleware(SubjectMiddleware, get_subject=lambda scope: dict(scope["headers"]).get(b"x-user", b"").decode()
                       or None)

    @app.post("/upload")
    def upload(request: Request):
        tracker.track(None, "uploads", ["f1"])
        return {"subject": current_subject()}

    with TestClient(app) as client:
        assert client.post("/upload", headers={"x-user": "u-42"}).json() == {"subject": "u-42"}
        assert client.post("/upload").json() == {"subject": None}
    assert rec.ids_for("u-42") == {"f1"} and tracker.stats["writes_without_subject"] == 1


def test_background_batches_and_retries_when_lethe_is_down():
    rec = Recorder(fail_times=2)
    t = Tracker(rec, background=True, flush_interval=0.05)
    for i in range(10):
        t.track("priya", "vec", [f"p{i}"])
    deadline = time.time() + 10
    while not rec.batches and time.time() < deadline:
        time.sleep(0.05)
    t.close()
    assert rec.ids_for("priya") == {f"p{i}" for i in range(10)}
    assert t.stats["failed_sends"] == 2 and t.stats["sent"] == 10
    # Coalesced into one item per (subject, store).
    assert all(len(b) == 1 for b in rec.batches)


def test_queue_overflow_drops_oldest_and_counts():
    rec = Recorder(fail_times=10**6)  # Lethe never reachable
    t = Tracker(rec, background=True, flush_interval=60, max_queue=5)
    for i in range(8):
        t.track("priya", "vec", [f"p{i}"])
    assert t.stats["dropped"] == 3
    with t._cond:  # don't keep retrying the unreachable sink at interpreter exit
        t._queue.clear()
        t._stop = True
        t._cond.notify_all()


def test_end_to_end_with_server_and_engine(make_engine):
    engine, tenant = make_engine(store("vec"))
    tracker = Tracker.for_engine(engine, tenant, background=False)
    qdrant_client = pytest.importorskip("qdrant_client")
    from qdrant_client import models

    client = track_qdrant(qdrant_client.QdrantClient(":memory:"), tracker, store="vec")
    client.create_collection("c", vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE))
    client.upsert("c", [models.PointStruct(id=7, vector=[1, 0], payload={"subject_id": "priya"})])
    memory_store("vec")["7"] = {"subject_id": "priya"}
    assert engine.subject_map(tenant, "priya")["total_tracked_records"] == 1


def test_batch_api_and_client(signer):
    from lethe.app import create_app
    from lethe.client import LetheClient
    from lethe.config import Settings, TenantConfig
    from lethe.crypto import SecretBox

    tenant = TenantConfig(id="acme", api_keys=["k"], stores=[store("vec")])
    app = create_app(Settings(database_path=":memory:", tenants=[tenant]), signer=signer, box=SecretBox.generate(),
                     start_worker=False)
    with TestClient(app) as http:
        lethe = LetheClient("http://testserver", "k", http=http)
        t = Tracker.for_client(lethe, background=False)
        t.track("priya", "vec", ["a", "b"])
        t.track("priya", "nope", ["c"])  # unknown store: reported, not retried forever
        assert lethe.data_map("priya")["total_tracked_records"] == 2
        res = lethe.track_batch([{"subject_id": "x", "store": "nope", "record_ids": ["1"]}])
        assert res["tracked"] == 0 and "unknown store" in json.dumps(res["errors"])
