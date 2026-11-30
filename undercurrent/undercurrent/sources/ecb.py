"""ECB TARGET balances: euro-area national central banks' claims on and liabilities to the Eurosystem."""

from __future__ import annotations

import csv
import io

from ..http import fetch
from ..model import Dataset

URL = "https://data-api.ecb.europa.eu/service/data/TGB/M.{areas}.N.A094T.U2.EUR.E"
AREAS = ["DE", "NL", "LU", "FI", "IE", "AT", "BE", "FR", "IT", "ES", "PT", "GR"]


def target_balances(start: str) -> Dataset:
    ds = Dataset(
        id="target2",
        title="TARGET balances of euro-area national central banks (end of month)",
        source="ecb",
        unit="EUR millions",
        frequency="Monthly",
        max_age_days=120,
        series_codes=[f"TGB.M.{a}.N.A094T.U2.EUR.E" for a in AREAS],
    )
    body, rec = fetch(URL.format(areas="+".join(AREAS)), params={"startPeriod": start, "format": "csvdata"}, headers={"Accept": "text/csv"})
    ds.fetches.append(rec)
    series: dict[str, dict] = {}
    for r in csv.DictReader(io.StringIO(body.decode("utf-8-sig"))):
        if r["OBS_VALUE"] == "":
            continue
        s = series.setdefault(r["REF_AREA"], {"title": r.get("TITLE", ""), "points": [], "status": {}})
        s["points"].append([r["TIME_PERIOD"], float(r["OBS_VALUE"])])
        if r.get("OBS_STATUS") and r["OBS_STATUS"] != "A":
            s["status"][r["TIME_PERIOD"]] = r["OBS_STATUS"]
    for s in series.values():
        s["points"].sort()
    ds.data = {"series": series}
    ds.as_of = max((s["points"][-1][0] for s in series.values() if s["points"]), default=None)
    ds.notes += [
        "Positive = the national central bank has a claim on the Eurosystem (money has flowed in); "
        "negative = a liability (money has flowed out).",
        "Observation status codes are the ECB's: A = normal, E = estimated, P = provisional. "
        "Non-normal statuses are kept with each point.",
    ]
    return ds
