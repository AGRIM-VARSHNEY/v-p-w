"""Fetch every source, derive, check, and write the snapshot and the self-contained dashboard."""

from __future__ import annotations

import json
import sys
import time
import traceback
from datetime import date, timedelta
from pathlib import Path

from . import __version__, derive, geo, history, research
from .http import utc_now
from .model import SOURCES, Dataset
from .sources import bis, cftc, comtrade, ecb, fdic, fed_h41, fed_rates, fiscaldata, imf, nyfed, spdr, tic, worldbank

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
        ("yields", "fed_h15", fed_rates.treasury_yields),
        ("dollar", "fed_h10", fed_rates.dollar_index),
        ("commodity_prices", "imf_pcps", lambda: imf.commodity_prices(f"{today.year - 6}-01")),
        ("fdic_banks", "fdic", lambda: fdic.banks(today.year - 3)),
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


REFERENCE_ONLY = {"countries"}  # metadata, not a time series: no observation-count checks


def integrity(datasets: dict[str, Dataset], prev_manifest: dict | None) -> dict[str, list]:
    """Read every dataset's observations and turn silent breakage into an error.

    A fetch that succeeds but yields nothing, or far fewer observations than the previous
    run, usually means the publisher changed its format. That must not pass as success.
    """
    obs = {}
    for ds_id, ds in datasets.items():
        if ds.status not in ("ok", "stale") or ds_id in REFERENCE_ONLY:
            continue
        o = history.observations(ds_id, ds.data)
        before = ((prev_manifest or {}).get("datasets", {}).get(ds_id) or {}).get("n_obs")
        if not o:
            ds.status, ds.error = "error", "Fetched, but no observations could be read; the publisher's format may have changed."
        elif before and before >= 20 and len(o) < before * 0.5:
            ds.status, ds.error = "error", (f"Only {len(o)} observations read, down from {before} on the previous run; "
                                            "the publisher's format may have changed.")
        else:
            obs[ds_id] = o
    return obs


def manifest(datasets: dict[str, Dataset], obs: dict[str, list], public: bool) -> dict:
    return {
        "generator": f"undercurrent {__version__}",
        "public_build": public,
        "datasets": {k: {"status": d.status, "as_of": d.as_of, "n_obs": len(obs.get(k, [])), "error": d.error,
                         "sha256": [f.sha256 for f in d.fetches]} for k, d in datasets.items()},
    }


def health(datasets: dict[str, Dataset], derived: dict) -> dict:
    """failed: a source errored. degraded: something is stale or a cross-check disagrees. ok: neither."""
    errors = [{"id": k, "title": d.title, "error": d.error} for k, d in datasets.items() if d.status == "error"]
    stale = [{"id": k, "title": d.title, "as_of": d.as_of} for k, d in datasets.items() if d.status == "stale"]
    checks = []
    for key in ("check_tga", "check_rrp", "check_gold_price"):
        c = derived.get(key)
        if c and c["dates_compared"] and c["matches_within_tolerance"] < c["dates_compared"]:
            checks.append({"id": key, "title": c["title"], "agree": c["matches_within_tolerance"], "of": c["dates_compared"],
                           "max_abs_diff": c["max_abs_diff"]})
    status = "failed" if errors else "degraded" if stale or checks else "ok"
    return {"status": status, "errors": errors, "stale": stale, "failed_checks": checks}


def health_markdown(h: dict, built_at: str) -> str:
    lines = [f"**Undercurrent build {built_at}: {h['status']}**", ""]
    if h["errors"]:
        lines += ["Sources that failed (nothing is shown in their place):", ""]
        lines += [f"- `{e['id']}` {e['title']}: {e['error']}" for e in h["errors"]]
        lines.append("")
    if h["failed_checks"]:
        lines += ["Cross-publisher checks that disagree:", ""]
        lines += [f"- {c['title']}: {c['agree']} of {c['of']} dates agree; largest difference {c['max_abs_diff']}" for c in h["failed_checks"]]
        lines.append("")
    if h["stale"]:
        lines += ["Stale (publisher has not released newer data within the usual window):", ""]
        lines += [f"- `{s['id']}` {s['title']}: latest {s['as_of']}" for s in h["stale"]]
        lines.append("")
    if h["status"] == "ok":
        lines.append("All sources fetched and current; cross-publisher checks agree.")
    return "\n".join(lines) + "\n"


def run(only: set[str] | None = None, public: bool = False, log=print, history_dir: Path | None = None,
        cache_dir: Path | None = None) -> dict:
    today = date.today()
    comtrade.CACHE_DIR = cache_dir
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

    built_at = utc_now()
    record = history_dir is not None and not only  # partial debug runs are not recorded
    prev = history.last_run(history_dir) if record else None
    obs = integrity(datasets, prev)
    for k in obs.keys() ^ {k for k, d in datasets.items() if d.status in ("ok", "stale") and k not in REFERENCE_ONLY}:
        log(f"  {k:<20} ERROR  {datasets[k].error}")
    changes = history.record(history_dir, built_at, obs, manifest(datasets, obs, public)) if record else None

    derived, readings, geo_index = _derive(datasets)
    return {
        "generator": f"undercurrent {__version__}",
        "built_at": built_at,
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
        "changes": changes,
        "health": health(datasets, derived),
    }


def _derive(datasets: dict[str, Dataset]) -> tuple[dict, list, dict]:
    derived = {
        "net_liquidity": derive.net_liquidity(datasets.get("fed_balance_sheet")),
        "check_tga": derive.reconcile_tga(datasets.get("fed_balance_sheet"), datasets.get("tga_daily")),
        "check_rrp": derive.reconcile_rrp(datasets.get("fed_balance_sheet"), datasets.get("on_rrp")),
        "cot": derive.cot_summary(datasets.get("cot")),
        "srf_calendar": derive.srf_calendar(datasets.get("srf")),
        "check_gold_price": derive.check_gold_unit_value(datasets.get("gold_trade"), datasets.get("commodity_prices")),
    }
    derived["research"] = research.run(datasets, derived)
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
    return {**snapshot, "derived": derived, "readings": readings, "geo": geo_index, "health": health(datasets, derived)}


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
    if snapshot.get("health"):
        (out_dir / "health.json").write_text(json.dumps({"built_at": snapshot["built_at"], **snapshot["health"]}, indent=1))
        (out_dir / "health.md").write_text(health_markdown(snapshot["health"], snapshot["built_at"]))
    return snap_path, html_path
