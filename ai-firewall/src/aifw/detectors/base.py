from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Direction, Finding, ScanContext


class Detector(ABC):
    """A detector looks at one piece of text and reports suspicious spans.

    Detectors only *find* things. What happens next (log, redact, block) is
    decided by the tenant's policy in the engine, never by the detector.
    """

    name: str = "detector"
    directions: frozenset[Direction] = frozenset({Direction.INPUT, Direction.OUTPUT})
    # Skip text written by the app itself (system/developer prompts).
    skip_trusted_roles: bool = False

    def applies(self, ctx: ScanContext) -> bool:
        if ctx.direction not in self.directions:
            return False
        if self.skip_trusted_roles and ctx.role_is_trusted:
            return False
        return True

    @abstractmethod
    def scan(self, text: str, ctx: ScanContext) -> list[Finding]:
        raise NotImplementedError
