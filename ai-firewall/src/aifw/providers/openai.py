"""OpenAI Chat Completions format (also used by Groq, Together, OpenRouter, vLLM, ...)."""

from __future__ import annotations

import json
from typing import AsyncIterator

from ..engine import Segment
from ..models import Verdict
from ..streaming import StreamGuard
from .base import GuardFactory, ProviderAdapter, SSEEvent


class OpenAIAdapter(ProviderAdapter):
    name = "openai"
    upstream_path = "/v1/chat/completions"

    def end_user(self, body: dict) -> str | None:
        value = body.get("safety_identifier") or body.get("user")
        return str(value) if value else None

    def input_segments(self, body: dict) -> list[Segment]:
        segs: list[Segment] = []
        for msg in body.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user")
            content = msg.get("content")
            if isinstance(content, str):
                segs.append(Segment(msg, "content", role))
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        segs.append(Segment(part, "text", role))
        return segs

    def output_segments(self, body: dict) -> list[Segment]:
        segs: list[Segment] = []
        for choice in body.get("choices") or []:
            msg = choice.get("message") or {}
            if isinstance(msg.get("content"), str):
                segs.append(Segment(msg, "content", "assistant"))
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                if isinstance(fn.get("arguments"), str):
                    segs.append(Segment(fn, "arguments", "tool_call"))
        return segs

    def input_block_body(self, verdict: Verdict, message: str, request_id: str) -> dict:
        cats = verdict.blocking_categories()
        body = self.error_body(f"{message} ({', '.join(cats)})", "aifw_policy_violation", request_id)
        body["error"]["code"] = cats[0] if cats else None
        body["error"]["param"] = None
        return body

    def block_output(self, body: dict, message: str) -> None:
        for choice in body.get("choices") or []:
            choice["message"] = {"role": "assistant", "content": message}
            choice["finish_reason"] = "content_filter"

    async def stream(
        self, events: AsyncIterator[SSEEvent], make_guard: GuardFactory, block_message: str
    ) -> AsyncIterator[str]:
        guards: dict[int, StreamGuard] = {}
        meta: dict = {}

        def block_chunk(index: int) -> str:
            chunk = {
                **meta,
                "object": "chat.completion.chunk",
                "choices": [{"index": index, "delta": {"content": block_message}, "finish_reason": "content_filter"}],
            }
            return SSEEvent(json.dumps(chunk)).encode() + SSEEvent("[DONE]").encode()

        async for ev in events:
            if ev.data.strip() == "[DONE]":
                for index, guard in guards.items():
                    res = guard.flush()
                    if res.blocked:
                        yield block_chunk(index)
                        return
                    if res.text:
                        chunk = {**meta, "object": "chat.completion.chunk",
                                 "choices": [{"index": index, "delta": {"content": res.text}, "finish_reason": None}]}
                        yield SSEEvent(json.dumps(chunk)).encode()
                yield ev.encode()
                return

            try:
                chunk = json.loads(ev.data)
            except json.JSONDecodeError:
                yield ev.encode()
                continue
            if not isinstance(chunk, dict):
                yield ev.encode()
                continue
            meta = {k: chunk[k] for k in ("id", "created", "model") if k in chunk}

            for choice in chunk.get("choices") or []:
                index = choice.get("index", 0)
                guard = guards.get(index)
                if guard is None:
                    guard = guards[index] = make_guard()
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if isinstance(content, str) and content:
                    res = guard.feed(content)
                    if res.blocked:
                        yield block_chunk(index)
                        return
                    delta["content"] = res.text
                if choice.get("finish_reason") is not None:
                    res = guard.flush()
                    if res.blocked:
                        yield block_chunk(index)
                        return
                    if res.text:
                        delta["content"] = (delta.get("content") or "") + res.text
                        choice["delta"] = delta
            yield SSEEvent(json.dumps(chunk), ev.event).encode()
