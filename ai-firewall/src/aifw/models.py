"""Core types shared by detectors, the policy engine and the proxy."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Direction(str, Enum):
    INPUT = "input"  # app -> model (prompts, documents, tool results)
    OUTPUT = "output"  # model -> app (answers, tool calls)


class Severity(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return _SEVERITY_RANK[self]


_SEVERITY_RANK = {Severity.LOW: 1, Severity.MEDIUM: 2, Severity.HIGH: 3, Severity.CRITICAL: 4}


class Action(str, Enum):
    ALLOW = "allow"  # ignore the finding entirely
    LOG = "log"  # record it, change nothing
    REDACT = "redact"  # replace the matched text, then forward
    BLOCK = "block"  # refuse the request / response

    @property
    def rank(self) -> int:
        return _ACTION_RANK[self]


_ACTION_RANK = {Action.ALLOW: 0, Action.LOG: 1, Action.REDACT: 2, Action.BLOCK: 3}


class Category(str, Enum):
    PROMPT_INJECTION = "prompt_injection"
    HIDDEN_TEXT = "hidden_text"
    PII = "pii"
    SECRET = "secret"
    CANARY_LEAK = "canary_leak"
    SYSTEM_PROMPT_LEAK = "system_prompt_leak"
    EXFILTRATION = "exfiltration"


@dataclass(frozen=True)
class Finding:
    """One suspicious span found by a detector."""

    detector: str
    category: Category
    severity: Severity
    start: int
    end: int
    message: str
    # Short uppercase tag used in placeholders, e.g. EMAIL -> [EMAIL_1].
    label: str = ""
    # Text to put in place of the span when redacting. None = engine default.
    replacement: str | None = None
    # Whether a redacted value may be restored in the model's answer.
    restorable: bool = False


@dataclass
class ScanContext:
    direction: Direction
    tenant_id: str = "default"
    role: str | None = None
    end_user: str | None = None
    trusted_roles: frozenset[str] = frozenset({"system", "developer"})
    allowed_domains: tuple[str, ...] = ()

    @property
    def role_is_trusted(self) -> bool:
        return self.role is not None and self.role in self.trusted_roles


@dataclass
class AppliedFinding:
    finding: Finding
    action: Action
    role: str | None = None

    def to_public_dict(self) -> dict:
        """Serializable view that never includes the matched text itself."""
        f = self.finding
        return {
            "detector": f.detector,
            "category": f.category.value,
            "severity": f.severity.value,
            "action": self.action.value,
            "message": f.message,
            "role": self.role,
            "start": f.start,
            "end": f.end,
        }


@dataclass
class Verdict:
    findings: list[AppliedFinding] = field(default_factory=list)

    @property
    def action(self) -> Action:
        if not self.findings:
            return Action.ALLOW
        return max((a.action for a in self.findings), key=lambda a: a.rank)

    @property
    def blocked(self) -> bool:
        return self.action is Action.BLOCK

    @property
    def decision(self) -> str:
        return {
            Action.ALLOW: "allow",
            Action.LOG: "allow",
            Action.REDACT: "redacted",
            Action.BLOCK: "blocked",
        }[self.action]

    def blocking_categories(self) -> list[str]:
        cats = {a.finding.category.value for a in self.findings if a.action is Action.BLOCK}
        return sorted(cats)

    def extend(self, other: "Verdict") -> None:
        self.findings.extend(other.findings)
