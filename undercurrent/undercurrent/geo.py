"""Place every dataset on the map: join each record to an ISO 3166 alpha-3 code.

Joins use the codes publishers ship (IMF and Comtrade alpha-3, BIS/ECB/World Bank alpha-2).
The only joins by name are the TIC table's country names, written out in TIC_NAMES below.
Anything that cannot be joined is listed under `unplaced`, never guessed.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from .model import Dataset

VENDOR = Path(__file__).resolve().parent.parent / "site" / "vendor"

# Treasury TIC Table 5 publishes names, not codes.
TIC_NAMES = {
    "Japan": "JPN", "United Kingdom": "GBR", "China, Mainland": "CHN", "Belgium": "BEL", "Cayman Islands": "CYM",
    "Canada": "CAN", "Luxembourg": "LUX", "Ireland": "IRL", "France": "FRA", "Taiwan": "TWN", "Switzerland": "CHE",
    "Singapore": "SGP", "Hong Kong": "HKG", "India": "IND", "Norway": "NOR", "Brazil": "BRA", "Korea, South": "KOR",
    "Saudi Arabia": "SAU", "Bermuda": "BMU", "United Arab Emirates": "ARE", "Germany": "DEU", "Netherlands": "NLD",
    "Mexico": "MEX", "Israel": "ISR", "Thailand": "THA", "Australia": "AUS", "Kuwait": "KWT", "Philippines": "PHL",
    "Sweden": "SWE", "Poland": "POL", "Iraq": "IRQ", "Spain": "ESP", "Bahamas": "BHS", "Italy": "ITA",
}
# Non-ISO codes that two publishers use for the same economy.
CODE_EQUIVALENTS = {"KOS": "XKX"}  # IMF 'Kosovo, Republic of' = World Bank 'Kosovo'


def _ok(ds: Dataset | None) -> bool:
    return bool(ds) and ds.status in ("ok", "stale") and bool(ds.data)


def build(datasets: dict[str, Dataset]) -> dict:
    iso = json.loads((VENDOR / "iso3166.json").read_text())
    world = json.loads((VENDOR / "world-110m.json").read_text())
    a2_to_a3 = {v["a2"]: k for k, v in iso.items()}
    wbc = datasets["countries"].data["countries"] if _ok(datasets.get("countries")) else {}
    for a3, c in wbc.items():
        a2_to_a3.setdefault(c["iso2"], a3)  # World Bank codes outside ISO, e.g. XK -> XKX

    names = {a3: v["name"] for a3, v in iso.items()}
    names.update({a3: c["name"] for a3, c in wbc.items()})
    anchors = {a3: {"lonlat": w["anchor"], "from": "shape"} for a3, w in world.items() if not a3.startswith("_")}
    for a3, c in wbc.items():
        if a3 not in anchors and c["lon"] is not None:
            anchors[a3] = {"lonlat": [c["lon"], c["lat"]], "from": "capital city (World Bank)"}

    unplaced: dict[str, list] = defaultdict(list)

    def a3_of(ds_id: str, label: str, code: str | None = None, a2: str | None = None) -> str | None:
        k = CODE_EQUIVALENTS.get(code, code) if code else a2_to_a3.get(a2) if a2 else None
        if k in anchors:
            return k
        if label not in unplaced[ds_id]:
            unplaced[ds_id].append(label)
        return None

    layers: dict[str, dict] = {}

    if _ok(datasets.get("cb_gold")):
        layers["cb_gold"] = {}
        for e in datasets["cb_gold"].data["entities"]:
            k = a3_of("cb_gold", e["name"], code=e["code"])
            if k:
                layers["cb_gold"][k] = {"tonnes": e["value"], "chg_12m": e["chg_12m"], "chg_1m": e["chg_1m"], "as_of": e["as_of"]}

    if _ok(datasets.get("imf_credit")):
        layers["imf_credit"] = {}
        for m in datasets["imf_credit"].data["members"]:
            k = a3_of("imf_credit", m["name"], code=m["code"])
            if k:
                layers["imf_credit"][k] = {"usd": m["usd"], "sdr_chg_12m": m["sdr_chg_12m"], "as_of": m["as_of"]}

    if _ok(datasets.get("wb_lending")):
        d = datasets["wb_lending"].data
        layers["wb_signed"] = {}
        for r in d["by_country"]:
            k = a3_of("wb_lending", r["country"], a2=r.get("code"))
            if k:
                layers["wb_signed"][k] = {"total": r["total"], "ibrd": r["IBRD"], "ida": r["IDA"], "count": r["count"],
                                          "window_days": d["window_days"], "as_of": d["snapshot"]}
        if _ok(datasets.get("wb_net_flows")):
            nf = datasets["wb_net_flows"].data
            fys = sorted(nf["by_fy"])
            fy = fys[-2] if len(fys) > 1 else fys[-1]  # latest complete fiscal year
            layers["wb_net"] = {}
            for r in nf["by_fy"][fy]:
                k = a3_of("wb_net_flows", r["country"], a2=d.get("codes_by_name", {}).get(r["country"]))
                if k:
                    layers["wb_net"][k] = {"net": r["net"], "gross": r["gross"], "repay": r["repay"], "fy": fy}

    if _ok(datasets.get("tic_holders")):
        t = datasets["tic_holders"].data
        layers["tic"] = {}
        for r in t["rows"]:
            if r["aggregate"]:
                continue
            k = a3_of("tic_holders", r["name"], code=TIC_NAMES.get(r["name"]))
            if k and r["values"][-1] is not None:
                first = r["values"][0]
                layers["tic"][k] = {"holding_bn": r["values"][-1], "chg_bn": r["values"][-1] - first if first is not None else None,
                                    "from": t["months"][0], "as_of": t["months"][-1]}

    if _ok(datasets.get("target2")):
        layers["target2"] = {}
        for a2, s in datasets["target2"].data["series"].items():
            k = a3_of("target2", a2, a2=a2)
            if k and s["points"]:
                (m0, v0) = s["points"][-13] if len(s["points"]) > 12 else (None, None)
                m, v = s["points"][-1]
                layers["target2"][k] = {"eur_m": v, "chg_12m": v - v0 if v0 is not None else None, "as_of": m, "from": m0}

    if _ok(datasets.get("bis_claims")):
        layers["bis"] = {}
        for cp, c in datasets["bis_claims"].data["countries"].items():
            k = a3_of("bis_claims", c["name"], a2=cp)
            if not k:
                continue
            lenders = []
            for l in c["lenders"]:
                lk = a3_of("bis_claims", l["name"], a2=l["code"])
                if lk:
                    lenders.append({"iso3": lk, "name": l["name"], "usd_m": l["value"], "chg_yoy": l["chg_yoy"]})
            layers["bis"][k] = {"quarter": c["quarter"], "total_usd_m": (c["total"] or {}).get("value"),
                                "total_chg_yoy": (c["total"] or {}).get("chg_yoy"), "lenders": lenders,
                                "not_published": c["not_published"]}

    if _ok(datasets.get("gold_trade")):
        for key, f in datasets["gold_trade"].data["flows"].items():
            layer = {"reporter": f["reporter_iso3"], "flow": f["flow"], "months": [m["period"] for m in f["months"]], "partners": {}}
            for i, m in enumerate(f["months"]):
                last = i == len(f["months"]) - 1
                for p in m["partners"]:
                    k = p["iso3"] if p["iso3"] in anchors else a3_of("gold_trade", p["name"])
                    if not k or not p["usd"]:
                        continue
                    e = layer["partners"].setdefault(k, {"usd_sum": 0.0, "kg_sum": 0.0, "kg_any_est": False, "months": 0})
                    e["usd_sum"] += p["usd"]
                    e["kg_sum"] += p["kg"] or 0
                    e["kg_any_est"] |= p["kg_estimated"]
                    e["months"] += 1
                    if last:
                        e.update(usd_latest=p["usd"], kg_latest=p["kg"], kg_latest_est=p["kg_estimated"])
            layers[key] = layer

    if _ok(datasets.get("oil_trade")):
        layers["oil"] = {}
        for imp in datasets["oil_trade"].data["importers"].values():
            if not imp["latest"] or imp["reporter_iso3"] not in anchors:
                continue
            prev = {p["code"]: p for p in (imp["year_earlier"] or {}).get("partners", [])}
            parts = []
            for p in imp["latest"]["partners"]:
                k = p["iso3"] if p["iso3"] in anchors else a3_of("oil_trade", p["name"])
                if k and p["usd"]:
                    q = prev.get(p["code"])
                    parts.append({"iso3": k, "name": p["name"], "usd": p["usd"], "kg": p["kg"], "kg_est": p["kg_estimated"],
                                  "usd_prev": q["usd"] if q else None})
            layers["oil"][imp["reporter_iso3"]] = {
                "label": imp["label"], "period": imp["latest"]["period"], "frequency": imp["frequency"],
                "prev_period": (imp["year_earlier"] or {}).get("period"),
                "world_usd": imp["latest"]["world_usd"], "world_kg": imp["latest"]["world_kg"],
                "world_usd_prev": (imp["year_earlier"] or {}).get("world_usd"), "partners": parts,
            }

    return {
        "names": {k: names.get(k, k) for k in anchors},
        "anchors": anchors,
        "layers": layers,
        "unplaced": dict(unplaced),
        "method": "Records are joined to ISO 3166 alpha-3 using the codes each publisher ships; Treasury TIC "
                  "country names use an explicit list. Shapes: Natural Earth 1:110m. Places too small for that map "
                  "are marked at their capital city using World Bank coordinates.",
    }
