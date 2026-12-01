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
    # instantly. Verification is first retried inline this many times...
    verify_attempts: int = 3
    verify_delay_seconds: float = 2.0
    # ...then, if records are still visible, re-checked in the background for
    # up to this long before the store counts as failed and the delete is retried.
    # (A self-hosted Langfuse took ~105 s to apply a trace delete in testing.)
    verify_window_seconds: float = 0

    def option(self, key: str, default: Any = None) -> Any:
        return (self.model_extra or {}).get(key, default)


FINAL_STATUSES = ["completed", "completed_with_exceptions", "partial", "failed"]


class NotifyConfig(BaseModel):
    """Where to send alerts when a deletion job finishes."""

    webhook_url: str | None = None
    # HMAC-signs the webhook body, like webhook stores: a stored secret's name
    # (hosted) or an environment variable (config-file tenants).
    webhook_signing_key_secret: str | None = None
    webhook_signing_key_env: str | None = None
    email_to: list[str] = Field(default_factory=list)
    events: list[str] = Field(default_factory=lambda: list(FINAL_STATUSES))


class SMTPSettings(BaseModel):
    host: str
    port: int = 587
    from_addr: str
    username_env: str | None = None
    password_env: str | None = None
    starttls: bool = True
    use_ssl: bool = False
    timeout_seconds: float = 20


class JobSettings(BaseModel):
    # Deletion passes per job before it is finalized as partial/failed.
    max_attempts: int = 5
    # Wait before pass 2, 3, ... (the last value repeats).
    retry_backoff_seconds: list[float] = Field(default_factory=lambda: [30, 120, 600, 1800, 7200])
    # How often stores in background verification are re-checked.
    verify_poll_seconds: float = 15
    worker_poll_seconds: float = 2
    # Run the retention job for every tenant this often (None = only on request).
    retention_interval_hours: float | None = 24
    run_worker: bool = True


class TenantConfig(BaseModel):
    id: str
    # Keys the tenant's app sends in the X-Lethe-Key header. Only for tenants in
    # the config file; hosted tenants get generated keys stored as hashes.
    api_keys: list[str] = Field(default_factory=list)
    stores: list[StoreConfig] = Field(default_factory=list)
    notify: NotifyConfig | None = None
    name: str | None = None
    # True for tenants created through the admin API (hosted mode): their
    # config lives in the database and is held to the hosted security rules.
    managed: bool = False

    def store(self, name: str) -> StoreConfig | None:
        for s in self.stores:
            if s.name == name:
                return s
        return None


HOSTED_STORE_TYPES = ["qdrant", "pinecone", "postgres", "mem0", "langfuse", "openai_files", "webhook", "manual"]


class HostedSettings(BaseModel):
    """Rules for tenants created through the admin API."""

    # Store types hosted tenants may add. sqlite/memory touch the server itself, so never.
    allowed_store_types: list[str] = Field(default_factory=lambda: list(HOSTED_STORE_TYPES))
    # Off by default: hosted tenants can only reach public https endpoints (no SSRF).
    allow_private_network: bool = False
    allow_http: bool = False
    max_stores_per_tenant: int = 50


class Settings(BaseModel):
    database_path: str = "lethe.db"
    # Postgres for hosted / multi-worker setups, e.g. postgresql://user:pass@host/db.
    # Overrides database_path. Can also come from LETHE_DATABASE_URL.
    database_url: str | None = None
    # Ed25519 key that signs deletion receipts. Generated on first run if missing.
    signing_key_path: str = "lethe_signing_key.pem"
    # Encrypts subject ids of queued jobs (and, in hosted mode, tenant secrets).
    # Or set LETHE_MASTER_KEY. Generated on first run if missing.
    master_key_path: str = "lethe_master.key"
    issuer: str = "lethe"
    tenants: list[TenantConfig] = Field(default_factory=list)
    jobs: JobSettings = Field(default_factory=JobSettings)
    smtp: SMTPSettings | None = None
    hosted: HostedSettings = Field(default_factory=HostedSettings)
    # Enables the /admin API (creating tenants and keys). Prefer LETHE_ADMIN_KEY
    # in the environment over writing it here.
    admin_key: str | None = None

    @property
    def database_target(self) -> str:
        return self.database_url or os.environ.get("LETHE_DATABASE_URL") or self.database_path

    @property
    def admin_key_value(self) -> str | None:
        return os.environ.get("LETHE_ADMIN_KEY") or self.admin_key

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
