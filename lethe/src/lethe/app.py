"""HTTP API. Tenant routes need the X-Lethe-Key header.

Subject ids travel in request bodies, never in URLs, so they don't end up in
access logs.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Callable

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .config import Settings, TenantConfig, load_settings
from .crypto import SecretBox
from .engine import FINAL_JOB, Lethe, UnknownStore, public_job
from .ledger import Ledger
from .notify import Notifier
from .receipts import ALG, Signer, verify_chain, verify_receipt
from .util import subject_ref
from .worker import Worker

KEY_HEADER = "x-lethe-key"


class TrackRequest(BaseModel):
    subject_id: str = Field(min_length=1)
    store: str
    record_ids: list[str] = Field(min_length=1, max_length=10_000)
    kind: str | None = None
    retention_days: float | None = Field(default=None, gt=0)


class SubjectRequest(BaseModel):
    subject_id: str = Field(min_length=1)
    discover: bool = False


class DeletionRequest(BaseModel):
    subject_id: str = Field(min_length=1)
    requested_by: str | None = None
    reason: str | None = None
    dry_run: bool = False
    # True: run the first pass now and answer with the result (202 if work continues
    # in the background). False: queue it and answer immediately with 202.
    wait: bool = True


class VerifyRequest(BaseModel):
    receipt: dict
    subject_id: str | None = None


def create_app(
    settings: Settings | None = None,
    transport: httpx.BaseTransport | None = None,
    signer: Signer | None = None,
    sleep: Callable[[float], None] | None = None,
    box: SecretBox | None = None,
    start_worker: bool | None = None,
    smtp_factory=None,
) -> FastAPI:
    settings = settings or load_settings()
    ledger = Ledger(settings.database_target)
    signer = signer or Signer.load_or_create(settings.signing_key_path)
    box = box or SecretBox.load_or_create(settings.master_key_path)
    notifier = Notifier(settings, transport=transport, smtp_factory=smtp_factory)
    kwargs = {"sleep": sleep} if sleep else {}
    engine = Lethe(settings, ledger, signer, transport=transport, box=box, notifier=notifier, **kwargs)
    worker = Worker(engine, lambda: [t.id for t in settings.tenants])
    run_worker = settings.jobs.run_worker if start_worker is None else start_worker

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_worker:
            worker.start()
        try:
            yield
        finally:
            worker.stop()
            engine.close()
            ledger.close()

    app = FastAPI(title="Lethe", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    app.state.worker = worker

    def tenant_dep(request: Request) -> TenantConfig:
        tenant = settings.tenant_by_key(request.headers.get(KEY_HEADER))
        if tenant is None:
            raise HTTPException(status_code=401, detail="Missing or unknown X-Lethe-Key header.")
        return tenant

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok", "version": __version__, "pending_jobs": engine.pending_jobs()}

    @app.get("/v1/public-key")
    def public_key() -> dict:
        """Anyone can fetch this to verify receipts offline."""
        return {"alg": ALG, "key_id": signer.key_id, "public_key_pem": signer.public_key_pem}

    @app.post("/v1/track")
    def track(req: TrackRequest, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        try:
            n = engine.track(tenant, req.subject_id, req.store, req.record_ids, req.kind, req.retention_days)
        except UnknownStore as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"tracked": n}

    @app.post("/v1/subjects/map")
    def subject_map(req: SubjectRequest, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return engine.subject_map(tenant, req.subject_id, discover=req.discover)

    @app.post("/v1/deletions")
    def create_deletion(req: DeletionRequest, tenant: TenantConfig = Depends(tenant_dep)):
        job = engine.delete_subject(tenant, req.subject_id, req.requested_by, req.reason, req.dry_run, req.wait)
        receipt = ledger.receipt_for_job(tenant.id, job["id"]) if job.get("receipt_id") else None
        status = 200 if job["status"] in FINAL_JOB else 202
        return JSONResponse({"job": job, "receipt": receipt}, status_code=status)

    @app.get("/v1/deletions")
    def list_deletions(limit: int = Query(default=50, ge=1, le=500), tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return {"jobs": [public_job(j) for j in ledger.list_jobs(tenant.id, limit, kind="deletion")]}

    @app.get("/v1/retention/runs")
    def list_retention(limit: int = Query(default=20, ge=1, le=200), tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return {"jobs": ledger.list_jobs(tenant.id, limit, kind="retention")}

    @app.get("/v1/deletions/{job_id}")
    def get_deletion(job_id: str, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        job = ledger.get_job(tenant.id, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="No such job.")
        return public_job(job)

    @app.get("/v1/deletions/{job_id}/receipt")
    def get_receipt(job_id: str, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        receipt = ledger.receipt_for_job(tenant.id, job_id)
        if receipt is None:
            raise HTTPException(status_code=404, detail="No receipt yet: the job is still running, or was a dry run.")
        return receipt

    @app.get("/v1/receipts")
    def list_receipts(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        receipts = ledger.receipts(tenant.id)
        ok, reason = verify_chain(receipts, signer.public_key)
        return {"receipts": receipts, "chain_valid": ok, "chain_detail": reason}

    @app.post("/v1/receipts/verify")
    def verify(req: VerifyRequest) -> dict:
        """Public: anyone holding a receipt can check it."""
        ok, reason = verify_receipt(req.receipt, signer.public_key)
        out = {"valid": ok, "reason": reason}
        if req.subject_id is not None and req.receipt.get("tenant_id"):
            out["subject_matches"] = subject_ref(req.receipt["tenant_id"], req.subject_id) == req.receipt.get("subject_ref")
        return out

    @app.post("/v1/retention/run")
    def retention(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return engine.run_retention(tenant)

    @app.get("/v1/coverage")
    def coverage(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return engine.coverage(tenant)

    return app
