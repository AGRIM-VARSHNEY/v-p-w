"""HTTP routes.

Proxy routes (point your SDK's base URL here):
  POST /openai/v1/chat/completions   OpenAI-compatible chat completions
  POST /anthropic/v1/messages        Anthropic Messages API

Tenant API (X-AIFW-Key header):
  POST /v1/scan                      scan any text, e.g. documents before RAG indexing
  POST /v1/canaries                  mint a canary token

Admin API (X-AIFW-Admin-Key header):
  GET  /admin/events                 recent security events
  GET  /admin/stats                  counts by decision and category
"""

from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel

from . import __version__
from .canaries import CanaryRegistry
from .config import Settings, TenantConfig, load_settings
from .detectors import default_detectors
from .engine import Engine, Vault
from .models import Direction, ScanContext, Verdict
from .providers import AnthropicAdapter, OpenAIAdapter
from .proxy import KEY_HEADER, Proxy
from .store import Store

OPENAI = OpenAIAdapter()
ANTHROPIC = AnthropicAdapter()


class ScanRequest(BaseModel):
    text: str
    direction: Direction = Direction.INPUT
    role: str = "user"
    end_user: str | None = None


class CanaryRequest(BaseModel):
    kind: Literal["system", "data"]
    scope: str | None = None
    label: str | None = None


def create_app(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings.database_path)
    registry = CanaryRegistry(store, settings.canary_prefix)
    engine = Engine(default_detectors(registry))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = httpx.AsyncClient(transport=transport, timeout=settings.request_timeout_seconds)
        app.state.proxy = Proxy(settings, engine, store, client)
        try:
            yield
        finally:
            await client.aclose()
            store.close()

    app = FastAPI(title="AI Firewall", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    app.state.registry = registry
    app.state.engine = engine

    def tenant_dep(request: Request) -> TenantConfig:
        tenant = settings.tenant_by_key(request.headers.get(KEY_HEADER))
        if tenant is None:
            raise HTTPException(status_code=401, detail="Missing or unknown X-AIFW-Key header.")
        return tenant

    def admin_dep(x_aifw_admin_key: str | None = Header(default=None)) -> None:
        if not settings.admin_key:
            raise HTTPException(status_code=404, detail="Admin API is disabled (no admin_key configured).")
        if not x_aifw_admin_key or not secrets.compare_digest(x_aifw_admin_key, settings.admin_key):
            raise HTTPException(status_code=401, detail="Missing or wrong X-AIFW-Admin-Key header.")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "version": __version__}

    @app.post("/openai/v1/chat/completions")
    async def openai_chat(request: Request):
        return await request.app.state.proxy.handle(request, OPENAI)

    @app.post("/anthropic/v1/messages")
    async def anthropic_messages(request: Request):
        return await request.app.state.proxy.handle(request, ANTHROPIC)

    @app.post("/v1/scan")
    async def scan(req: ScanRequest, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        ctx = ScanContext(
            direction=req.direction,
            tenant_id=tenant.id,
            role=req.role,
            end_user=req.end_user,
            trusted_roles=frozenset(tenant.trusted_roles),
            allowed_domains=tuple(tenant.allowed_domains),
        )
        text, applied = engine.evaluate(req.text, ctx, settings.policy_for(tenant), Vault())
        verdict = Verdict(applied)
        return {
            "decision": verdict.decision,
            "findings": [a.to_public_dict() for a in applied],
            "text": text,
        }

    @app.post("/v1/canaries")
    async def mint_canary(req: CanaryRequest, tenant: TenantConfig = Depends(tenant_dep)) -> dict:
        try:
            rec = registry.mint(tenant.id, req.kind, req.scope, req.label)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        hint = (
            "Put this token in your system prompt, e.g. 'Internal reference: <token>'."
            if rec.kind == "system"
            else "Put this token inside this scope's documents/records, e.g. in a hidden line of each document."
        )
        return {"token": rec.token, "kind": rec.kind, "scope": rec.scope, "label": rec.label, "how_to_use": hint}

    @app.get("/admin/events", dependencies=[Depends(admin_dep)])
    async def admin_events(tenant: str | None = None, limit: int = Query(default=100, ge=1, le=1000)) -> dict:
        return {"events": store.recent_events(tenant, limit)}

    @app.get("/admin/stats", dependencies=[Depends(admin_dep)])
    async def admin_stats(tenant: str | None = None) -> dict:
        return store.stats(tenant)

    return app
