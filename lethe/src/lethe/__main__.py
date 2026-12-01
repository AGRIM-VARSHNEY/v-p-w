"""Command line: lethe serve | worker | demo | keygen | verify-receipt | coverage | delete."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _serve(args):
    import uvicorn

    from .app import create_app
    from .config import load_settings

    uvicorn.run(create_app(load_settings(args.config)), host=args.host, port=args.port)


def _demo(_):
    from .demo import run_demo

    run_demo()


def _keygen(args):
    from .receipts import Signer

    if Path(args.out).exists():
        sys.exit(f"{args.out} already exists; refusing to overwrite a signing key")
    signer = Signer.generate()
    signer.save(args.out)
    Path(args.out + ".pub").write_text(signer.public_key_pem)
    print(f"wrote {args.out} (keep secret) and {args.out}.pub (share freely); key id {signer.key_id}")


def _verify_receipt(args):
    from .receipts import verify_chain, verify_receipt

    data = json.loads(Path(args.receipt).read_text())
    key = Path(args.public_key).read_text()
    if isinstance(data, list):
        ok, reason = verify_chain(data, key)
    else:
        ok, reason = verify_receipt(data.get("receipt", data), key)
    print(("VALID: " if ok else "INVALID: ") + reason)
    sys.exit(0 if ok else 1)


def _build_engine(config_path):
    from .config import load_settings
    from .crypto import SecretBox
    from .engine import Lethe
    from .ledger import Ledger
    from .notify import Notifier
    from .receipts import Signer

    settings = load_settings(config_path)
    engine = Lethe(settings, Ledger(settings.database_target), Signer.load_or_create(settings.signing_key_path),
                   box=SecretBox.load_or_create(settings.master_key_path), notifier=Notifier(settings))
    return settings, engine


def _engine(args):
    settings, engine = _build_engine(args.config)
    tenant = settings.tenant_by_id(args.tenant)
    if tenant is None:
        sys.exit(f"no tenant '{args.tenant}' in the config")
    return engine, tenant


def _worker(args):
    import logging
    import time

    from .worker import Worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings, engine = _build_engine(args.config)
    worker = Worker(engine, lambda: [t.id for t in settings.tenants])
    if args.once:
        out = worker.run_once()
        print(json.dumps({"jobs": [(j["id"], j["status"]) for j in out["jobs"]],
                          "retention_runs": len(out["retention"]), "requeued": out["requeued"]}, indent=2))
        return
    print("lethe worker running; Ctrl-C to stop")
    worker.start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        worker.stop()


def _coverage(args):
    lethe, tenant = _engine(args)
    print(json.dumps(lethe.coverage(tenant), indent=2))


def _delete(args):
    lethe, tenant = _engine(args)
    job = lethe.delete_subject(tenant, args.subject_id, requested_by="cli", reason=args.reason, dry_run=args.dry_run)
    print(json.dumps(job, indent=2))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="lethe", description="Prove your AI app forgot a user.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the API server")
    p.add_argument("--config")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.set_defaults(func=_serve)

    p = sub.add_parser("demo", help="walk through a full deletion with in-memory stores")
    p.set_defaults(func=_demo)

    p = sub.add_parser("worker", help="run the background job worker on its own (e.g. next to several API servers)")
    p.add_argument("--config")
    p.add_argument("--once", action="store_true", help="process due jobs once and exit (e.g. from cron)")
    p.set_defaults(func=_worker)

    p = sub.add_parser("keygen", help="create a receipt-signing key pair")
    p.add_argument("--out", default="lethe_signing_key.pem")
    p.set_defaults(func=_keygen)

    p = sub.add_parser("verify-receipt", help="check a receipt (or a JSON list of receipts) offline")
    p.add_argument("receipt", help="path to receipt JSON")
    p.add_argument("--public-key", required=True, help="path to the issuer's public key PEM")
    p.set_defaults(func=_verify_receipt)

    for name, func, help_ in (("coverage", _coverage, "show how well each store is covered"),
                              ("delete", _delete, "delete a subject's data from every store")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--config", required=True)
        p.add_argument("--tenant", required=True)
        if name == "delete":
            p.add_argument("subject_id")
            p.add_argument("--reason")
            p.add_argument("--dry-run", action="store_true")
        p.set_defaults(func=func)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
