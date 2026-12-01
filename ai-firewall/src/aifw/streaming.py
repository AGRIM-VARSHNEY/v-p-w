"""Scanning streamed answers without waiting for the whole response.

The guard holds back the last `holdback` characters of the stream. Anything
older is scanned, redacted and released. Because every pattern the detectors
look for is shorter than the holdback, a match can't be split across the
release point without being seen whole first.

Known limits (see README roadmap):
* If something must be blocked mid-stream, the text already released stays
  with the user; the stream is then cut with a block message.
* Streamed tool-call arguments are passed through unscanned for now.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Policy
from .engine import Engine, Vault, apply_redactions
from .models import Action, ScanContext, Verdict

_PLACEHOLDER_MAX = 32

# Constructs that can be longer than the holdback (data-carrying URLs often
# are). While one is still open at the end of the buffer, hold it whole.
_UNTERMINATED = [
    re.compile(r"!\[[^\]\n]{0,500}(?:\](?:\([^)\n]*)?)?\Z"),  # markdown image in progress
    re.compile(r"\[[^\]\n]{0,500}\]\([^)\n]*\Z"),  # markdown link URL in progress
    re.compile(r"<img\b[^>]*\Z", re.IGNORECASE),  # HTML image tag in progress
    re.compile(r"(?m)^[ \t]*\[[^\]\n]{1,200}\]:[^\n]*\Z"),  # reference-style URL definition
]
_PEM_END = re.compile(r"-----END [A-Z0-9 ]+-----")
# Past this size an open construct is released anyway, to bound memory.
_MAX_STRUCTURE_HOLD = 4096


@dataclass
class GuardResult:
    text: str
    blocked: bool = False


class StreamGuard:
    def __init__(
        self,
        engine: Engine,
        ctx: ScanContext,
        policy: Policy,
        vault: Vault,
        restore: bool,
        holdback: int = 128,
    ):
        self.engine = engine
        self.ctx = ctx
        self.policy = policy
        self.vault = vault
        self.restore = restore
        self.holdback = holdback
        self.verdict = Verdict()
        self.blocked = False
        self._buffer = ""
        self._offset = 0  # stream position of _buffer[0]
        self._seen: set[tuple[str, str, int]] = set()

    def feed(self, delta: str) -> GuardResult:
        if self.blocked:
            return GuardResult("", True)
        self._buffer += delta
        return self._process(final=False)

    def flush(self) -> GuardResult:
        if self.blocked:
            return GuardResult("", True)
        return self._process(final=True)

    def _process(self, final: bool) -> GuardResult:
        buf = self._buffer
        if not buf:
            return GuardResult("")

        applied = self.engine.assess(buf, self.ctx, self.policy)
        for a in applied:
            key = (a.finding.detector, a.finding.category.value, self._offset + a.finding.start)
            if key not in self._seen:
                self._seen.add(key)
                self.verdict.findings.append(a)
        if any(a.action is Action.BLOCK for a in applied):
            self.blocked = True
            self._buffer = ""
            return GuardResult("", True)

        cut = len(buf) if final else self._safe_cut(buf, applied)
        if cut <= 0:
            return GuardResult("")

        redactions = [a.finding for a in applied if a.action is Action.REDACT and a.finding.end <= cut]
        text = apply_redactions(buf[:cut], redactions, self.vault)
        if self.restore:
            text = self.vault.restore(text)
        self._buffer = buf[cut:]
        self._offset += cut
        return GuardResult(text)

    def _safe_cut(self, buf: str, applied) -> int:
        cut = len(buf) - self.holdback
        if cut <= 0:
            return 0
        # A private key block can be longer than the holdback: hold it whole.
        pem = buf.rfind("-----BEGIN")
        if pem != -1 and not _PEM_END.search(buf, pem):
            cut = min(cut, pem)
        tail_start = max(0, len(buf) - _MAX_STRUCTURE_HOLD)
        for pattern in _UNTERMINATED:
            m = pattern.search(buf, tail_start)
            if m:
                cut = min(cut, m.start())
        # Never cut through a finding.
        changed = True
        while changed:
            changed = False
            for a in applied:
                if a.finding.start < cut < a.finding.end:
                    cut = a.finding.start
                    changed = True
        # Never cut through a placeholder like [EMAIL_1] (it must be restored whole).
        lb = buf.rfind("[", max(0, cut - _PLACEHOLDER_MAX), cut)
        if lb != -1 and "]" not in buf[lb:cut]:
            cut = lb
        return cut
