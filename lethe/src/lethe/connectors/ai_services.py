"""AI-stack services that keep copies of user data.

* openai_files - files uploaded to OpenAI (and optionally a vector store using them)
* langfuse     - LLM traces (full prompts and answers) in Langfuse
* mem0         - long-term user memory in Mem0

Written against each service's public REST API and tested against fake
servers only; check against the live services before relying on them.
"""

from __future__ import annotations

from .base import Capability, HTTPConnector, Outcome, Presence


class OpenAIFilesConnector(HTTPConnector):
    """Options: api_key_env, url (default https://api.openai.com/v1), vector_store_id (optional)."""

    type = "openai_files"
    default_capabilities = frozenset({Capability.DELETE, Capability.VERIFY})

    def base_url(self):
        return self.opt("url", "https://api.openai.com/v1").rstrip("/")

    def headers(self):
        return {"Authorization": f"Bearer {self.secret()}"}

    def delete(self, record_ids):
        vs = self.opt("vector_store_id")
        out = {}
        for fid in record_ids:
            if vs:
                self.request("DELETE", f"/vector_stores/{vs}/files/{fid}", ok_statuses=(404,))
            resp = self.request("DELETE", f"/files/{fid}", ok_statuses=(404,))
            out[fid] = Outcome.NOT_FOUND if resp.status_code == 404 else Outcome.DELETED
        return out

    def verify(self, record_ids):
        out = {}
        for fid in record_ids:
            resp = self.request("GET", f"/files/{fid}", ok_statuses=(404,))
            out[fid] = Presence.GONE if resp.status_code == 404 else Presence.PRESENT
        return out


class LangfuseConnector(HTTPConnector):
    """Options: url (default https://cloud.langfuse.com), public_key_env, secret_key_env.

    Records are trace ids. Discovery finds traces whose userId is the subject id,
    so set userId on traces in your app. Trace deletion is processed
    asynchronously by Langfuse, so give this store a few verify attempts.
    """

    type = "langfuse"
    default_capabilities = frozenset({Capability.DELETE, Capability.VERIFY, Capability.DISCOVER})

    def base_url(self):
        return self.opt("url", "https://cloud.langfuse.com").rstrip("/")

    def auth(self):
        return (self.secret("public_key_env"), self.secret("secret_key_env"))

    def delete(self, record_ids):
        out = {}
        for tid in record_ids:
            resp = self.request("DELETE", f"/api/public/traces/{tid}", ok_statuses=(404,))
            out[tid] = Outcome.NOT_FOUND if resp.status_code == 404 else Outcome.DELETED
        return out

    def verify(self, record_ids):
        out = {}
        for tid in record_ids:
            resp = self.request("GET", f"/api/public/traces/{tid}", ok_statuses=(404,))
            out[tid] = Presence.GONE if resp.status_code == 404 else Presence.PRESENT
        return out

    def discover(self, subject_id):
        ids: list[str] = []
        page = 1
        while True:
            data = self.request(
                "GET", "/api/public/traces", params={"userId": subject_id, "page": page, "limit": 100}
            ).json()
            ids.extend(t["id"] for t in data.get("data") or [])
            total_pages = (data.get("meta") or {}).get("totalPages") or 1
            if page >= total_pages:
                return ids
            page += 1


class Mem0Connector(HTTPConnector):
    """Options: url (default https://api.mem0.ai), api_key_env. Records are memory ids;
    the subject id is Mem0's user_id."""

    type = "mem0"
    default_capabilities = frozenset(
        {Capability.DELETE, Capability.VERIFY, Capability.DISCOVER, Capability.DELETE_SUBJECT}
    )

    def base_url(self):
        return self.opt("url", "https://api.mem0.ai").rstrip("/")

    def headers(self):
        return {"Authorization": f"Token {self.secret()}"}

    def delete(self, record_ids):
        out = {}
        for mid in record_ids:
            resp = self.request("DELETE", f"/v1/memories/{mid}/", ok_statuses=(404,))
            out[mid] = Outcome.NOT_FOUND if resp.status_code == 404 else Outcome.DELETED
        return out

    def verify(self, record_ids):
        out = {}
        for mid in record_ids:
            resp = self.request("GET", f"/v1/memories/{mid}/", ok_statuses=(404,))
            out[mid] = Presence.GONE if resp.status_code == 404 else Presence.PRESENT
        return out

    def discover(self, subject_id):
        data = self.request("GET", "/v1/memories/", params={"user_id": subject_id}).json()
        items = data.get("results", data) if isinstance(data, dict) else data
        return [m["id"] for m in items or []]

    def delete_subject(self, subject_id):
        n = len(self.discover(subject_id))
        self.request("DELETE", "/v1/memories/", params={"user_id": subject_id})
        return n
