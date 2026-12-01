"""API keys, tokens and private keys.

Secrets are masked, never restored: a key pasted into a chat should not reach
the model provider, and a key the model produces should not reach the user.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..models import Category, Finding, ScanContext, Severity
from .base import Detector


@dataclass(frozen=True)
class _SecretPattern:
    label: str
    regex: re.Pattern[str]
    severity: Severity
    what: str
    group: int = 0


_PATTERNS = [
    _SecretPattern(
        "PRIVATE_KEY",
        re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----[\s\S]+?-----END (?:[A-Z]+ )*PRIVATE KEY-----"),
        Severity.CRITICAL,
        "private key block",
    ),
    _SecretPattern("AWS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), Severity.CRITICAL, "AWS access key ID"),
    _SecretPattern("ANTHROPIC_KEY", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"), Severity.CRITICAL, "Anthropic API key"),
    _SecretPattern(
        "OPENAI_KEY",
        re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "OpenAI-style API key",
    ),
    _SecretPattern(
        "GITHUB_TOKEN",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
        Severity.CRITICAL,
        "GitHub token",
    ),
    _SecretPattern("SLACK_TOKEN", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), Severity.HIGH, "Slack token"),
    _SecretPattern(
        "STRIPE_KEY", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), Severity.CRITICAL, "Stripe secret key"
    ),
    _SecretPattern("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), Severity.HIGH, "Google API key"),
    _SecretPattern(
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        Severity.HIGH,
        "JSON Web Token",
    ),
    _SecretPattern(
        "CREDENTIAL",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)\b"
            r"[\"']?\s*[:=]\s*[\"']?([^\s\"'`,;]{8,})"
        ),
        Severity.MEDIUM,
        "credential in key=value form",
        group=1,
    ),
]

_PLACEHOLDER_HINTS = ("<", "{", "$", "xxxx", "****", "your_", "your-", "example", "[redacted")


class SecretsDetector(Detector):
    name = "secrets"

    def scan(self, text: str, ctx: ScanContext) -> list[Finding]:
        out: list[Finding] = []
        for p in _PATTERNS:
            for m in p.regex.finditer(text):
                value = m.group(p.group)
                if p.label == "CREDENTIAL" and any(h in value.lower() for h in _PLACEHOLDER_HINTS):
                    continue
                out.append(
                    Finding(
                        detector=self.name,
                        category=Category.SECRET,
                        severity=p.severity,
                        start=m.start(p.group),
                        end=m.end(p.group),
                        message=p.what,
                        label=p.label,
                    )
                )
        return out
