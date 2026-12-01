"""Anthropic Messages API format."""

from __future__ import annotations

import json
from typing import AsyncIterator

from ..engine import Segment, string_leaves
from ..models import Verdict
from ..streaming import StreamGuard
from .base import GuardFactory, ProviderAdapter, SSEEvent


def _text_blocks(blocks: list, role: str) -> list[Segment]:
    segs: list[Segment] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            segs.append(Segment(block, "text", role))
        elif btype == "tool_result":
            inner = block.get("content")
            if isinstance(inner, str):
                segs.append(Segment(block, "content", "tool"))
            elif isinstance(inner, list):
                segs.extend(_text_blocks(inner, "tool"))
        elif btype == "document":
            source = block.get("source") or {}
            if source.get("type") == "text" and isinstance(source.get("data"), str):
                segs.append(Segment(source, "data", "tool"))
    return segs


class AnthropicAdapter(ProviderAdapter):
    name = "anthropic"
    upstream_path = "/v1/messages"

    def end_user(self, body: dict) -> str | None:
        meta = body.get("metadata") or {}
        value = meta.get("user_id") if isinstance(meta, dict) else None
        return str(value) if value else None

    def input_segments(self, body: dict) -> list[Segment]:
        segs: list[Segment] = []
        system = body.get("system")
        if isinstance(system, str):
            segs.append(Segment(body, "system", "system"))
        elif isinstance(system, list):
            segs.extend(_text_blocks(system, "system"))
        for msg in body.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user")
            content = msg.get("content")
            if isinstance(content, str):
                segs.append(Segment(msg, "content", role))
            elif isinstance(content, list):
                segs.extend(_text_blocks(content, role))
        return segs

    def output_segments(self, body: dict) -> list[Segment]:
        segs: list[Segment] = []
        for block in body.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                segs.append(Segment(block, "text", "assistant"))
            elif block.get("type") == "tool_use" and isinstance(block.get("input"), (dict, list)):
                segs.extend(string_leaves(block["input"], "tool_call"))
        return segs

    def input_block_body(self, verdict: Verdict, message: str, request_id: str) -> dict:
        cats = verdict.blocking_categories()
        return {
            "type": "error",
            "error": {
                "type": "aifw_policy_violation",
                "message": f"{message} ({', '.join(cats)})",
                "categories": cats,
                "request_id": request_id,
            },
        }

    def block_output(self, body: dict, message: str) -> None:
        body["content"] = [{"type": "text", "text": message}]
        body["stop_reason"] = "refusal"

    async def stream(
        self, events: AsyncIterator[SSEEvent], make_guard: GuardFactory, block_message: str
    ) -> AsyncIterator[str]:
        guards: dict[int, StreamGuard] = {}

        def text_delta(index: int, text: str) -> str:
            data = {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text}}
            return SSEEvent(json.dumps(data), "content_block_delta").encode()

        def block_events(index: int) -> str:
            return "".join(
                [
                    text_delta(index, block_message),
                    SSEEvent(json.dumps({"type": "content_block_stop", "index": index}), "content_block_stop").encode(),
                    SSEEvent(
                        json.dumps(
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "refusal", "stop_sequence": None},
                                "usage": {"output_tokens": 0},
                            }
                        ),
                        "message_delta",
                    ).encode(),
                    SSEEvent(json.dumps({"type": "message_stop"}), "message_stop").encode(),
                ]
            )

        async for ev in events:
            try:
                data = json.loads(ev.data)
            except json.JSONDecodeError:
                yield ev.encode()
                continue
            etype = data.get("type") if isinstance(data, dict) else None

            if etype == "content_block_delta" and (data.get("delta") or {}).get("type") == "text_delta":
                index = data.get("index", 0)
                guard = guards.get(index)
                if guard is None:
                    guard = guards[index] = make_guard()
                res = guard.feed(data["delta"].get("text") or "")
                if res.blocked:
                    yield block_events(index)
                    return
                if res.text:
                    yield text_delta(index, res.text)
                continue

            # Release held-back text before the event that closes its block.
            if etype == "content_block_stop":
                to_flush = [data.get("index", 0)]
            elif etype in ("message_delta", "message_stop", "error"):
                to_flush = list(guards)
            else:
                to_flush = []
            for index in to_flush:
                guard = guards.get(index)
                if guard is None:
                    continue
                res = guard.flush()
                if res.blocked:
                    yield block_events(index)
                    return
                if res.text:
                    yield text_delta(index, res.text)
            yield ev.encode()
