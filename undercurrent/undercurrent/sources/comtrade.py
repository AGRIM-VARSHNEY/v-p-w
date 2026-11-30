"""UN Comtrade: physical gold (HS 7108) and crude oil (HS 2709) shipped between countries, by month."""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

from ..http import FetchError, FetchRecord, build_url, fetch, utc_now
from ..model import Dataset

PREVIEW = "https://comtradeapi.un.org/public/v1/preview/C/{freq}/HS"
PARTNERS = "https://comtradeapi.un.org/files/v1/app/reference/partnerAreas.json"
ISO_TABLE = Path(__file__).resolve().parent.parent.parent / "site" / "vendor" / "iso3166.json"

GOLD_FLOWS = {
    # (reporter M49 code, flow code): (key, label)
    (757, "X"): ("swiss_exports", "Switzerland: gold exports by destination"),
    (757, "M"): ("swiss_imports", "Switzerland: gold imports by origin"),
    (699, "M"): ("india_imports", "India: gold imports by origin"),
}

# Optional on-disk cache. Comtrade allows one month per request and rate-limits hard, so months
# that are at least CACHE_MIN_AGE_MONTHS old are re-used for up to CACHE_TTL_DAYS before being
# fetched again (which also picks up any revision). The provenance record keeps the original
# retrieval time and SHA-256 and adds `cached_at`. Empty answers are never cached.
CACHE_DIR: Path | None = None
CACHE_MIN_AGE_MONTHS = 4
CACHE_TTL_DAYS = 35


def _months_old(period: str, today: date) -> int:
    y, m = int(period[:4]), int(period[4:6]) if len(period) == 6 else 12
    return (today.year * 12 + today.month) - (y * 12 + m)


def _cache_get(url: str) -> tuple[list, FetchRecord] | None:
    if not CACHE_DIR:
        return None
    f = CACHE_DIR / "comtrade" / f"{hashlib.sha256(url.encode()).hexdigest()[:32]}.json.gz"
    if not f.exists():
        return None
    entry = json.loads(gzip.decompress(f.read_bytes()))
    first = datetime.fromisoformat(entry["record"]["retrieved_at"].replace("Z", "+00:00"))
    if (datetime.now(timezone.utc) - first).days > CACHE_TTL_DAYS:
        return None
    return entry["data"], replace(FetchRecord(**entry["record"]), cached_at=utc_now())


def _cache_put(url: str, data: list, rec: FetchRecord) -> None:
    if not CACHE_DIR or not data:
        return
    d = CACHE_DIR / "comtrade"
    d.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"record": {**rec.to_dict(), "cached_at": None}, "data": data}, separators=(",", ":")).encode()
    (d / f"{hashlib.sha256(url.encode()).hexdigest()[:32]}.json.gz").write_bytes(gzip.compress(payload, mtime=0))
OIL_IMPORTERS = {156: "China", 699: "India", 842: "USA", 392: "Japan", 410: "Rep. of Korea"}


def _months_back(start: date, n: int) -> list[str]:
    t = start.year * 12 + start.month - 1
    return [f"{(t - i) // 12:04d}{(t - i) % 12 + 1:02d}" for i in range(n)]


def _year_earlier(period: str) -> str:
    return f"{int(period[:4]) - 1:04d}{period[4:]}"


def _query(reporter: int, flow: str, cmd: str, period: str, ds: Dataset, freq: str = "M", today: date | None = None) -> list[dict]:
    params = {"reporterCode": reporter, "period": period, "cmdCode": cmd, "flowCode": flow}
    url = build_url(PREVIEW.format(freq=freq), params)
    cacheable = today is not None and _months_old(period, today) >= CACHE_MIN_AGE_MONTHS
    if cacheable and (hit := _cache_get(url)):
        ds.fetches.append(hit[1])
        return hit[0]
    for _ in range(4):
        body, rec = fetch(PREVIEW.format(freq=freq), params=params)
        doc = json.loads(body)
        if doc.get("statusCode") == 429:  # rate limited inside a 200 response; the fetcher's throttle waits
            continue
        ds.fetches.append(rec)
        if doc.get("error"):
            raise FetchError(f"Comtrade error for {reporter}/{flow}/{cmd}/{period}: {doc['error']}")
        data = doc.get("data") or []
        if cacheable:
            _cache_put(url, data, rec)
        return data
    raise FetchError(f"Comtrade kept rate-limiting {reporter}/{flow}/{cmd}/{period}")


def _partner_table(ds: Dataset) -> dict[int, dict]:
    """Comtrade's partner list. ISO alpha-3 is kept only when it is a real ISO 3166 code
    (Comtrade also uses codes such as S19 'Other Asia, nes' and W00 'World')."""
    body, rec = fetch(PARTNERS)
    ds.fetches.append(rec)
    iso = set(json.loads(ISO_TABLE.read_text()))
    out = {}
    for p in json.loads(body)["results"]:
        a3 = p.get("PartnerCodeIsoAlpha3")
        out[p["PartnerCode"]] = {"name": p["PartnerDesc"], "iso3": a3 if a3 in iso and not p.get("isGroup") else None}
    return out


def _month(period: str, rows: list[dict], partners: dict) -> dict:
    rows = [r for r in rows if r.get("customsCode") == "C00" and r.get("motCode") == 0 and r.get("partner2Code") == 0]
    world = next((r for r in rows if r["partnerCode"] == 0), None)
    parts = sorted(
        (
            {
                "code": r["partnerCode"],
                "iso3": partners.get(r["partnerCode"], {}).get("iso3"),
                "name": partners.get(r["partnerCode"], {}).get("name", str(r["partnerCode"])),
                "usd": r["primaryValue"],
                "kg": r["netWgt"],
                "kg_estimated": bool(r.get("isNetWgtEstimated")),
            }
            for r in rows
            if r["partnerCode"] != 0
        ),
        key=lambda p: -(p["usd"] or 0),
    )
    return {
        "period": f"{period[:4]}-{period[4:]}" if len(period) == 6 else period,
        "world_usd": world["primaryValue"] if world else None,
        "world_kg": world["netWgt"] if world else None,
        "world_kg_estimated": bool(world.get("isNetWgtEstimated")) if world else None,
        "partners": parts,
    }


def _latest(reporter: int, flow: str, cmd: str, today: date, want: int, probe: int, ds: Dataset) -> dict[str, list]:
    """Walk back month by month from `today`; stop after `want` published months, or give up
    if nothing is published within the first `probe` months."""
    found: dict[str, list] = {}
    for i, period in enumerate(_months_back(today, probe + want)):
        if not found and i >= probe:
            break
        rows = _query(reporter, flow, cmd, period, ds, today=today)
        if rows:
            found[period] = rows
        if len(found) == want:
            break
    return found


def gold_trade(today: date, months: int = 12, probe: int = 6) -> Dataset:
    ds = Dataset(
        id="gold_trade",
        title="Physical gold trade by partner (UN Comtrade, HS 7108)",
        source="comtrade",
        unit="USD (customs value); kilograms (net weight)",
        frequency="Monthly",
        max_age_days=200,
        series_codes=[f"reporter {r} · flow {f} · HS 7108" for r, f in GOLD_FLOWS],
    )
    partners = _partner_table(ds)
    out = {}
    for (reporter, flow), (key, label) in GOLD_FLOWS.items():
        found = _latest(reporter, flow, "7108", today, months, probe, ds)
        out[key] = {
            "label": label, "reporter": reporter, "reporter_iso3": partners.get(reporter, {}).get("iso3"), "flow": flow,
            "months": [_month(p, found[p], partners) for p in sorted(found)],
        }
    ds.data = {"flows": out}
    periods = [m["period"] for f in out.values() for m in f["months"]]
    ds.as_of = max(periods) if periods else None
    ds.notes += [
        "HS 7108 covers non-monetary gold (powder, unwrought including doré, semi-manufactured) and monetary gold.",
        "Weights flagged as estimated are UN Comtrade's own estimates (isNetWgtEstimated = true) and are "
        "marked 'est.'. Rankings use customs value, which is not flagged as estimated.",
        "Partner country is as recorded by the reporting country's customs; whether it means origin, "
        "consignment or destination follows that reporter's own practice.",
        "Customs records shipments, not purchases: gold moved into a vault abroad is recorded as an export "
        "to that country whether or not its owner changed.",
    ]
    return ds


def oil_imports(today: date, probe: int = 8) -> Dataset:
    """Crude oil imports of the largest importers, by partner: latest published month and the same month a year earlier."""
    ds = Dataset(
        id="oil_trade",
        title="Crude oil imports by origin (UN Comtrade, HS 2709)",
        source="comtrade",
        unit="USD (customs value); kilograms (net weight)",
        frequency="Monthly",
        max_age_days=200,
        series_codes=[f"reporter {r} · flow M · HS 2709" for r in OIL_IMPORTERS],
    )
    partners = _partner_table(ds)
    out = {}
    for reporter, label in OIL_IMPORTERS.items():
        base = {"label": label, "reporter": reporter, "reporter_iso3": partners.get(reporter, {}).get("iso3")}
        found = _latest(reporter, "M", "2709", today, 1, probe, ds)
        if found:
            period = next(iter(found))
            prior = _query(reporter, "M", "2709", _year_earlier(period), ds, today=today)
            out[str(reporter)] = {**base, "frequency": "monthly", "latest": _month(period, found[period], partners),
                                  "year_earlier": _month(_year_earlier(period), prior, partners) if prior else None}
            continue
        # No recent monthly release (China reports crude imports to Comtrade annually only): use the latest year.
        for year in (today.year - 1, today.year - 2):
            rows = _query(reporter, "M", "2709", str(year), ds, freq="A", today=today)
            if rows:
                prior = _query(reporter, "M", "2709", str(year - 1), ds, freq="A", today=today)
                out[str(reporter)] = {**base, "frequency": "annual", "latest": _month(str(year), rows, partners),
                                      "year_earlier": _month(str(year - 1), prior, partners) if prior else None,
                                      "note": f"No monthly release in the last {probe} months; showing calendar-year totals."}
                break
        else:
            out[str(reporter)] = {**base, "frequency": None, "latest": None, "year_earlier": None,
                                  "note": f"Nothing published in the last {probe} months or the last two years."}
    ds.data = {"importers": out}
    periods = [v["latest"]["period"] for v in out.values() if v["latest"] and v["frequency"] == "monthly"]
    ds.as_of = max(periods) if periods else None
    ds.notes += [
        "HS 2709: petroleum oils and oils obtained from bituminous minerals, crude.",
        "Each importer publishes on its own schedule, so the latest month differs by importer. Importers with no "
        "monthly release in the last 8 months are shown with calendar-year totals and labelled as annual.",
        "Lines on the map join the two countries named in the customs record. They are not shipping routes.",
        "Origin is as declared to the importer's customs. Cargoes transferred between ships at sea can be declared "
        "with an origin other than where the oil was produced.",
        "Weights flagged as estimated are UN Comtrade's own estimates and are marked 'est.'.",
    ]
    return ds
