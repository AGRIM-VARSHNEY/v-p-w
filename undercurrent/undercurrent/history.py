"""Point-in-time history of every published figure.

Each run stores only what is new or revised since earlier runs, as one small gzipped
JSON-lines file, plus a manifest of what was fetched (status, observation count, the
SHA-256 of every response). Replaying the files gives, for every series and period,
each value the publisher has shown and when this tool first saw it. That is what a
backtest needs: the data as it was known on a given day, not as later revised.

Layout:
    <dir>/changes/<run>.jsonl.gz   {"s": series, "p": period, "v": value, "t": "new"|"rev", "prev": old}
    <dir>/runs/<run>.json          run manifest
where <run> is the build time, e.g. 2026-11-30T091152Z.

Observations that drop out of a fetch window (the H.4.1 request asks for the last 160
weeks, so the oldest week falls away each week) are not treated as deletions.
"""

from __future__ import annotations

import csv
import fnmatch
import gzip
import io
import json
from pathlib import Path

PRECISION = 6  # decimal places compared and stored


def _pts(prefix: str, points, out: list) -> None:
    for p in points or []:
        if p[1] is not None:
            out.append((prefix, str(p[0]), float(p[1])))


def observations(ds_id: str, data: dict) -> list[tuple[str, str, float]]:
    """Flatten one dataset into (series id, period, value) triples."""
    o: list[tuple[str, str, float]] = []
    if not data:
        return o
    if ds_id == "tga_daily":
        _pts("tga", data.get("points"), o)
    elif ds_id == "on_rrp":
        _pts("on_rrp/usd", data.get("points"), o)
        _pts("on_rrp/award_rate", data.get("award_rate"), o)
    elif ds_id == "srf":
        _pts("srf/usd", data.get("points"), o)
        _pts("srf/min_bid_rate", data.get("min_bid_rate"), o)
    elif ds_id in ("sofr", "effr"):
        for k in ("points", "p1", "p99", "volume_bn", "target_from", "target_to"):
            _pts(f"{ds_id}/{'rate' if k == 'points' else k}", data.get(k), o)
    elif ds_id == "fed_balance_sheet":
        for key, s in data.get("series", {}).items():
            _pts(f"h41/{key}", s["points"], o)
    elif ds_id == "tic_holders":
        for r in data.get("rows", []):
            _pts(f"tic/{r['name']}", zip(data["months"], r["values"]), o)
    elif ds_id == "cot":
        for mkt, m in data.get("markets", {}).items():
            for w in m["weeks"]:
                o.append((f"cot/{mkt}/open_interest", w["date"], float(w["open_interest"])))
                for g, v in w.items():
                    if isinstance(v, dict):
                        for side in ("long", "short", "net"):
                            o.append((f"cot/{mkt}/{g}/{side}", w["date"], float(v[side])))
    elif ds_id == "cb_gold":
        for code, pts in data.get("series_tonnes", {}).items():
            _pts(f"cb_gold/{code}", pts, o)
    elif ds_id == "imf_credit":
        for code, pts in data.get("series_usd", {}).items():
            _pts(f"imf_credit/{code}/usd", pts, o)
        for m in data.get("members", []):
            _pts(f"imf_credit/{m['code']}/usd", [[m["as_of"], m["usd"]]], o)
            _pts(f"imf_credit/{m['code']}/sdr", [[m["as_of"], m["sdr"]]], o)
    elif ds_id == "coupon_auctions":
        for a in data.get("auctions", []):
            for k in ("high_yield", "bid_to_cover", "indirect_pct", "direct_pct", "dealer_pct", "comp_accepted"):
                _pts(f"auction/{a['group']}/{k}", [[a["auction_date"], a.get(k)]], o)
    elif ds_id == "gold_trade":
        for key, f in data.get("flows", {}).items():
            for m in f["months"]:
                _pts(f"gold_trade/{key}/world/usd", [[m["period"], m["world_usd"]]], o)
                for p in m["partners"]:
                    _pts(f"gold_trade/{key}/{p['code']}/usd", [[m["period"], p["usd"]]], o)
                    _pts(f"gold_trade/{key}/{p['code']}/kg", [[m["period"], p["kg"]]], o)
    elif ds_id == "oil_trade":
        for rep, imp in data.get("importers", {}).items():
            for m in (imp.get("latest"), imp.get("year_earlier")):
                if not m:
                    continue
                _pts(f"oil_trade/{rep}/world/usd", [[m["period"], m["world_usd"]]], o)
                for p in m["partners"]:
                    _pts(f"oil_trade/{rep}/{p['code']}/usd", [[m["period"], p["usd"]]], o)
    elif ds_id == "gld":
        _pts("gld/tonnes", data.get("points"), o)
    elif ds_id == "bis_claims":
        for cp, c in data.get("countries", {}).items():
            _pts(f"bis/{cp}/total", c.get("total_history"), o)
            for l in c.get("lenders", []):
                _pts(f"bis/{cp}/{l['code']}", [[c["quarter"], l["value"]]], o)
    elif ds_id == "target2":
        for area, s in data.get("series", {}).items():
            _pts(f"target2/{area}", s["points"], o)
    elif ds_id == "wb_lending":
        for a in data.get("recent", []):
            _pts(f"wb_agreement/{a['number']}", [[a["signed"], a["principal_usd"]]], o)
        for c in data.get("by_country", []):
            _pts(f"wb_signed/{c.get('code') or c['country']}", [[data["snapshot"], c["total"]]], o)
    elif ds_id == "wb_net_flows":
        for fy, rows in data.get("by_fy", {}).items():
            for r in rows:
                _pts(f"wb_net/{r['country']}", [[f"FY{fy}", r["net"]]], o)
    elif ds_id in ("yields", "dollar", "commodity_prices"):
        for key, ser in data.get("series", {}).items():
            _pts(f"{ds_id}/{key}", ser["points"], o)
    elif ds_id == "fdic_banks":
        for g, rows in data.get("groups", {}).items():
            for r in rows:
                for k in list(data.get("fields", {})) + ["unrealized", "banks"]:
                    _pts(f"fdic/{g}/{k}", [[r["quarter"], r.get(k)]], o)
        for m in data.get("movers", []):
            _pts(f"fdic/bank/{m['cert']}/dep", [[data["movers_quarters"][-1], m["dep"]], [data["movers_quarters"][0], m["dep_prev"]]], o)
    # 'countries' is reference metadata, not a time series.
    seen, out = set(), []
    for s, p, v in o:
        if (s, p) not in seen:
            seen.add((s, p))
            out.append((s, p, round(v, PRECISION)))
    return out


def run_id(built_at: str) -> str:
    return built_at.replace(":", "").replace("+00:00", "Z")


def replay(directory: Path) -> dict[tuple[str, str], list[tuple[str, float]]]:
    """(series, period) -> [(first-seen run, value), ...] in the order values were seen."""
    vint: dict[tuple[str, str], list[tuple[str, float]]] = {}
    for f in sorted((directory / "changes").glob("*.jsonl.gz")):
        run = f.name.split(".")[0]
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                vint.setdefault((r["s"], r["p"]), []).append((run, r["v"]))
    return vint


def last_run(directory: Path) -> dict | None:
    runs = sorted((directory / "runs").glob("*.json"))
    return json.loads(runs[-1].read_text()) if runs else None


def diff(current: dict[str, list], vint: dict) -> dict[str, dict[str, list]]:
    """Per dataset: observations not seen before, and ones whose value changed."""
    out = {}
    for ds_id, obs in current.items():
        new, rev = [], []
        for s, p, v in obs:
            hist = vint.get((s, p))
            if hist is None:
                new.append((s, p, v))
            elif round(hist[-1][1], PRECISION) != v:
                rev.append((s, p, v, hist[-1][1]))
        out[ds_id] = {"new": new, "revised": rev}
    return out


def record(directory: Path, built_at: str, current: dict[str, list], manifest: dict) -> dict:
    """Append this run's new and revised observations and its manifest. Returns a summary for the page."""
    directory = Path(directory)
    (directory / "changes").mkdir(parents=True, exist_ok=True)
    (directory / "runs").mkdir(parents=True, exist_ok=True)
    prev = last_run(directory)
    vint = replay(directory)
    d = diff(current, vint)
    rid = run_id(built_at)
    lines = []
    for ds_id in sorted(d):
        lines += [{"s": s, "p": p, "v": v, "t": "new"} for s, p, v in d[ds_id]["new"]]
        lines += [{"s": s, "p": p, "v": v, "t": "rev", "prev": pv} for s, p, v, pv in d[ds_id]["revised"]]
    if lines:
        raw = "".join(json.dumps(x, separators=(",", ":"), ensure_ascii=False) + "\n" for x in lines).encode()
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:  # mtime=0: identical input, identical file
            gz.write(raw)
        (directory / "changes" / f"{rid}.jsonl.gz").write_bytes(buf.getvalue())
    (directory / "runs" / f"{rid}.json").write_text(json.dumps({"built_at": built_at, **manifest}, indent=1))
    return summarise(d, prev, manifest, first_run=not vint)


def summarise(d: dict, prev: dict | None, manifest: dict, first_run: bool) -> dict:
    datasets = []
    for ds_id, ch in d.items():
        if not ch["new"] and not ch["revised"]:
            continue
        periods = sorted({p for _, p, _ in ch["new"]})
        datasets.append({
            "id": ds_id,
            "newly_tracked": bool(prev) and not (prev["datasets"].get(ds_id) or {}).get("n_obs"),
            "new": len(ch["new"]),
            "revised": len(ch["revised"]),
            "new_periods": periods[-3:],
            "n_periods": len(periods),
            "revisions": [{"s": s, "p": p, "v": v, "prev": pv} for s, p, v, pv in ch["revised"][:5]],
        })
    status_changes = []
    if prev:
        for ds_id, m in manifest["datasets"].items():
            before = prev["datasets"].get(ds_id, {}).get("status")
            if before and before != m["status"]:
                status_changes.append({"id": ds_id, "from": before, "to": m["status"]})
    return {
        "first_run": first_run,
        "previous_run": prev["built_at"] if prev else None,
        "observations_total": sum(m.get("n_obs", 0) for m in manifest["datasets"].values()),
        "datasets": datasets,
        "status_changes": status_changes,
    }


def export(directory: Path, pattern: str, as_known_on: str | None = None) -> str:
    """CSV of every series matching `pattern` (shell-style), optionally as it was known on a date."""
    vint = replay(Path(directory))
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["series", "period", "value", "first_seen", "vintages"])
    for (s, p), hist in sorted(vint.items()):
        if not fnmatch.fnmatch(s, pattern):
            continue
        if as_known_on:
            hist = [h for h in hist if h[0][:10] <= as_known_on]
            if not hist:
                continue
        w.writerow([s, p, hist[-1][1], hist[0][0], len(hist)])
    return out.getvalue()
