"""Places data can't be deleted from on request, declared honestly.

Examples: database backups that rotate out after 35 days, an LLM provider
that keeps API inputs for 30 days for abuse monitoring, a fine-tuned model
trained on user data. Receipts list these as exceptions with the date by which
the copy expires, instead of pretending the deletion was total.

Options: note (shown on receipts), expires_after_days (optional).
"""

from __future__ import annotations

from .base import Connector


class ManualConnector(Connector):
    type = "manual"
    default_capabilities = frozenset()

    @property
    def note(self) -> str:
        return self.opt("note", "copies here are not deleted automatically")

    @property
    def expires_after_days(self) -> float | None:
        value = self.opt("expires_after_days")
        return float(value) if value is not None else None
