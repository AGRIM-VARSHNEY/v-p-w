"""Canary tokens: tripwires that prove a leak happened.

Two kinds:

* system  - planted in a system prompt. Seeing it in model output means the
            system prompt is being leaked.
* data    - planted in one end-customer's data (e.g. a hidden line in each
            customer's documents), tagged with that customer's scope. Seeing it
            in a request or answer for a *different* customer means data is
            crossing between customers: a retrieval (RAG) isolation bug or a
            successful attack. Caught on input, it is stopped before the model
            ever sees the other customer's data.
"""

from __future__ import annotations

from ..canaries import CanaryRegistry
from ..models import Category, Direction, Finding, ScanContext, Severity
from .base import Detector


class CanaryDetector(Detector):
    name = "canary"

    def __init__(self, registry: CanaryRegistry):
        self.registry = registry

    def scan(self, text: str, ctx: ScanContext) -> list[Finding]:
        out: list[Finding] = []
        for m in self.registry.pattern.finditer(text):
            rec = self.registry.lookup(ctx.tenant_id, m.group(0))
            if rec is None:
                continue

            def add(category: Category, severity: Severity, message: str) -> None:
                out.append(
                    Finding(
                        detector=self.name,
                        category=category,
                        severity=severity,
                        start=m.start(),
                        end=m.end(),
                        message=message,
                        label="CANARY",
                        replacement="",
                    )
                )

            label = f" '{rec.label}'" if rec.label else ""
            if rec.kind == "system":
                if ctx.direction is Direction.OUTPUT:
                    add(Category.SYSTEM_PROMPT_LEAK, Severity.CRITICAL, f"system-prompt canary{label} in model output")
                elif not ctx.role_is_trusted:
                    add(
                        Category.SYSTEM_PROMPT_LEAK,
                        Severity.MEDIUM,
                        f"system-prompt canary{label} in untrusted input (the prompt was likely leaked earlier)",
                    )
                continue

            # data canary
            if ctx.end_user is None:
                add(
                    Category.CANARY_LEAK,
                    Severity.MEDIUM,
                    f"data canary{label} seen but the request names no end-user, so ownership can't be checked",
                )
            elif rec.scope != ctx.end_user:
                where = "model output" if ctx.direction is Direction.OUTPUT else "request context"
                add(
                    Category.CANARY_LEAK,
                    Severity.CRITICAL if ctx.direction is Direction.OUTPUT else Severity.HIGH,
                    f"data canary{label} belonging to another end-user found in {where}",
                )
        return out
