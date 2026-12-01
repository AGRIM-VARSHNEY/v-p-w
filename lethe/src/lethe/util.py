from __future__ import annotations

import hashlib
import time
import uuid
from datetime import datetime, timezone


def subject_ref(tenant_id: str, subject_id: str) -> str:
    """Pseudonymous reference to a data subject.

    Lethe stores this hash, never the raw subject id, so its own database is not
    a list of who your users are. Anyone who knows the subject id can recompute
    it to check that a receipt is about them.
    """
    digest = hashlib.sha256(f"lethe:v1:{tenant_id}:{subject_id}".encode()).hexdigest()
    return f"sha256:{digest}"


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def now() -> float:
    return time.time()


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DAY = 86400.0
