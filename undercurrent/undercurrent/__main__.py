"""Command line: python -m undercurrent build [--public] [--out DIR] [--only id,id] [--debug]"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .build import ROOT, make_public, rederive, run, write


def main() -> None:
    ap = argparse.ArgumentParser(prog="undercurrent", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="fetch all sources and write snapshot.json + index.html")
    b.add_argument("--out", type=Path, default=ROOT / "dist")
    b.add_argument("--public", action="store_true", help="withhold sources whose terms forbid redistribution")
    b.add_argument("--only", help="comma-separated dataset ids (for debugging one source)")
    b.add_argument("--debug", action="store_true", help="print tracebacks for failed sources")
    r = sub.add_parser("render", help="recompute derived values and re-render index.html from an existing snapshot.json (no network)")
    r.add_argument("--out", type=Path, default=ROOT / "dist")
    r.add_argument("--public", action="store_true", help="withhold restricted sources from the rendered page")
    r.add_argument("--to", type=Path, help="write to this directory instead of --out")
    args = ap.parse_args()

    if args.cmd == "build":
        print("Fetching official sources…")
        snap = run(only=set(args.only.split(",")) if args.only else None, public=args.public)
        snap_path, html_path = write(snap, args.out)
        bad = [k for k, v in snap["datasets"].items() if v["status"] in ("error", "stale")]
        print(f"\nWrote {snap_path} and {html_path}")
        if bad:
            print("Needs attention: " + ", ".join(f"{k} ({snap['datasets'][k]['status']})" for k in bad))
    else:
        snap = rederive(json.loads((args.out / "snapshot.json").read_text()))
        if args.public:
            snap = make_public(snap)
        _, html_path = write(snap, args.to or args.out)
        print(f"Re-rendered {html_path}")


if __name__ == "__main__":
    main()
