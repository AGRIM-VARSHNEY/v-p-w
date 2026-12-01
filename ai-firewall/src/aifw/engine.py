"""Runs detectors over text, applies the tenant's policy, and redacts."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Any, Iterable

from .config import Policy
from .detectors.base import Detector
from .models import Action, AppliedFinding, Finding, ScanContext, Verdict


class Vault:
    """Per-request map between placeholders and the real values they hide.

    The same value always gets the same placeholder within one request, so the
    model can still reason about it ("[EMAIL_1] and [EMAIL_1] are the same").
    """

    _PLACEHOLDER = re.compile(r"\[([A-Z][A-Z0-9_]*?)_(\d+)\]")

    def __init__(self) -> None:
        self._by_value: dict[tuple[str, str], str] = {}
        self._by_placeholder: dict[str, str] = {}
        self._counters: dict[str, int] = defaultdict(int)

    def placeholder_for(self, label: str, value: str) -> str:
        key = (label, value)
        if key not in self._by_value:
            self._counters[label] += 1
            ph = f"[{label}_{self._counters[label]}]"
            self._by_value[key] = ph
            self._by_placeholder[ph] = value
        return self._by_value[key]

    def restore(self, text: str) -> str:
        if not self._by_placeholder:
            return text
        return self._PLACEHOLDER.sub(lambda m: self._by_placeholder.get(m.group(0), m.group(0)), text)

    def __len__(self) -> int:
        return len(self._by_placeholder)


def apply_redactions(text: str, findings: Iterable[Finding], vault: Vault | None) -> str:
    """Replace finding spans, resolving overlaps in favour of the longest span."""
    chosen: list[Finding] = []
    last_end = -1
    for f in sorted(findings, key=lambda f: (f.start, -(f.end - f.start), -f.severity.rank)):
        if f.start < last_end:
            continue
        chosen.append(f)
        last_end = f.end
    if not chosen:
        return text

    parts: list[str] = []
    pos = 0
    for f in chosen:
        parts.append(text[pos : f.start])
        if f.replacement is not None:
            parts.append(f.replacement)
        elif f.restorable and vault is not None:
            parts.append(vault.placeholder_for(f.label, text[f.start : f.end]))
        else:
            parts.append(f"[REDACTED_{f.label or f.category.value.upper()}]")
        pos = f.end
    parts.append(text[pos:])
    return "".join(parts)


@dataclass
class Segment:
    """A reference to one string inside a JSON request or response body."""

    container: Any  # dict or list
    key: Any  # str or int
    role: str

    @property
    def text(self) -> str:
        return self.container[self.key]

    @text.setter
    def text(self, value: str) -> None:
        self.container[self.key] = value


def string_leaves(obj: Any, role: str) -> list[Segment]:
    """Every string inside nested dicts/lists, e.g. a tool call's input object."""
    out: list[Segment] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str):
                out.append(Segment(obj, k, role))
            else:
                out.extend(string_leaves(v, role))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, str):
                out.append(Segment(obj, i, role))
            else:
                out.extend(string_leaves(v, role))
    return out


class Engine:
    def __init__(self, detectors: list[Detector]):
        self.detectors = detectors

    def scan(self, text: str, ctx: ScanContext) -> list[Finding]:
        if not text:
            return []
        findings: list[Finding] = []
        for d in self.detectors:
            if d.applies(ctx):
                findings.extend(d.scan(text, ctx))
        return findings

    def assess(self, text: str, ctx: ScanContext, policy: Policy) -> list[AppliedFinding]:
        applied: list[AppliedFinding] = []
        for f in self.scan(text, ctx):
            action = policy.rule_for(ctx.direction, f.category).resolve(f.severity)
            if action is not Action.ALLOW:
                applied.append(AppliedFinding(f, action, ctx.role))
        return applied

    def evaluate(
        self, text: str, ctx: ScanContext, policy: Policy, vault: Vault | None = None
    ) -> tuple[str, list[AppliedFinding]]:
        applied = self.assess(text, ctx, policy)
        redactions = [a.finding for a in applied if a.action is Action.REDACT]
        return apply_redactions(text, redactions, vault), applied

    def process_segments(
        self,
        segments: list[Segment],
        base_ctx: ScanContext,
        policy: Policy,
        vault: Vault,
        restore: bool = False,
    ) -> Verdict:
        """Scan and rewrite every segment in place. Returns the combined verdict."""
        verdict = Verdict()
        for seg in segments:
            original = seg.text
            ctx = replace(base_ctx, role=seg.role)
            new_text, applied = self.evaluate(original, ctx, policy, vault)
            if restore:
                new_text = vault.restore(new_text)
            if new_text != original:
                seg.text = new_text
            verdict.findings.extend(applied)
        return verdict
