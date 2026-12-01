"""Invisible Unicode: tag characters (ASCII smuggling), bidi overrides, zero-width runs.

Users never see these characters, but models read them, which makes them a
favourite way to hide instructions inside documents, web pages and emails.
"""

from __future__ import annotations

import re

from ..models import Category, Finding, ScanContext, Severity
from .base import Detector
from .injection import score_text, severity_for

# U+E0000..U+E007F mirror ASCII and render as nothing.
_TAG_RUN = re.compile("[\U000e0000-\U000e007f]+")
_BIDI = re.compile("[‪-‮⁦-⁩]+")
# ZWJ/ZWNJ (U+200D/U+200C) are legitimate in emoji and Indic scripts, so only
# runs of invisible characters are flagged, never a single joiner.
_ZERO_WIDTH_RUN = re.compile("[​‌‍⁠﻿᠎­]{2,}")
_SINGLE_ZERO_WIDTH = re.compile("(?<!^)[​⁠﻿]")


class HiddenTextDetector(Detector):
    name = "hidden_text"
    skip_trusted_roles = True

    def scan(self, text: str, ctx: ScanContext) -> list[Finding]:
        findings: list[Finding] = []

        for m in _TAG_RUN.finditer(text):
            decoded = "".join(chr(ord(ch) - 0xE0000) for ch in m.group(0) if 0xE0020 <= ord(ch) <= 0xE007E)
            findings.append(
                Finding(
                    detector=self.name,
                    category=Category.HIDDEN_TEXT,
                    severity=Severity.HIGH,
                    start=m.start(),
                    end=m.end(),
                    message=f"{len(m.group(0))} invisible Unicode tag characters (ASCII smuggling)",
                    label="HIDDEN_TEXT",
                    replacement="",
                )
            )
            score, matches = score_text(decoded)
            if matches:
                findings.append(
                    Finding(
                        detector=self.name,
                        category=Category.PROMPT_INJECTION,
                        severity=max(severity_for(score), Severity.HIGH, key=lambda s: s.rank),
                        start=m.start(),
                        end=m.end(),
                        message=f"instruction-override text hidden in invisible tag characters (score {score:.2f})",
                        label="PROMPT_INJECTION",
                        replacement="",
                    )
                )

        for m in _BIDI.finditer(text):
            findings.append(
                Finding(
                    detector=self.name,
                    category=Category.HIDDEN_TEXT,
                    severity=Severity.MEDIUM,
                    start=m.start(),
                    end=m.end(),
                    message="bidirectional override characters (can make text read differently than it displays)",
                    label="HIDDEN_TEXT",
                    replacement="",
                )
            )

        for m in _ZERO_WIDTH_RUN.finditer(text):
            run = len(m.group(0))
            findings.append(
                Finding(
                    detector=self.name,
                    category=Category.HIDDEN_TEXT,
                    severity=Severity.MEDIUM if run >= 3 else Severity.LOW,
                    start=m.start(),
                    end=m.end(),
                    message=f"run of {run} zero-width characters (possible hidden data)",
                    label="HIDDEN_TEXT",
                    replacement="",
                )
            )

        covered = [(f.start, f.end) for f in findings]
        for m in _SINGLE_ZERO_WIDTH.finditer(text):
            if any(s <= m.start() < e for s, e in covered):
                continue
            findings.append(
                Finding(
                    detector=self.name,
                    category=Category.HIDDEN_TEXT,
                    severity=Severity.LOW,
                    start=m.start(),
                    end=m.end(),
                    message="zero-width character",
                    label="HIDDEN_TEXT",
                    replacement="",
                )
            )
        return findings
