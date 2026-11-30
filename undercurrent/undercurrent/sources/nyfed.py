"""Federal Reserve Bank of New York: money-market rates and the Fed's repo facilities."""

from __future__ import annotations

import json
from collections import defaultdict

from ..http import fetch
from ..model import Dataset

BASE = "https://markets.newyorkfed.org/api"


def _ops(start: str, end: str, ds: Dataset) -> list[dict]:
    body, rec = fetch(f"{BASE}/rp/results/search.json", params={"startDate": start, "endDate": end})
    ds.fetches.append(rec)
    return [o for o in json.loads(body)["repo"]["operations"] if o.get("auctionStatus") == "Results"]


def on_rrp(start: str, end: str) -> Dataset:
    """Overnight reverse repo: cash money funds and others park at the Fed."""
    ds = Dataset(
        id="on_rrp",
        title="Fed overnight reverse repo (ON RRP): amount accepted",
        source="nyfed",
        unit="USD",
        frequency="Daily (business days)",
        max_age_days=7,
        series_codes=["rp/reverserepo/propositions", "rp/results (operationType = Reverse Repo)"],
    )
    rate_by_day = {}
    for o in _ops(start, end, ds):
        if o["operationType"] == "Reverse Repo" and o.get("term") == "Overnight":
            rates = [d.get("percentAwardRate") for d in o.get("details", []) if d.get("percentAwardRate") is not None]
            if rates:
                rate_by_day[o["operationDate"]] = rates[0]
    body, rec = fetch(f"{BASE}/rp/reverserepo/propositions/search.json", params={"startDate": start, "endDate": end})
    ds.fetches.append(rec)
    by_day: dict[str, dict] = {}
    for o in json.loads(body)["repo"]["operations"]:
        day = o["operationDate"]
        row = by_day.setdefault(day, {"total": 0.0, "by_counterparty": defaultdict(float)})
        row["total"] += o["totalAmtAccepted"]
        for p in o.get("propositions", []):
            row["by_counterparty"][p["counterpartyType"]] += p["amtAccepted"]
    days = sorted(by_day)
    ds.data = {
        "points": [[d, by_day[d]["total"]] for d in days],
        "by_counterparty": {d: dict(by_day[d]["by_counterparty"]) for d in days},
        "award_rate": [[d, rate_by_day[d]] for d in days if d in rate_by_day],
        "counterparty_labels": {"mmf": "Money market funds", "gse": "GSEs", "bank": "Banks", "pd": "Primary dealers"},
    }
    ds.as_of = days[-1] if days else None
    return ds


def standing_repo(start: str, end: str) -> Dataset:
    """Standing Repo Facility: cash the Fed lends to dealers and banks against collateral."""
    ds = Dataset(
        id="srf",
        title="Fed Standing Repo Facility (SRF): amount accepted",
        source="nyfed",
        unit="USD",
        frequency="Daily (business days)",
        max_age_days=7,
        series_codes=["rp/results (operationType = Repo)"],
    )
    by_day: dict[str, dict] = {}
    for o in _ops(start, end, ds):
        if o["operationType"] != "Repo":
            continue
        row = by_day.setdefault(o["operationDate"], {"total": 0.0, "operations": 0, "min_bid_rate": None, "terms": set()})
        row["total"] += o["totalAmtAccepted"]
        row["operations"] += 1
        row["terms"].add(o.get("term"))
        rates = [d.get("percentOfferingRate") for d in o.get("details", []) if d.get("percentOfferingRate") is not None]
        if rates:
            row["min_bid_rate"] = rates[0]
    days = sorted(by_day)
    ds.data = {
        "points": [[d, by_day[d]["total"]] for d in days],
        "min_bid_rate": [[d, by_day[d]["min_bid_rate"]] for d in days if by_day[d]["min_bid_rate"] is not None],
        "operations_per_day": {d: by_day[d]["operations"] for d in days},
    }
    ds.as_of = days[-1] if days else None
    ds.notes.append(
        "Daily total sums every repo operation held that day (morning and afternoon, overnight and term). "
        "Minimum bid rate is the rate published in the operation results."
    )
    return ds


def reference_rate(kind: str, start: str, end: str) -> Dataset:
    """SOFR (secured) or EFFR (unsecured), with published percentiles and, for EFFR, the target range."""
    path = {"sofr": "rates/secured/sofr", "effr": "rates/unsecured/effr"}[kind]
    ds = Dataset(
        id=kind,
        title={"sofr": "Secured Overnight Financing Rate (SOFR)", "effr": "Effective Federal Funds Rate (EFFR)"}[kind],
        source="nyfed",
        unit="Percent; volume in USD billions",
        frequency="Daily (business days)",
        max_age_days=7,
        series_codes=[path],
    )
    body, rec = fetch(f"{BASE}/{path}/search.json", params={"startDate": start, "endDate": end})
    ds.fetches.append(rec)
    rows = sorted(json.loads(body)["refRates"], key=lambda r: r["effectiveDate"])
    ds.data = {
        "points": [[r["effectiveDate"], r["percentRate"]] for r in rows],
        "p1": [[r["effectiveDate"], r.get("percentPercentile1")] for r in rows],
        "p99": [[r["effectiveDate"], r.get("percentPercentile99")] for r in rows],
        "volume_bn": [[r["effectiveDate"], r.get("volumeInBillions")] for r in rows],
    }
    if kind == "effr":
        ds.data["target_from"] = [[r["effectiveDate"], r.get("targetRateFrom")] for r in rows]
        ds.data["target_to"] = [[r["effectiveDate"], r.get("targetRateTo")] for r in rows]
    ds.as_of = rows[-1]["effectiveDate"] if rows else None
    return ds
