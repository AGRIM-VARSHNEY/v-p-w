"""Federal Reserve H.4.1: the Fed's weekly balance sheet, via its Data Download Program.

Packages are discovered from the release's own download page each run, and
series are located by the Fed's series identifiers rather than by column position.
"""

from __future__ import annotations

import csv
import html
import io
import re

from ..http import fetch
from ..model import Dataset

CHOOSE = "https://www.federalreserve.gov/datadownload/Choose.aspx"
OUTPUT = "https://www.federalreserve.gov/datadownload/Output.aspx"

# Fed series identifier -> short key used downstream. Labels are taken from the Fed's CSV.
SERIES = {
    "RESPPA_N.WW": "total_assets",
    "RESH4R_N.WW": "reserves",
    "RESPPLLDT_N.WW": "tga",
    "RESPPLLRD_N.WW": "rrp_others",
    "RESPPLLRF_N.WW": "rrp_foreign_official",
    "RESPPALGUO_N.WW": "treasuries_held",
    "RESPPALGUOB_N.WW": "tbills_held",
    "RESPPALGASMO_N.WW": "mbs_held",
    "RESH4SCS_N.WW": "cb_swaps",
    "RESPPALD_N.WW": "loans",
    "RESPPALDP_N.WW": "primary_credit",
    "RESH4FG_N.WW": "foreign_custody_treasuries",
}

_PKG = re.compile(r'series=([0-9a-f]{32})[^"]*type=package"[^>]*>(.*?)\[csv', re.S)


def _get(params: dict, ds: Dataset, attempts: int = 4) -> bytes:
    """The DDP occasionally answers 200 with an empty body; treat that as transient."""
    import time

    for i in range(attempts):
        body, rec = fetch(OUTPUT, params=params)
        ds.fetches.append(rec)
        if body.strip():
            return body
        time.sleep(3 * (i + 1))
    raise ValueError(f"Federal Reserve DDP returned an empty file {attempts} times for package {params['series']}")


def discover_packages(rel: str, ds: Dataset) -> list[tuple[str, str]]:
    body, rec = fetch(CHOOSE, params={"rel": rel})
    ds.fetches.append(rec)
    text = body.decode("utf-8", "replace")
    out = []
    for m in _PKG.finditer(text):
        label = html.unescape(" ".join(re.sub(r"<[^>]+>", " ", m.group(2)).split()))
        out.append((m.group(1), label))
    return out


def parse_ddp_csv(raw: bytes) -> dict[str, dict]:
    """Parse a DDP 'seriescolumn' CSV into {series_id: {label, unit, multiplier, points}}."""
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    if len(rows) < 7 or rows[0][0] != "Series Description":
        raise ValueError("unexpected DDP CSV layout")
    labels, units, mults, ids = rows[0], rows[1], rows[2], rows[5]
    out: dict[str, dict] = {}
    for j in range(1, len(ids)):
        pts = []
        for r in rows[6:]:
            if j < len(r) and r[j] not in ("", "NA", "ND"):
                pts.append([r[0], float(r[j])])
        out[ids[j]] = {"label": labels[j], "unit": units[j], "multiplier": mults[j], "points": pts}
    return out


def balance_sheet(weeks: int = 160) -> Dataset:
    ds = Dataset(
        id="fed_balance_sheet",
        title="Federal Reserve balance sheet (H.4.1), Wednesday levels",
        source="fed_h41",
        unit="USD millions",
        frequency="Weekly (Wednesday level, published Thursday)",
        max_age_days=14,
        series_codes=list(SERIES),
    )
    found: dict[str, dict] = {}
    for pkg, label in discover_packages("H41", ds):
        # A one-observation request is enough to see which series a package holds.
        head = _get(_params("H41", pkg, 1), ds)
        wanted = [s for s in parse_ddp_csv(head) if s in SERIES and s not in found]
        if not wanted:
            continue
        full = _get(_params("H41", pkg, weeks), ds)
        parsed = parse_ddp_csv(full)
        for s in wanted:
            found[s] = {**parsed[s], "package": label}
        if len(found) == len(SERIES):
            break
    missing = sorted(set(SERIES) - set(found))
    if missing:
        ds.notes.append(f"Not found in any H.4.1 package this run: {', '.join(missing)}")
    for s, v in found.items():
        if v["multiplier"] != "1000000":
            raise ValueError(f"{s}: unexpected multiplier {v['multiplier']}")
    ds.data = {"series": {SERIES[s]: {"code": s, "label": v["label"], "package": v["package"], "points": v["points"]} for s, v in found.items()}}
    lasts = [v["points"][-1][0] for v in found.values() if v["points"]]
    ds.as_of = max(lasts) if lasts else None
    ds.notes.append(
        "Reverse repos are split as the Fed publishes them: 'Foreign official and international accounts' "
        "(the foreign repo pool) and 'Others' (the overnight RRP facility used by money funds, GSEs and dealers)."
    )
    return ds


def _params(rel: str, pkg: str, lastobs: int) -> dict:
    return {
        "rel": rel, "series": pkg, "lastobs": lastobs, "from": "", "to": "",
        "filetype": "csv", "label": "include", "layout": "seriescolumn", "type": "package",
    }
