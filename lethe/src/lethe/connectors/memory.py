"""In-process store, for the demo and tests. Behaves like a vector store with metadata."""

from __future__ import annotations

import threading
from typing import ClassVar

from .base import Capability, Connector, Outcome, Presence

_STORES: dict[str, dict[str, dict]] = {}
_LOCK = threading.Lock()


def memory_store(name: str) -> dict[str, dict]:
    """The shared dict behind a memory store: {record_id: {"subject_id": ..., ...}}."""
    with _LOCK:
        return _STORES.setdefault(name, {})


def reset_memory_stores() -> None:
    with _LOCK:
        _STORES.clear()


class MemoryConnector(Connector):
    type = "memory"
    default_capabilities: ClassVar = frozenset(
        {Capability.DELETE, Capability.VERIFY, Capability.DISCOVER, Capability.DELETE_SUBJECT}
    )

    @property
    def data(self) -> dict[str, dict]:
        return memory_store(self.opt("store_key", self.name))

    @property
    def subject_field(self) -> str:
        return self.opt("subject_field", "subject_id")

    def delete(self, record_ids):
        out = {}
        for rid in record_ids:
            out[rid] = Outcome.DELETED if self.data.pop(rid, None) is not None else Outcome.NOT_FOUND
        return out

    def verify(self, record_ids):
        return {rid: Presence.PRESENT if rid in self.data else Presence.GONE for rid in record_ids}

    def discover(self, subject_id):
        return [rid for rid, meta in list(self.data.items()) if meta.get(self.subject_field) == subject_id]

    def delete_subject(self, subject_id):
        ids = self.discover(subject_id)
        for rid in ids:
            self.data.pop(rid, None)
        return len(ids)
