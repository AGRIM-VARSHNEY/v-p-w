"""The request pipeline: scan input -> forward -> scan output -> log."""

from __future__ import annotations

import uuid
from dataclasses import replace

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .config import Settings, TenantConfig
from .engine import Engine, Vault
from .models import Direction, ScanContext, Verdict
from .providers.base import ProviderAdapter, forward_request_headers, forward_response_headers, parse_sse
from .store import Store
from .streaming import StreamGuard

KEY_HEADER = "x-aifw-key"
END_USER_HEADER = "x-aifw-end-user"


def new_request_id() -> str:
    return "aifw_" + uuid.uuid4().hex[:24]


def decision_headers(request_id: str, *verdicts: Verdict) -> dict[str, str]:
    combined = Verdict()
    for v in verdicts:
        combined.extend(v)
    return {
        "x-aifw-request-id": request_id,
        "x-aifw-decision": combined.decision,
        "x-aifw-findings": str(len(combined.findings)),
    }


class Proxy:
    def __init__(self, settings: Settings, engine: Engine, store: Store, client: httpx.AsyncClient):
        self.settings = settings
        self.engine = engine
        self.store = store
        self.client = client

    def authenticate(self, request: Request) -> TenantConfig | None:
        return self.settings.tenant_by_key(request.headers.get(KEY_HEADER))

    def context_for(self, tenant: TenantConfig, direction: Direction, end_user: str | None) -> ScanContext:
        return ScanContext(
            direction=direction,
            tenant_id=tenant.id,
            end_user=end_user,
            trusted_roles=frozenset(tenant.trusted_roles),
            allowed_domains=tuple(tenant.allowed_domains),
        )

    async def record(
        self, request_id: str, tenant: TenantConfig, end_user: str | None, route: str, direction: Direction, verdict: Verdict
    ) -> None:
        if not verdict.findings:
            return
        await run_in_threadpool(
            self.store.record_event,
            request_id=request_id,
            tenant_id=tenant.id,
            end_user=end_user,
            route=route,
            direction=direction.value,
            decision=verdict.decision,
            findings=[a.to_public_dict() for a in verdict.findings],
        )

    async def handle(self, request: Request, adapter: ProviderAdapter) -> Response:
        request_id = new_request_id()
        tenant = self.authenticate(request)
        if tenant is None:
            return JSONResponse(
                adapter.error_body("Missing or unknown X-AIFW-Key header.", "aifw_auth_error", request_id),
                status_code=401,
            )
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse(
                adapter.error_body("Request body must be a JSON object.", "invalid_request_error", request_id),
                status_code=400,
            )

        route = adapter.name
        end_user = request.headers.get(END_USER_HEADER) or adapter.end_user(body)
        policy = self.settings.policy_for(tenant)
        vault = Vault()

        # 1. Input
        in_ctx = self.context_for(tenant, Direction.INPUT, end_user)
        in_verdict = self.engine.process_segments(adapter.input_segments(body), in_ctx, policy, vault)
        await self.record(request_id, tenant, end_user, route, Direction.INPUT, in_verdict)
        if in_verdict.blocked:
            return JSONResponse(
                adapter.input_block_body(in_verdict, tenant.block_message, request_id),
                status_code=400,
                headers=decision_headers(request_id, in_verdict),
            )

        # 2. Forward
        url = self.settings.upstream_for(tenant, adapter.name) + adapter.upstream_path
        headers = forward_request_headers(request.headers)
        out_ctx = replace(in_ctx, direction=Direction.OUTPUT)
        if body.get("stream"):
            return await self._stream(request_id, tenant, end_user, adapter, url, headers, body, out_ctx, vault, in_verdict)

        try:
            upstream = await self.client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            return JSONResponse(
                adapter.error_body(f"Upstream request failed: {type(exc).__name__}", "aifw_upstream_error", request_id),
                status_code=502,
                headers=decision_headers(request_id, in_verdict),
            )

        resp_headers = forward_response_headers(upstream.headers)
        try:
            out = upstream.json() if upstream.status_code < 400 else None
        except ValueError:
            out = None
        if not isinstance(out, dict):
            # Errors and non-JSON bodies pass through untouched.
            return Response(
                upstream.content,
                status_code=upstream.status_code,
                media_type=upstream.headers.get("content-type"),
                headers={**resp_headers, **decision_headers(request_id, in_verdict)},
            )

        # 3. Output
        out_verdict = self.engine.process_segments(
            adapter.output_segments(out), out_ctx, policy, vault, restore=tenant.restore_pii
        )
        if out_verdict.blocked:
            adapter.block_output(out, tenant.block_message)
        await self.record(request_id, tenant, end_user, route, Direction.OUTPUT, out_verdict)
        return JSONResponse(
            out,
            status_code=upstream.status_code,
            headers={**resp_headers, **decision_headers(request_id, in_verdict, out_verdict)},
        )

    async def _stream(
        self,
        request_id: str,
        tenant: TenantConfig,
        end_user: str | None,
        adapter: ProviderAdapter,
        url: str,
        headers: dict[str, str],
        body: dict,
        out_ctx: ScanContext,
        vault: Vault,
        in_verdict: Verdict,
    ) -> Response:
        policy = self.settings.policy_for(tenant)
        try:
            upstream = await self.client.send(self.client.build_request("POST", url, json=body, headers=headers), stream=True)
        except httpx.HTTPError as exc:
            return JSONResponse(
                adapter.error_body(f"Upstream request failed: {type(exc).__name__}", "aifw_upstream_error", request_id),
                status_code=502,
                headers=decision_headers(request_id, in_verdict),
            )
        resp_headers = forward_response_headers(upstream.headers)
        if upstream.status_code >= 400:
            content = await upstream.aread()
            await upstream.aclose()
            return Response(
                content,
                status_code=upstream.status_code,
                media_type=upstream.headers.get("content-type"),
                headers={**resp_headers, **decision_headers(request_id, in_verdict)},
            )

        guards: list[StreamGuard] = []

        def make_guard() -> StreamGuard:
            guard = StreamGuard(
                self.engine, out_ctx, policy, vault, tenant.restore_pii, holdback=self.settings.stream_holdback
            )
            guards.append(guard)
            return guard

        async def body_iter():
            try:
                async for chunk in adapter.stream(parse_sse(upstream.aiter_lines()), make_guard, tenant.block_message):
                    yield chunk
            finally:
                await upstream.aclose()
                out_verdict = Verdict()
                for g in guards:
                    out_verdict.extend(g.verdict)
                await self.record(request_id, tenant, end_user, adapter.name, Direction.OUTPUT, out_verdict)

        # Output findings are only known as the stream goes, so the headers
        # describe the input side; the full picture is in the event log.
        return StreamingResponse(
            body_iter(),
            status_code=upstream.status_code,
            media_type="text/event-stream",
            headers={**resp_headers, **decision_headers(request_id, in_verdict)},
        )
