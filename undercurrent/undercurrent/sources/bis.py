"""BIS consolidated banking statistics: which countries' banks are exposed to which borrowers."""

from __future__ import annotations

import csv
import io
import json
import math

from ..http import fetch
from ..model import Dataset

BASE = "https://stats.bis.org/api/v2"

# Borrower countries to profile (BIS two-letter codes).
COUNTERPARTIES = [
    "CN", "IN", "TR", "BR", "MX", "AR", "ZA", "ID", "SA", "AE", "KR", "EG", "PK", "UA", "RU",
    "US", "GB", "JP", "DE", "FR", "IT", "CH", "HK", "SG",
    "CL", "CO", "PE", "PH", "TH", "VN", "MY", "NG", "KZ", "PL", "HU", "RO", "CZ", "GR", "PT", "ES",
    "IE", "NL", "QA", "KW", "IL", "AU", "CA", "KE", "MA", "BD", "LK", "GH", "EC", "TW",
]

# Q.S.{reporter}.4R.U.C.A.A.TO1.A.{counterparty}: amounts outstanding; domestic banks excluding
# domestic positions; guarantor (ultimate risk) basis; total claims; all instruments; all
# maturities; all currencies; all counterparty sectors. Labels are re-read from the BIS codelists.
KEY = "Q.S.{rep}.4R.U.C.A.A.TO1.A.{cp}"


def _labels(ds: Dataset) -> dict[str, dict[str, str]]:
    body, rec = fetch(f"{BASE}/structure/datastructure/BIS/BIS_CBS/~", params={"references": "codelist", "format": "sdmx-json"})
    ds.fetches.append(rec)
    out = {}
    for cl in json.loads(body)["data"]["codelists"]:
        out[cl["id"]] = {c["id"]: c.get("name", c["id"]) for c in cl["codes"]}
    return out


def foreign_claims(start_period: str) -> Dataset:
    ds = Dataset(
        id="bis_claims",
        title="Bank claims on each country, by nationality of the lending banks (BIS CBS)",
        source="bis",
        unit="USD millions",
        frequency="Quarterly",
        max_age_days=270,
        series_codes=[KEY.format(rep="*", cp="{country}")],
    )
    cl = _labels(ds)
    area = cl["CL_BIS_IF_REF_AREA"]
    body, rec = fetch(
        f"{BASE}/data/dataflow/BIS/WS_CBS_PUB/1.0/{KEY.format(rep='*', cp='+'.join(COUNTERPARTIES))}",
        params={"startPeriod": start_period, "format": "csv"},
    )
    ds.fetches.append(rec)
    obs: dict[str, dict[str, dict[str, float | None]]] = {}
    for r in csv.DictReader(io.StringIO(body.decode("utf-8-sig"))):
        v = r["OBS_VALUE"]
        val = None if v in ("", "NaN") or (v and math.isnan(float(v))) else float(v)
        obs.setdefault(r["L_CP_COUNTRY"], {}).setdefault(r["L_REP_CTY"], {})[r["TIME_PERIOD"]] = val
    countries = {}
    for cp, by_rep in obs.items():
        quarters = sorted({q for reps in by_rep.values() for q, v in reps.items() if v is not None})
        if not quarters:
            continue
        latest = quarters[-1]
        y, q = latest.split("-Q")
        year_ago = f"{int(y) - 1}-Q{q}"
        lenders = []
        total = None
        for rep, series in by_rep.items():
            cur = series.get(latest)
            prev = series.get(year_ago)
            row = {"code": rep, "name": area.get(rep, rep), "value": cur, "chg_yoy": cur - prev if cur is not None and prev is not None else None}
            if rep == "5A":
                total = row
            elif cur is not None:
                lenders.append(row)
        withheld = sorted(area.get(rep, rep) for rep, s in by_rep.items() if rep != "5A" and latest in s and s[latest] is None)
        lenders.sort(key=lambda r: -r["value"])
        countries[cp] = {
            "name": area.get(cp, cp),
            "quarter": latest,
            "total": total,
            "lenders": lenders,
            "not_published": withheld,
            "total_history": sorted([[q_, v] for q_, v in by_rep.get("5A", {}).items() if v is not None]),
        }
    ds.data = {
        "countries": countries,
        "dimension_labels": {
            "CBS_BANK_TYPE": cl["CL_BIS_IF_REF_AREA"].get("4R"),
            "CBS_BASIS": cl["CL_CBS_BASIS"].get("U"),
            "L_POSITION": cl["CL_L_POSITION"].get("C"),
            "L_INSTR": cl["CL_L_INSTR"].get("A"),
            "L_CP_SECTOR": cl["CL_L_SECTOR"].get("A"),
        },
    }
    ds.as_of = max((c["quarter"] for c in countries.values()), default=None)
    ds.notes += [
        "'All reporting countries' (BIS code 5A) is the BIS's own total, not a sum computed here.",
        "Some national authorities do not publish their banks' claims on every country; those cells "
        "are returned empty by the BIS and are listed as not published.",
    ]
    return ds
