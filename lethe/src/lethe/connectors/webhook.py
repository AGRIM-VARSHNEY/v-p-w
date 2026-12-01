"""Any custom store, through endpoints the startup implements in its own backend.

Lethe POSTs JSON to:
  {url}/delete          {"record_ids": [...]}  -> {"results": {"<id>": "deleted" | "not_found" | "error"}}
  {url}/verify          {"record_ids": [...]}  -> {"results": {"<id>": "gone" | "present"}}
  {url}/discover        {"subject_id": "..."}  -> {"record_ids": [...]}
  {url}/delete_subject  {"subject_id": "..."}  -> {"deleted": <int>}

Every request carries X-Lethe-Timestamp and X-Lethe-Signature:
  hex(HMAC-SHA256(secret, f"{timestamp}.{body}"))
so the backend can reject requests that don't come from Lethe.

Options: url, signing_key_env, capabilities (list; default [delete, verify]).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

from .base import Capability, ConnectorError, HTTPConnector, Outcome, Presence, chunks


def sign_webhook(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_webhook_signature(secret: str, timestamp: str, body: bytes, signature: str, max_age: float = 300) -> bool:
    """Helper for the startup's backend to check incoming Lethe requests."""
    try:
        if abs(time.time() - float(timestamp)) > max_age:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(sign_webhook(secret, timestamp, body), signature)


class WebhookConnector(HTTPConnector):
    type = "webhook"

    @property
    def capabilities(self):
        names = self.opt("capabilities", ["delete", "verify"])
        try:
            return frozenset(Capability(n) for n in names) | {Capability.DELETE}
        except ValueError as exc:
            raise ConnectorError(f"store '{self.name}': unknown capability in {names}") from exc

    def check_config(self) -> None:
        super().check_config()
        self.secret("signing_key_env")
        self.capabilities  # noqa: B018 - validates capability names

    def _post(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload).encode()
        ts = str(int(time.time()))
        headers = {"content-type": "application/json", "x-lethe-timestamp": ts,
                   "x-lethe-signature": sign_webhook(self.secret("signing_key_env"), ts, body)}
        data = self.request("POST", path, content=body, headers=headers).json()
        if not isinstance(data, dict):
            raise ConnectorError(f"webhook store '{self.name}': {path} returned non-object JSON")
        return data

    def delete(self, record_ids):
        out = {}
        for batch in chunks(list(record_ids), 500):
            results = self._post("/delete", {"record_ids": batch}).get("results") or {}
            for rid in batch:
                try:
                    out[rid] = Outcome(results.get(rid, "error"))
                except ValueError:
                    out[rid] = Outcome.ERROR
        return out

    def verify(self, record_ids):
        out = {}
        for batch in chunks(list(record_ids), 500):
            results = self._post("/verify", {"record_ids": batch}).get("results") or {}
            for rid in batch:
                try:
                    out[rid] = Presence(results.get(rid, "unknown"))
                except ValueError:
                    out[rid] = Presence.UNKNOWN
        return out

    def discover(self, subject_id):
        return [str(r) for r in self._post("/discover", {"subject_id": subject_id}).get("record_ids") or []]

    def delete_subject(self, subject_id):
        return self._post("/delete_subject", {"subject_id": subject_id}).get("deleted")
