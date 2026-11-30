"""Federal Reserve H.15 (Treasury yields) and H.10 (dollar indexes), daily, via the Data Download Program."""

from __future__ import annotations

from ..model import Dataset
from .fed_h41 import _get, _params, discover_packages, parse_ddp_csv

YIELDS = {"RIFLGFCM03_N.B": "3m", "RIFLGFCY02_N.B": "2y", "RIFLGFCY10_N.B": "10y", "RIFLGFCY30_N.B": "30y"}
DOLLAR = {"JRXWTFB_N.B": "broad", "JRXWTFN_N.B": "advanced", "JRXWTFO_N.B": "emerging"}


def _package(rel: str, label: str, ds: Dataset, obs: int, wanted: dict[str, str]) -> dict:
    packages = {lab: pkg for pkg, lab in discover_packages(rel, ds)}
    if label not in packages:
        raise ValueError(f"{rel}: download package {label!r} not found (available: {', '.join(packages)})")
    parsed = parse_ddp_csv(_get(_params(rel, packages[label], obs), ds))
    missing = [c for c in wanted if c not in parsed]
    if missing:
        raise ValueError(f"{rel}: series not found in {label!r}: {', '.join(missing)}")
    return {key: {"code": c, "label": parsed[c]["label"], "unit": parsed[c]["unit"], "points": parsed[c]["points"]} for c, key in wanted.items()}


def _finish(ds: Dataset) -> Dataset:
    lasts = [s["points"][-1][0] for s in ds.data["series"].values() if s["points"]]
    ds.as_of = max(lasts) if lasts else None
    return ds


def treasury_yields(obs: int = 800) -> Dataset:
    ds = Dataset(
        id="yields", title="U.S. Treasury yields, constant maturity (H.15)", source="fed_h15",
        unit="Percent per year", frequency="Daily (business days)", max_age_days=7, series_codes=list(YIELDS),
    )
    ds.data = {"series": _package("H15", "Treasury Constant Maturities", ds, obs, YIELDS)}
    return _finish(ds)


def dollar_index(obs: int = 800) -> Dataset:
    ds = Dataset(
        id="dollar", title="Nominal dollar indexes (H.10), January 1997 = 100", source="fed_h10",
        unit="Index, Jan 1997 = 100", frequency="Daily (published weekly)", max_age_days=14, series_codes=list(DOLLAR),
    )
    ds.data = {"series": _package("H10", "H.10 Statistical Release - Daily Indexes", ds, obs, DOLLAR)}
    ds.notes.append("A higher index means a stronger dollar against the currencies in the basket (Fed trade weights).")
    return _finish(ds)
