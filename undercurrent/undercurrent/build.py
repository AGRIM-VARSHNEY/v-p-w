"""Fetch every source, derive, check, and write the snapshot and the self-contained dashboard."""

from __future__ import annotations

import json
import sys
import time
import traceback
from datetime import date, timedelta
from pathlib import Path

from . import __version__, derive, geo
from .http import utc_now
from .model import SOURCES, Dataset
from .sources import bis, cftc, comtrade, ecb, fed_h41, fiscaldata, imf, nyfed, spdr, tic, worldbank

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "site" / "index.html"
PLACEHOLDER = "/*__SNAPSHOT__*/null"
WORLD_PLACEHOLDER = "/*__WORLD__*/null"
WORLD = ROOT / "site" / "vendor" / "world-110m.json"


def jobs(today: date) -> list[tuple[str, str, callable]]:
    """(dataset id, source key, thunk) for every dataset. Ids must match what each thunk returns."""
    y3 = (today - timedelta(days=3 * 366)).isoformat()
    y5 = (today - timedelta(days=5 * 366)).isoformat()
    end = today.isoformat()
    return [
        ("tga_daily", "fiscaldata", lambda: fiscaldata.tga_daily(y3)),
        ("coupon_auctions", "fiscaldata", lambda: fiscaldata.coupon_auctions(y3)),
        ("on_rrp", "nyfed", lambda: nyfed.on_rrp(y3, end)),
        ("srf", "nyfed", lambda: nyfed.standing_repo(y3, end)),
        ("sofr", "nyfed", lambda: nyfed.reference_rate("sofr", y3, end)),
        ("effr", "nyfed", lambda: nyfed.reference_rate("effr", y3, end)),
        ("fed_balance_sheet", "fed_h41", lambda: fed_h41.balance_sheet(weeks=160)),
        ("tic_holders", "ticdata", tic.major_foreign_holders),
        ("cot", "cftc", lambda: cftc.positioning(y5)),
        ("cb_gold", "imf", lambda: imf.gold_reserves(f"{today.year - 4}-01")),
        ("imf_credit", "imf", lambda: imf.imf_credit(f"{today.year - 3}-01")),
        ("gold_trade", "comtrade", lambda: comtrade.gold_trade(today)),
        ("oil_trade", "comtrade", lambda: comtrade.oil_imports(today)),
        ("gld", "spdr", lambda: spdr.gld_holdings(y3)),
        ("bis_claims", "bis", lambda: bis.foreign_claims(f"{today.year - 2}-Q1")),
        ("target2", "ecb", lambda: ecb.target_balances("2008-01")),
        ("wb_lending", "worldbank", worldbank.lending),
        ("wb_net_flows", "worldbank", worldbank.net_flows),
        ("countries", "worldbank", worldbank.countries),
    ]


def run(only: set[str] | None = None, public: bool = False, log=print) -> dict:
    today = date.today()
    datasets: dict[str, Dataset] = {}
    for ds_id, source, thunk in jobs(today):
        if only and ds_id not in only:
            continue
        if public and not SOURCES[source].redistribution:
            datasets[ds_id] = Dataset(id=ds_id, title=ds_id, source=source, unit="", frequency="", max_age_days=0,
                                      status="withheld", error=f"Withheld from public build: {SOURCES[source].terms_summary}")
            log(f"  {ds_id:<20} withheld (redistribution not permitted)")
            continue
        t0 = time.monotonic()
        try:
            ds = thunk()
            ds.staleness_check(today)
            log(f"  {ds_id:<20} {ds.status:<6} as of {ds.as_of}  ({len(ds.fetches)} requests, {time.monotonic() - t0:.0f}s)")
        except Exception as exc:  # a failed source is reported, never filled in
            ds = Dataset(id=ds_id, title=ds_id, source=source, unit="", frequency="", max_age_days=0,
                         status="error", error=f"{type(exc).__name__}: {exc}")
            log(f"  {ds_id:<20} ERROR  {exc}")
            if "--debug" in sys.argv:
                traceback.print_exc()
        datasets[ds_id] = ds

    derived, readings, geo_index = _derive(datasets)
    return {
        "generator": f"undercurrent {__version__}",
        "built_at": utc_now(),
        "build_date": today.isoformat(),
        "public_build": public,
        "principles": [
            "Every value is read from an official publisher's response; the exact request URL, retrieval time and SHA-256 of the response are recorded.",
            "No estimates, interpolation, forward-filling or proxies. Missing or confidential values stay missing.",
            "Derived values use arithmetic on same-date published figures only, with the formula shown.",
            "Datasets past their normal release window are flagged stale.",
            "Readings are factual statements computed from the data. They are not forecasts or advice.",
        ],
        "sources": {k: vars(v) for k, v in SOURCES.items()},
        "datasets": {k: v.to_dict() for k, v in datasets.items()},
        "derived": derived,
        "readings": readings,
        "geo": geo_index,
    }


def _derive(datasets: dict[str, Dataset]) -> tuple[dict, list, dict]:
    derived = {
        "net_liquidity": derive.net_liquidity(datasets.get("fed_balance_sheet")),
        "check_tga": derive.reconcile_tga(datasets.get("fed_balance_sheet"), datasets.get("tga_daily")),
        "check_rrp": derive.reconcile_rrp(datasets.get("fed_balance_sheet"), datasets.get("on_rrp")),
        "cot": derive.cot_summary(datasets.get("cot")),
    }
    return derived, derive.readings(datasets, derived), geo.build(datasets)


def rederive(snapshot: dict) -> dict:
    """Recompute derived values and readings from a saved snapshot, without fetching anything."""
    from .http import FetchRecord

    fields = {"id", "title", "source", "unit", "frequency", "series_codes", "data", "as_of", "notes", "status", "error"}
    datasets = {}
    for k, d in snapshot["datasets"].items():
        ds = Dataset(max_age_days=0, **{f: d[f] for f in fields})
        ds.fetches = [FetchRecord(**f) for f in d["fetches"]]
        datasets[k] = ds
    derived, readings, geo_index = _derive(datasets)
    return {**snapshot, "derived": derived, "readings": readings, "geo": geo_index}


def make_public(snapshot: dict) -> dict:
    """Withhold datasets whose publisher forbids redistribution from an existing snapshot."""
    restricted = {k for k, s in snapshot["sources"].items() if not s["redistribution"]}
    out = {**snapshot, "public_build": True, "datasets": dict(snapshot["datasets"])}
    for ds_id, d in snapshot["datasets"].items():
        if d["source"] in restricted:
            out["datasets"][ds_id] = {**d, "status": "withheld", "data": {}, "fetches": [], "as_of": None,
                                      "error": f"Withheld from public build: {snapshot['sources'][d['source']]['terms_summary']}"}
    gone = {k for k, d in out["datasets"].items() if d["status"] == "withheld"}
    out["readings"] = [r for r in snapshot["readings"] if not gone & set(r["datasets"])]
    return out


def write(snapshot: dict, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    snap_path = out_dir / "snapshot.json"
    snap_path.write_text(json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False))
    page = TEMPLATE.read_text()
    if PLACEHOLDER not in page:
        raise RuntimeError(f"{TEMPLATE} is missing the snapshot placeholder {PLACEHOLDER!r}")
    # Escape '</' so the embedded JSON cannot close the <script> element early.
    embedded = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    html_path = out_dir / "index.html"
    world = WORLD.read_text() if WORLD_PLACEHOLDER in page else ""
    html_path.write_text(page.replace(PLACEHOLDER, embedded).replace(WORLD_PLACEHOLDER, world))
    return snap_path, html_path
