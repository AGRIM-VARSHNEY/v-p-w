"""World Bank FinancesOne: every IBRD loan and IDA credit, and net flows by country."""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date, datetime, timedelta

from ..http import fetch
from ..model import Dataset

FILES = "https://financesonefiles.worldbank.org/f-one"
IBRD = f"{FILES}/DS00047/RS00049/IBRD_Statement_of_Loans_and_Guarantees___Latest_Available_Snapshot.csv"
IDA = f"{FILES}/DS00001/RS00001/IDA_Statement_of_Credits__Grants_and_Guarantees___Latest_Available_Snapshot.csv"
NET_FLOWS = f"{FILES}/DS00044/RS00043/IBRD_and_IDA_Net_Flows___Commitments.csv"


def _rows(url: str, ds: Dataset) -> list[dict]:
    body, rec = fetch(url, timeout=300)
    ds.fetches.append(rec)
    return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))


def _d(s: str) -> date | None:
    return datetime.strptime(s, "%m/%d/%Y").date() if s else None


def _f(s: str) -> float:
    return float(s) if s not in ("", None) else 0.0


def lending(signed_within_days: int = 365, list_days: int = 120) -> Dataset:
    ds = Dataset(
        id="wb_lending",
        title="World Bank lending: IBRD loans and IDA credits/grants signed",
        source="worldbank",
        unit="USD",
        frequency="Monthly snapshot",
        max_age_days=75,
        series_codes=["DS00047 IBRD Statement of Loans and Guarantees (latest snapshot)",
                      "DS00001 IDA Statement of Credits, Grants and Guarantees (latest snapshot)"],
    )
    agreements = []
    snapshot_dates = set()
    for arm, url, num_col in (("IBRD", IBRD, "Loan Number"), ("IDA", IDA, "Credit Number")):
        for r in _rows(url, ds):
            snapshot_dates.add(r["End of Period"])
            signed = _d(r["Agreement Signing Date"])
            if not signed:
                continue
            agreements.append({
                "arm": arm,
                "number": r[num_col],
                "code": r["Country / Economy Code"],
                "country": r["Country / Economy"],
                "borrower": r["Borrower"],
                "project": r["Project Name"],
                "project_id": r["Project ID"],
                "status": r.get("Loan Status") or r.get("Credit Status"),
                "signed": signed.isoformat(),
                "principal_usd": _f(r["Original Principal Amount (US$)"]),
                "undisbursed_usd": _f(r["Undisbursed Amount (US$)"]),
            })
    if len(snapshot_dates) != 1:
        ds.notes.append(f"Files report different snapshot dates: {sorted(snapshot_dates)}")
    snap = max(_d(s) for s in snapshot_dates)
    recent = [a for a in agreements if date.fromisoformat(a["signed"]) > snap - timedelta(days=list_days)]
    recent.sort(key=lambda a: a["principal_usd"], reverse=True)
    window = [a for a in agreements if date.fromisoformat(a["signed"]) > snap - timedelta(days=signed_within_days)]
    by_country: dict[str, dict] = defaultdict(lambda: {"IBRD": 0.0, "IDA": 0.0, "count": 0})
    codes = {a["country"]: a["code"] for a in agreements}
    for a in window:
        c = by_country[a["country"]]
        c["code"] = a["code"]
        c[a["arm"]] += a["principal_usd"]
        c["count"] += 1
    ranked = sorted(({"country": k, **v, "total": v["IBRD"] + v["IDA"]} for k, v in by_country.items()), key=lambda r: -r["total"])
    ds.data = {
        "snapshot": snap.isoformat(),
        "recent": recent,
        "recent_days": list_days,
        "by_country": ranked,
        "window_days": signed_within_days,
        "codes_by_name": codes,
    }
    ds.as_of = snap.isoformat()
    ds.notes += [
        f"'Recent' lists agreements whose signing date falls in the {list_days} days up to the snapshot date, largest first.",
        f"Country totals sum the original principal of agreements signed in the {signed_within_days} days "
        "up to the snapshot date. Regional and multi-country borrowers appear under the name the World Bank uses.",
    ]
    return ds


def net_flows() -> Dataset:
    ds = Dataset(
        id="wb_net_flows",
        title="World Bank net disbursements by country (IBRD + IDA)",
        source="worldbank",
        unit="USD",
        frequency="Fiscal year (July–June)",
        max_age_days=400,
        series_codes=["DS00044 IBRD and IDA Net Flows & Commitments"],
    )
    rows = _rows(NET_FLOWS, ds)
    years = sorted({int(r["Fiscal Year"]) for r in rows})
    out = {}
    for fy in years[-3:]:
        agg: dict[str, dict] = defaultdict(lambda: {"gross": 0.0, "repay": 0.0, "net": 0.0, "interest": 0.0})
        for r in rows:
            if int(r["Fiscal Year"]) != fy:
                continue
            a = agg[r["Country / Economy"]]
            a["gross"] += _f(r["Gross Disbursement (US$)"])
            a["repay"] += _f(r["Repayments (US$)"])
            a["net"] += _f(r["Net Disbursement (US$)"])
            a["interest"] += _f(r["Interest (US$)"])
        out[str(fy)] = sorted(({"country": k, **v} for k, v in agg.items()), key=lambda r: -r["net"])
    ds.data = {"by_fy": out, "latest_fy": str(years[-1]) if years else None}
    # The file carries no publication date; the fiscal-year label is the only period marker.
    ds.as_of = f"FY{years[-1]}" if years else None
    ds.notes += [
        "Net disbursement = gross disbursement − repayments, as published (IBRD and IDA rows added together per country).",
        "World Bank fiscal years end on 30 June. The latest fiscal year in the file may be in progress; "
        "the file does not state its cut-off date.",
    ]
    return ds


API = "https://api.worldbank.org/v2/country"


def countries() -> Dataset:
    """Country list with ISO codes and capital-city coordinates, as published by the World Bank."""
    import json

    ds = Dataset(
        id="countries",
        title="Countries and economies: ISO codes and capital coordinates (World Bank API)",
        source="worldbank",
        unit="Degrees (WGS84)",
        frequency="Reference list",
        max_age_days=100000,
        series_codes=["v2/country"],
    )
    body, rec = fetch(API, params={"format": "json", "per_page": 400})
    ds.fetches.append(rec)
    meta, rows = json.loads(body)
    out = {}
    for r in rows:
        if r["region"]["id"] == "NA":  # the API's marker for aggregates (regions, income groups)
            continue
        out[r["id"]] = {
            "iso2": r["iso2Code"], "name": r["name"], "capital": r["capitalCity"],
            "lon": float(r["longitude"]) if r["longitude"] else None,
            "lat": float(r["latitude"]) if r["latitude"] else None,
            "region": r["region"]["value"].strip(), "income": r["incomeLevel"]["value"],
        }
    ds.data = {"countries": out}
    ds.as_of = None
    ds.notes.append("Aggregates (regions, income groups) are excluded using the API's own region marker.")
    return ds
