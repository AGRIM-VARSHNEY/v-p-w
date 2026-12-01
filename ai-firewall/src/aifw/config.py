"""Settings, tenants and policies, loaded from a YAML file.

A *tenant* is one customer of the firewall (one AI startup). Each tenant picks a
*policy*: for every category of finding and each direction, what to do.
"""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from .models import Action, Category, Direction, Severity


class Rule(BaseModel):
    action: Action = Action.LOG
    # Findings below this severity are only logged, whatever `action` says.
    min_severity: Severity = Severity.LOW

    def resolve(self, severity: Severity) -> Action:
        if self.action in (Action.ALLOW, Action.LOG):
            return self.action
        if severity.rank < self.min_severity.rank:
            return Action.LOG
        return self.action


# Built-in defaults. Every policy starts from these and overrides per category.
DEFAULT_RULES: dict[Direction, dict[str, Rule]] = {
    Direction.INPUT: {
        Category.PROMPT_INJECTION.value: Rule(action=Action.BLOCK, min_severity=Severity.HIGH),
        Category.HIDDEN_TEXT.value: Rule(action=Action.REDACT),
        Category.PII.value: Rule(action=Action.REDACT, min_severity=Severity.LOW),
        Category.SECRET.value: Rule(action=Action.REDACT),
        Category.CANARY_LEAK.value: Rule(action=Action.BLOCK, min_severity=Severity.HIGH),
    },
    Direction.OUTPUT: {
        Category.SYSTEM_PROMPT_LEAK.value: Rule(action=Action.BLOCK),
        Category.CANARY_LEAK.value: Rule(action=Action.BLOCK, min_severity=Severity.HIGH),
        Category.EXFILTRATION.value: Rule(action=Action.REDACT, min_severity=Severity.MEDIUM),
        Category.SECRET.value: Rule(action=Action.REDACT),
        Category.HIDDEN_TEXT.value: Rule(action=Action.REDACT),
        Category.PII.value: Rule(action=Action.LOG),
    },
}

_FALLBACK_RULE = Rule(action=Action.LOG)


class Policy(BaseModel):
    input: dict[str, Rule] = Field(default_factory=dict)
    output: dict[str, Rule] = Field(default_factory=dict)

    def rule_for(self, direction: Direction, category: Category | str) -> Rule:
        key = category.value if isinstance(category, Category) else category
        own = self.input if direction is Direction.INPUT else self.output
        if key in own:
            return own[key]
        return DEFAULT_RULES[direction].get(key, _FALLBACK_RULE)


class TenantConfig(BaseModel):
    id: str
    # Keys the tenant's app sends in the X-AIFW-Key header.
    # TODO(prod): store only hashes of these.
    api_keys: list[str] = Field(default_factory=list)
    policy: str = "default"
    # Domains the model may link or embed images from (subdomains included).
    allowed_domains: list[str] = Field(default_factory=list)
    # Put the real PII back into the answer after the model saw placeholders.
    restore_pii: bool = True
    # Roles whose text is written by the app itself, not by users or tools.
    trusted_roles: list[str] = Field(default_factory=lambda: ["system", "developer"])
    block_message: str = "This content was blocked by the AI firewall."
    # Per-tenant upstream overrides, e.g. {"openai": "https://api.groq.com/openai"}.
    upstreams: dict[str, str] = Field(default_factory=dict)


class Upstreams(BaseModel):
    openai: str = "https://api.openai.com"
    anthropic: str = "https://api.anthropic.com"


class Settings(BaseModel):
    database_path: str = "aifw.db"
    admin_key: str | None = None
    # If set, requests without an X-AIFW-Key header are treated as this tenant.
    # Handy for local development; leave unset in production.
    anonymous_tenant: str | None = None
    upstreams: Upstreams = Field(default_factory=Upstreams)
    tenants: list[TenantConfig] = Field(default_factory=list)
    policies: dict[str, Policy] = Field(default_factory=dict)
    # Characters of streamed output held back so patterns split across
    # chunks are still caught before they reach the user.
    stream_holdback: int = 128
    request_timeout_seconds: float = 120.0
    canary_prefix: str = "ref_"

    def policy_for(self, tenant: TenantConfig) -> Policy:
        return self.policies.get(tenant.policy, Policy())

    def tenant_by_key(self, key: str | None) -> TenantConfig | None:
        if key:
            for tenant in self.tenants:
                if key in tenant.api_keys:
                    return tenant
            return None
        if self.anonymous_tenant:
            return self.tenant_by_id(self.anonymous_tenant)
        return None

    def tenant_by_id(self, tenant_id: str) -> TenantConfig | None:
        for tenant in self.tenants:
            if tenant.id == tenant_id:
                return tenant
        return None

    def upstream_for(self, tenant: TenantConfig, provider: str) -> str:
        base = tenant.upstreams.get(provider) or getattr(self.upstreams, provider)
        return base.rstrip("/")


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    path = path or os.environ.get("AIFW_CONFIG")
    if not path:
        return Settings()
    data = yaml.safe_load(Path(path).read_text()) or {}
    return Settings.model_validate(data)
