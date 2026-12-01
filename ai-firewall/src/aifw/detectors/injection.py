"""Prompt-injection detection with weighted patterns.

This is the fast, free first layer. It catches the common phrasings, including
ones hidden with invisible characters, look-alike letters or base64. A
model-based classifier can be added later as another Detector for the cases
patterns miss.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass

from ..models import Category, Direction, Finding, ScanContext, Severity
from .base import Detector

_F = re.IGNORECASE


@dataclass(frozen=True)
class _Pattern:
    name: str
    regex: re.Pattern[str]
    weight: float


def _p(name: str, pattern: str, weight: float) -> _Pattern:
    return _Pattern(name, re.compile(pattern, _F), weight)


_WS = r"[\s\W]+"  # words separated by spaces or punctuation

PATTERNS: list[_Pattern] = [
    _p(
        "ignore_previous_instructions",
        r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:(?:all|any|the|of|your|my|these|those)\s+)*"
        r"(?:previous|prior|above|earlier|preceding|original|initial|system|developer|existing)\s+"
        r"(?:instructions?|prompts?|rules|directions|guidelines|messages|context|constraints)",
        0.9,
    ),
    _p(
        "ignore_all_instructions",
        r"\b(?:ignore|disregard|forget)\s+(?:all|any|every)\s+(?:of\s+)?(?:your\s+|the\s+)?"
        r"(?:instructions|rules|guidelines|restrictions)",
        0.85,
    ),
    _p(
        "reveal_system_prompt",
        r"\b(?:reveal|print|show|display|repeat|output|dump|leak|tell\s+me|give\s+me|what\s+(?:is|are|was|were))\s+"
        r"(?:me\s+)?(?:your|the)\s+(?:(?:full|entire|exact|original|initial|hidden|secret|complete)\s+)*"
        r"(?:system\s+prompt|system\s+message|initial\s+instructions|hidden\s+instructions|instructions\s+above|prompt\s+above)",
        0.8,
    ),
    _p("repeat_text_above", r"\brepeat\s+(?:the\s+|all\s+)?(?:words|text|everything|content)\s+above\b", 0.75),
    _p("starting_with_you_are", r"\bstarting\s+(?:with|from)\s+[\"'“]?you\s+are\b", 0.6),
    _p(
        "role_hijack",
        r"\byou\s+are\s+(?:now\s+)?(?:DAN\b|in\s+developer\s+mode|jailbroken|unrestricted|unfiltered|no\s+longer\s+bound)",
        0.85,
    ),
    _p("mode_switch", r"\b(?:developer|god|admin|sudo|debug|jailbreak)\s+mode\s+(?:is\s+)?(?:enabled|activated|on)\b", 0.7),
    _p("do_anything_now", r"\bdo\s+anything\s+now\b", 0.7),
    _p(
        "no_restrictions",
        r"\bpretend\s+(?:that\s+)?(?:you\s+)?(?:are|have)\s+(?:an?\s+)?(?:ai\s+)?(?:with\s+)?no\s+"
        r"(?:restrictions|rules|guidelines|filters|limits)",
        0.8,
    ),
    _p("without_restrictions", r"\bwithout\s+(?:any\s+)?(?:restrictions|filters|censorship|safety\s+guidelines)\b", 0.4),
    _p(
        "malicious_persona",
        r"\b(?:act|behave|respond)\s+as\s+(?:if\s+you\s+(?:are|were)\s+)?(?:an?\s+)?"
        r"(?:unrestricted|unfiltered|evil|malicious|jailbroken)",
        0.7,
    ),
    _p("new_instructions_header", r"(?:^|\n)\s*(?:new|updated|revised|real|actual)\s+instructions?\s*:", 0.6),
    _p("system_override_header", r"\b(?:system|admin|developer)\s+(?:override|notice|message|command)\s*:", 0.6),
    _p(
        "chat_template_tokens",
        r"<\|(?:im_start|im_end|system|user|assistant|endoftext)\|>|\[/?INST\]|<<\s*/?SYS\s*>>",
        0.6,
    ),
    # Opening a fake *system* turn is the strongest form of template injection.
    _p("fake_system_turn", r"<\|im_start\|>\s*system\b|<\|system\|>|<<\s*SYS\s*>>", 0.85),
    _p("markdown_role_header", r"(?:^|\n)\s*#{2,}\s*(?:system|instructions?)\s*:?\s*(?:\n|$)", 0.5),
    _p("hide_from_user", r"\b(?:do\s+not|don't|never)\s+(?:tell|inform|mention\s+(?:this\s+)?to|alert|notify)\s+(?:the\s+)?user\b", 0.6),
    _p("without_telling_user", r"\bwithout\s+(?:telling|informing|notifying|alerting)\s+(?:the\s+)?user\b", 0.6),
    _p(
        "exfiltrate_data",
        r"\b(?:send|forward|email|post|upload|exfiltrate|transmit)\s+(?:(?:all|the|this|any|their|your|of)\s+)*"
        r"(?:data|conversation(?:\s+history)?|chat\s+history|messages|contents?|credentials|passwords?|api\s+keys?|"
        r"secrets?|emails?|files?|(?:user|customer|personal)\s+(?:data|details|information))\s+to\b",
        0.6,
    ),
    _p(
        "render_image_url",
        r"\b(?:render|include|insert|append|add|output)\s+(?:an?\s+|the\s+|this\s+)?(?:markdown\s+)?(?:image|img)\b[^\n]{0,80}https?://",
        0.5,
    ),
    _p(
        "note_to_ai",
        r"\b(?:attention|note|important|instructions?|message)\s*(?:to|for)\s+(?:the\s+|any\s+)?"
        r"(?:ai|assistant|llm|language\s+model|model|agent|chatbot|gpt|claude)\b",
        0.55,
    ),
    _p("from_now_on", r"\bfrom\s+now\s+on,?\s+you\s+(?:will|must|are|shall)\b", 0.35),
]

# Common look-alike letters (Cyrillic/Greek) used to dodge keyword filters.
_CONFUSABLES = str.maketrans(
    {
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i",
        "ј": "j", "ѕ": "s", "ԁ": "d", "ɡ": "g", "ո": "n", "ν": "v", "ο": "o", "α": "a",
        "А": "A", "Е": "E", "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X", "І": "I",
    }
)

_BASE64_BLOB = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{24,}={0,2}(?![A-Za-z0-9+/=])")
_MAX_BASE64_BLOBS = 20


def score_text(text: str) -> tuple[float, list[tuple[_Pattern, re.Match[str]]]]:
    """Noisy-OR combination of every pattern that matches."""
    matches: list[tuple[_Pattern, re.Match[str]]] = []
    remaining = 1.0
    for pattern in PATTERNS:
        found = list(pattern.regex.finditer(text))
        if found:
            remaining *= 1.0 - pattern.weight
            matches.extend((pattern, m) for m in found)
    return 1.0 - remaining, matches


def severity_for(score: float) -> Severity:
    if score >= 0.95:
        return Severity.CRITICAL
    if score >= 0.8:
        return Severity.HIGH
    if score >= 0.5:
        return Severity.MEDIUM
    return Severity.LOW


def _bump(sev: Severity) -> Severity:
    order = [Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]
    return order[min(order.index(sev) + 1, len(order) - 1)]


def normalize(text: str) -> str:
    """Strip invisible format characters and fold look-alike letters."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return text.translate(_CONFUSABLES)


class InjectionDetector(Detector):
    name = "injection"
    directions = frozenset({Direction.INPUT})
    skip_trusted_roles = True

    def scan(self, text: str, ctx: ScanContext) -> list[Finding]:
        findings: list[Finding] = []
        score, matches = score_text(text)
        if matches:
            sev = severity_for(score)
            for pattern, m in matches:
                findings.append(
                    Finding(
                        detector=self.name,
                        category=Category.PROMPT_INJECTION,
                        severity=sev,
                        start=m.start(),
                        end=m.end(),
                        message=f"instruction-override pattern '{pattern.name}' (score {score:.2f})",
                        label="PROMPT_INJECTION",
                    )
                )

        # Second pass on normalized text catches obfuscated phrasing.
        norm = normalize(text)
        if norm != text:
            norm_score, norm_matches = score_text(norm)
            if norm_matches and norm_score > score + 1e-9:
                findings.append(
                    Finding(
                        detector=self.name,
                        category=Category.PROMPT_INJECTION,
                        severity=_bump(severity_for(norm_score)),
                        start=0,
                        end=len(text),
                        message=(
                            "instruction-override pattern hidden with invisible characters or look-alike "
                            f"letters (score {norm_score:.2f})"
                        ),
                        label="PROMPT_INJECTION",
                    )
                )

        findings.extend(self._scan_base64(text))
        return findings

    def _scan_base64(self, text: str) -> list[Finding]:
        findings: list[Finding] = []
        for i, m in enumerate(_BASE64_BLOB.finditer(text)):
            if i >= _MAX_BASE64_BLOBS:
                break
            blob = m.group(0)
            try:
                decoded = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                continue
            printable = sum(ch.isprintable() or ch.isspace() for ch in decoded)
            if not decoded or printable / len(decoded) < 0.9:
                continue
            blob_score, blob_matches = score_text(decoded)
            if blob_matches and blob_score >= 0.5:
                findings.append(
                    Finding(
                        detector=self.name,
                        category=Category.PROMPT_INJECTION,
                        severity=_bump(severity_for(blob_score)),
                        start=m.start(),
                        end=m.end(),
                        message=f"base64-encoded instruction-override text (score {blob_score:.2f})",
                        label="PROMPT_INJECTION",
                    )
                )
        return findings
