"""Command line.

  python -m undercurrent build   [--public] [--out DIR] [--history DIR | --no-history] [--allow-errors] [--only id,id] [--debug]
  python -m undercurrent render  [--public] [--out DIR] [--to DIR]
  python -m undercurrent history export PATTERN [--as-known-on YYYY-MM-DD] [--history DIR] [--csv FILE]
  python -m undercurrent history ingest SNAPSHOT.json [--history DIR]

`build` exits with status 1 when any source fails (including a source that returns no data
or far less than last time), so schedulers and CI see the failure. Stale data is a warning.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import history
from .build import ROOT, make_public, rederive, run, write

DEFAULT_HISTORY = ROOT / "history"


def _annotate(snap: dict) -> None:
    """Surface problems in the GitHub Actions run summary, not only in the log."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    h = snap["health"]
    for e in h["errors"]:
        print(f"::error title=Source failed: {e['id']}::{e['error']}")
    for c in h["failed_checks"]:
        print(f"::warning title=Cross-check disagrees::{c['title']}: {c['agree']} of {c['of']} dates agree")
    for s in h["stale"]:
        print(f"::warning title=Stale: {s['id']}::latest observation {s['as_of']}")


def main() -> int:
    ap = argparse.ArgumentParser(prog="undercurrent", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="fetch all sources, record history, write snapshot.json + index.html")
    b.add_argument("--out", type=Path, default=ROOT / "dist")
    b.add_argument("--public", action="store_true", help="withhold sources whose terms forbid redistribution")
    b.add_argument("--history", type=Path, default=DEFAULT_HISTORY, help="history directory (default: %(default)s)")
    b.add_argument("--no-history", action="store_true", help="do not record this run")
    b.add_argument("--cache", type=Path, default=ROOT / ".cache", help="cache for older UN Comtrade months (default: %(default)s)")
    b.add_argument("--no-cache", action="store_true", help="fetch every Comtrade month from the publisher")
    b.add_argument("--allow-errors", action="store_true", help="exit 0 even if a source failed")
    b.add_argument("--only", help="comma-separated dataset ids (debugging; not recorded in history)")
    b.add_argument("--debug", action="store_true", help="print tracebacks for failed sources")
    r = sub.add_parser("render", help="recompute derived values and re-render index.html from an existing snapshot.json (no network)")
    r.add_argument("--out", type=Path, default=ROOT / "dist")
    r.add_argument("--public", action="store_true", help="withhold restricted sources from the rendered page")
    r.add_argument("--to", type=Path, help="write to this directory instead of --out")
    h = sub.add_parser("history", help="export point-in-time data, or ingest an existing snapshot")
    hs = h.add_subparsers(dest="hcmd", required=True)
    ex = hs.add_parser("export", help="CSV of series matching a pattern, e.g. 'cot/gold/*'")
    ex.add_argument("pattern")
    ex.add_argument("--as-known-on", help="only values first seen on or before this date (YYYY-MM-DD)")
    ex.add_argument("--history", type=Path, default=DEFAULT_HISTORY)
    ex.add_argument("--csv", type=Path, help="write here instead of stdout")
    ing = hs.add_parser("ingest", help="record an existing snapshot.json as a run")
    ing.add_argument("snapshot", type=Path)
    ing.add_argument("--history", type=Path, default=DEFAULT_HISTORY)
    args = ap.parse_args()

    if args.cmd == "build":
        print("Fetching official sources…")
        snap = run(only=set(args.only.split(",")) if args.only else None, public=args.public,
                   history_dir=None if args.no_history else args.history,
                   cache_dir=None if args.no_cache else args.cache)
        snap_path, html_path = write(snap, args.out)
        hl = snap["health"]
        print(f"\nWrote {snap_path}, {html_path} and {args.out / 'health.md'}")
        if snap["changes"]:
            c = snap["changes"]
            if c["first_run"]:
                print(f"History: baseline of {c['observations_total']:,} observations recorded in {args.history}")
            else:
                print(f"History: {sum(d['new'] for d in c['datasets']):,} new and {sum(d['revised'] for d in c['datasets']):,} "
                      f"revised observations since {c['previous_run']}")
        print(f"Health: {hl['status'].upper()}" + (f" ({len(hl['errors'])} failed, {len(hl['stale'])} stale)" if hl["status"] != "ok" else ""))
        _annotate(snap)
        return 1 if hl["status"] == "failed" and not args.allow_errors else 0

    if args.cmd == "render":
        snap = rederive(json.loads((args.out / "snapshot.json").read_text()))
        if args.public:
            snap = make_public(snap)
        _, html_path = write(snap, args.to or args.out)
        print(f"Re-rendered {html_path}")
        return 0

    if args.hcmd == "export":
        out = history.export(args.history, args.pattern, args.as_known_on)
        if args.csv:
            args.csv.write_text(out)
            print(f"Wrote {args.csv} ({out.count(chr(10)) - 1} rows)")
        else:
            sys.stdout.write(out)
        return 0

    snap = json.loads(args.snapshot.read_text())
    obs = {k: history.observations(k, d["data"]) for k, d in snap["datasets"].items() if d["status"] in ("ok", "stale")}
    obs = {k: v for k, v in obs.items() if v}
    man = {"generator": snap.get("generator"), "public_build": snap.get("public_build"), "ingested_from": str(args.snapshot),
           "datasets": {k: {"status": d["status"], "as_of": d["as_of"], "n_obs": len(obs.get(k, [])), "error": d["error"],
                            "sha256": [f["sha256"] for f in d["fetches"]]} for k, d in snap["datasets"].items()}}
    c = history.record(args.history, snap["built_at"], obs, man)
    print(f"Ingested {args.snapshot} as run {history.run_id(snap['built_at'])}: "
          f"{sum(d['new'] for d in c['datasets']):,} new, {sum(d['revised'] for d in c['datasets']):,} revised observations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
