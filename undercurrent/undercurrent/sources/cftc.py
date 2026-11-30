"""CFTC Commitments of Traders (Disaggregated, futures only): who is long and short."""

from __future__ import annotations

import json

from ..http import fetch
from ..model import Dataset

URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"

# CFTC contract market codes. Display names come from the CFTC's own response.
MARKETS = {
    "088691": "gold",
    "084691": "silver",
    "085692": "copper",
    "067651": "wti_crude",
}

FIELDS = [
    "report_date_as_yyyy_mm_dd", "cftc_contract_market_code", "market_and_exchange_names",
    "open_interest_all",
    "prod_merc_positions_long", "prod_merc_positions_short",
    "swap_positions_long_all", "swap__positions_short_all",
    "m_money_positions_long_all", "m_money_positions_short_all",
    "other_rept_positions_long", "other_rept_positions_short",
    "nonrept_positions_long_all", "nonrept_positions_short_all",
]

GROUPS = {
    "managed_money": ("m_money_positions_long_all", "m_money_positions_short_all"),
    "producer_merchant": ("prod_merc_positions_long", "prod_merc_positions_short"),
    "swap_dealers": ("swap_positions_long_all", "swap__positions_short_all"),
    "other_reportables": ("other_rept_positions_long", "other_rept_positions_short"),
    "non_reportable": ("nonrept_positions_long_all", "nonrept_positions_short_all"),
}


def positioning(since: str) -> Dataset:
    ds = Dataset(
        id="cot",
        title="Futures positioning by trader category (CFTC COT, disaggregated)",
        source="cftc",
        unit="Contracts",
        frequency="Weekly (positions as of Tuesday, released Friday)",
        max_age_days=17,
        series_codes=[f"72hh-3qpy · cftc_contract_market_code = {c}" for c in MARKETS],
    )
    codes = ",".join(f"'{c}'" for c in MARKETS)
    body, rec = fetch(
        URL,
        params={
            "$select": ",".join(FIELDS),
            "$where": f"cftc_contract_market_code in({codes}) AND report_date_as_yyyy_mm_dd >= '{since}T00:00:00'",
            "$order": "report_date_as_yyyy_mm_dd",
            "$limit": 50000,
        },
    )
    ds.fetches.append(rec)
    markets: dict[str, dict] = {}
    for r in json.loads(body):
        key = MARKETS[r["cftc_contract_market_code"]]
        m = markets.setdefault(key, {"code": r["cftc_contract_market_code"], "name": r["market_and_exchange_names"], "weeks": []})
        week = {"date": r["report_date_as_yyyy_mm_dd"][:10], "open_interest": int(r["open_interest_all"])}
        for g, (lf, sf) in GROUPS.items():
            week[g] = {"long": int(r[lf]), "short": int(r[sf]), "net": int(r[lf]) - int(r[sf])}
        m["weeks"].append(week)
    ds.data = {"markets": markets, "group_labels": {
        "managed_money": "Managed money (CTAs, CPOs and unregistered funds, per CFTC definition)",
        "producer_merchant": "Producers / merchants / processors / users",
        "swap_dealers": "Swap dealers",
        "other_reportables": "Other reportables",
        "non_reportable": "Non-reportable (small traders)",
    }}
    dates = [m["weeks"][-1]["date"] for m in markets.values() if m["weeks"]]
    ds.as_of = max(dates) if dates else None
    ds.notes.append("Net = long − short contracts for the category, futures only, all contract months combined.")
    return ds
