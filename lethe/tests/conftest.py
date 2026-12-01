from __future__ import annotations

import pytest

from lethe.config import JobSettings, Settings, StoreConfig, TenantConfig
from lethe.connectors import reset_memory_stores
from lethe.engine import Lethe
from lethe.ledger import Ledger
from lethe.receipts import Signer

from .fakes import FakeCloud

FAST = {"verify_attempts": 1, "verify_delay_seconds": 0}


class Clock:
    """A clock tests can move forward, so retries and backoffs need no real waiting."""

    def __init__(self, start: float = 1_800_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> float:
        self.t += seconds
        return self.t


def store(name: str, type_: str = "memory", **kw) -> StoreConfig:
    return StoreConfig(name=name, type=type_, **{**FAST, **kw})


@pytest.fixture(autouse=True)
def _clean_memory_stores():
    reset_memory_stores()
    yield
    reset_memory_stores()


@pytest.fixture
def cloud() -> FakeCloud:
    return FakeCloud()


@pytest.fixture
def signer() -> Signer:
    return Signer.generate()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_engine(cloud, signer, clock):
    engines: list[Lethe] = []

    def _make(*stores: StoreConfig, tenant_id: str = "acme", notifier=None, notify=None,
              **job_settings) -> tuple[Lethe, TenantConfig]:
        tenant = TenantConfig(id=tenant_id, api_keys=["key"], stores=list(stores), notify=notify)
        settings = Settings(tenants=[tenant], jobs=JobSettings(**job_settings))
        sleeps: list[float] = []
        engine = Lethe(settings, Ledger(":memory:"), signer, transport=cloud.transport, sleep=sleeps.append,
                       clock=clock, notifier=notifier)
        engine.sleeps = sleeps  # type: ignore[attr-defined]
        engines.append(engine)
        return engine, tenant

    yield _make
    for e in engines:
        e.close()
        e.ledger.close()
