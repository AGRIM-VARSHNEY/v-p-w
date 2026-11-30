"""Treasury International Capital: major foreign holders of U.S. Treasury securities."""

from __future__ import annotations

from ..http import fetch
from ..model import Dataset

URL = "https://ticdata.treasury.gov/resource-center/data-chart-center/tic/Documents/slt_table5.txt"
AGGREGATE_PREFIXES = ("All Other", "Grand Total", "Of Which")


def parse_table5(text: str) -> tuple[list[str], list[dict], list[str]]:
    lines = [ln.rstrip("\r") for ln in text.splitlines()]
    start = next(i for i, ln in enumerate(lines) if ln.split("\t")[0].strip() == "Country")
    months = [c.strip() for c in lines[start].split("\t")[1:] if c.strip()]
    rows, notes = [], []
    i = start + 1
    while i < len(lines) and lines[i].split("\t")[0].strip():
        cells = [c.strip() for c in lines[i].split("\t")]
        values = [float(c) if c not in ("", "n.a.") else None for c in cells[1 : 1 + len(months)]]
        rows.append({"name": cells[0], "aggregate": cells[0].startswith(AGGREGATE_PREFIXES), "values": values})
        i += 1
    tail = " ".join(" ".join(c.strip() for c in ln.split("\t") if c.strip()) for ln in lines[i:])
    if "Notes:" in tail:
        notes.append(tail.split("Notes:", 1)[1].strip())
    return months, rows, notes


def major_foreign_holders() -> Dataset:
    ds = Dataset(
        id="tic_holders",
        title="Major foreign holders of U.S. Treasury securities (TIC Table 5)",
        source="ticdata",
        unit="USD billions",
        frequency="Monthly (published ~6 weeks after month end)",
        max_age_days=110,
        series_codes=["slt_table5.txt"],
    )
    body, rec = fetch(URL)
    ds.fetches.append(rec)
    months, rows, notes = parse_table5(body.decode("utf-8", "replace"))
    # The file lists months newest first; store oldest first.
    months = months[::-1]
    for r in rows:
        r["values"] = r["values"][: len(months)][::-1]
    ds.data = {"months": months, "rows": rows}
    ds.as_of = months[-1] if months else None
    if notes:
        ds.notes.append("Treasury's own caveat: " + notes[0][:600])
    return ds
