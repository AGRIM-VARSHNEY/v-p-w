"""Deletion, verification, retention and coverage across all of a tenant's stores."""

from __future__ import annotations

import threading
import time
from typing import Callable

import httpx

from .config import Settings, StoreConfig, TenantConfig
from .connectors import Capability, Connector, ConnectorError, ManualConnector, Outcome, Presence, build_connector
from .ledger import Ledger
from .receipts import Signer, receipt_hash
from .util import DAY, iso, new_id, now, subject_ref


class UnknownStore(ValueError):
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


class Lethe:
    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        signer: Signer,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.settings = settings
        self.ledger = ledger
        self.signer = signer
        self.transport = transport
        self.sleep = sleep
        self._connectors: dict[tuple[str, str], Connector] = {}
        self._lock = threading.Lock()

    def close(self) -> None:
        for c in self._connectors.values():
            c.close()

    def connector(self, tenant: TenantConfig, cfg: StoreConfig) -> Connector:
        key = (tenant.id, cfg.name)
        with self._lock:
            if key not in self._connectors:
                self._connectors[key] = build_connector(cfg, self.transport)
            return self._connectors[key]

    # tracking ----------------------------------------------------------------

    def track(
        self,
        tenant: TenantConfig,
        subject_id: str,
        store: str,
        record_ids: list[str],
        kind: str | None = None,
        retention_days: float | None = None,
    ) -> int:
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

    # deletion ----------------------------------------------------------------

    def delete_subject(
        self,
        tenant: TenantConfig,
        subject_id: str,
        requested_by: str | None = None,
        reason: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        ref = subject_ref(tenant.id, subject_id)
        job_id = new_id("del")
        started = now()
        tracked = self.ledger.active_records(tenant.id, ref)

        results: list[dict] = []
        exceptions: list[dict] = []
        for cfg in tenant.stores:
            records = tracked.get(cfg.name, [])
            try:
                conn = self.connector(tenant, cfg)
            except ConnectorError as exc:
                results.append(self._failed(cfg.name, cfg.type, len(records), str(exc)))
                continue
            if isinstance(conn, ManualConnector):
                if conn.opt("applies_to", "all") == "tracked" and not records:
                    continue
                expires = conn.expires_after_days
                exceptions.append({
                    "store": cfg.name,
                    "reason": conn.note,
                    "expires_by": iso(started + expires * DAY) if expires is not None else None,
                })
                results.append({"store": cfg.name, "type": conn.type, "proof_level": "manual", "tracked": len(records),
                                "status": "exception", "note": conn.note})
                continue
            result, gone_ids = self._erase_store(conn, cfg, [r.record_id for r in records], subject_id, dry_run)
            results.append(result)
            if result["status"] == "unverified":
                exceptions.append({"store": cfg.name, "reason": "deletion succeeded but this store can't be re-checked",
                                   "expires_by": None})
            if not dry_run:
                self.ledger.mark_deleted(tenant.id, cfg.name, gone_ids, job_id)

        for name, records in tracked.items():
            if tenant.store(name) is None:
                results.append(self._failed(name, None, len(records),
                                            "store has tracked records for this subject but is not configured"))

        job = {
            "id": job_id,
            "kind": "deletion",
            "tenant_id": tenant.id,
            "subject_ref": ref,
            "dry_run": dry_run,
            "status": self._job_status(results, dry_run),
            "created_at": started,
            "completed_at": now(),
            "requested_by": requested_by,
            "reason": reason,
            "stores": results,
            "exceptions": exceptions,
            "summary": self._summary(results),
            "receipt_id": None,
        }
        if not dry_run:
            receipt = self._issue_receipt(tenant, job)
            job["receipt_id"] = receipt["receipt_id"]
        self.ledger.save_job(job)
        return job

    def _erase_store(
        self, conn: Connector, cfg: StoreConfig, tracked: list[str], subject_id: str | None, dry_run: bool
    ) -> tuple[dict, list[str]]:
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
        ids = list(dict.fromkeys(tracked))
        try:
            if subject_id and conn.can(Capability.DISCOVER):
                known = set(ids)
                untracked = [r for r in conn.discover(subject_id) if r not in known]
                res["untracked_found"] = len(untracked)
                ids += untracked

            if dry_run:
                res["status"] = "dry_run"
                res["would_delete"] = len(ids)
                return res, []
            if not ids:
                res["status"] = "no_data"
                return res, []

            outcomes = conn.delete(ids)
            failed = [r for r in ids if outcomes.get(r) is Outcome.ERROR]
            res["deleted"] = sum(o is Outcome.DELETED for o in outcomes.values())
            res["already_gone"] = sum(o is Outcome.NOT_FOUND for o in outcomes.values())
            if failed:
                res["errors"].append(f"{len(failed)} record(s) could not be deleted")
            if subject_id and conn.can(Capability.DELETE_SUBJECT):
                conn.delete_subject(subject_id)  # catches anything tagged but missed above

            to_check = [r for r in ids if r not in set(failed)]
            gone, present, unknown = self._verify(conn, cfg, to_check)
            leftover = self._sweep(conn, cfg, subject_id) if subject_id and conn.can(Capability.DISCOVER) else []
            still = set(present) | set(leftover) | set(failed)
            res["verified_gone"] = len(set(gone) - still)
            res["still_present"] = len(still)
            res["unverified"] = len(unknown)
        except ConnectorError as exc:
            res["errors"].append(str(exc))
            res["status"] = "failed"
            return res, []

        if res["still_present"]:
            res["status"] = "partial"
        elif res["unverified"]:
            res["status"] = "unverified"
        gone_ids = [r for r in tracked if r not in still]
        return res, gone_ids

    def _verify(self, conn: Connector, cfg: StoreConfig, ids: list[str]) -> tuple[list[str], list[str], list[str]]:
        if not ids:
            return [], [], []
        if not conn.can(Capability.VERIFY):
            return [], [], list(ids)
        gone: list[str] = []
        unknown: list[str] = []
        pending = list(ids)
        attempts = max(1, cfg.verify_attempts)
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
    def _failed(store: str, type_: str | None, tracked: int, error: str) -> dict:
        return {"store": store, "type": type_, "proof_level": None, "tracked": tracked, "status": "failed",
                "errors": [error]}

    @staticmethod
    def _job_status(results: list[dict], dry_run: bool) -> str:
        if dry_run:
            return "dry_run"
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
                results.append(self._failed(store_name, None, len(ids), "store is not configured"))
                continue
            try:
                conn = self.connector(tenant, cfg)
            except ConnectorError as exc:
                results.append(self._failed(store_name, cfg.type, len(ids), str(exc)))
                continue
            if isinstance(conn, ManualConnector):
                # Manual stores (e.g. backups) rotate out on their own; record that they have.
                self.ledger.mark_deleted(tenant.id, store_name, ids, job_id)
                results.append({"store": store_name, "type": conn.type, "status": "expired", "tracked": len(ids)})
                continue
            result, gone_ids = self._erase_store(conn, cfg, ids, None, dry_run=False)
            self.ledger.mark_deleted(tenant.id, store_name, gone_ids, job_id)
            results.append(result)
        job = {
            "id": job_id,
            "kind": "retention",
            "tenant_id": tenant.id,
            "status": self._job_status(results, False) if results else "completed",
            "created_at": started,
            "completed_at": now(),
            "stores": results,
            "summary": self._summary(results),
        }
        self.ledger.save_job(job)
        return job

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
                "active_records": s.get("active") or 0,
                "deleted_records": s.get("deleted") or 0,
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
                entry["warnings"].append(f"{s['overdue']} record(s) are past their retention period; run retention")
            if not s:
                entry["warnings"].append("nothing has been tracked in this store yet")
            stores.append(entry)
        unconfigured = sorted(set(stats) - {c.name for c in tenant.stores})
        return {
            "tenant_id": tenant.id,
            "stores": stores,
            "unconfigured_stores_with_data": unconfigured,
        }
