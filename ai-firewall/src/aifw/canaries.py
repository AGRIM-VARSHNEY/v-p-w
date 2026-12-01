"""Minting and looking up canary tokens (kept in memory, persisted in the store)."""

from __future__ import annotations

import re
import secrets
import threading
import time

from .store import CanaryRecord, Store

_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"  # base32, lowercase
_TOKEN_CHARS = 16  # 80 bits: collisions and guessing are not a concern


class CanaryRegistry:
    def __init__(self, store: Store, prefix: str = "ref_"):
        self.store = store
        self.prefix = prefix
        self.pattern = re.compile(re.escape(prefix) + "[a-z2-7]{%d}" % _TOKEN_CHARS)
        self._lock = threading.Lock()
        self._by_token: dict[str, CanaryRecord] = {r.token: r for r in store.all_canaries()}

    def mint(self, tenant_id: str, kind: str, scope: str | None = None, label: str | None = None) -> CanaryRecord:
        if kind not in ("system", "data"):
            raise ValueError("kind must be 'system' or 'data'")
        if kind == "data" and not scope:
            raise ValueError("data canaries need a scope (the end-user or workspace that owns the data)")
        token = self.prefix + "".join(secrets.choice(_ALPHABET) for _ in range(_TOKEN_CHARS))
        rec = CanaryRecord(token, tenant_id, kind, scope, label, time.time())
        self.store.add_canary(rec)
        with self._lock:
            self._by_token[token] = rec
        return rec

    def lookup(self, tenant_id: str, token: str) -> CanaryRecord | None:
        rec = self._by_token.get(token)
        if rec is None or rec.tenant_id != tenant_id:
            return None
        return rec
