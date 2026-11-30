"""IMF SDMX 3.0 API: central-bank gold holdings (IL) and IMF lending outstanding (FA)."""

from __future__ import annotations

import csv
import io
import json
import re

from ..http import fetch
from ..model import Dataset

BASE = "https://api.imf.org/external/sdmx/3.0"
CSV = {"Accept": "application/vnd.sdmx.data+csv;version=2.0.0"}

# 1 troy ounce = 31.1034768 g exactly (international yard and pound agreement),
# so 1 metric tonne = 1e6 / 31.1034768 troy ounces.
TROY_OZ_PER_TONNE = 1_000_000 / 31.1034768

# Codes in the IMF country lists that are not a single reporting economy or
# institution are aggregates (G…, U…, GX…, TX…). Single entities use three letters.
_ENTITY = re.compile(r"^[A-Z]{3}$")


def _codelist(cl_id: str, ds: Dataset, agency: str = "IMF.STA") -> dict[str, str]:
    body, rec = fetch(f"{BASE}/structure/codelist/{agency}/{cl_id}/+", headers={"Accept": "application/json"})
    ds.fetches.append(rec)
    doc = json.loads(body)
    return {c["id"]: c.get("name", c["id"]) for c in doc["data"]["codelists"][0]["codes"]}


def _data(flow: str, key: str, start: str, ds: Dataset, agency: str = "IMF.STA") -> list[dict]:
    body, rec = fetch(f"{BASE}/data/dataflow/{agency}/{flow}/+/{key}", params={"c[TIME_PERIOD]": f"ge:{start}"}, headers=CSV)
    ds.fetches.append(rec)
    return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))


def _month(p: str) -> str:
    # IMF monthly labels look like 2026-M09.
    return p.replace("-M", "-")


def _shift(month: str, n: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    t = y * 12 + (m - 1) - n
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def _summarise(series: dict[str, list], names: dict[str, str], scale) -> list[dict]:
    """Per entity: latest value and changes vs exactly 1 and 12 months earlier, when published."""
    rows = []
    for code, pts in series.items():
        if not pts:
            continue
        by = dict(pts)
        last_m, last_v = pts[-1]
        row = {"code": code, "name": names.get(code, code), "as_of": last_m, "value": scale(last_v)}
        for n in (1, 12):
            prev = by.get(_shift(last_m, n))
            row[f"chg_{n}m"] = round(scale(last_v) - scale(prev), 3) if prev is not None else None
        rows.append(row)
    return rows


def gold_reserves(start: str) -> Dataset:
    ds = Dataset(
        id="cb_gold",
        title="Official gold holdings by reporting entity (IMF International Liquidity)",
        source="imf",
        unit="Tonnes (converted from fine troy ounces)",
        frequency="Monthly",
        max_age_days=150,
        series_codes=["IL · {COUNTRY}.RGV_REVS.FTO.M (Gold reserves, volume)"],
    )
    names = _codelist("CL_IL_COUNTRY", ds)
    series: dict[str, list] = {}
    for r in _data("IL", "*.RGV_REVS.FTO.M", start, ds):
        code = r["COUNTRY"]
        if not _ENTITY.match(code) or r["OBS_VALUE"] in ("", "NaN"):
            continue
        series.setdefault(code, []).append([_month(r["TIME_PERIOD"]), float(r["OBS_VALUE"])])
    for pts in series.values():
        pts.sort()
    to_t = lambda oz: round(oz / TROY_OZ_PER_TONNE, 3)  # noqa: E731
    rows = _summarise(series, names, to_t)
    ds.data = {
        "entities": sorted(rows, key=lambda r: -r["value"]),
        "series_tonnes": {c: [[m, to_t(v)] for m, v in pts] for c, pts in series.items()},
        "names": {c: names.get(c, c) for c in series},
    }
    months = sorted({r["as_of"] for r in rows})
    ds.as_of = months[-1] if months else None
    ds.notes += [
        "Tonnes = fine troy ounces ÷ 32,150.7466 (1 troy oz = 31.1034768 g exactly).",
        "Each entity reports on its own schedule, so the latest month differs by entity; each row "
        "shows its own as-of month. Changes are computed only when the IMF published a value for "
        "exactly 1 or 12 months earlier.",
        "Entity names are the IMF's. Some entities are institutions rather than countries "
        "(for example the European Central Bank).",
    ]
    return ds


def imf_credit(start: str) -> Dataset:
    ds = Dataset(
        id="imf_credit",
        title="IMF credit and loans outstanding, by member",
        source="imf",
        unit="USD (ranking); SDR (changes)",
        frequency="Monthly",
        max_age_days=120,
        series_codes=["FA · {COUNTRY}.CLIMF_USD.M", "FA · {COUNTRY}.CLIMF_XDR.M (Use of IMF Credit and Loans)"],
    )
    names = _codelist("CL_FA_COUNTRY", ds)
    usd: dict[str, list] = {}
    xdr: dict[str, list] = {}
    for r in _data("FA", "*.CLIMF_USD+CLIMF_XDR.M", start, ds):
        code = r["COUNTRY"]
        if not _ENTITY.match(code) or r["OBS_VALUE"] in ("", "NaN"):
            continue
        target = usd if r["INDICATOR"] == "CLIMF_USD" else xdr
        target.setdefault(code, []).append([_month(r["TIME_PERIOD"]), float(r["OBS_VALUE"])])
    for d in (usd, xdr):
        for pts in d.values():
            pts.sort()
    ident = lambda v: v  # noqa: E731
    by_usd = {r["code"]: r for r in _summarise(usd, names, ident)}
    by_xdr = {r["code"]: r for r in _summarise(xdr, names, ident)}
    rows = []
    for code, u in by_usd.items():
        if not u["value"]:
            continue
        x = by_xdr.get(code)
        rows.append({
            "code": code, "name": u["name"], "as_of": u["as_of"], "usd": u["value"],
            "sdr": x["value"] if x and x["as_of"] == u["as_of"] else None,
            "sdr_chg_12m": x["chg_12m"] if x and x["as_of"] == u["as_of"] else None,
        })
    rows.sort(key=lambda r: -r["usd"])
    ds.data = {"members": rows, "series_usd": {r["code"]: usd[r["code"]] for r in rows[:25]}}
    ds.as_of = max((r["as_of"] for r in rows), default=None)
    ds.notes.append(
        "The IMF lends in SDR. USD amounts move with the SDR/USD exchange rate, so 12-month changes "
        "are shown in SDR to isolate new lending and repayments."
    )
    return ds


PRICES = {"PGOLD": "gold", "POILBRE": "brent", "POILWTI": "wti", "PCOPP": "copper", "PSILVER": "silver"}


def commodity_prices(start: str) -> Dataset:
    """Monthly average prices from the IMF's Primary Commodity Price System (world series G001, in US dollars)."""
    ds = Dataset(
        id="commodity_prices",
        title="Commodity prices, monthly averages (IMF Primary Commodity Prices)",
        source="imf_pcps",
        unit="US dollars (unit per series label)",
        frequency="Monthly (average of the month)",
        max_age_days=75,
        series_codes=[f"PCPS · G001.{k}.USD.M" for k in PRICES],
    )
    names = _codelist("CL_PCPS_INDICATOR", ds, agency="IMF.RES")
    series: dict[str, dict] = {}
    for r in _data("PCPS", f"G001.{'+'.join(PRICES)}.USD.M", start, ds, agency="IMF.RES"):
        if r["OBS_VALUE"] in ("", "NaN"):
            continue
        key = PRICES[r["INDICATOR"]]
        s = series.setdefault(key, {"code": r["INDICATOR"], "label": names.get(r["INDICATOR"], r["INDICATOR"]), "points": []})
        s["points"].append([_month(r["TIME_PERIOD"]), float(r["OBS_VALUE"])])
    for s in series.values():
        s["points"].sort()
    ds.data = {"series": series}
    ds.as_of = max((s["points"][-1][0] for s in series.values() if s["points"]), default=None)
    ds.notes.append("Monthly averages of daily prices as compiled by the IMF; labels and units are the IMF's.")
    return ds
