"""Command line: `aifw serve`, `aifw scan`, `aifw demo`."""

from __future__ import annotations

import argparse
import json
import sys

from .canaries import CanaryRegistry
from .config import TenantConfig, load_settings
from .detectors import default_detectors
from .engine import Engine, Vault
from .models import Direction, ScanContext, Verdict
from .store import Store


def _serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .app import create_app

    uvicorn.run(create_app(load_settings(args.config)), host=args.host, port=args.port)


def _scan(args: argparse.Namespace) -> None:
    settings = load_settings(args.config)
    tenant = settings.tenant_by_id(args.tenant) if args.tenant else None
    tenant = tenant or TenantConfig(id=args.tenant or "cli")
    text = args.text if args.text is not None else sys.stdin.read()
    store = Store(settings.database_path if args.config else ":memory:")
    engine = Engine(default_detectors(CanaryRegistry(store, settings.canary_prefix)))
    ctx = ScanContext(
        direction=Direction(args.direction),
        tenant_id=tenant.id,
        role=args.role,
        end_user=args.end_user,
        trusted_roles=frozenset(tenant.trusted_roles),
        allowed_domains=tuple(tenant.allowed_domains),
    )
    out, applied = engine.evaluate(text, ctx, settings.policy_for(tenant), Vault())
    print(
        json.dumps(
            {"decision": Verdict(applied).decision, "findings": [a.to_public_dict() for a in applied], "text": out},
            indent=2,
            ensure_ascii=False,
        )
    )
    store.close()


def _demo(_: argparse.Namespace) -> None:
    from .demo import run_demo

    run_demo()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="aifw", description="AI Firewall")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the proxy server")
    p.add_argument("--config", help="path to YAML config (or set AIFW_CONFIG)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=_serve)

    p = sub.add_parser("scan", help="scan text from an argument or stdin and print findings")
    p.add_argument("text", nargs="?", help="text to scan (default: read stdin)")
    p.add_argument("--direction", choices=[d.value for d in Direction], default="input")
    p.add_argument("--role", default="user")
    p.add_argument("--end-user")
    p.add_argument("--tenant", help="tenant id from the config, to use its policy")
    p.add_argument("--config")
    p.set_defaults(func=_scan)

    p = sub.add_parser("demo", help="run sample attacks through the engine")
    p.set_defaults(func=_demo)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
