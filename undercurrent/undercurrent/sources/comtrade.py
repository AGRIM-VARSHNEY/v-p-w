"""UN Comtrade: where physical gold (HS 7108) is shipped, by partner country, month by month."""

from __future__ import annotations

import json
from datetime import date

from ..http import FetchError, fetch
from ..model import Dataset

PREVIEW = "https://comtradeapi.un.org/public/v1/preview/C/M/HS"
PARTNERS = "https://comtradeapi.un.org/files/v1/app/reference/partnerAreas.json"

FLOWS = {
    # (reporter M49 code, flow code): description
    (757, "X"): ("swiss_exports", "Switzerland: gold exports by destination"),
    (699, "M"): ("india_imports", "India: gold imports by origin"),
}


def _months_back(start: date, n: int) -> list[str]:
    t = start.year * 12 + start.month - 1
    return [f"{(t - i) // 12:04d}{(t - i) % 12 + 1:02d}" for i in range(n)]


def _query(reporter: int, flow: str, period: str, ds: Dataset) -> list[dict]:
    for _ in range(3):
        body, rec = fetch(PREVIEW, params={"reporterCode": reporter, "period": period, "cmdCode": "7108", "flowCode": flow})
        doc = json.loads(body)
        if doc.get("statusCode") == 429:  # rate limited inside a 200 response; the fetcher's throttle waits
            continue
        ds.fetches.append(rec)
        if doc.get("error"):
            raise FetchError(f"Comtrade error for {reporter}/{flow}/{period}: {doc['error']}")
        return doc.get("data") or []
    raise FetchError(f"Comtrade kept rate-limiting {reporter}/{flow}/{period}")


def gold_trade(today: date, months: int = 12, probe: int = 6) -> Dataset:
    ds = Dataset(
        id="gold_trade",
        title="Physical gold trade by partner (UN Comtrade, HS 7108)",
        source="comtrade",
        unit="USD (customs value); kilograms (net weight)",
        frequency="Monthly",
        max_age_days=200,
        series_codes=[f"reporter {r} · flow {f} · HS 7108" for r, f in FLOWS],
    )
    body, rec = fetch(PARTNERS)
    ds.fetches.append(rec)
    names = {p["PartnerCode"]: p["PartnerDesc"] for p in json.loads(body)["results"]}
    out = {}
    for (reporter, flow), (key, label) in FLOWS.items():
        candidates = _months_back(today, probe + months)
        found: dict[str, list[dict]] = {}
        for i, period in enumerate(candidates):
            if not found and i >= probe:
                break  # nothing published in the probe window
            rows = _query(reporter, flow, period, ds)
            if rows:
                found[period] = rows
            if len(found) == months:
                break
        monthly = []
        for period in sorted(found):
            rows = [r for r in found[period] if r.get("customsCode") == "C00" and r.get("motCode") == 0 and r.get("partner2Code") == 0]
            world = next((r for r in rows if r["partnerCode"] == 0), None)
            partners = sorted(
                (
                    {
                        "code": r["partnerCode"],
                        "name": names.get(r["partnerCode"], str(r["partnerCode"])),
                        "usd": r["primaryValue"],
                        "kg": r["netWgt"],
                        "kg_estimated": bool(r.get("isNetWgtEstimated")),
                    }
                    for r in rows
                    if r["partnerCode"] != 0
                ),
                key=lambda p: -(p["usd"] or 0),
            )
            monthly.append({
                "period": f"{period[:4]}-{period[4:]}",
                "world_usd": world["primaryValue"] if world else None,
                "world_kg": world["netWgt"] if world else None,
                "world_kg_estimated": bool(world.get("isNetWgtEstimated")) if world else None,
                "partners": partners,
            })
        out[key] = {"label": label, "reporter": reporter, "flow": flow, "months": monthly}
    ds.data = {"flows": out}
    periods = [m["period"] for f in out.values() for m in f["months"]]
    ds.as_of = max(periods) if periods else None
    ds.notes += [
        "HS 7108 covers non-monetary gold (powder, unwrought including doré, semi-manufactured) and monetary gold.",
        "Weights flagged as estimated are UN Comtrade's own estimates (isNetWgtEstimated = true) and are "
        "marked 'est.'. Rankings use customs value, which is not flagged as estimated.",
        "Partner country is as recorded by the reporting country's customs; whether it means origin, "
        "consignment or destination follows that reporter's own practice.",
    ]
    return ds
