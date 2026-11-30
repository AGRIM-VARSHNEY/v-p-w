"""SPDR Gold Trust (GLD): tonnes of gold held, from the issuer's historical archive.

The issuer's file prohibits redistribution without written consent, so this
dataset is kept out of public builds (see Source.redistribution).
"""

from __future__ import annotations

import io
from datetime import datetime

from ..http import fetch
from ..model import Dataset

URL = "https://api.spdrgoldshares.com/api/v1/historical-archive"


def gld_holdings(since: str) -> Dataset:
    ds = Dataset(
        id="gld",
        title="SPDR Gold Trust (GLD): gold held in the trust",
        source="spdr",
        unit="Tonnes",
        frequency="Daily (NYSE trading days)",
        max_age_days=7,
        series_codes=["US GLD Historical Archive · 'Tonnes of Gold'"],
    )
    try:
        import openpyxl
    except ImportError as exc:  # optional dependency
        raise RuntimeError("openpyxl is required to read the GLD archive (pip install openpyxl)") from exc
    body, rec = fetch(URL, params={"product": "gld", "exchange": "NYSE", "lang": "en"})
    ds.fetches.append(rec)
    wb = openpyxl.load_workbook(io.BytesIO(body), read_only=True, data_only=True)
    ws = wb["US GLD Historical Archive"]
    rows = ws.iter_rows(values_only=True)
    header = [str(h).strip() if h else "" for h in next(rows)]
    i_date, i_t = header.index("Date"), header.index("Tonnes of Gold")
    pts = []
    for r in rows:
        d, t = r[i_date], r[i_t]
        if not d or not isinstance(t, (int, float)):
            continue  # holiday rows carry text such as 'US Holiday'
        iso = (d if isinstance(d, datetime) else datetime.strptime(str(d).strip(), "%d-%b-%Y")).date().isoformat()
        if iso >= since:
            pts.append([iso, float(t)])
    pts.sort()
    ds.data = {"points": pts}
    ds.as_of = pts[-1][0] if pts else None
    return ds
