"""Live test against a real Langfuse (self-hosted via live/docker-compose.yml, or Langfuse Cloud)."""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from lethe.config import StoreConfig

from .conftest import assert_receipt, need, run_until_final

pytestmark = pytest.mark.live


@pytest.fixture
def langfuse(monkeypatch):
    env = need("LETHE_LIVE_LANGFUSE_URL", "LETHE_LIVE_LANGFUSE_PUBLIC_KEY", "LETHE_LIVE_LANGFUSE_SECRET_KEY")
    monkeypatch.setenv("LF_PUB", env["LETHE_LIVE_LANGFUSE_PUBLIC_KEY"])
    monkeypatch.setenv("LF_SEC", env["LETHE_LIVE_LANGFUSE_SECRET_KEY"])
    url = env["LETHE_LIVE_LANGFUSE_URL"].rstrip("/")
    auth = (env["LETHE_LIVE_LANGFUSE_PUBLIC_KEY"], env["LETHE_LIVE_LANGFUSE_SECRET_KEY"])
    with httpx.Client(base_url=url, auth=auth, timeout=30) as c:
        yield c, url


def ingest(c: httpx.Client, user: str, trace_id: str) -> None:
    ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    event = {
        "id": str(uuid.uuid4()),
        "timestamp": ts,
        "type": "trace-create",
        "body": {"id": trace_id, "name": "chat", "userId": user, "timestamp": ts,
                 "input": f"question from {user}", "output": "answer"},
    }
    r = c.post("/api/public/ingestion", json={"batch": [event]})
    assert r.status_code in (200, 207), r.text
    assert not r.json().get("errors"), r.text


def traces_for(c: httpx.Client, user: str) -> set[str]:
    data = c.get("/api/public/traces", params={"userId": user, "limit": 100}).json()
    return {t["id"] for t in data.get("data", [])}


def wait_until(predicate, timeout: float = 90, step: float = 2) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def test_langfuse_live(langfuse, live_engine, unique):
    c, url = langfuse
    priya, rahul = f"priya-{unique}", f"rahul-{unique}"
    p_ids = [f"lethe-{unique}-p{i}" for i in range(3)]
    r_id = f"lethe-{unique}-r0"
    for tid in p_ids:
        ingest(c, priya, tid)
    ingest(c, rahul, r_id)
    assert wait_until(lambda: traces_for(c, priya) == set(p_ids) and traces_for(c, rahul) == {r_id}), \
        "traces never became visible"

    # Langfuse applies trace deletions asynchronously (~1-2 minutes when tested),
    # so the store gets a background verification window instead of a long inline wait.
    engine, tenant, signer = live_engine(
        StoreConfig(name="traces", type="langfuse", url=url, public_key_env="LF_PUB", secret_key_env="LF_SEC",
                    verify_attempts=2, verify_delay_seconds=1, verify_window_seconds=600),
        verify_poll_seconds=5,
    )
    engine.track(tenant, priya, "traces", [p_ids[0]])  # the other two were never tracked

    job = engine.delete_subject(tenant, priya)
    assert job["status"] in ("verifying", "completed"), job
    started = time.time()
    job = run_until_final(engine, job)
    print(f"\nLangfuse deletion verified {time.time() - started:.0f}s after the first pass")
    s = job["stores"][0]
    assert job["status"] == "completed", job
    assert s["untracked_found"] == 2 and s["still_present"] == 0 and s["verified_gone"] == 3
    assert traces_for(c, priya) == set()
    assert traces_for(c, rahul) == {r_id}
    assert_receipt(engine, tenant, signer, job)

    run_until_final(engine, engine.delete_subject(tenant, rahul))  # clean up
