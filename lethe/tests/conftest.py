from __future__ import annotations

import pytest

from lethe.config import Settings, StoreConfig, TenantConfig
from lethe.connectors import reset_memory_stores
from lethe.engine import Lethe
from lethe.ledger import Ledger
from lethe.receipts import Signer

from .fakes import FakeCloud

FAST = {"verify_attempts": 1, "verify_delay_seconds": 0}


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
def make_engine(cloud, signer):
    engines: list[Lethe] = []

    def _make(*stores: StoreConfig, tenant_id: str = "acme") -> tuple[Lethe, TenantConfig]:
        tenant = TenantConfig(id=tenant_id, api_keys=["key"], stores=list(stores))
        settings = Settings(tenants=[tenant])
        sleeps: list[float] = []
        engine = Lethe(settings, Ledger(":memory:"), signer, transport=cloud.transport, sleep=sleeps.append)
        engine.sleeps = sleeps  # type: ignore[attr-defined]
        engines.append(engine)
        return engine, tenant

    yield _make
    for e in engines:
        e.close()
        e.ledger.close()
