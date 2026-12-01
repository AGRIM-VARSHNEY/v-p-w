"""Background worker: runs queued deletions, retries, background verification and scheduled retention.

Runs inside the API server by default (jobs.run_worker), or on its own with
`lethe worker`, so several workers can share one Postgres database: jobs are
claimed atomically, so no job runs twice.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable

from .engine import Lethe

log = logging.getLogger("lethe")

STALE_AFTER_SECONDS = 15 * 60


class Worker:
    def __init__(self, engine: Lethe, tenant_ids: Callable[[], list[str]]):
        self.engine = engine
        self.tenant_ids = tenant_ids
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self, at: float | None = None) -> dict:
        at = at if at is not None else self.engine.clock()
        requeued = self.engine.ledger.requeue_stale(older_than=at - STALE_AFTER_SECONDS, due_at=at)
        jobs = self.engine.run_due_jobs(at)
        retention = self.engine.run_scheduled_retention(self.tenant_ids(), at)
        return {"jobs": jobs, "retention": retention, "requeued": requeued}

    def _loop(self) -> None:
        poll = self.engine.settings.jobs.worker_poll_seconds
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                log.exception("worker iteration failed")
            self._stop.wait(poll)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="lethe-worker", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
