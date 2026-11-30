"""FDIC call-report data: what U.S. banks hold and owe, quarterly, for every insured bank."""

from __future__ import annotations

import json

from ..http import fetch
from ..model import Dataset

URL = "https://api.fdic.gov/banks/financials"
# FDIC field codes (amounts in USD thousands).
FIELDS = {
    "ASSET": "Total assets", "DEP": "Total deposits", "DEPINS": "Insured deposits (estimated)",
    "DEPUNINS": "Uninsured deposits (estimated)", "LNLSNET": "Net loans and leases",
    "SCHA": "Held-to-maturity securities, amortized cost", "SCHF": "Held-to-maturity securities, fair value",
    "SCAA": "Available-for-sale securities, amortized cost", "SCAF": "Available-for-sale securities, fair value",
    "OTHBFHLB": "Federal Home Loan Bank advances", "EQ": "Total equity capital", "NETINC": "Net income (year to date)",
}
LARGE_K = 100_000_000   # $100bn, in thousands: the size split used on the page
MOVERS_MIN_K = 10_000_000  # banks with $10bn+ of assets are listed individually


def _q(repdte: str) -> str:
    return f"{repdte[:4]}-Q{(int(repdte[4:6]) - 1) // 3 + 1}"


def _unrealized(r: dict) -> float | None:
    parts = [r.get(k) for k in ("SCHF", "SCHA", "SCAF", "SCAA")]
    if any(p is None for p in parts):
        return None
    return (parts[0] - parts[1]) + (parts[2] - parts[3])


def banks(since_year: int) -> Dataset:
    ds = Dataset(
        id="fdic_banks",
        title="U.S. banks: deposits, borrowing and securities losses (FDIC call reports)",
        source="fdic",
        unit="USD thousands",
        frequency="Quarterly (filed about a month after quarter end)",
        max_age_days=150,
        series_codes=[f"financials · {k}" for k in FIELDS],
    )
    groups = {"all": "", "large": f" AND ASSET:[{LARGE_K} TO *]", "other": f" AND ASSET:[0 TO {LARGE_K - 1}]"}
    out = {}
    for g, extra in groups.items():
        body, rec = fetch(URL, params={"filters": f"REPDTE:[{since_year}0101 TO 99991231]{extra}", "agg_by": "REPDTE",
                                       "agg_sum_fields": ",".join(FIELDS), "agg_limit": 200, "limit": 200})
        ds.fetches.append(rec)
        rows = []
        for item in json.loads(body)["data"]:
            r = item["data"]
            row = {"quarter": _q(r["REPDTE"]), "repdte": r["REPDTE"], "banks": r["count"]}
            row.update({k: r.get(f"sum_{k}") for k in FIELDS})
            row["unrealized"] = _unrealized(row)
            rows.append(row)
        out[g] = sorted(rows, key=lambda x: x["repdte"])
    dates = [r["repdte"] for r in out["all"]]
    if len(dates) < 2:
        raise ValueError("FDIC returned fewer than two quarters")
    per_bank = {}
    for d in dates[-2:]:
        body, rec = fetch(URL, params={"filters": f"REPDTE:{d} AND ASSET:[{MOVERS_MIN_K} TO *]",
                                       "fields": "CERT,NAMEFULL,STNAME,ASSET,DEP,DEPUNINS,SCHA,SCHF,SCAA,SCAF,EQ",
                                       "limit": 2000, "sort_by": "ASSET", "sort_order": "DESC"})
        ds.fetches.append(rec)
        per_bank[d] = {x["data"]["CERT"]: x["data"] for x in json.loads(body)["data"]}
    prev, last = (per_bank[d] for d in dates[-2:])
    movers = []
    for cert, b in last.items():
        a = prev.get(cert)
        if not a or not a.get("DEP") or b.get("DEP") is None:
            continue
        u = _unrealized(b)
        movers.append({
            "cert": cert, "name": b["NAMEFULL"], "state": b.get("STNAME"), "assets": b["ASSET"], "dep": b["DEP"],
            "dep_prev": a["DEP"], "dep_chg_pct": round(100 * (b["DEP"] - a["DEP"]) / a["DEP"], 2),
            "uninsured_pct": round(100 * b["DEPUNINS"] / b["DEP"], 1) if b.get("DEPUNINS") is not None and b["DEP"] else None,
            "unrealized": u, "unrealized_pct_equity": round(100 * u / b["EQ"], 1) if u is not None and b.get("EQ") else None,
        })
    ds.data = {"groups": out, "fields": FIELDS, "large_threshold_usd_k": LARGE_K, "movers_min_usd_k": MOVERS_MIN_K,
               "movers": movers, "movers_quarters": [_q(d) for d in dates[-2:]]}
    ds.as_of = out["all"][-1]["quarter"]
    ds.notes += [
        "Industry and size-group totals are sums computed by the FDIC API across every bank's call report.",
        "Size groups are set each quarter by that quarter's total assets: $100bn or more, and under $100bn.",
        "Unrealized gains/losses = (held-to-maturity fair value − amortized cost) + (available-for-sale fair value − amortized cost).",
        "Deposit changes for individual banks compare the two latest call reports. Mergers and acquisitions can move deposits between banks.",
    ]
    return ds
