"""Live tests against cloud-only services. Each creates its own uniquely named data and cleans up.

Pinecone: point LETHE_LIVE_PINECONE_HOST at an existing (e.g. free-tier) index host.
OpenAI:   uploads one tiny file.  Mem0: adds two memories for a throwaway user id.
"""

from __future__ import annotations

import time

import httpx
import pytest

from lethe.config import StoreConfig

from .conftest import assert_receipt, need

pytestmark = pytest.mark.live


def wait_until(predicate, timeout: float = 120, step: float = 3) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def test_pinecone_live(live_engine, unique, monkeypatch):
    env = need("LETHE_LIVE_PINECONE_API_KEY", "LETHE_LIVE_PINECONE_HOST")
    monkeypatch.setenv("PC_KEY", env["LETHE_LIVE_PINECONE_API_KEY"])
    host = env["LETHE_LIVE_PINECONE_HOST"]
    host = host if host.startswith("http") else f"https://{host}"
    ns = f"lethe-live-{unique}"
    headers = {"Api-Key": env["LETHE_LIVE_PINECONE_API_KEY"], "X-Pinecone-API-Version": "2025-04"}
    with httpx.Client(base_url=host, headers=headers, timeout=30) as c:
        dim = c.post("/describe_index_stats", json={}).json()["dimension"]
        vec = lambda i: [((i + j) % 7 + 1) / 10 for j in range(dim)]  # noqa: E731
        vectors = [{"id": f"priya#{i}", "values": vec(i), "metadata": {"user_id": "priya"}} for i in range(3)]
        vectors.append({"id": "rahul#0", "values": vec(9), "metadata": {"user_id": "rahul"}})
        c.post("/vectors/upsert", json={"vectors": vectors, "namespace": ns}).raise_for_status()

        def visible(ids):
            got = c.get("/vectors/fetch", params=[("ids", i) for i in ids] + [("namespace", ns)]).json()
            return set(got.get("vectors", {}))

        try:
            assert wait_until(lambda: len(visible([v["id"] for v in vectors])) == 4)
            engine, tenant, signer = live_engine(
                StoreConfig(name="pc", type="pinecone", url=host, namespace=ns, api_key_env="PC_KEY",
                            id_prefix="{subject_id}#", verify_attempts=20, verify_delay_seconds=3)
            )
            engine.track(tenant, "priya", "pc", ["priya#0"])
            job = engine.delete_subject(tenant, "priya")
            assert job["status"] == "completed", job
            assert job["stores"][0]["untracked_found"] == 2
            assert visible(["rahul#0"]) == {"rahul#0"}
            assert_receipt(engine, tenant, signer, job)
        finally:
            c.post("/vectors/delete", json={"deleteAll": True, "namespace": ns})


def test_openai_files_live(live_engine, unique, monkeypatch):
    env = need("LETHE_LIVE_OPENAI_API_KEY")
    monkeypatch.setenv("OA_KEY", env["LETHE_LIVE_OPENAI_API_KEY"])
    headers = {"Authorization": f"Bearer {env['LETHE_LIVE_OPENAI_API_KEY']}"}
    with httpx.Client(base_url="https://api.openai.com/v1", headers=headers, timeout=60) as c:
        up = c.post("/files", data={"purpose": "user_data"},
                    files={"file": (f"lethe-live-{unique}.txt", b"lethe live test file", "text/plain")})
        up.raise_for_status()
        fid = up.json()["id"]
        try:
            engine, tenant, signer = live_engine(
                StoreConfig(name="uploads", type="openai_files", api_key_env="OA_KEY", verify_attempts=5,
                            verify_delay_seconds=2)
            )
            engine.track(tenant, "priya", "uploads", [fid])
            job = engine.delete_subject(tenant, "priya")
            assert job["status"] == "completed", job
            assert c.get(f"/files/{fid}").status_code == 404
            assert_receipt(engine, tenant, signer, job)
        finally:
            c.delete(f"/files/{fid}")


def test_mem0_live(live_engine, unique, monkeypatch):
    env = need("LETHE_LIVE_MEM0_API_KEY")
    monkeypatch.setenv("M0_KEY", env["LETHE_LIVE_MEM0_API_KEY"])
    user = f"lethe-live-{unique}"
    headers = {"Authorization": f"Token {env['LETHE_LIVE_MEM0_API_KEY']}"}
    with httpx.Client(base_url="https://api.mem0.ai", headers=headers, timeout=60) as c:
        msgs = [{"role": "user", "content": "I live in Pune and I am allergic to peanuts."}]
        c.post("/v1/memories/", json={"messages": msgs, "user_id": user}).raise_for_status()

        def memories():
            data = c.get("/v1/memories/", params={"user_id": user}).json()
            items = data.get("results", data) if isinstance(data, dict) else data
            return [m["id"] for m in items or []]

        try:
            assert wait_until(lambda: len(memories()) > 0), "Mem0 never stored a memory"
            engine, tenant, signer = live_engine(
                StoreConfig(name="memory", type="mem0", api_key_env="M0_KEY", verify_attempts=10,
                            verify_delay_seconds=3)
            )
            job = engine.delete_subject(tenant, user)  # nothing tracked: discovery finds them
            assert job["status"] == "completed", job
            assert job["stores"][0]["untracked_found"] >= 1
            assert memories() == []
            assert_receipt(engine, tenant, signer, job)
        finally:
            c.delete("/v1/memories/", params={"user_id": user})
