"""HTTP API.

Tenant routes need X-Lethe-Key. Admin routes (creating tenants and keys) need
X-Lethe-Admin-Key. Subject ids travel in request bodies, never in URLs, so
they don't end up in access logs.
"""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import NotifyConfig, Settings, StoreConfig, TenantConfig, load_settings
from .crypto import SecretBox
from .engine import FINAL_JOB, UnknownStore, public_job
from .receipts import ALG, Signer, verify_chain, verify_receipt
from .registry import Conflict, RegistryError
from .runtime import build_runtime
from .util import subject_ref

KEY_HEADER = "x-lethe-key"


class TrackRequest(BaseModel):
    subject_id: str = Field(min_length=1)
    store: str
    record_ids: list[str] = Field(min_length=1, max_length=10_000)
    kind: str | None = None
    retention_days: float | None = Field(default=None, gt=0)


class TrackBatch(BaseModel):
    items: list[TrackRequest] = Field(min_length=1, max_length=1000)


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


class TenantCreate(BaseModel):
    id: str
    name: str | None = None


class TenantUpdate(BaseModel):
    name: str | None = None
    disabled: bool | None = None


class KeyCreate(BaseModel):
    label: str | None = None


class SecretValue(BaseModel):
    value: str = Field(min_length=1, max_length=16_384)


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
    rt = build_runtime(settings, transport=transport, signer=signer, box=box, sleep=sleep, smtp_factory=smtp_factory)
    ledger, signer, registry, engine, worker = rt.ledger, rt.signer, rt.registry, rt.engine, rt.worker
    run_worker = settings.jobs.run_worker if start_worker is None else start_worker

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_worker:
            worker.start()
        try:
            yield
        finally:
            rt.close()

    app = FastAPI(title="Lethe", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    app.state.worker = worker
    app.state.registry = registry

    def tenant_dep(request: Request) -> TenantConfig:
        tenant = registry.by_key(request.headers.get(KEY_HEADER))
        if tenant is None:
            raise HTTPException(status_code=401, detail="Missing or unknown X-Lethe-Key header.")
        return tenant

    def admin_dep(x_lethe_admin_key: str | None = Header(default=None)) -> None:
        expected = settings.admin_key_value
        if not expected:
            raise HTTPException(status_code=404, detail="Admin API is disabled (set LETHE_ADMIN_KEY).")
        if not x_lethe_admin_key or not hmac.compare_digest(x_lethe_admin_key, expected):
            raise HTTPException(status_code=401, detail="Missing or wrong X-Lethe-Admin-Key header.")

    def registry_call(fn, *args):
        try:
            return fn(*args)
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RegistryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"no tenant {exc}") from exc

    # --- dashboard ---------------------------------------------------------------------

    app.mount("/dashboard", StaticFiles(directory=Path(__file__).parent / "dashboard", html=True), name="dashboard")

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("dashboard/")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/dashboard"):
            response.headers["content-security-policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
            )
            response.headers["x-content-type-options"] = "nosniff"
            response.headers["referrer-policy"] = "no-referrer"
            response.headers["cache-control"] = "no-store"
        return response

    # --- public -------------------------------------------------------------------

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok", "version": __version__, "pending_jobs": engine.pending_jobs()}

    @app.get("/v1/public-key")
    def public_key() -> dict:
        """Anyone can fetch this to verify receipts offline."""
        return {"alg": ALG, "key_id": signer.key_id, "public_key_pem": signer.public_key_pem}

    @app.post("/v1/receipts/verify")
    def verify(req: VerifyRequest) -> dict:
        """Anyone holding a receipt can check it."""
        ok, reason = verify_receipt(req.receipt, signer.public_key)
        out = {"valid": ok, "reason": reason}
        if req.subject_id is not None and req.receipt.get("tenant_id"):
            out["subject_matches"] = subject_ref(req.receipt["tenant_id"], req.subject_id) == req.receipt.get("subject_ref")
        return out

    # --- tenant: data and deletions -------------------------------------------------

    @app.get("/v1/me")
    def me(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return {"tenant_id": tenant.id, "name": tenant.name, "hosted": tenant.managed}

    @app.post("/v1/track")
    def track(req: TrackRequest, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        try:
            n = engine.track(tenant, req.subject_id, req.store, req.record_ids, req.kind, req.retention_days)
        except UnknownStore as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"tracked": n}

    @app.post("/v1/track/batch")
    def track_batch(req: TrackBatch, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        """Used by the auto-tracking client: many writes in one request."""
        tracked, errors = 0, []
        for i, it in enumerate(req.items):
            try:
                tracked += engine.track(tenant, it.subject_id, it.store, it.record_ids, it.kind, it.retention_days)
            except UnknownStore as exc:
                errors.append({"index": i, "error": str(exc)})
        return {"tracked": tracked, "errors": errors}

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

    @app.post("/v1/retention/run")
    def retention(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return engine.run_retention(tenant)

    @app.get("/v1/retention/runs")
    def list_retention(limit: int = Query(default=20, ge=1, le=200), tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return {"jobs": ledger.list_jobs(tenant.id, limit, kind="retention")}

    @app.get("/v1/coverage")
    def coverage(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return engine.coverage(tenant)

    # --- tenant: self-service configuration (hosted tenants) --------------------------

    @app.get("/v1/config")
    def get_config(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return {
            "tenant_id": tenant.id,
            "editable": tenant.managed,
            "stores": [s.model_dump(exclude_none=True) for s in tenant.stores],
            "notify": tenant.notify.model_dump(exclude_none=True) if tenant.notify else None,
            "secrets": registry.list_secrets(tenant.id),
        }

    @app.put("/v1/config/stores/{name}")
    def put_store(name: str, body: dict = Body(...), tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        try:
            cfg = StoreConfig(**{**body, "name": name})
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        registry_call(registry.put_store, tenant.id, cfg)
        return {"store": cfg.model_dump(exclude_none=True)}

    @app.delete("/v1/config/stores/{name}")
    def delete_store(name: str, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        if not registry_call(registry.delete_store, tenant.id, name):
            raise HTTPException(status_code=404, detail="No such store.")
        return {"deleted": name}

    @app.put("/v1/config/notify")
    def put_notify(body: NotifyConfig, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        registry_call(registry.put_notify, tenant.id, body)
        return {"notify": body.model_dump(exclude_none=True)}

    @app.get("/v1/config/secrets")
    def list_secrets(tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        return {"secrets": registry.list_secrets(tenant.id)}

    @app.put("/v1/config/secrets/{name}")
    def put_secret(name: str, body: SecretValue, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        registry_call(registry.put_secret, tenant.id, name, body.value)
        return {"stored": name}  # never echoed back

    @app.delete("/v1/config/secrets/{name}")
    def delete_secret(name: str, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        if not registry.delete_secret(tenant.id, name):
            raise HTTPException(status_code=404, detail="No such secret.")
        return {"deleted": name}

    # --- admin: tenants and keys ------------------------------------------------------

    @app.post("/admin/tenants", dependencies=[Depends(admin_dep)], status_code=201)
    def create_tenant(body: TenantCreate) -> dict:
        tenant, key = registry_call(registry.create_tenant, body.id, body.name)
        return {"tenant_id": tenant.id, "api_key": key, "note": "store this key now; it is not shown again"}

    @app.get("/admin/tenants", dependencies=[Depends(admin_dep)])
    def list_tenants() -> dict:
        return {"tenants": registry.list_tenants()}

    @app.patch("/admin/tenants/{tenant_id}", dependencies=[Depends(admin_dep)])
    def update_tenant(tenant_id: str, body: TenantUpdate) -> dict:
        if body.name is not None:
            registry_call(registry.rename, tenant_id, body.name)
        if body.disabled is not None:
            registry_call(registry.set_disabled, tenant_id, body.disabled)
        return {"tenant_id": tenant_id, "updated": body.model_dump(exclude_none=True)}

    @app.post("/admin/tenants/{tenant_id}/keys", dependencies=[Depends(admin_dep)], status_code=201)
    def create_key(tenant_id: str, body: KeyCreate) -> dict:
        key = registry_call(registry.create_key, tenant_id, body.label)
        return {"api_key": key, "prefix": key[:12], "note": "store this key now; it is not shown again"}

    @app.get("/admin/tenants/{tenant_id}/keys", dependencies=[Depends(admin_dep)])
    def list_keys(tenant_id: str) -> dict:
        return {"keys": registry_call(registry.list_keys, tenant_id)}

    @app.delete("/admin/tenants/{tenant_id}/keys/{prefix}", dependencies=[Depends(admin_dep)])
    def revoke_key(tenant_id: str, prefix: str) -> dict:
        if not registry_call(registry.revoke_key, tenant_id, prefix):
            raise HTTPException(status_code=404, detail="No active key with that prefix.")
        return {"revoked": prefix}

    return app
