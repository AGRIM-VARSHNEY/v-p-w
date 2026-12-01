"""What a connector to a data store must do.

Every connector can *delete* records by id. Most can also:
* verify  - check, independently of the delete call, that each record is gone
* discover - find records tagged with a subject that were never tracked
             (catches places where the app forgot to call `track`)
* delete_subject - delete everything tagged with a subject in one call
"""

from __future__ import annotations

import os
from abc import ABC
from enum import Enum
from typing import Callable, ClassVar

import httpx

from ..config import StoreConfig
from ..netguard import OPEN, BlockedAddress, NetGuard

SecretLookup = Callable[[str], "str | None"]


class Capability(str, Enum):
    DELETE = "delete"
    VERIFY = "verify"
    DISCOVER = "discover"
    DELETE_SUBJECT = "delete_subject"


class Outcome(str, Enum):
    DELETED = "deleted"
    NOT_FOUND = "not_found"  # already gone: counts as deleted
    ERROR = "error"


class Presence(str, Enum):
    GONE = "gone"
    PRESENT = "present"
    UNKNOWN = "unknown"


class ConnectorError(Exception):
    """The store could not be reached or refused the request."""


class Connector(ABC):
    type: ClassVar[str] = "base"
    default_capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.DELETE})

    def __init__(self, config: StoreConfig, transport: httpx.BaseTransport | None = None,
                 secrets: SecretLookup | None = None, guard: NetGuard = OPEN):
        self.config = config
        self.name = config.name
        self.transport = transport
        self.secrets = secrets  # the tenant's encrypted secret store
        self.guard = guard

    @property
    def capabilities(self) -> frozenset[Capability]:
        return self.default_capabilities

    def can(self, cap: Capability) -> bool:
        return cap in self.capabilities

    # helpers ---------------------------------------------------------------

    def opt(self, key: str, default=None, required: bool = False):
        value = self.config.option(key, default)
        if required and value in (None, ""):
            raise ConnectorError(f"store '{self.name}' ({self.type}) is missing required option '{key}'")
        return value

    def secret(self, option: str = "api_key_env", required: bool = True) -> str | None:
        """Look up a secret the config refers to by name, never by value.

        `<x>_secret: name` reads the tenant's encrypted secret store (hosted mode);
        `<x>_env: VAR` reads an environment variable (config-file tenants only).
        """
        base = option[: -len("_env")] if option.endswith("_env") else option
        vault_name = self.opt(f"{base}_secret")
        if vault_name:
            value = self.secrets(vault_name) if self.secrets else None
            if not value and required:
                raise ConnectorError(f"secret '{vault_name}' (for store '{self.name}') is not set")
            return value
        env_name = self.opt(option)
        if not env_name:
            if required:
                raise ConnectorError(
                    f"store '{self.name}' needs '{base}_secret' (a stored secret) or '{option}' (an environment variable)"
                )
            return None
        value = os.environ.get(env_name)
        if not value and required:
            raise ConnectorError(f"environment variable {env_name} (for store '{self.name}') is not set")
        return value

    def describe_verification(self) -> str:
        parts = []
        if self.can(Capability.VERIFY):
            parts.append("each record re-fetched by id after deletion")
        if self.can(Capability.DISCOVER):
            parts.append("store searched for any remaining records tagged with the subject")
        return "; ".join(parts) or "not verifiable: deletion calls succeeded but the store can't be re-checked"

    def check_config(self) -> None:
        """Raise ConnectorError if required options or secrets are missing. Makes no network calls."""

    @staticmethod
    def normalize_id(record_id: str) -> str:
        """The store's canonical spelling of an id, so ids written one way and reported
        back another (e.g. UUIDs with or without dashes) are recognised as the same record."""
        return record_id

    # operations ------------------------------------------------------------

    def delete(self, record_ids: list[str]) -> dict[str, Outcome]:
        raise NotImplementedError

    def verify(self, record_ids: list[str]) -> dict[str, Presence]:
        return {rid: Presence.UNKNOWN for rid in record_ids}

    def discover(self, subject_id: str) -> list[str]:
        raise NotImplementedError

    def delete_subject(self, subject_id: str) -> int | None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class HTTPConnector(Connector):
    """Base for connectors that talk to a store's REST API."""

    timeout: float = 30.0

    def __init__(self, config: StoreConfig, transport: httpx.BaseTransport | None = None,
                 secrets: SecretLookup | None = None, guard: NetGuard = OPEN):
        super().__init__(config, transport, secrets, guard)
        self._client: httpx.Client | None = None

    def base_url(self) -> str:
        return self.opt("url", required=True).rstrip("/")

    def headers(self) -> dict[str, str]:
        return {}

    def auth(self) -> httpx.Auth | tuple[str, str] | None:
        return None

    def check_config(self) -> None:
        self.base_url()
        self.headers()
        self.auth()

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            try:
                self.guard.url(self.base_url())
            except BlockedAddress as exc:
                raise ConnectorError(f"store '{self.name}': {exc}") from exc
            self._client = httpx.Client(
                base_url=self.base_url(),
                headers=self.headers(),
                auth=self.auth(),
                transport=self.transport,
                timeout=self.timeout,
            )
        return self._client

    def request(self, method: str, path: str, ok_statuses: tuple[int, ...] = (), **kwargs) -> httpx.Response:
        try:
            resp = self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ConnectorError(f"{self.type} store '{self.name}': {type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400 and resp.status_code not in ok_statuses:
            raise ConnectorError(
                f"{self.type} store '{self.name}': {method} {path} returned {resp.status_code}: {resp.text[:200]}"
            )
        return resp

    def close(self) -> None:
        if self._client is not None:
            self._client.close()


def chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]
