"""Builds the full set of Lethe components the same way for the API server, the
standalone worker and the CLI, so they can't drift apart."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import httpx

from .config import Settings
from .crypto import SecretBox
from .engine import Lethe
from .ledger import Ledger
from .notify import Notifier
from .receipts import Signer
from .registry import TenantRegistry
from .worker import Worker


@dataclass
class Runtime:
    settings: Settings
    ledger: Ledger
    signer: Signer
    box: SecretBox
    registry: TenantRegistry
    notifier: Notifier
    engine: Lethe
    worker: Worker

    def close(self) -> None:
        self.worker.stop()
        self.engine.close()
        self.ledger.close()


def build_runtime(
    settings: Settings,
    transport: httpx.BaseTransport | None = None,
    signer: Signer | None = None,
    box: SecretBox | None = None,
    sleep: Callable[[float], None] | None = None,
    smtp_factory=None,
) -> Runtime:
    ledger = Ledger(settings.database_target)
    signer = signer or Signer.load_or_create(settings.signing_key_path)
    box = box or SecretBox.load_or_create(settings.master_key_path)
    registry = TenantRegistry(settings, ledger, box)
    notifier = Notifier(settings, transport=transport, smtp_factory=smtp_factory, registry=registry)
    kwargs = {"sleep": sleep} if sleep else {}
    engine = Lethe(settings, ledger, signer, transport=transport, box=box, notifier=notifier, registry=registry,
                   **kwargs)
    worker = Worker(engine, registry.all_ids)
    return Runtime(settings, ledger, signer, box, registry, notifier, engine, worker)
