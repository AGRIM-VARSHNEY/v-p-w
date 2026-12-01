"""What every LLM provider adapter must do, plus SSE and header helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import AsyncIterator, Callable, Mapping

from ..engine import Segment
from ..models import Verdict
from ..streaming import StreamGuard


@dataclass
class SSEEvent:
    data: str
    event: str | None = None

    def encode(self) -> str:
        head = f"event: {self.event}\n" if self.event else ""
        body = "".join(f"data: {line}\n" for line in self.data.split("\n"))
        return f"{head}{body}\n"


async def parse_sse(lines: AsyncIterator[str]) -> AsyncIterator[SSEEvent]:
    event: str | None = None
    data: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if line == "":
            if data:
                yield SSEEvent("\n".join(data), event)
            event, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data:
        yield SSEEvent("\n".join(data), event)


GuardFactory = Callable[[], StreamGuard]

_FORWARD_REQUEST_HEADERS = {"authorization", "x-api-key", "content-type", "accept", "user-agent"}
_FORWARD_REQUEST_PREFIXES = ("anthropic-", "openai-", "x-stainless-")
_FORWARD_RESPONSE_HEADERS = {"x-request-id", "request-id", "retry-after", "openai-processing-ms"}
_FORWARD_RESPONSE_PREFIXES = ("x-ratelimit-", "anthropic-ratelimit-", "openai-")


def forward_request_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Pass the app's provider credentials through; never our own x-aifw-* headers."""
    out = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk in _FORWARD_REQUEST_HEADERS or lk.startswith(_FORWARD_REQUEST_PREFIXES):
            out[lk] = v
    return out


def forward_response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    out = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk in _FORWARD_RESPONSE_HEADERS or lk.startswith(_FORWARD_RESPONSE_PREFIXES):
            out[lk] = v
    return out


class ProviderAdapter(ABC):
    name: str
    upstream_path: str

    @abstractmethod
    def end_user(self, body: dict) -> str | None:
        """End-user id carried in the request body, if the app sets one."""

    @abstractmethod
    def input_segments(self, body: dict) -> list[Segment]: ...

    @abstractmethod
    def output_segments(self, body: dict) -> list[Segment]: ...

    @abstractmethod
    def input_block_body(self, verdict: Verdict, message: str, request_id: str) -> dict: ...

    @abstractmethod
    def block_output(self, body: dict, message: str) -> None:
        """Replace a response's content with the block message, in place."""

    @abstractmethod
    def stream(
        self, events: AsyncIterator[SSEEvent], make_guard: GuardFactory, block_message: str
    ) -> AsyncIterator[str]:
        """Re-emit an upstream SSE stream with every text delta passed through a guard."""

    @staticmethod
    def error_body(message: str, err_type: str, request_id: str | None = None) -> dict:
        body: dict = {"error": {"message": message, "type": err_type}}
        if request_id:
            body["error"]["request_id"] = request_id
        return body
