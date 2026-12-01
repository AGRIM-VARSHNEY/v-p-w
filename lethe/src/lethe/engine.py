"""Deletion jobs, verification, retries, retention and coverage across a tenant's stores.

A deletion is a job that moves through:

    queued -> running -> completed | completed_with_exceptions          (receipt issued)
                      -> verifying  (a store deletes eventually: re-checked in the background)
                      -> retrying   (a store failed or kept data: another pass after a backoff)
                      -> partial | failed   (after max attempts; receipt issued, honestly)

The subject id is needed while a job runs (to search stores for untracked
copies). It is kept encrypted on the job and erased when the job finishes.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Callable

import httpx

from .config import Settings, StoreConfig, TenantConfig
from .connectors import Capability, Connector, ConnectorError, ManualConnector, Outcome, Presence, build_connector
from .crypto import SecretBox
from .ledger import PENDING_STATUSES, Ledger
from .netguard import OPEN
from .receipts import Signer, receipt_hash
from .util import DAY, iso, new_id, now, subject_ref

log = logging.getLogger("lethe")

STORE_DONE = {"ok", "no_data", "exception", "unverified"}
FINAL_JOB = {"completed", "completed_with_exceptions", "partial", "failed", "dry_run"}
_COUNTS = ("deleted", "already_gone", "untracked_found", "verified_gone")


class UnknownStore(ValueError):
    pass


class UnknownTenant(LookupError):
    pass


def proof_level(connector: Connector) -> str:
    """How strongly a deletion in this store can be proven."""
    if isinstance(connector, ManualConnector):
        return "manual"
    if connector.can(Capability.VERIFY) and connector.can(Capability.DISCOVER):
        return "proven"  # re-checked by id AND swept for untracked copies
    if connector.can(Capability.VERIFY):
        return "verified"  # re-checked by id only
    return "unverified"


def public_job(job: dict) -> dict:
    """A job as shown to API users: internal state (record ids) removed."""
    return {k: v for k, v in job.items() if not k.startswith("_")}


class Lethe:
    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        signer: Signer,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        box: SecretBox | None = None,
        notifier=None,
        clock: Callable[[], float] = now,
        registry=None,
    ):
        self.settings = settings
        self.ledger = ledger
        self.signer = signer
        self.transport = transport
        self.sleep = sleep
        self.box = box or SecretBox.generate()
        self.notifier = notifier
        self.clock = clock
        self.registry = registry  # hosted tenants, secrets and network rules
        self._tenant_resolver = registry.by_id if registry is not None else settings.tenant_by_id
        self._connectors: dict[tuple[str, str], tuple[str, Connector]] = {}
        self._lock = threading.Lock()

    def close(self) -> None:
        for _, c in self._connectors.values():
            c.close()

    def tenant(self, tenant_id: str) -> TenantConfig:
        tenant = self._tenant_resolver(tenant_id)
        if tenant is None:
            raise UnknownTenant(tenant_id)
        return tenant

    def connector(self, tenant: TenantConfig, cfg: StoreConfig) -> Connector:
        key = (tenant.id, cfg.name)
        if self.registry is not None:
            secrets = self.registry.secret_lookup(tenant)
            guard = self.registry.guard_for(tenant)
            version = self.registry.secrets_version(tenant.id)
        else:
            secrets, guard, version = None, OPEN, 0
        # Rebuilt when the store's config, the tenant's secrets or the network rules change.
        fingerprint = f"{cfg.model_dump_json()}|{version}|{guard.enabled}"
        with self._lock:
            cached = self._connectors.get(key)
            if cached is None or cached[0] != fingerprint:
                if cached:
                    cached[1].close()
                cached = (fingerprint, build_connector(cfg, self.transport, secrets, guard))
                self._connectors[key] = cached
            return cached[1]

    # tracking ----------------------------------------------------------------

    def track(self, tenant: TenantConfig, subject_id: str, store: str, record_ids: list[str],
              kind: str | None = None, retention_days: float | None = None) -> int:
        cfg = tenant.store(store)
        if cfg is None:
            known = ", ".join(s.name for s in tenant.stores) or "none configured"
            raise UnknownStore(f"unknown store '{store}' (known: {known})")
        days = retention_days if retention_days is not None else cfg.retention_days
        expires_at = now() + days * DAY if days else None
        ids = [str(r) for r in record_ids]
        return self.ledger.track(tenant.id, subject_ref(tenant.id, subject_id), store, ids, kind, expires_at)

    def subject_map(self, tenant: TenantConfig, subject_id: str, discover: bool = False) -> dict:
        """Where this subject's data is, per store. With discover=True, also asks
        each store directly and reports copies that were never tracked."""
        active = self.ledger.active_records(tenant.id, subject_ref(tenant.id, subject_id))
        stores = []
        for cfg in tenant.stores:
            records = active.get(cfg.name, [])
            entry: dict = {
                "store": cfg.name,
                "type": cfg.type,
                "tracked_records": len(records),
                "kinds": sorted({r.kind for r in records if r.kind}),
                "oldest": iso(min((r.created_at for r in records), default=None)),
            }
            if discover:
                try:
                    conn = self.connector(tenant, cfg)
                    if conn.can(Capability.DISCOVER):
                        found = set(conn.discover(subject_id))
                        entry["found_in_store"] = len(found)
                        entry["untracked_copies"] = len(found - {r.record_id for r in records})
                except ConnectorError as exc:
                    entry["error"] = str(exc)
            stores.append(entry)
        for name, records in active.items():
            if tenant.store(name) is None:
                stores.append({"store": name, "type": None, "tracked_records": len(records),
                               "error": "store has tracked records but is not configured"})
        return {"subject_ref": subject_ref(tenant.id, subject_id), "stores": stores,
                "total_tracked_records": sum(len(v) for v in active.values())}

    # deletion jobs -------------------------------------------------------------

    def delete_subject(self, tenant: TenantConfig, subject_id: str, requested_by: str | None = None,
                       reason: str | None = None, dry_run: bool = False, wait: bool = True) -> dict:
        """Start a deletion. With wait=True the first pass runs now; anything that
        needs more time (slow stores, retries) continues in the background worker."""
        started = self.clock()
        job = {
            "id": new_id("del"),
            "kind": "deletion",
            "tenant_id": tenant.id,
            "subject_ref": subject_ref(tenant.id, subject_id),
            "dry_run": dry_run,
            "status": "queued",
            "created_at": started,
            "completed_at": None,
            "requested_by": requested_by,
            "reason": reason,
            "attempts": 0,
            "stores": [],
            "exceptions": [],
            "summary": {},
            "receipt_id": None,
            "next_run_at": None,
            "_state": {},
        }
        if dry_run:
            job["stores"] = self._dry_run(tenant, subject_id)
            job["summary"] = self._summary(job["stores"])
            job["status"] = "dry_run"
            job["completed_at"] = self.clock()
            self.ledger.save_job(job)
            return public_job(job)

        enc = self.box.encrypt(subject_id)
        if not wait:
            job["next_run_at"] = started
            self.ledger.save_job(job, next_run_at=started, subject_enc=enc)
            return public_job(job)
        job["status"] = "running"
        self.ledger.save_job(job, subject_enc=enc)
        return public_job(self._step(tenant, job, subject_id))

    def run_job(self, job_id: str, tenant_id: str, expected_status: str) -> dict | None:
        """Take one queued job and run its next step. Returns None if another worker has it."""
        if not self.ledger.claim(job_id, expected_status):
            return None
        tenant = self.tenant(tenant_id)
        job = self.ledger.get_job(tenant_id, job_id)
        enc = self.ledger.subject_enc(job_id)
        if job is None or enc is None:
            log.error("job %s has no subject; marking failed", job_id)
            if job is not None:
                job["status"] = "failed"
                job["completed_at"] = self.clock()
                self.ledger.save_job(job)
            return job
        return public_job(self._step(tenant, job, self.box.decrypt(enc)))

    def run_due_jobs(self, at: float | None = None, limit: int = 20) -> list[dict]:
        at = at if at is not None else self.clock()
        done = []
        for row in self.ledger.due_jobs(at, limit):
            try:
                job = self.run_job(row["id"], row["tenant_id"], row["status"])
            except Exception:  # never let one job stop the worker
                log.exception("job %s crashed; retrying it later", row["id"])
                self.ledger.release(row["id"], "retrying", self.clock() + 60)
                continue
            if job is not None:
                done.append(job)
        return done

    def _step(self, tenant: TenantConfig, job: dict, subject_id: str) -> dict:
        at = self.clock()
        state: dict = job.setdefault("_state", {})
        previous = {r["store"]: r for r in job["stores"]}
        tracked = self.ledger.active_records(tenant.id, job["subject_ref"])
        # A deletion pass runs first, and again when the job is due for a retry.
        # Steps in between only re-check stores that are still verifying.
        is_retry_pass = not previous or job["status"] in ("queued", "retrying")
        if is_retry_pass:
            job["attempts"] = job.get("attempts", 0) + 1

        results: list[dict] = []
        for cfg in tenant.stores:
            prev = previous.get(cfg.name)
            if prev is not None and prev["status"] in STORE_DONE:
                results.append(prev)
                continue
            records = tracked.get(cfg.name, [])
            st = state.setdefault(cfg.name, {})
            try:
                conn = self.connector(tenant, cfg)
            except ConnectorError as exc:
                results.append(self._failed(cfg.name, cfg.type, len(records), str(exc), prev))
                continue
            if isinstance(conn, ManualConnector):
                if conn.opt("applies_to", "all") == "tracked" and not records:
                    continue
                expires = conn.expires_after_days
                results.append({"store": cfg.name, "type": conn.type, "proof_level": "manual",
                                "tracked": len(records), "status": "exception", "note": conn.note,
                                "expires_by": iso(job["created_at"] + expires * DAY) if expires is not None else None})
                continue
            if prev is not None and prev["status"] == "verifying":
                results.append(self._continue_verification(conn, cfg, tenant, job, subject_id, prev, st, at))
            elif prev is None or is_retry_pass:
                results.append(self._deletion_pass(conn, cfg, tenant, job, subject_id,
                                                   [r.record_id for r in records], prev, st, at))
            else:
                results.append(prev)

        for name, records in tracked.items():
            if tenant.store(name) is None:
                results.append(self._failed(name, None, len(records),
                                            "store has tracked records for this subject but is not configured",
                                            previous.get(name)))

        job["stores"] = results
        job["summary"] = self._summary(results)
        job["exceptions"] = self._exceptions(results)
        statuses = {r["status"] for r in results}
        jobs = self.settings.jobs

        if "verifying" in statuses:
            job["status"] = "verifying"
            job["next_run_at"] = at + jobs.verify_poll_seconds
        elif statuses & {"failed", "partial"} and job["attempts"] < jobs.max_attempts:
            backoff = jobs.retry_backoff_seconds or [60]
            job["status"] = "retrying"
            job["next_run_at"] = at + backoff[min(job["attempts"] - 1, len(backoff) - 1)]
        else:
            return self._finalize(tenant, job)
        self.ledger.save_job(job, next_run_at=job["next_run_at"])
        return job

    def _finalize(self, tenant: TenantConfig, job: dict) -> dict:
        job["status"] = self._job_status(job["stores"])
        job["completed_at"] = self.clock()
        job["next_run_at"] = None
        job.pop("_state", None)
        receipt = self._issue_receipt(tenant, job)
        job["receipt_id"] = receipt["receipt_id"]
        self.ledger.save_job(job)
        self.ledger.clear_subject(job["id"])
        if self.notifier is not None:
            try:
                sent = self.notifier.job_finished(tenant, public_job(job), receipt)
                if sent:
                    job["notifications"] = sent
                    self.ledger.save_job(job)
            except Exception:
                log.exception("notification for job %s failed", job["id"])
        return job

    def _deletion_pass(self, conn: Connector, cfg: StoreConfig, tenant: TenantConfig, job: dict, subject_id: str,
                       tracked_ids: list[str], prev: dict | None, st: dict, at: float) -> dict:
        res, gone_ids, still_ids = self._erase_store(conn, cfg, tracked_ids, subject_id, dry_run=False)
        self.ledger.mark_deleted(tenant.id, cfg.name, gone_ids, job["id"])
        merged = self._merge(prev, res)
        if res["status"] == "partial" and not res["errors"] and cfg.verify_window_seconds > 0:
            deadline = st.setdefault("verify_deadline", at + cfg.verify_window_seconds)
            if at < deadline:
                merged["status"] = "verifying"
                st["pending"] = still_ids
        return merged

    def _continue_verification(self, conn: Connector, cfg: StoreConfig, tenant: TenantConfig, job: dict,
                               subject_id: str, prev: dict, st: dict, at: float) -> dict:
        pending = list(st.get("pending", []))
        res = copy.deepcopy(prev)
        try:
            gone, present, unknown = self._verify(conn, cfg, pending, attempts=1)
            leftover = conn.discover(subject_id) if conn.can(Capability.DISCOVER) else []
        except ConnectorError as exc:
            res["errors"] = [str(exc)]
            return res  # stay verifying; the next poll tries again (until the deadline)
        norm = conn.normalize_id
        remaining_norm = {norm(r) for r in present} | {norm(r) for r in leftover}
        newly_gone = [r for r in gone if norm(r) not in remaining_norm]
        self.ledger.mark_deleted(tenant.id, cfg.name, newly_gone, job["id"])
        res["verified_gone"] = res.get("verified_gone", 0) + len(newly_gone)
        res["still_present"] = len(remaining_norm)
        original = {norm(r): r for r in pending}
        remaining = {original.get(n, n) for n in remaining_norm}
        res["unverified"] = res.get("unverified", 0) + len(unknown)
        res["errors"] = []
        if not remaining:
            res["status"] = "unverified" if res["unverified"] else "ok"
            st.pop("pending", None)
        elif at >= st.get("verify_deadline", 0):
            res["status"] = "partial"  # gave up waiting: the retry pass deletes again
            res["errors"] = [f"{len(remaining)} record(s) still present after waiting {cfg.verify_window_seconds:.0f}s"]
            st.pop("verify_deadline", None)
        else:
            st["pending"] = sorted(remaining)
        return res

    @staticmethod
    def _merge(prev: dict | None, new: dict) -> dict:
        """Combine a retry pass with earlier passes so counts stay cumulative."""
        if prev is None:
            new["attempts"] = 1
            return new
        out = dict(new)
        for k in _COUNTS:
            out[k] = prev.get(k, 0) + new.get(k, 0)
        out["tracked"] = max(prev.get("tracked", 0), new.get("tracked", 0))
        out["attempts"] = prev.get("attempts", 1) + 1
        if new["status"] == "no_data" and prev.get("status") in ("failed", "partial", "verifying"):
            out["status"] = "ok"  # nothing left to delete: earlier passes finished the job
        return out

    def _dry_run(self, tenant: TenantConfig, subject_id: str) -> list[dict]:
        tracked = self.ledger.active_records(tenant.id, subject_ref(tenant.id, subject_id))
        results = []
        for cfg in tenant.stores:
            records = tracked.get(cfg.name, [])
            try:
                conn = self.connector(tenant, cfg)
            except ConnectorError as exc:
                results.append(self._failed(cfg.name, cfg.type, len(records), str(exc), None))
                continue
            if isinstance(conn, ManualConnector):
                results.append({"store": cfg.name, "type": conn.type, "proof_level": "manual",
                                "tracked": len(records), "status": "exception", "note": conn.note})
                continue
            res, _, _ = self._erase_store(conn, cfg, [r.record_id for r in records], subject_id, dry_run=True)
            results.append(res)
        return results

    def _erase_store(self, conn: Connector, cfg: StoreConfig, tracked: list[str], subject_id: str | None,
                     dry_run: bool) -> tuple[dict, list[str], list[str]]:
        """One deletion pass on one store. Returns (result, tracked ids now gone, ids still present)."""
        res: dict = {
            "store": cfg.name,
            "type": conn.type,
            "proof_level": proof_level(conn),
            "verification": conn.describe_verification(),
            "tracked": len(tracked),
            "untracked_found": 0,
            "deleted": 0,
            "already_gone": 0,
            "verified_gone": 0,
            "still_present": 0,
            "unverified": 0,
            "errors": [],
            "status": "ok",
        }
        norm = conn.normalize_id
        ids = list(dict.fromkeys(tracked))
        try:
            if subject_id and conn.can(Capability.DISCOVER):
                known = {norm(r) for r in ids}
                untracked = [r for r in dict.fromkeys(conn.discover(subject_id)) if norm(r) not in known]
                res["untracked_found"] = len(untracked)
                ids += untracked
            if dry_run:
                res["status"] = "dry_run"
                res["would_delete"] = len(ids)
                return res, [], []
            if not ids:
                res["status"] = "no_data"
                return res, [], []

            outcomes = conn.delete(ids)
            failed = {r for r in ids if outcomes.get(r) is Outcome.ERROR}
            res["deleted"] = sum(o is Outcome.DELETED for o in outcomes.values())
            res["already_gone"] = sum(o is Outcome.NOT_FOUND for o in outcomes.values())
            if failed:
                res["errors"].append(f"{len(failed)} record(s) could not be deleted")
            if subject_id and conn.can(Capability.DELETE_SUBJECT):
                conn.delete_subject(subject_id)  # catches anything tagged but missed above

            gone, present, unknown = self._verify(conn, cfg, [r for r in ids if r not in failed])
            leftover = self._sweep(conn, cfg, subject_id) if subject_id and conn.can(Capability.DISCOVER) else []
        except ConnectorError as exc:
            res["errors"].append(str(exc))
            res["status"] = "failed"
            return res, [], []

        still = {norm(r) for r in present} | {norm(r) for r in leftover} | {norm(r) for r in failed}
        res["verified_gone"] = len({norm(r) for r in gone} - still)
        res["still_present"] = len(still)
        res["unverified"] = len(unknown)
        if still:
            res["status"] = "partial"
        elif unknown:
            res["status"] = "unverified"
        # Ids still present, in the spelling the ledger knows them by (for background re-checks).
        original = {norm(r): r for r in ids}
        failed_norm = {norm(r) for r in failed}
        still_ids = sorted(original.get(n, n) for n in still - failed_norm)
        return res, [r for r in tracked if norm(r) not in still], still_ids

    def _verify(self, conn: Connector, cfg: StoreConfig, ids: list[str],
                attempts: int | None = None) -> tuple[list[str], list[str], list[str]]:
        if not ids:
            return [], [], []
        if not conn.can(Capability.VERIFY):
            return [], [], list(ids)
        gone: list[str] = []
        unknown: list[str] = []
        pending = list(ids)
        attempts = max(1, attempts if attempts is not None else cfg.verify_attempts)
        for attempt in range(attempts):
            presence = conn.verify(pending)
            gone += [r for r in pending if presence.get(r) is Presence.GONE]
            unknown += [r for r in pending if presence.get(r, Presence.UNKNOWN) is Presence.UNKNOWN]
            pending = [r for r in pending if presence.get(r) is Presence.PRESENT]
            if not pending:
                break
            if attempt < attempts - 1:
                self.sleep(cfg.verify_delay_seconds)
        return gone, pending, unknown

    def _sweep(self, conn: Connector, cfg: StoreConfig, subject_id: str) -> list[str]:
        attempts = max(1, cfg.verify_attempts)
        leftover: list[str] = []
        for attempt in range(attempts):
            leftover = conn.discover(subject_id)
            if not leftover:
                return []
            if attempt < attempts - 1:
                self.sleep(cfg.verify_delay_seconds)
        return leftover

    @staticmethod
    def _failed(store: str, type_: str | None, tracked: int, error: str, prev: dict | None) -> dict:
        res = {"store": store, "type": type_, "proof_level": None, "tracked": tracked, "status": "failed",
               "errors": [error]}
        if prev:
            for k in _COUNTS:
                res[k] = prev.get(k, 0)
            res["tracked"] = max(tracked, prev.get("tracked", 0))
            res["attempts"] = prev.get("attempts", 1) + 1
        return res

    @staticmethod
    def _exceptions(results: list[dict]) -> list[dict]:
        out = []
        for r in results:
            if r["status"] == "exception":
                out.append({"store": r["store"], "reason": r.get("note"), "expires_by": r.get("expires_by")})
            elif r["status"] == "unverified":
                out.append({"store": r["store"], "reason": "deletion succeeded but this store can't be re-checked",
                            "expires_by": None})
        return out

    @staticmethod
    def _job_status(results: list[dict]) -> str:
        statuses = [r["status"] for r in results]
        if any(s in ("failed", "partial") for s in statuses):
            if all(s == "failed" for s in statuses if s not in ("no_data", "exception")):
                return "failed"
            return "partial"
        if any(s in ("exception", "unverified") for s in statuses):
            return "completed_with_exceptions"
        return "completed"

    @staticmethod
    def _summary(results: list[dict]) -> dict:
        def total(key: str) -> int:
            return sum(r.get(key, 0) or 0 for r in results)

        return {
            "stores_checked": len(results),
            "records_deleted": total("deleted"),
            "records_already_gone": total("already_gone"),
            "records_verified_gone": total("verified_gone"),
            "untracked_copies_found": total("untracked_found"),
            "records_still_present": total("still_present"),
            "records_unverified": total("unverified"),
            "stores_failed": sum(r["status"] == "failed" for r in results),
        }

    def _issue_receipt(self, tenant: TenantConfig, job: dict) -> dict:
        last = self.ledger.last_receipt(tenant.id)
        seq = (last[0] + 1) if last else 1
        payload = {
            "type": "lethe.deletion_receipt",
            "version": 1,
            "receipt_id": new_id("rcpt"),
            "issuer": self.settings.issuer,
            "tenant_id": tenant.id,
            "subject_ref": job["subject_ref"],
            "job_id": job["id"],
            "sequence": seq,
            "requested_at": iso(job["created_at"]),
            "completed_at": iso(job["completed_at"]),
            "status": job["status"],
            "attempts": job.get("attempts", 1),
            "summary": job["summary"],
            # Counts and outcomes only: receipts never contain record ids or data.
            "stores": [
                {k: r.get(k) for k in ("store", "type", "proof_level", "status", "tracked", "untracked_found",
                                       "deleted", "already_gone", "verified_gone", "still_present", "unverified")
                 if k in r}
                for r in job["stores"]
            ],
            "exceptions": job["exceptions"],
            "previous_receipt_hash": last[1] if last else None,
        }
        receipt = self.signer.sign(payload)
        self.ledger.save_receipt(tenant.id, job["id"], seq, receipt_hash(receipt), receipt)
        return receipt

    # retention ---------------------------------------------------------------

    def run_retention(self, tenant: TenantConfig, at: float | None = None) -> dict:
        """Delete every tracked record whose retention period has passed."""
        at = at or now()
        job_id = new_id("ret")
        started = now()
        expired = self.ledger.expired_records(tenant.id, at)
        results = []
        for store_name, records in expired.items():
            cfg = tenant.store(store_name)
            ids = [r.record_id for r in records]
            if cfg is None:
                results.append(self._failed(store_name, None, len(ids), "store is not configured", None))
                continue
            try:
                conn = self.connector(tenant, cfg)
            except ConnectorError as exc:
                results.append(self._failed(store_name, cfg.type, len(ids), str(exc), None))
                continue
            if isinstance(conn, ManualConnector):
                # Manual stores (e.g. backups) rotate out on their own; record that they have.
                self.ledger.mark_deleted(tenant.id, store_name, ids, job_id)
                results.append({"store": store_name, "type": conn.type, "status": "expired", "tracked": len(ids)})
                continue
            result, gone_ids, _ = self._erase_store(conn, cfg, ids, None, dry_run=False)
            self.ledger.mark_deleted(tenant.id, store_name, gone_ids, job_id)
            results.append(result)
        job = {
            "id": job_id,
            "kind": "retention",
            "tenant_id": tenant.id,
            "status": self._job_status(results) if results else "completed",
            "created_at": started,
            "completed_at": now(),
            "stores": results,
            "summary": self._summary(results),
        }
        self.ledger.save_job(job)
        return job

    def run_scheduled_retention(self, tenant_ids: list[str], at: float | None = None) -> list[dict]:
        interval = self.settings.jobs.retention_interval_hours
        if not interval:
            return []
        at = at if at is not None else self.clock()
        out = []
        for tid in tenant_ids:
            key = f"retention_last_run:{tid}"
            last = self.ledger.kv_get(key)
            if last is not None and at - float(last) < interval * 3600:
                continue
            self.ledger.kv_set(key, str(at))
            try:
                out.append(self.run_retention(self.tenant(tid), at=at))
            except Exception:
                log.exception("scheduled retention for %s failed", tid)
        return out

    # coverage ----------------------------------------------------------------

    def coverage(self, tenant: TenantConfig) -> dict:
        """How well each store is covered, with plain-language warnings."""
        stats = self.ledger.store_stats(tenant.id)
        stores = []
        for cfg in tenant.stores:
            s = stats.get(cfg.name, {})
            entry: dict = {
                "store": cfg.name,
                "type": cfg.type,
                "description": cfg.description,
                "active_records": int(s.get("active") or 0),
                "deleted_records": int(s.get("deleted") or 0),
                "last_tracked": iso(s.get("last_tracked")),
                "retention_days": cfg.retention_days,
                "warnings": [],
            }
            try:
                conn = self.connector(tenant, cfg)
                conn.check_config()
                entry["capabilities"] = sorted(c.value for c in conn.capabilities)
                entry["proof_level"] = proof_level(conn)
                if isinstance(conn, ManualConnector):
                    entry["warnings"].append(f"not deleted automatically: {conn.note}")
                else:
                    if not conn.can(Capability.VERIFY):
                        entry["warnings"].append("deletions here can't be verified")
                    if not conn.can(Capability.DISCOVER):
                        entry["warnings"].append(
                            "copies that were never tracked can't be found here, so every write must be tracked"
                        )
            except ConnectorError as exc:
                entry["proof_level"] = None
                entry["warnings"].append(str(exc))
            if s.get("overdue"):
                entry["warnings"].append(f"{int(s['overdue'])} record(s) are past their retention period; run retention")
            if not s:
                entry["warnings"].append("nothing has been tracked in this store yet")
            stores.append(entry)
        unconfigured = sorted(set(stats) - {c.name for c in tenant.stores})
        return {"tenant_id": tenant.id, "stores": stores, "unconfigured_stores_with_data": unconfigured}

    def pending_jobs(self) -> int:
        return len(self.ledger.due_jobs(float("inf"), limit=10_000))


__all__ = ["Lethe", "UnknownStore", "UnknownTenant", "proof_level", "public_job", "PENDING_STATUSES", "FINAL_JOB"]
