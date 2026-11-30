"""Data model: publishers, datasets and the provenance that ties them together."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .http import FetchRecord


@dataclass(frozen=True)
class Source:
    key: str
    publisher: str
    product: str
    homepage: str
    terms_summary: str
    terms_url: str
    # False means the publisher forbids redistribution without consent. Such
    # datasets are fetched for local use but withheld from public builds.
    redistribution: bool = True


SOURCES: dict[str, Source] = {
    s.key: s
    for s in [
        Source(
            "fiscaldata",
            "U.S. Department of the Treasury, Bureau of the Fiscal Service",
            "Daily Treasury Statement; Treasury Securities Auctions Data",
            "https://fiscaldata.treasury.gov/",
            "U.S. Government work; public domain in the United States.",
            "https://fiscaldata.treasury.gov/about-us/",
        ),
        Source(
            "ticdata",
            "U.S. Department of the Treasury, Treasury International Capital (TIC) System",
            "Major Foreign Holders of Treasury Securities (Table 5)",
            "https://home.treasury.gov/data/treasury-international-capital-tic-system",
            "U.S. Government work; public domain in the United States.",
            "https://home.treasury.gov/data/treasury-international-capital-tic-system",
        ),
        Source(
            "nyfed",
            "Federal Reserve Bank of New York",
            "Reference rates; Repo and reverse repo operations",
            "https://markets.newyorkfed.org/",
            "Free to use with attribution under the NY Fed's terms of use.",
            "https://www.newyorkfed.org/termsofuse",
        ),
        Source(
            "fed_h41",
            "Board of Governors of the Federal Reserve System",
            "H.4.1 Factors Affecting Reserve Balances (Data Download Program)",
            "https://www.federalreserve.gov/releases/h41/",
            "U.S. Government work; public domain in the United States.",
            "https://www.federalreserve.gov/disclaimer.htm",
        ),
        Source(
            "fed_h15",
            "Board of Governors of the Federal Reserve System",
            "H.15 Selected Interest Rates: Treasury constant maturities (Data Download Program)",
            "https://www.federalreserve.gov/releases/h15/",
            "U.S. Government work; public domain in the United States.",
            "https://www.federalreserve.gov/disclaimer.htm",
        ),
        Source(
            "fed_h10",
            "Board of Governors of the Federal Reserve System",
            "H.10 Foreign Exchange Rates: nominal dollar indexes (Data Download Program)",
            "https://www.federalreserve.gov/releases/h10/",
            "U.S. Government work; public domain in the United States.",
            "https://www.federalreserve.gov/disclaimer.htm",
        ),
        Source(
            "fdic",
            "Federal Deposit Insurance Corporation",
            "BankFind Suite financial data (quarterly call reports)",
            "https://banks.data.fdic.gov/",
            "U.S. Government work; public domain in the United States.",
            "https://www.fdic.gov/policies/privacy/website-policies",
        ),
        Source(
            "imf_pcps",
            "International Monetary Fund, Research Department",
            "Primary Commodity Prices (PCPS), monthly averages",
            "https://data.imf.org/",
            "Free to reuse with attribution under the IMF's copyright and usage terms.",
            "https://www.imf.org/external/terms.htm",
        ),
        Source(
            "cftc",
            "U.S. Commodity Futures Trading Commission",
            "Commitments of Traders, Disaggregated Futures-Only",
            "https://publicreporting.cftc.gov/",
            "U.S. Government work; public domain in the United States.",
            "https://www.cftc.gov/MarketReports/CommitmentsofTraders/index.htm",
        ),
        Source(
            "imf",
            "International Monetary Fund, Statistics Department",
            "International Liquidity (IL); Fund Accounts (FA)",
            "https://data.imf.org/",
            "Free to reuse with attribution under the IMF's copyright and usage terms.",
            "https://www.imf.org/external/terms.htm",
        ),
        Source(
            "bis",
            "Bank for International Settlements",
            "Consolidated banking statistics (WS_CBS_PUB)",
            "https://data.bis.org/",
            "Free to reuse with attribution under the BIS terms of use.",
            "https://www.bis.org/terms_conditions.htm",
        ),
        Source(
            "ecb",
            "European Central Bank",
            "TARGET balances (TGB)",
            "https://data.ecb.europa.eu/",
            "Free to reuse with attribution under the ECB's copyright terms.",
            "https://www.ecb.europa.eu/services/disclaimer/html/index.en.html",
        ),
        Source(
            "comtrade",
            "United Nations Statistics Division, UN Comtrade",
            "International merchandise trade by partner, HS 7108 (gold)",
            "https://comtradeplus.un.org/",
            "Free public preview; attribution required. Check the terms before commercial use.",
            "https://uncomtrade.org/docs/terms-of-use/",
        ),
        Source(
            "worldbank",
            "World Bank, Financial Data (FinancesOne)",
            "IBRD/IDA statements of loans and credits; IBRD/IDA net flows",
            "https://financesone.worldbank.org/",
            "Creative Commons Attribution 4.0 (CC BY 4.0).",
            "https://www.worldbank.org/en/about/legal/terms-of-use-for-datasets",
        ),
        Source(
            "spdr",
            "World Gold Trust Services / State Street Global Advisors (SPDR Gold Trust issuer)",
            "SPDR Gold Shares (GLD) historical archive",
            "https://www.spdrgoldshares.com/usa/gld/",
            "The issuer's file states that reproduction or redistribution is prohibited "
            "without prior written consent. Kept out of public builds.",
            "https://www.spdrgoldshares.com/usa/gld/",
            redistribution=False,
        ),
    ]
}


@dataclass
class Dataset:
    """One published dataset as fetched, with the provenance needed to re-check it.

    `data` holds only values read from the publisher's response (plus unit
    conversions with exact constants, which are named in `notes`).
    """

    id: str
    title: str
    source: str
    unit: str
    frequency: str
    max_age_days: int
    series_codes: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    as_of: str | None = None
    fetches: list[FetchRecord] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    status: str = "ok"  # ok | stale | error | withheld
    error: str | None = None

    def staleness_check(self, today: date) -> None:
        if self.status != "ok" or not self.as_of:
            return
        age = (today - parse_period_end(self.as_of)).days
        if age > self.max_age_days:
            self.status = "stale"
            self.notes.append(
                f"Latest observation ({self.as_of}) is {age} days old, beyond the "
                f"{self.max_age_days}-day window expected for this release. Treat as out of date."
            )

    def to_dict(self) -> dict:
        src = SOURCES[self.source]
        return {
            "id": self.id,
            "title": self.title,
            "source": self.source,
            "publisher": src.publisher,
            "unit": self.unit,
            "frequency": self.frequency,
            "series_codes": self.series_codes,
            "as_of": self.as_of,
            "status": self.status,
            "error": self.error,
            "notes": self.notes,
            "fetches": [f.to_dict() for f in self.fetches],
            "data": self.data,
        }


def parse_period_end(period: str) -> date:
    """Last calendar day covered by a period label: 2026-11-25, 2026-09, 2026-Q2, 2026."""
    import calendar

    p = period.strip()
    if p.startswith("FY"):  # World Bank fiscal year, ending 30 June
        return date(int(p[2:]), 6, 30)
    if len(p) == 10:
        return date.fromisoformat(p)
    if "-Q" in p:
        y, q = p.split("-Q")
        m = int(q) * 3
        return date(int(y), m, calendar.monthrange(int(y), m)[1])
    if len(p) == 7:
        y, m = int(p[:4]), int(p[5:7])
        return date(y, m, calendar.monthrange(y, m)[1])
    if len(p) == 4:
        return date(int(p), 12, 31)
    raise ValueError(f"unrecognised period label: {period!r}")
