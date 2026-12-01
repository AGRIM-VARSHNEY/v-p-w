"""Small client for apps that talk to a Lethe server.

    from lethe.client import LetheClient

    lethe = LetheClient("http://localhost:8090", api_key="...")

    # wherever the app writes user data somewhere:
    qdrant.upsert(points=[...], payload={**doc, **lethe.tag(user_id)})
    lethe.track(user_id, store="doc-embeddings", record_ids=[p.id for p in points])

    # when the user asks to be forgotten:
    result = lethe.delete(user_id, reason="user request")
    result["receipt"]  # signed proof to hand back
"""

from __future__ import annotations

import httpx


class LetheError(Exception):
    pass


class LetheClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 120.0,
                 http: httpx.Client | None = None, subject_field: str = "subject_id"):
        self.subject_field = subject_field
        self._headers = {"X-Lethe-Key": api_key}
        self._owns_http = http is None
        self._http = http or httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout)

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "LetheClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _call(self, method: str, path: str, **kwargs) -> dict:
        resp = self._http.request(method, path, headers=self._headers, **kwargs)
        if resp.status_code >= 400:
            raise LetheError(f"{method} {path} -> {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    def tag(self, subject_id: str) -> dict:
        """Metadata to store alongside a record so Lethe can find it even if tracking was missed."""
        return {self.subject_field: subject_id}

    def track(self, subject_id: str, store: str, record_ids: list[str], kind: str | None = None,
              retention_days: float | None = None) -> int:
        body = {"subject_id": subject_id, "store": store, "record_ids": [str(r) for r in record_ids], "kind": kind}
        if retention_days is not None:
            body["retention_days"] = retention_days
        return self._call("POST", "/v1/track", json=body)["tracked"]

    def track_batch(self, items: list[dict]) -> dict:
        """items: [{"subject_id", "store", "record_ids", "kind"?}, ...] (max 1000 per call).
        Unknown stores are reported in "errors" and dropped, not retried."""
        out = {"tracked": 0, "errors": []}
        for i in range(0, len(items), 1000):
            res = self._call("POST", "/v1/track/batch", json={"items": items[i:i + 1000]})
            out["tracked"] += res["tracked"]
            out["errors"] += res["errors"]
        return out

    def data_map(self, subject_id: str, discover: bool = False) -> dict:
        return self._call("POST", "/v1/subjects/map", json={"subject_id": subject_id, "discover": discover})

    def delete(self, subject_id: str, reason: str | None = None, requested_by: str | None = None,
               dry_run: bool = False) -> dict:
        return self._call("POST", "/v1/deletions", json={
            "subject_id": subject_id, "reason": reason, "requested_by": requested_by, "dry_run": dry_run,
        })

    def receipt(self, job_id: str) -> dict:
        return self._call("GET", f"/v1/deletions/{job_id}/receipt")

    def coverage(self) -> dict:
        return self._call("GET", "/v1/coverage")

    def run_retention(self) -> dict:
        return self._call("POST", "/v1/retention/run")
