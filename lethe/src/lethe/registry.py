"""Tenants: from the config file (single-server setups) and from the database (hosted).

Hosted tenants are created through the admin API. Their API keys are stored
only as SHA-256 hashes (keys are long random values, so a fast hash is safe),
their store credentials are encrypted with the master key, and their store
configs are held to rules that keep them away from the server itself: no
environment-variable or file-path options, no sqlite/memory stores, and only
public https endpoints.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets as pysecrets
from typing import Callable

from .config import NotifyConfig, Settings, StoreConfig, TenantConfig
from .connectors import ConnectorError, build_connector
from .crypto import SecretBox
from .ledger import Ledger
from .netguard import BlockedAddress, NetGuard, check_url

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
KEY_PREFIX = "lk_"


class RegistryError(ValueError):
    pass


class Conflict(RegistryError):
    pass


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class TenantRegistry:
    def __init__(self, settings: Settings, ledger: Ledger, box: SecretBox):
        self.settings = settings
        self.ledger = ledger
        self.box = box

    # lookup -----------------------------------------------------------------

    def by_key(self, key: str | None) -> TenantConfig | None:
        if not key:
            return None
        for tenant in self.settings.tenants:
            if any(hmac.compare_digest(key, k) for k in tenant.api_keys):
                return tenant
        if key.startswith(KEY_PREFIX):
            tenant_id = self.ledger.tenant_for_key_hash(hash_key(key))
            if tenant_id:
                return self.by_id(tenant_id)
        return None

    def by_id(self, tenant_id: str) -> TenantConfig | None:
        tenant = self.settings.tenant_by_id(tenant_id)
        if tenant is not None:
            return tenant
        row = self.ledger.get_tenant_row(tenant_id)
        if row is None or row["disabled"]:
            return None
        return self._from_row(row)

    def all_ids(self) -> list[str]:
        ids = [t.id for t in self.settings.tenants]
        ids += [r["id"] for r in self.ledger.list_tenant_rows() if not r["disabled"]]
        return ids

    @staticmethod
    def _from_row(row: dict) -> TenantConfig:
        import json

        config = json.loads(row["config"])
        return TenantConfig(id=row["id"], name=row["name"], managed=True,
                            stores=[StoreConfig(**s) for s in config.get("stores", [])],
                            notify=NotifyConfig(**config["notify"]) if config.get("notify") else None)

    def guard_for(self, tenant: TenantConfig) -> NetGuard:
        hosted = self.settings.hosted
        return NetGuard(enabled=tenant.managed and not hosted.allow_private_network, allow_http=hosted.allow_http)

    def secret_lookup(self, tenant: TenantConfig) -> Callable[[str], str | None]:
        return lambda name: self.get_secret(tenant.id, name)

    # tenants (admin) ------------------------------------------------------------

    def create_tenant(self, tenant_id: str, name: str | None = None) -> tuple[TenantConfig, str]:
        if not _ID.match(tenant_id):
            raise RegistryError("tenant id: 2-63 chars, lowercase letters, digits, '-' or '_'")
        if self.settings.tenant_by_id(tenant_id) is not None or not self.ledger.insert_tenant(tenant_id, name, {}):
            raise Conflict(f"tenant '{tenant_id}' already exists")
        key = self.create_key(tenant_id, "initial")
        return self.by_id(tenant_id), key

    def list_tenants(self) -> list[dict]:
        out = [{"id": t.id, "name": t.name, "source": "config-file", "disabled": False, "stores": len(t.stores)}
               for t in self.settings.tenants]
        for r in self.ledger.list_tenant_rows():
            t = self._from_row(r)
            out.append({"id": t.id, "name": t.name, "source": "hosted", "disabled": bool(r["disabled"]),
                        "stores": len(t.stores), "created_at": r["created_at"]})
        return out

    def _managed_row(self, tenant_id: str) -> dict:
        if self.settings.tenant_by_id(tenant_id) is not None:
            raise Conflict(f"tenant '{tenant_id}' is defined in the config file; edit the file instead")
        row = self.ledger.get_tenant_row(tenant_id)
        if row is None:
            raise KeyError(tenant_id)
        return row

    def set_disabled(self, tenant_id: str, disabled: bool) -> None:
        self._managed_row(tenant_id)
        self.ledger.update_tenant(tenant_id, disabled=disabled)

    def rename(self, tenant_id: str, name: str) -> None:
        self._managed_row(tenant_id)
        self.ledger.update_tenant(tenant_id, name=name)

    # keys ----------------------------------------------------------------------

    def create_key(self, tenant_id: str, label: str | None = None) -> str:
        self._managed_row(tenant_id)
        key = KEY_PREFIX + pysecrets.token_urlsafe(32)
        self.ledger.insert_api_key(hash_key(key), tenant_id, key[:12], label)
        return key  # shown once; only the hash is kept

    def list_keys(self, tenant_id: str) -> list[dict]:
        self._managed_row(tenant_id)
        return self.ledger.list_api_keys(tenant_id)

    def revoke_key(self, tenant_id: str, prefix: str) -> bool:
        self._managed_row(tenant_id)
        return self.ledger.revoke_api_key(tenant_id, prefix) > 0

    # stores & notify (tenant self-service) ---------------------------------------

    def _config(self, tenant_id: str) -> dict:
        import json

        return json.loads(self._managed_row(tenant_id)["config"])

    def validate_store(self, cfg: StoreConfig) -> None:
        hosted = self.settings.hosted
        if not _NAME.match(cfg.name):
            raise RegistryError("store name: letters, digits, '.', '-', '_' (max 64)")
        if cfg.type not in hosted.allowed_store_types:
            raise RegistryError(f"store type '{cfg.type}' is not available here (allowed: "
                                f"{', '.join(hosted.allowed_store_types)})")
        extras = cfg.model_extra or {}
        for key in extras:
            if key.endswith("_env") or key in ("path", "store_key"):
                raise RegistryError(f"option '{key}' is not allowed for hosted stores; "
                                    f"store credentials with PUT /v1/config/secrets and use '<option>_secret'")
        try:
            conn = build_connector(cfg)
            conn.capabilities  # noqa: B018 - validates options such as capability names
        except ConnectorError as exc:
            raise RegistryError(str(exc)) from exc
        url = extras.get("url")
        if url and not hosted.allow_private_network:
            try:
                check_url(str(url), allow_http=hosted.allow_http)
            except BlockedAddress as exc:
                raise RegistryError(str(exc)) from exc

    def put_store(self, tenant_id: str, cfg: StoreConfig) -> None:
        config = self._config(tenant_id)
        self.validate_store(cfg)
        stores = [s for s in config.get("stores", []) if s["name"] != cfg.name]
        if len(stores) >= self.settings.hosted.max_stores_per_tenant:
            raise RegistryError("too many stores for this tenant")
        stores.append(cfg.model_dump(exclude_none=True))
        config["stores"] = stores
        self.ledger.update_tenant(tenant_id, config=config)

    def delete_store(self, tenant_id: str, name: str) -> bool:
        config = self._config(tenant_id)
        before = len(config.get("stores", []))
        config["stores"] = [s for s in config.get("stores", []) if s["name"] != name]
        self.ledger.update_tenant(tenant_id, config=config)
        return len(config["stores"]) < before

    def put_notify(self, tenant_id: str, notify: NotifyConfig | None) -> None:
        config = self._config(tenant_id)
        if notify is not None:
            if notify.webhook_signing_key_env:
                raise RegistryError("use webhook_signing_key_secret (a stored secret) for hosted tenants")
            if notify.webhook_url and not self.settings.hosted.allow_private_network:
                try:
                    check_url(notify.webhook_url, allow_http=self.settings.hosted.allow_http)
                except BlockedAddress as exc:
                    raise RegistryError(str(exc)) from exc
        config["notify"] = notify.model_dump(exclude_none=True) if notify else None
        self.ledger.update_tenant(tenant_id, config=config)

    # secrets ---------------------------------------------------------------------

    def put_secret(self, tenant_id: str, name: str, value: str) -> None:
        if not _NAME.match(name):
            raise RegistryError("secret name: letters, digits, '.', '-', '_' (max 64)")
        if self.settings.tenant_by_id(tenant_id) is None:
            self._managed_row(tenant_id)
        self.ledger.put_secret(tenant_id, name, self.box.encrypt(value))

    def get_secret(self, tenant_id: str, name: str) -> str | None:
        enc = self.ledger.get_secret(tenant_id, name)
        return self.box.decrypt(enc) if enc else None

    def list_secrets(self, tenant_id: str) -> list[dict]:
        return self.ledger.list_secrets(tenant_id)  # names and dates only, never values

    def delete_secret(self, tenant_id: str, name: str) -> bool:
        return self.ledger.delete_secret(tenant_id, name) > 0

    def secrets_version(self, tenant_id: str) -> float:
        return self.ledger.secrets_version(tenant_id)
