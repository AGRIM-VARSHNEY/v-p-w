"""Vector databases: Qdrant and Pinecone (REST APIs).

Deleting an embedding matters: research shows much of the original text can be
reconstructed from its embedding, so a vector left behind is a copy of the data.
"""

from __future__ import annotations

import uuid

from .base import Capability, ConnectorError, HTTPConnector, Outcome, Presence, chunks


class QdrantConnector(HTTPConnector):
    """Options: url, collection, api_key_env (optional), subject_field (payload key, enables discovery)."""

    type = "qdrant"

    @property
    def capabilities(self):
        caps = {Capability.DELETE, Capability.VERIFY}
        if self.opt("subject_field"):
            caps |= {Capability.DISCOVER, Capability.DELETE_SUBJECT}
        return frozenset(caps)

    def headers(self):
        key = self.secret(required=False)
        return {"api-key": key} if key else {}

    @property
    def path(self) -> str:
        return f"/collections/{self.opt('collection', required=True)}/points"

    def check_config(self) -> None:
        super().check_config()
        self.path  # noqa: B018 - collection is required

    @staticmethod
    def normalize_id(record_id: str) -> str:
        # Qdrant ids are unsigned integers or UUIDs; UUIDs may be written without
        # dashes (LangChain does this) but Qdrant always reports them dashed.
        if record_id.isdigit():
            return record_id
        try:
            return str(uuid.UUID(record_id))
        except ValueError:
            return record_id

    @classmethod
    def _point_id(cls, rid: str):
        return int(rid) if rid.isdigit() else cls.normalize_id(rid)

    def _subject_filter(self, subject_id: str) -> dict:
        return {"must": [{"key": self.opt("subject_field"), "match": {"value": subject_id}}]}

    def _existing(self, record_ids: list[str]) -> set[str]:
        """Normalized ids of the given records that exist."""
        found: set[str] = set()
        for batch in chunks(record_ids, 256):
            resp = self.request(
                "POST",
                self.path,
                json={"ids": [self._point_id(r) for r in batch], "with_payload": False, "with_vector": False},
            )
            found |= {self.normalize_id(str(p["id"])) for p in resp.json().get("result") or []}
        return found

    def delete(self, record_ids):
        existing = self._existing(list(record_ids))
        for batch in chunks(sorted(existing), 256):
            self.request("POST", f"{self.path}/delete", params={"wait": "true"},
                         json={"points": [self._point_id(r) for r in batch]})
        return {rid: Outcome.DELETED if self.normalize_id(rid) in existing else Outcome.NOT_FOUND
                for rid in record_ids}

    def verify(self, record_ids):
        existing = self._existing(list(record_ids))
        return {rid: Presence.PRESENT if self.normalize_id(rid) in existing else Presence.GONE for rid in record_ids}

    def discover(self, subject_id):
        ids: list[str] = []
        offset = None
        while True:
            body = {"filter": self._subject_filter(subject_id), "limit": 256, "with_payload": False, "with_vector": False}
            if offset is not None:
                body["offset"] = offset
            result = self.request("POST", f"{self.path}/scroll", json=body).json().get("result") or {}
            ids.extend(str(p["id"]) for p in result.get("points") or [])
            offset = result.get("next_page_offset")
            if offset is None:
                return ids

    def delete_subject(self, subject_id):
        n = len(self.discover(subject_id))
        self.request("POST", f"{self.path}/delete", params={"wait": "true"},
                     json={"filter": self._subject_filter(subject_id)})
        return n


class PineconeConnector(HTTPConnector):
    """Options: url (the index host), namespace, api_key_env, api_version,
    id_prefix (e.g. "{subject_id}#": enables discovery when vector ids start with the subject id).

    Pinecone serverless indexes can't delete by metadata filter, so discovery
    relies on an id prefix convention. Deletes are eventually consistent, so
    verification is retried (see verify_attempts in the store config).
    """

    type = "pinecone"

    @property
    def capabilities(self):
        caps = {Capability.DELETE, Capability.VERIFY}
        if self.opt("id_prefix"):
            caps |= {Capability.DISCOVER}
        return frozenset(caps)

    def headers(self):
        return {"Api-Key": self.secret(), "X-Pinecone-API-Version": self.opt("api_version", "2025-04")}

    @property
    def namespace(self) -> str:
        return self.opt("namespace", "")

    def _existing(self, record_ids: list[str]) -> set[str]:
        found: set[str] = set()
        for batch in chunks(record_ids, 100):
            params = [("ids", r) for r in batch] + [("namespace", self.namespace)]
            resp = self.request("GET", "/vectors/fetch", params=params)
            found |= set((resp.json().get("vectors") or {}).keys())
        return found

    def delete(self, record_ids):
        existing = self._existing(list(record_ids))
        for batch in chunks(sorted(existing), 1000):
            self.request("POST", "/vectors/delete", json={"ids": batch, "namespace": self.namespace})
        return {rid: Outcome.DELETED if rid in existing else Outcome.NOT_FOUND for rid in record_ids}

    def verify(self, record_ids):
        existing = self._existing(list(record_ids))
        return {rid: Presence.PRESENT if rid in existing else Presence.GONE for rid in record_ids}

    def discover(self, subject_id):
        prefix = self.opt("id_prefix")
        if not prefix:
            raise ConnectorError("discovery needs the id_prefix option")
        ids: list[str] = []
        token = None
        while True:
            params = {"prefix": prefix.format(subject_id=subject_id), "namespace": self.namespace}
            if token:
                params["paginationToken"] = token
            data = self.request("GET", "/vectors/list", params=params).json()
            ids.extend(v["id"] for v in data.get("vectors") or [])
            token = (data.get("pagination") or {}).get("next")
            if not token:
                return ids
