"""U.S. Treasury FiscalData: the Treasury's cash account and auction results."""

from __future__ import annotations

import json
from collections import defaultdict

from ..http import fetch
from ..model import Dataset

BASE = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service"
TGA_CLOSING = "Treasury General Account (TGA) Closing Balance"


def _paged(endpoint: str, params: dict, ds: Dataset) -> list[dict]:
    rows: list[dict] = []
    page = 1
    while True:
        body, rec = fetch(f"{BASE}{endpoint}", params={**params, "page[number]": page, "page[size]": 1000})
        ds.fetches.append(rec)
        doc = json.loads(body)
        rows.extend(doc["data"])
        if page >= int(doc["meta"].get("total-pages") or 1):
            return rows
        page += 1


def _num(v: str | None) -> float | None:
    if v in (None, "", "null"):
        return None
    return float(v)


def tga_daily(since: str) -> Dataset:
    ds = Dataset(
        id="tga_daily",
        title="Treasury General Account: closing balance",
        source="fiscaldata",
        unit="USD millions",
        frequency="Daily (business days)",
        max_age_days=7,
        series_codes=[f"dts/operating_cash_balance · account_type = '{TGA_CLOSING}'"],
    )
    rows = _paged(
        "/v1/accounting/dts/operating_cash_balance",
        {
            "filter": f"record_date:gte:{since},account_type:eq:{TGA_CLOSING}",
            "fields": "record_date,account_type,open_today_bal,close_today_bal",
            "sort": "record_date",
        },
        ds,
    )
    points = []
    for r in rows:
        # In the DTS API the closing-balance row carries its amount in `open_today_bal`
        # (`close_today_bal` is null). The cross-check against the Fed's H.4.1 TGA line
        # in derive.reconcile_tga() confirms these are the same figures.
        v = _num(r.get("close_today_bal")) if _num(r.get("close_today_bal")) is not None else _num(r.get("open_today_bal"))
        if v is not None:
            points.append([r["record_date"], v])
    ds.data = {"points": points}
    ds.as_of = points[-1][0] if points else None
    ds.notes.append(
        "Amount read from the closing-balance row of DTS Table I. The API places that row's "
        "amount in the field labelled `open_today_bal`."
    )
    return ds


AUCTION_FIELDS = [
    "auction_date", "issue_date", "cusip", "security_type", "security_term", "original_security_term",
    "reopening", "inflation_index_security", "floating_rate", "high_yield", "high_discnt_margin",
    "bid_to_cover_ratio", "offering_amt", "total_accepted", "comp_accepted",
    "indirect_bidder_accepted", "direct_bidder_accepted", "primary_dealer_accepted", "soma_accepted",
    "pdf_filenm_comp_results",
]


def coupon_auctions(since: str, trailing: int = 6) -> Dataset:
    """Note and bond auctions. Bidder shares are the Treasury's own split of competitive awards."""
    ds = Dataset(
        id="coupon_auctions",
        title="Treasury note & bond auctions: who took the paper",
        source="fiscaldata",
        unit="USD; shares in percent of competitive accepted",
        frequency="Per auction (results loaded into FiscalData after the auction)",
        max_age_days=35,
        series_codes=["od/auctions_query"],
    )
    rows = _paged(
        "/v1/accounting/od/auctions_query",
        {
            "filter": f"auction_date:gte:{since},security_type:in:(Note,Bond)",
            "fields": ",".join(AUCTION_FIELDS),
            "sort": "auction_date",
        },
        ds,
    )
    out = []
    history: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        comp = _num(r.get("comp_accepted"))
        if not comp:
            continue  # announced but not yet held
        kind = "TIPS" if r.get("inflation_index_security") == "Yes" else "FRN" if r.get("floating_rate") == "Yes" else "Nominal"
        group = f"{r['original_security_term']} {kind}" if kind != "Nominal" else r["original_security_term"]
        rec = {
            "auction_date": r["auction_date"],
            "cusip": r["cusip"],
            "group": group,
            "security_term": r["security_term"],
            "reopening": r.get("reopening"),
            "high_yield": _num(r.get("high_yield")),
            "bid_to_cover": _num(r.get("bid_to_cover_ratio")),
            "offering_amt": _num(r.get("offering_amt")),
            "comp_accepted": comp,
            "indirect_pct": round(100 * _num(r["indirect_bidder_accepted"]) / comp, 2),
            "direct_pct": round(100 * _num(r["direct_bidder_accepted"]) / comp, 2),
            "dealer_pct": round(100 * _num(r["primary_dealer_accepted"]) / comp, 2),
            "results_pdf_filename": r.get("pdf_filenm_comp_results"),
        }
        prior = history[group][-trailing:]
        if len(prior) == trailing:
            for k in ("bid_to_cover", "indirect_pct", "dealer_pct"):
                vals = [p[k] for p in prior if p[k] is not None]
                if len(vals) == trailing and rec[k] is not None:
                    rec[f"{k}_vs_prior{trailing}"] = round(rec[k] - sum(vals) / trailing, 2)
        history[group].append(rec)
        out.append(rec)
    ds.data = {"auctions": out, "trailing_window": trailing}
    ds.as_of = out[-1]["auction_date"] if out else None
    ds.notes += [
        "Shares = bidder-class accepted amount ÷ competitive accepted amount (comp_accepted). "
        "Indirect + direct + primary dealer = 100% of competitive awards.",
        f"'vs prior {trailing}' = this auction minus the simple mean of the previous {trailing} auctions "
        "of the same original term and type, all from this dataset. Shown only when all "
        f"{trailing} prior auctions are present.",
        "Indirect bidders include foreign and international monetary authorities bidding through "
        "the New York Fed, plus other bidders submitting through intermediaries. Treasury does not "
        "break indirect bidders down further.",
    ]
    return ds
