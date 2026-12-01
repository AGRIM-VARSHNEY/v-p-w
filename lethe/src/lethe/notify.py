"""Alerts when a deletion job finishes: a signed webhook and/or an email.

Payloads contain the job summary and the receipt, never record ids or raw
user ids.
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
import time
from email.message import EmailMessage
from typing import Callable

import httpx

from .config import Settings, TenantConfig
from .connectors.webhook import sign_webhook
from .netguard import BlockedAddress

log = logging.getLogger("lethe")

_SUBJECTS = {
    "completed": "Deletion completed",
    "completed_with_exceptions": "Deletion completed, with exceptions",
    "partial": "Deletion incomplete: action needed",
    "failed": "Deletion failed: action needed",
}


class Notifier:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None,
                 smtp_factory: Callable[..., smtplib.SMTP] | None = None, registry=None):
        self.settings = settings
        self.transport = transport
        self.smtp_factory = smtp_factory
        self.registry = registry  # for hosted tenants' stored secrets and network rules

    def job_finished(self, tenant: TenantConfig, job: dict, receipt: dict | None) -> list[dict]:
        cfg = tenant.notify
        if cfg is None or job["status"] not in cfg.events:
            return []
        event = f"deletion.{job['status']}"
        results = []
        if cfg.webhook_url:
            results.append(self._webhook(tenant, cfg, event, job, receipt))
        if cfg.email_to:
            results.append(self._email(tenant, cfg.email_to, job, receipt))
        return results

    def _signing_key(self, tenant: TenantConfig, cfg) -> str | None:
        if cfg.webhook_signing_key_secret and self.registry is not None:
            return self.registry.get_secret(tenant.id, cfg.webhook_signing_key_secret)
        if cfg.webhook_signing_key_env and not tenant.managed:
            return os.environ.get(cfg.webhook_signing_key_env)
        return None

    def _webhook(self, tenant, cfg, event, job, receipt) -> dict:
        url = cfg.webhook_url
        if self.registry is not None:
            try:
                self.registry.guard_for(tenant).url(url)
            except BlockedAddress as exc:
                return {"channel": "webhook", "ok": False, "error": str(exc)}
        body = json.dumps({"event": event, "tenant_id": tenant.id, "job": job, "receipt": receipt}).encode()
        headers = {"content-type": "application/json", "x-lethe-event": event}
        secret = self._signing_key(tenant, cfg)
        if secret:
            ts = str(int(time.time()))
            headers["x-lethe-timestamp"] = ts
            headers["x-lethe-signature"] = sign_webhook(secret, ts, body)
        try:
            with httpx.Client(transport=self.transport, timeout=15) as client:
                resp = client.post(url, content=body, headers=headers)
            ok = resp.status_code < 300
            return {"channel": "webhook", "ok": ok, "status_code": resp.status_code}
        except httpx.HTTPError as exc:
            log.warning("webhook to %s failed: %s", url, exc)
            return {"channel": "webhook", "ok": False, "error": type(exc).__name__}

    def _email(self, tenant, to: list[str], job: dict, receipt: dict | None) -> dict:
        smtp_cfg = self.settings.smtp
        if smtp_cfg is None:
            return {"channel": "email", "ok": False, "error": "no smtp settings configured"}
        s = job["summary"]
        lines = [
            f"{_SUBJECTS.get(job['status'], job['status'])} for subject {job['subject_ref']}.",
            "",
            f"Job: {job['id']}    Attempts: {job.get('attempts')}",
            f"Records deleted: {s.get('records_deleted')}    Verified gone: {s.get('records_verified_gone')}",
            f"Untracked copies found: {s.get('untracked_copies_found')}    Still present: {s.get('records_still_present')}",
            "",
            "Per store:",
        ]
        for r in job["stores"]:
            err = f"  ({r['errors'][0]})" if r.get("errors") else ""
            lines.append(f"  - {r['store']}: {r['status']}{err}")
        for e in job.get("exceptions", []):
            by = f", gone by {e['expires_by']}" if e.get("expires_by") else ""
            lines.append(f"  ! {e['store']}: {e['reason']}{by}")
        if job["status"] in ("partial", "failed"):
            lines += ["", "Some data could not be deleted after every retry. Fix the failing store(s) and",
                      "start a new deletion for this subject; the receipt above records what happened."]
        msg = EmailMessage()
        msg["Subject"] = f"[Lethe] {_SUBJECTS.get(job['status'], job['status'])} ({tenant.id})"
        msg["From"] = smtp_cfg.from_addr
        msg["To"] = ", ".join(to)
        msg.set_content("\n".join(lines))
        if receipt is not None:
            msg.add_attachment(json.dumps(receipt, indent=2).encode(), maintype="application", subtype="json",
                               filename=f"{receipt['receipt_id']}.json")
        try:
            factory = self.smtp_factory or (smtplib.SMTP_SSL if smtp_cfg.use_ssl else smtplib.SMTP)
            with factory(smtp_cfg.host, smtp_cfg.port, timeout=smtp_cfg.timeout_seconds) as smtp:
                if smtp_cfg.starttls and not smtp_cfg.use_ssl:
                    smtp.starttls()
                user = os.environ.get(smtp_cfg.username_env) if smtp_cfg.username_env else None
                password = os.environ.get(smtp_cfg.password_env) if smtp_cfg.password_env else None
                if user and password:
                    smtp.login(user, password)
                smtp.send_message(msg)
            return {"channel": "email", "ok": True, "to": len(to)}
        except (OSError, smtplib.SMTPException) as exc:
            log.warning("email notification failed: %s", exc)
            return {"channel": "email", "ok": False, "error": type(exc).__name__}
