"""Automatic tracking: wrap the clients an AI app already uses, so every write is
recorded in Lethe without hand-written track() calls.

    from lethe.autotrack import Tracker, track_qdrant, track_langchain, track_openai_files
    from lethe.client import LetheClient

    tracker = Tracker.for_client(LetheClient("https://lethe.example.com", api_key="lk_..."))
    qdrant = track_qdrant(QdrantClient(url=...), tracker, store="doc-embeddings", subject_field="user_id")
    vectorstore = track_langchain(QdrantVectorStore(...), tracker, store="doc-embeddings")
    openai_client = track_openai_files(OpenAI(), tracker, store="openai-uploads")

    # Writes whose data doesn't name the user (e.g. file uploads) take it from the
    # request context; set it once per request:
    with tracker.subject(current_user.id):
        openai_client.files.create(file=f, purpose="user_data")

Tracking never blocks or breaks the app: writes are queued in memory and sent
in batches by a background thread, retried with backoff if Lethe is
unreachable. If the queue overflows, the oldest entries are dropped and
counted in `tracker.stats` (Lethe's discovery sweep still finds tagged copies).
"""

from __future__ import annotations

import atexit
import contextvars
import functools
import logging
import threading
import time
import weakref
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Any, Callable, Iterable

log = logging.getLogger("lethe.autotrack")

_subject: contextvars.ContextVar[str | None] = contextvars.ContextVar("lethe_subject", default=None)
_inside: contextvars.ContextVar[frozenset] = contextvars.ContextVar("lethe_inside_wrapper", default=frozenset())


def current_subject() -> str | None:
    return _subject.get()


def set_subject(subject_id: str | None) -> contextvars.Token:
    return _subject.set(subject_id)


Sink = Callable[[list[dict]], None]


class Tracker:
    def __init__(self, sink: Sink, background: bool = True, flush_interval: float = 1.0, max_batch: int = 500,
                 max_queue: int = 100_000):
        self.sink = sink
        self.background = background
        self.flush_interval = flush_interval
        self.max_batch = max_batch
        self.max_queue = max_queue
        self.stats = {"queued": 0, "sent": 0, "dropped": 0, "failed_sends": 0, "writes_without_subject": 0}
        self._queue: deque[dict] = deque()
        self._cond = threading.Condition()
        self._stop = False
        self._warned: set[str] = set()
        self._thread: threading.Thread | None = None
        if background:
            self._thread = threading.Thread(target=self._loop, name="lethe-tracker", daemon=True)
            self._thread.start()
            ref = weakref.ref(self)
            atexit.register(lambda: (t := ref()) is not None and t.close(timeout=5))

    # construction ---------------------------------------------------------------

    @classmethod
    def for_client(cls, client, **kw) -> "Tracker":
        """Send to a Lethe server through LetheClient."""
        return cls(lambda items: client.track_batch(items), **kw)

    @classmethod
    def for_engine(cls, engine, tenant, **kw) -> "Tracker":
        """Write straight to an embedded engine (single-process apps, tests)."""
        def sink(items: list[dict]) -> None:
            for it in items:
                engine.track(tenant, it["subject_id"], it["store"], it["record_ids"], it.get("kind"))
        return cls(sink, **kw)

    # recording ----------------------------------------------------------------------

    @contextmanager
    def subject(self, subject_id: str):
        token = _subject.set(subject_id)
        try:
            yield
        finally:
            _subject.reset(token)

    def track(self, subject_id: str | None, store: str, record_ids: Iterable[Any], kind: str | None = None) -> None:
        ids = [str(r) for r in record_ids if r is not None]
        if not ids:
            return
        subject_id = subject_id if subject_id is not None else current_subject()
        if subject_id is None:
            self.stats["writes_without_subject"] += len(ids)
            if store not in self._warned:
                self._warned.add(store)
                log.warning("lethe: write to store %r has no subject (no metadata field and no "
                            "tracker.subject(...) context); it was not tracked", store)
            return
        item = {"subject_id": str(subject_id), "store": store, "record_ids": ids, "kind": kind}
        if not self.background:
            self._send([item])
            return
        with self._cond:
            self._queue.append(item)
            self.stats["queued"] += 1
            while len(self._queue) > self.max_queue:
                self._queue.popleft()
                self.stats["dropped"] += 1
            if len(self._queue) >= self.max_batch:
                self._cond.notify()

    def tracks(self, store: str, ids: Callable[[Any], Iterable[Any]], subject: Callable[..., str | None] | None = None,
               kind: str | None = None):
        """Decorator for the app's own write functions:

            @tracker.tracks("crm-notes", ids=lambda result: [result.id],
                            subject=lambda *args, **kwargs: kwargs["user_id"])
            def save_note(*, user_id, text): ...
        """
        def deco(fn):
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                result = fn(*args, **kwargs)
                try:
                    sid = subject(*args, **kwargs) if subject else None
                    self.track(sid, store, ids(result), kind)
                except Exception:
                    log.exception("lethe: tracking %s failed (the write itself succeeded)", fn.__name__)
                return result
            return wrapper
        return deco

    # sending ------------------------------------------------------------------------

    @staticmethod
    def _coalesce(items: list[dict]) -> list[dict]:
        merged: dict[tuple, list[str]] = defaultdict(list)
        for it in items:
            merged[(it["subject_id"], it["store"], it.get("kind"))].extend(it["record_ids"])
        return [{"subject_id": s, "store": st, "kind": k, "record_ids": list(dict.fromkeys(ids))}
                for (s, st, k), ids in merged.items()]

    def _send(self, items: list[dict]) -> None:
        batch = self._coalesce(items)
        self.sink(batch)
        self.stats["sent"] += sum(len(b["record_ids"]) for b in batch)

    def _take(self) -> list[dict]:
        with self._cond:
            n = min(self.max_batch, len(self._queue))
            return [self._queue.popleft() for _ in range(n)]

    def _loop(self) -> None:
        backoff = 0.0
        while True:
            with self._cond:
                if not self._stop:
                    self._cond.wait(timeout=backoff or self.flush_interval)
                stopping = self._stop
            items = self._take()
            if items:
                try:
                    self._send(items)
                    backoff = 0.0
                except Exception as exc:
                    self.stats["failed_sends"] += 1
                    log.warning("lethe: sending %d tracked writes failed (%s); will retry", len(items), exc)
                    with self._cond:
                        self._queue.extendleft(reversed(items))
                    backoff = min(30.0, max(1.0, backoff * 2))
                    if stopping:
                        return
            if stopping and not self._queue:
                return

    def flush(self, timeout: float = 10.0) -> bool:
        """Send everything queued now. Returns True if the queue is empty."""
        if not self.background:
            return True
        deadline = time.time() + timeout
        while time.time() < deadline:
            items = self._take()
            if not items:
                return True
            try:
                self._send(items)
            except Exception:
                with self._cond:
                    self._queue.extendleft(reversed(items))
                time.sleep(0.2)
        return not self._queue

    def close(self, timeout: float = 10.0) -> None:
        self.flush(timeout)
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None


# --- wrappers ------------------------------------------------------------------------


def _get(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _lookup(payload: Any, field: str):
    """Read `field` from a payload/metadata dict; dots reach into nested dicts."""
    cur = payload
    for part in field.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _patch(obj: Any, method: str, make_wrapper: Callable[[Callable], Callable]) -> None:
    original = getattr(obj, method)
    if getattr(original, "__lethe_wrapped__", False):
        return  # already wrapped
    wrapper = make_wrapper(original)
    wrapper.__lethe_wrapped__ = True  # type: ignore[attr-defined]
    setattr(obj, method, wrapper)


def _by_subject(pairs: Iterable[tuple[Any, Any]]) -> dict[Any, list]:
    out: dict[Any, list] = defaultdict(list)
    for rid, sid in pairs:
        out[sid].append(rid)
    return out


def track_qdrant(client, tracker: Tracker, store: str, collection: str | None = None,
                 subject_field: str = "subject_id", kind: str = "embedding"):
    """Track points written with qdrant_client.QdrantClient.upsert / upload_points.
    The subject comes from each point's payload[subject_field], else the request context."""

    def points_of(points) -> list[tuple[Any, Any]]:
        if hasattr(points, "ids") and hasattr(points, "payloads"):  # models.Batch
            payloads = points.payloads or [None] * len(points.ids)
            return [(i, _lookup(p or {}, subject_field)) for i, p in zip(points.ids, payloads)]
        return [(_get(p, "id"), _lookup(_get(p, "payload") or {}, subject_field)) for p in points]

    def record(collection_name, points) -> None:
        if collection is not None and collection_name != collection:
            return
        for sid, ids in _by_subject(points_of(points)).items():
            tracker.track(sid, store, ids, kind)

    def wrap_upsert(original):
        @functools.wraps(original)
        def upsert(collection_name, points, *args, **kwargs):
            result = original(collection_name, points, *args, **kwargs)
            record(collection_name, points)
            return result
        return upsert

    def wrap_upload(original):
        @functools.wraps(original)
        def upload_points(collection_name, points, *args, **kwargs):
            points = list(points)  # it may be a one-shot iterator
            result = original(collection_name, points, *args, **kwargs)
            record(collection_name, points)
            return result
        return upload_points

    _patch(client, "upsert", wrap_upsert)
    if hasattr(client, "upload_points"):
        _patch(client, "upload_points", wrap_upload)
    return client


def track_pinecone(index, tracker: Tracker, store: str, namespace: str | None = None,
                   subject_field: str = "subject_id", kind: str = "embedding"):
    """Track vectors written with a Pinecone Index.upsert. Vectors may be tuples
    (id, values[, metadata]), dicts or Vector objects."""

    def pairs(vectors) -> list[tuple[Any, Any]]:
        out = []
        for v in vectors:
            if isinstance(v, (tuple, list)):
                vid, meta = v[0], (v[2] if len(v) > 2 else None)
            else:
                vid, meta = _get(v, "id"), _get(v, "metadata")
            out.append((vid, _lookup(meta or {}, subject_field)))
        return out

    def wrap(original):
        @functools.wraps(original)
        def upsert(vectors=None, *args, **kwargs):
            vectors = list(vectors or kwargs.get("vectors") or [])
            result = original(vectors, *args, **{k: v for k, v in kwargs.items() if k != "vectors"})
            ns = kwargs.get("namespace", args[0] if args else "")
            if namespace is None or (ns or "") == namespace:
                for sid, ids in _by_subject(pairs(vectors)).items():
                    tracker.track(sid, store, ids, kind)
            return result
        return upsert

    _patch(index, "upsert", wrap)
    return index


def track_langchain(vectorstore, tracker: Tracker, store: str, subject_field: str = "subject_id",
                    kind: str = "embedding"):
    """Track documents added to any LangChain VectorStore (add_texts / add_documents).
    The subject comes from each document's metadata[subject_field], else the request context.
    For LangChain's Qdrant store, set the Lethe store's subject_field to "metadata.<field>"."""
    key = id(vectorstore)

    def guarded(original, extract):
        @functools.wraps(original)
        def method(*args, **kwargs):
            inside = _inside.get()
            if key in inside:  # add_documents and add_texts call each other internally
                return original(*args, **kwargs)
            token = _inside.set(inside | {key})
            try:
                ids = original(*args, **kwargs)
            finally:
                _inside.reset(token)
            metas = extract(args, kwargs)
            subjects = [_lookup(m or {}, subject_field) for m in metas] if metas else [None] * len(ids or [])
            for sid, rids in _by_subject(zip(ids or [], subjects)).items():
                tracker.track(sid, store, rids, kind)
            return ids
        return method

    def metas_from_texts(args, kwargs):
        metas = kwargs.get("metadatas", args[1] if len(args) > 1 else None)
        return list(metas) if metas else None

    def metas_from_docs(args, kwargs):
        docs = kwargs.get("documents", args[0] if args else [])
        return [getattr(d, "metadata", None) for d in docs]

    _patch(vectorstore, "add_texts", lambda o: guarded(o, metas_from_texts))
    _patch(vectorstore, "add_documents", lambda o: guarded(o, metas_from_docs))
    return vectorstore


def track_openai_files(client, tracker: Tracker, store: str, kind: str = "file"):
    """Track files uploaded with openai.OpenAI().files.create. Uploads don't name the
    user, so the subject comes from the request context (tracker.subject / middleware)."""

    def wrap(original):
        @functools.wraps(original)
        def create(*args, **kwargs):
            result = original(*args, **kwargs)
            tracker.track(None, store, [_get(result, "id")], kind)
            return result
        return create

    _patch(client.files, "create", wrap)
    return client


def track_mem0(client, tracker: Tracker, store: str, kind: str = "memory"):
    """Track memories added with mem0's MemoryClient.add when ids come back synchronously.
    (Mem0's async mode returns no ids; Lethe's discovery by user_id still finds them.)"""

    def wrap(original):
        @functools.wraps(original)
        def add(*args, **kwargs):
            result = original(*args, **kwargs)
            items = result.get("results", []) if isinstance(result, dict) else (result or [])
            ids = [_get(m, "id") for m in items if isinstance(m, dict) or hasattr(m, "id")]
            tracker.track(kwargs.get("user_id"), store, ids, kind)
            return result
        return add

    _patch(client, "add", wrap)
    return client


class SubjectMiddleware:
    """ASGI middleware (FastAPI, Starlette, Django ASGI) that sets the tracking subject
    for each request:

        app.add_middleware(SubjectMiddleware, get_subject=lambda scope: scope["state"].get("user_id"))
    """

    def __init__(self, app, get_subject: Callable[[dict], str | None]):
        self.app = app
        self.get_subject = get_subject

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        try:
            sid = self.get_subject(scope)
        except Exception:
            sid = None
        token = _subject.set(sid)
        try:
            await self.app(scope, receive, send)
        finally:
            _subject.reset(token)
