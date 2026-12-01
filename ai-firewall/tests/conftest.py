from __future__ import annotations

import json
from typing import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from aifw.app import create_app
from aifw.canaries import CanaryRegistry
from aifw.config import Policy, Settings, TenantConfig, Upstreams
from aifw.detectors import default_detectors
from aifw.engine import Engine
from aifw.models import Direction, ScanContext
from aifw.store import Store

TENANT_KEY = "test-key"
ADMIN_KEY = "admin-key"


@pytest.fixture
def registry() -> CanaryRegistry:
    return CanaryRegistry(Store(":memory:"))


@pytest.fixture
def engine(registry: CanaryRegistry) -> Engine:
    return Engine(default_detectors(registry))


@pytest.fixture
def policy() -> Policy:
    return Policy()


def ctx(direction: str = "input", role: str = "user", **kw) -> ScanContext:
    return ScanContext(direction=Direction(direction), tenant_id="t1", role=role, **kw)


class Upstream:
    """Fake LLM provider. Records requests and replies with a canned response."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply: Callable[[httpx.Request], httpx.Response] = lambda r: httpx.Response(500)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply(request)

    @property
    def last_json(self) -> dict:
        return json.loads(self.requests[-1].content)


def sse(events: list[tuple[str | None, object]]) -> bytes:
    out = []
    for name, data in events:
        payload = data if isinstance(data, str) else json.dumps(data)
        out.append((f"event: {name}\n" if name else "") + f"data: {payload}\n\n")
    return "".join(out).encode()


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def make_client(upstream: Upstream):
    clients: list[TestClient] = []

    def _make(**tenant_kw) -> TestClient:
        tenant = TenantConfig(id="t1", api_keys=[TENANT_KEY], **tenant_kw)
        settings = Settings(
            database_path=":memory:",
            admin_key=ADMIN_KEY,
            tenants=[tenant],
            upstreams=Upstreams(openai="https://openai.test", anthropic="https://anthropic.test"),
            stream_holdback=32,
        )
        client = TestClient(create_app(settings, transport=httpx.MockTransport(upstream.handler)))
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for c in clients:
        c.__exit__(None, None, None)
