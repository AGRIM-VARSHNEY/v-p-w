"""Fake versions of the services Lethe talks to, served through httpx.MockTransport.

Each fake keeps state in a dict so tests can check what really got deleted.
"""

from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs

import httpx

from lethe.connectors import verify_webhook_signature


def _json(request: httpx.Request) -> dict:
    return json.loads(request.content or b"{}")


class FakeCloud:
    """Routes requests to fakes by host. Set `fail_hosts` to simulate an outage."""

    def __init__(self) -> None:
        self.services: dict[str, object] = {}
        self.fail_hosts: set[str] = set()
        self.calls: list[tuple[str, str, str]] = []

    def add(self, host: str, service) -> None:
        self.services[host] = service

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls.append((host, request.method, request.url.path))
        if host in self.fail_hosts:
            return httpx.Response(503, text="service unavailable")
        return self.services[host].handle(request)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class FakeQdrant:
    def __init__(self, collection: str = "docs", api_key: str | None = None):
        self.collection = collection
        self.api_key = api_key
        self.points: dict[str, dict] = {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        if self.api_key and req.headers.get("api-key") != self.api_key:
            return httpx.Response(401, text="bad key")
        base = f"/collections/{self.collection}/points"
        path = req.url.path
        body = _json(req)

        def match(payload: dict, flt: dict) -> bool:
            return all(payload.get(c["key"]) == c["match"]["value"] for c in flt.get("must", []))

        if path == base:
            found = [{"id": int(i) if i.isdigit() else i} for i in map(str, body["ids"]) if i in self.points]
            return httpx.Response(200, json={"result": found, "status": "ok"})
        if path == f"{base}/delete":
            if "points" in body:
                for i in map(str, body["points"]):
                    self.points.pop(i, None)
            else:
                for i in [i for i, p in self.points.items() if match(p, body["filter"])]:
                    del self.points[i]
            return httpx.Response(200, json={"result": {"status": "completed"}})
        if path == f"{base}/scroll":
            ids = sorted(i for i, p in self.points.items() if match(p, body["filter"]))
            start = body.get("offset") or 0
            page = ids[start : start + 2]  # tiny pages to exercise pagination
            nxt = start + 2 if start + 2 < len(ids) else None
            return httpx.Response(200, json={"result": {"points": [{"id": i} for i in page], "next_page_offset": nxt}})
        return httpx.Response(404)


class FakePinecone:
    def __init__(self, api_key: str = "pc-key", lag: int = 0):
        self.api_key = api_key
        self.vectors: dict[str, dict] = {}
        # Deleted ids stay visible to this many fetches (eventual consistency).
        self.lag = lag
        self._ghosts: dict[str, int] = {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("api-key") != self.api_key:
            return httpx.Response(401)
        q = parse_qs(req.url.query.decode())
        if req.url.path == "/vectors/fetch":
            out = {}
            for i in q.get("ids", []):
                if i in self.vectors:
                    out[i] = {"id": i}
                elif self._ghosts.get(i, 0) > 0:
                    self._ghosts[i] -= 1
                    out[i] = {"id": i}
            return httpx.Response(200, json={"vectors": out, "namespace": q.get("namespace", [""])[0]})
        if req.url.path == "/vectors/delete":
            for i in _json(req)["ids"]:
                if self.vectors.pop(i, None) is not None and self.lag:
                    self._ghosts[i] = self.lag
            return httpx.Response(200, json={})
        if req.url.path == "/vectors/list":
            prefix = q["prefix"][0]
            ids = sorted(i for i in self.vectors if i.startswith(prefix))
            start = int(q.get("paginationToken", ["0"])[0])
            page = ids[start : start + 2]
            nxt = str(start + 2) if start + 2 < len(ids) else None
            return httpx.Response(200, json={"vectors": [{"id": i} for i in page], "pagination": {"next": nxt} if nxt else {}})
        return httpx.Response(404)


class FakeOpenAI:
    def __init__(self, api_key: str = "sk-test"):
        self.api_key = api_key
        self.files: set[str] = set()
        self.vector_store_files: dict[str, set[str]] = {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization") != f"Bearer {self.api_key}":
            return httpx.Response(401)
        parts = req.url.path.strip("/").split("/")  # v1/files/{id} or v1/vector_stores/{vs}/files/{id}
        if parts[1] == "files":
            fid = parts[2]
            if fid not in self.files:
                return httpx.Response(404, json={"error": {"message": "No such File object"}})
            if req.method == "DELETE":
                self.files.discard(fid)
                return httpx.Response(200, json={"id": fid, "deleted": True})
            return httpx.Response(200, json={"id": fid, "object": "file"})
        if parts[1] == "vector_stores" and req.method == "DELETE":
            vs, fid = parts[2], parts[4]
            files = self.vector_store_files.get(vs, set())
            if fid not in files:
                return httpx.Response(404)
            files.discard(fid)
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404)


class FakeLangfuse:
    def __init__(self, public: str = "pk-lf", secret: str = "sk-lf"):
        self.auth = "Basic " + base64.b64encode(f"{public}:{secret}".encode()).decode()
        self.traces: dict[str, str] = {}  # trace id -> userId

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization") != self.auth:
            return httpx.Response(401)
        path = req.url.path
        if path == "/api/public/traces" and req.method == "GET":
            q = parse_qs(req.url.query.decode())
            ids = sorted(t for t, u in self.traces.items() if u == q["userId"][0])
            page, limit = int(q["page"][0]), 2  # tiny pages to exercise pagination
            chunk = ids[(page - 1) * limit : page * limit]
            pages = max(1, -(-len(ids) // limit))
            return httpx.Response(200, json={"data": [{"id": t} for t in chunk], "meta": {"page": page, "totalPages": pages}})
        if path.startswith("/api/public/traces/"):
            tid = path.rsplit("/", 1)[1]
            if tid not in self.traces:
                return httpx.Response(404)
            if req.method == "DELETE":
                del self.traces[tid]
            return httpx.Response(200, json={"id": tid})
        return httpx.Response(404)


class FakeMem0:
    def __init__(self, api_key: str = "m0-key"):
        self.api_key = api_key
        self.memories: dict[str, str] = {}  # memory id -> user_id

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization") != f"Token {self.api_key}":
            return httpx.Response(401)
        path = req.url.path
        q = parse_qs(req.url.query.decode())
        if path == "/v1/memories/":
            user = q["user_id"][0]
            ids = [m for m, u in self.memories.items() if u == user]
            if req.method == "DELETE":
                for m in ids:
                    del self.memories[m]
                return httpx.Response(200, json={"message": "deleted"})
            return httpx.Response(200, json=[{"id": m, "memory": "..."} for m in ids])
        mid = path.strip("/").split("/")[-1]
        if mid not in self.memories:
            return httpx.Response(404)
        if req.method == "DELETE":
            del self.memories[mid]
        return httpx.Response(200, json={"id": mid})


class FakeWebhookBackend:
    """What a startup would implement for a custom store."""

    def __init__(self, secret: str = "whsec"):
        self.secret = secret
        self.rows: dict[str, str] = {}  # record id -> subject
        self.rejected = 0
        self.lie = False  # claim deletions without doing them

    def handle(self, req: httpx.Request) -> httpx.Response:
        if not verify_webhook_signature(
            self.secret, req.headers.get("x-lethe-timestamp", ""), req.content, req.headers.get("x-lethe-signature", "")
        ):
            self.rejected += 1
            return httpx.Response(401)
        body = _json(req)
        path = req.url.path.rsplit("/", 1)[1]
        if path == "delete":
            out = {}
            for rid in body["record_ids"]:
                if self.lie:
                    out[rid] = "deleted"
                    continue
                out[rid] = "deleted" if self.rows.pop(rid, None) is not None else "not_found"
            return httpx.Response(200, json={"results": out})
        if path == "verify":
            return httpx.Response(200, json={"results": {r: "present" if r in self.rows else "gone" for r in body["record_ids"]}})
        if path == "discover":
            return httpx.Response(200, json={"record_ids": [r for r, s in self.rows.items() if s == body["subject_id"]]})
        if path == "delete_subject":
            ids = [r for r, s in self.rows.items() if s == body["subject_id"]]
            for r in ids:
                del self.rows[r]
            return httpx.Response(200, json={"deleted": len(ids)})
        return httpx.Response(404)
