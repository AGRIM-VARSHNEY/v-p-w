"""Settings, tenants and data stores, loaded from a YAML file.

A *tenant* is one customer of Lethe (one AI startup). Each tenant lists the
*stores* where its users' data can end up: vector databases, AI memory,
LLM traces, provider file storage, SQL tables, backups.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field


class StoreConfig(BaseModel):
    # Connector-specific options (url, collection, api_key_env, ...) are kept as extras.
    model_config = ConfigDict(extra="allow")

    name: str
    type: str
    description: str | None = None
    # Tracked records older than this are deleted by the retention job.
    retention_days: float | None = None
    # Some stores (traces, serverless vector DBs) delete eventually, not
    # instantly. Verification is retried this many times before giving up.
    verify_attempts: int = 3
    verify_delay_seconds: float = 2.0

    def option(self, key: str, default: Any = None) -> Any:
        return (self.model_extra or {}).get(key, default)


class TenantConfig(BaseModel):
    id: str
    # Keys the tenant's app sends in the X-Lethe-Key header.
    # TODO(prod): store only hashes of these.
    api_keys: list[str] = Field(default_factory=list)
    stores: list[StoreConfig] = Field(default_factory=list)

    def store(self, name: str) -> StoreConfig | None:
        for s in self.stores:
            if s.name == name:
                return s
        return None


class Settings(BaseModel):
    database_path: str = "lethe.db"
    # Ed25519 key that signs deletion receipts. Generated on first run if missing.
    signing_key_path: str = "lethe_signing_key.pem"
    issuer: str = "lethe"
    tenants: list[TenantConfig] = Field(default_factory=list)

    def tenant_by_key(self, key: str | None) -> TenantConfig | None:
        if not key:
            return None
        for tenant in self.tenants:
            if key in tenant.api_keys:
                return tenant
        return None

    def tenant_by_id(self, tenant_id: str) -> TenantConfig | None:
        for tenant in self.tenants:
            if tenant.id == tenant_id:
                return tenant
        return None


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    path = path or os.environ.get("LETHE_CONFIG")
    if not path:
        return Settings()
    data = yaml.safe_load(Path(path).read_text()) or {}
    return Settings.model_validate(data)
