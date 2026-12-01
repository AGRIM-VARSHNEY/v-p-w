from __future__ import annotations

import httpx

from ..config import StoreConfig
from ..netguard import OPEN, NetGuard
from .ai_services import LangfuseConnector, Mem0Connector, OpenAIFilesConnector
from .base import Capability, Connector, ConnectorError, Outcome, Presence, SecretLookup
from .manual import ManualConnector
from .memory import MemoryConnector, memory_store, reset_memory_stores
from .sql import PostgresConnector, SQLConnector
from .vectors import PineconeConnector, QdrantConnector
from .webhook import WebhookConnector, verify_webhook_signature

CONNECTOR_TYPES: dict[str, type[Connector]] = {
    c.type: c
    for c in (
        MemoryConnector,
        SQLConnector,
        PostgresConnector,
        QdrantConnector,
        PineconeConnector,
        OpenAIFilesConnector,
        LangfuseConnector,
        Mem0Connector,
        WebhookConnector,
        ManualConnector,
    )
}


def build_connector(config: StoreConfig, transport: httpx.BaseTransport | None = None,
                    secrets: SecretLookup | None = None, guard: NetGuard = OPEN) -> Connector:
    cls = CONNECTOR_TYPES.get(config.type)
    if cls is None:
        known = ", ".join(sorted(CONNECTOR_TYPES))
        raise ConnectorError(f"store '{config.name}': unknown type '{config.type}' (known: {known})")
    return cls(config, transport, secrets, guard)


__all__ = [
    "CONNECTOR_TYPES",
    "Capability",
    "Connector",
    "ConnectorError",
    "ManualConnector",
    "Outcome",
    "Presence",
    "build_connector",
    "memory_store",
    "reset_memory_stores",
    "verify_webhook_signature",
]
