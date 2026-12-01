"""Personal data: emails, phones, cards, Aadhaar, PAN, US SSN.

PII findings are *restorable*: on input they become placeholders like
[EMAIL_1], so the model provider never sees the real value, and the firewall
puts the real value back into the answer (and into tool calls) on the way out.
"""

from __future__ import annotations

import re

from ..models import Category, Finding, ScanContext, Severity
from .base import Detector
from .checksums import luhn_valid, verhoeff_valid

_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}\b")
_PHONE_IN = re.compile(r"(?<![\w+])(?:\+91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
_PHONE_INTL = re.compile(r"(?<![\w+])\+\d[\d\s().-]{6,18}\d(?!\d)")
_PHONE_US = re.compile(r"(?<![\w+])(?:\+?1[\s.-]?)?\(?[2-9]\d{2}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_AADHAAR = re.compile(r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)")
_PAN = re.compile(r"\b[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]\b")
_SSN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


class PIIDetector(Detector):
    name = "pii"

    def scan(self, text: str, ctx: ScanContext) -> list[Finding]:
        out: list[Finding] = []

        def add(m: re.Match[str], label: str, severity: Severity, what: str) -> None:
            out.append(
                Finding(
                    detector=self.name,
                    category=Category.PII,
                    severity=severity,
                    start=m.start(),
                    end=m.end(),
                    message=what,
                    label=label,
                    restorable=True,
                )
            )

        for m in _EMAIL.finditer(text):
            add(m, "EMAIL", Severity.LOW, "email address")
        for m in _CARD.finditer(text):
            d = _digits(m.group(0))
            if 13 <= len(d) <= 19 and len(set(d)) > 1 and luhn_valid(d):
                add(m, "CARD", Severity.HIGH, "payment card number (Luhn-valid)")
        for m in _AADHAAR.finditer(text):
            if verhoeff_valid(_digits(m.group(0))):
                add(m, "AADHAAR", Severity.HIGH, "Aadhaar number (checksum-valid)")
        for m in _PAN.finditer(text):
            add(m, "PAN", Severity.MEDIUM, "Indian PAN")
        for m in _SSN.finditer(text):
            add(m, "SSN", Severity.HIGH, "US social security number")
        for regex in (_PHONE_IN, _PHONE_US, _PHONE_INTL):
            for m in regex.finditer(text):
                n = len(_digits(m.group(0)))
                if 10 <= n <= 15:
                    add(m, "PHONE", Severity.LOW, "phone number")
        return out
