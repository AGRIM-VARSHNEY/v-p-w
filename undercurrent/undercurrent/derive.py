"""Derived metrics and cross-source checks.

Rules:
  * Arithmetic only on values published for the same date (no alignment by
    nearest date, no interpolation, no forward fill).
  * Each output names its formula and the series it uses.
  * Cross-publisher checks report differences; they never "correct" data.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from typing import Iterable

from .model import Dataset


def _series(ds: Dataset | None, key: str) -> dict[str, float]:
    if ds is None or ds.status == "error":
        return {}
    s = ds.data.get("series", {}).get(key)
    return dict(s["points"]) if s else {}


def percentile_rank(values: list[float], x: float) -> float:
    """Share of values ≤ x, in percent (0–100). Includes x itself if it is in `values`."""
    if not values:
        raise ValueError("empty window")
    return round(100.0 * sum(1 for v in values if v <= x) / len(values), 1)


def net_liquidity(h41: Dataset | None) -> dict | None:
    """Fed total assets − Treasury General Account − overnight RRP ('Others'), same Wednesday, same release."""
    ta, tga, rrp = (_series(h41, k) for k in ("total_assets", "tga", "rrp_others"))
    dates = sorted(set(ta) & set(tga) & set(rrp))
    if not dates:
        return None
    return {
        "id": "net_liquidity",
        "title": "Fed net liquidity",
        "unit": "USD millions",
        "formula": "RESPPA_N.WW (total assets) − RESPPLLDT_N.WW (Treasury General Account) − RESPPLLRD_N.WW "
                   "(reverse repos: Others, i.e. the overnight RRP facility), all Wednesday levels from the same H.4.1 release",
        "inputs": ["fed_balance_sheet"],
        "points": [[d, ta[d] - tga[d] - rrp[d]] for d in dates],
        "caveat": "A widely used market shorthand for dollar liquidity, not an official Federal Reserve measure.",
    }


def _compare(a: dict[str, float], b: dict[str, float], tol: float) -> dict:
    common = sorted(set(a) & set(b))
    diffs = [[d, a[d], b[d], round(a[d] - b[d], 3)] for d in common]
    worst = max((abs(x[3]) for x in diffs), default=None)
    return {
        "dates_compared": len(common),
        "matches_within_tolerance": sum(1 for x in diffs if abs(x[3]) <= tol),
        "max_abs_diff": worst,
        "tolerance": tol,
        "recent": diffs[-8:],
    }


def reconcile_tga(h41: Dataset | None, dts: Dataset | None) -> dict | None:
    if not h41 or not dts or dts.status == "error":
        return None
    out = _compare(_series(h41, "tga"), dict(dts.data.get("points", [])), tol=0.0)
    return {
        "id": "check_tga",
        "title": "Treasury cash: Fed H.4.1 vs Treasury Daily Statement",
        "unit": "USD millions",
        "what": "H.4.1 'U.S. Treasury, General Account' (Wednesday level) compared with the DTS TGA closing balance on the same Wednesday.",
        **out,
    }


def reconcile_rrp(h41: Dataset | None, nyfed: Dataset | None) -> dict | None:
    if not h41 or not nyfed or nyfed.status == "error":
        return None
    nyf = {d: v / 1e6 for d, v in nyfed.data.get("points", [])}  # USD -> USD millions
    out = _compare(_series(h41, "rrp_others"), nyf, tol=1.0)
    return {
        "id": "check_rrp",
        "title": "Overnight RRP: Fed H.4.1 vs NY Fed operation results",
        "unit": "USD millions",
        "what": "H.4.1 reverse repos 'Others' (Wednesday level) compared with the NY Fed ON RRP amount accepted that Wednesday.",
        **out,
    }


def weekdays_left_in_month(d: date) -> int:
    """Monday-to-Friday days after `d` in its month (public holidays are not excluded)."""
    last = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
    return sum(1 for i in range(1, (last - d).days + 1) if (d + timedelta(days=i)).weekday() < 5)


def srf_calendar(srf: Dataset | None) -> dict | None:
    """Where the largest Standing Repo Facility take-ups fall relative to month-end."""
    if not srf or srf.status == "error" or not srf.data.get("points"):
        return None
    pts = srf.data["points"]
    top = sorted((p for p in pts if p[1] > 0), key=lambda p: -p[1])[:10]
    rows = [{"date": d, "usd": v, "weekdays_left": weekdays_left_in_month(date.fromisoformat(d)),
             "quarter_end_month": int(d[5:7]) in (3, 6, 9, 12)} for d, v in top]
    last = pts[-1]
    return {
        "top": rows,
        "near_month_end": sum(1 for r in rows if r["weekdays_left"] <= 1),
        "latest": {"date": last[0], "usd": last[1], "weekdays_left": weekdays_left_in_month(date.fromisoformat(last[0]))},
        "rule": "'Near month-end' = the last or second-to-last weekday (Monday to Friday) of the month; public holidays are not excluded.",
    }


TROY_OZ_PER_KG = 1000 / 31.1034768


def check_gold_unit_value(gold: Dataset | None, prices: Dataset | None, tol_pct: float = 5.0) -> dict | None:
    """Swiss customs value per ounce of exported gold vs the IMF's monthly gold price.

    Uses only partner rows whose weight UN Comtrade reports as measured (not estimated)."""
    if not gold or not prices or gold.status == "error" or prices.status == "error":
        return None
    flow = gold.data.get("flows", {}).get("swiss_exports")
    px = dict(prices.data.get("series", {}).get("gold", {}).get("points", []))
    if not flow or not px:
        return None
    rows = []
    for m in flow["months"]:
        sel = [p for p in m["partners"] if p["kg"] and p["usd"] and not p["kg_estimated"]]
        usd, kg = sum(p["usd"] for p in sel), sum(p["kg"] for p in sel)
        if kg and m["period"] in px:
            implied = usd / (kg * TROY_OZ_PER_KG)
            rows.append([m["period"], round(implied, 2), round(px[m["period"]], 2), round(100 * (implied / px[m["period"]] - 1), 2)])
    if not rows:
        return None
    return {
        "id": "check_gold_price",
        "title": "Gold: Swiss customs value per ounce vs IMF gold price",
        "what": "Customs value ÷ measured net weight of Switzerland's gold exports (UN Comtrade) compared with the IMF's "
                "average gold price for the same month. Differences can come from timing and purity (doré), so the tolerance is 5%.",
        "unit": "percent",
        "dates_compared": len(rows),
        "matches_within_tolerance": sum(1 for r in rows if abs(r[3]) <= tol_pct),
        "max_abs_diff": max(abs(r[3]) for r in rows),
        "tolerance": tol_pct,
        "recent": rows[-8:],
    }


def cot_summary(cot: Dataset | None, window: int = 156) -> dict:
    """Latest net position per trader group, its share of open interest, and where it sits in the trailing window."""
    if not cot or cot.status == "error":
        return {}
    out = {}
    for key, m in cot.data["markets"].items():
        weeks = m["weeks"]
        if not weeks:
            continue
        last = weeks[-1]
        win = weeks[-window:]
        groups = {}
        for g in ("managed_money", "producer_merchant", "swap_dealers"):
            nets = [w[g]["net"] for w in win]
            prev4 = weeks[-5][g]["net"] if len(weeks) >= 5 else None
            groups[g] = {
                "net": last[g]["net"],
                "net_pct_oi": round(100 * last[g]["net"] / last["open_interest"], 1) if last["open_interest"] else None,
                "chg_4w": last[g]["net"] - prev4 if prev4 is not None else None,
                "pctile": percentile_rank(nets, last[g]["net"]),
                "window_weeks": len(win),
                "window_min": min(nets),
                "window_max": max(nets),
            }
        out[key] = {"name": m["name"], "date": last["date"], "open_interest": last["open_interest"], "groups": groups}
    return out


def ordinal(x: float) -> str:
    """21 -> '21st'. Rounds half up, matching the dashboard."""
    n = int(x + 0.5)
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _signed(v: float, fmt: str, plus: bool = True) -> str:
    """Format with a true minus sign (and a plus, unless plus=False)."""
    body = fmt.format(abs(v))
    return ("−" if v < 0 else "+" if plus and v > 0 else "") + body


def _fmt_bn(millions: float) -> str:
    return f"${millions / 1000:,.1f}bn"


def _first(items: Iterable, pred):
    return next((i for i in items if pred(i)), None)


def readings(ds: dict[str, Dataset], derived: dict) -> list[dict]:
    """Plain factual statements computed from the data. No forecasts, no recommendations."""
    out: list[dict] = []

    def add(section: str, text: str, sources: list[str], as_of: str | None):
        out.append({"section": section, "text": text, "datasets": sources, "as_of": as_of})

    ok = lambda k: k in ds and ds[k].status in ("ok", "stale") and ds[k].data  # noqa: E731

    if ok("tga_daily"):
        pts = ds["tga_daily"].data["points"]
        d, v = pts[-1]
        if len(pts) > 20:
            d0, v0 = pts[-21]
            add("plumbing", f"Treasury's cash account at the Fed closed at {_fmt_bn(v)} on {d}, "
                f"{'up' if v >= v0 else 'down'} {_fmt_bn(abs(v - v0))} from {d0} (20 business days earlier).",
                ["tga_daily"], d)

    nl = derived.get("net_liquidity")
    if nl and len(nl["points"]) > 4:
        d, v = nl["points"][-1]
        d0, v0 = nl["points"][-5]
        add("plumbing", f"Net liquidity (Fed assets − TGA − ON RRP) was {_fmt_bn(v)} on {d}, "
            f"{'up' if v >= v0 else 'down'} {_fmt_bn(abs(v - v0))} versus {d0}.", ["fed_balance_sheet"], d)

    if ok("srf"):
        pts = ds["srf"].data["points"]
        d, v = pts[-1]
        bigger = _first(reversed(pts[:-1]), lambda p: p[1] >= v)
        if v > 0:
            since = f"the largest since {bigger[0]}" if bigger else "the largest in the fetched window"
            add("plumbing", f"Banks and dealers took ${v / 1e9:,.2f}bn from the Fed's Standing Repo Facility on {d}, {since}.",
                ["srf"], d)
        nonzero = [p for p in pts[-60:] if p[1] > 0]
        add("plumbing", f"The Standing Repo Facility was used on {len(nonzero)} of the last {min(60, len(pts))} operation days.", ["srf"], d)

    if ok("sofr") and ok("on_rrp") and ok("srf"):
        sofr = dict(ds["sofr"].data["points"])
        rrp_rate = dict(ds["on_rrp"].data["award_rate"])
        srf_rate = dict(ds["srf"].data["min_bid_rate"])
        common = sorted(set(sofr) & set(rrp_rate) & set(srf_rate))
        if common:
            d = common[-1]
            add("plumbing", f"On {d} SOFR printed {sofr[d]:.2f}% inside the Fed's floor-to-ceiling band of "
                f"{rrp_rate[d]:.2f}% (ON RRP award rate) to {srf_rate[d]:.2f}% (SRF minimum bid rate): "
                f"{100 * (sofr[d] - rrp_rate[d]):.0f} bp above the floor, {100 * (srf_rate[d] - sofr[d]):.0f} bp below the ceiling.",
                ["sofr", "on_rrp", "srf"], d)

    if ok("on_rrp"):
        pts = ds["on_rrp"].data["points"]
        d, v = pts[-1]
        peak = max(pts, key=lambda p: p[1])
        add("plumbing", f"Overnight reverse repo usage was ${v / 1e9:,.2f}bn on {d}, against ${peak[1] / 1e9:,.1f}bn at its peak in the fetched window ({peak[0]}).",
            ["on_rrp"], d)

    if ok("fed_balance_sheet"):
        swaps = _series(ds["fed_balance_sheet"], "cb_swaps")
        if swaps:
            d = max(swaps)
            add("plumbing", f"Dollar swap lines drawn by foreign central banks stood at ${swaps[d]:,.0f}m on {d}.", ["fed_balance_sheet"], d)
        cust = sorted(_series(ds["fed_balance_sheet"], "foreign_custody_treasuries").items())
        if len(cust) > 52:
            (d0, v0), (d, v) = cust[-53], cust[-1]
            add("treasury_demand", f"Treasuries held at the New York Fed for foreign official accounts: {_fmt_bn(v)} on {d}, "
                f"{'up' if v >= v0 else 'down'} {_fmt_bn(abs(v - v0))} from {d0}.", ["fed_balance_sheet"], d)

    if ok("tic_holders"):
        t = ds["tic_holders"].data
        months = t["months"]
        movers = [(r["name"], r["values"][-1] - r["values"][0]) for r in t["rows"]
                  if not r["aggregate"] and r["values"][-1] is not None and r["values"][0] is not None]
        if movers:
            sell = min(movers, key=lambda m: m[1])
            buy = max(movers, key=lambda m: m[1])
            add("treasury_demand", f"From {months[0]} to {months[-1]}, the biggest reported increase in Treasury holdings was "
                f"{buy[0]} (+${buy[1]:,.1f}bn) and the biggest decrease was {sell[0]} (−${abs(sell[1]):,.1f}bn).",
                ["tic_holders"], months[-1])

    if ok("coupon_auctions"):
        a = ds["coupon_auctions"].data["auctions"][-1]
        w = ds["coupon_auctions"].data["trailing_window"]
        extra = ""
        if a.get(f"indirect_pct_vs_prior{w}") is not None:
            extra = f" ({a[f'indirect_pct_vs_prior{w}']:+.1f} pts vs the prior {w} {a['group']} auctions)"
        what = a["group"] if a["security_term"] == a["group"] else f"{a['group']} reopening, {a['security_term']} to maturity"
        add("treasury_demand", f"Latest coupon auction with published results ({a['auction_date']}, {what}): bid-to-cover "
            f"{a['bid_to_cover']:.2f}, indirect bidders {a['indirect_pct']:.1f}%{extra}, primary dealers {a['dealer_pct']:.1f}%.",
            ["coupon_auctions"], a["auction_date"])

    cot = derived.get("cot", {})
    for key in ("gold", "wti_crude"):
        if key in cot:
            c = cot[key]
            mm = c["groups"]["managed_money"]
            name = re.sub(r"[-\s]*(grade\s*)?#\d+$", "", c["name"].split(" - ")[0], flags=re.I).strip().capitalize()
            add("positioning", f"{name} futures: managed money net {mm['net']:+,} contracts on {c['date']} "
                f"({mm['net_pct_oi']:+.1f}% of open interest), at the {ordinal(mm['pctile'])} percentile of the last {mm['window_weeks']} weeks.",
                ["cot"], c["date"])

    if ok("cb_gold"):
        ents = [e for e in ds["cb_gold"].data["entities"] if e["chg_12m"] is not None]
        if ents:
            top = sorted(ents, key=lambda e: -e["chg_12m"])[:3]
            bottom = sorted(ents, key=lambda e: e["chg_12m"])[:2]
            add("gold", "Largest reported 12-month additions to official gold: " +
                ", ".join(f"{e['name']} +{e['chg_12m']:,.1f} t (to {e['as_of']})" for e in top) + ".", ["cb_gold"], ds["cb_gold"].as_of)
            if bottom and bottom[0]["chg_12m"] < 0:
                add("gold", "Largest reported 12-month reductions: " +
                    ", ".join(f"{e['name']} −{abs(e['chg_12m']):,.1f} t (to {e['as_of']})" for e in bottom if e["chg_12m"] < 0) + ".",
                    ["cb_gold"], ds["cb_gold"].as_of)

    if ok("gold_trade"):
        sw = ds["gold_trade"].data["flows"].get("swiss_exports", {}).get("months", [])
        if sw:
            m = sw[-1]
            top = m["partners"][:3]
            if m["world_usd"] and top:
                add("gold", f"Swiss gold exports in {m['period']}: ${m['world_usd'] / 1e9:,.1f}bn; top destinations by value: " +
                    ", ".join(f"{p['name']} ${p['usd'] / 1e9:,.2f}bn" for p in top) + ".", ["gold_trade"], m["period"])

    if ok("gld"):
        pts = ds["gld"].data["points"]
        if len(pts) > 21:
            (d0, v0), (d, v) = pts[-22], pts[-1]
            add("gold", f"GLD held {v:,.1f} t of gold on {d}, {_signed(v - v0, '{:,.1f}')} t versus {d0}.", ["gld"], d)

    if ok("imf_credit"):
        mem = ds["imf_credit"].data["members"]
        if mem:
            top = mem[:3]
            add("sovereign", "Largest IMF borrowers by credit outstanding: " +
                ", ".join(f"{m['name']} ${m['usd'] / 1e9:,.1f}bn ({m['as_of']})" for m in top) + ".", ["imf_credit"], ds["imf_credit"].as_of)

    if ok("wb_lending"):
        bc = ds["wb_lending"].data["by_country"][:3]
        if bc:
            add("sovereign", f"World Bank agreements signed in the {ds['wb_lending'].data['window_days']} days to "
                f"{ds['wb_lending'].data['snapshot']}, largest recipients: " +
                ", ".join(f"{c['country']} ${c['total'] / 1e9:,.2f}bn" for c in bc) + ".", ["wb_lending"], ds["wb_lending"].as_of)

    if ok("yields"):
        y = ds["yields"].data["series"]
        for k, label in (("10y", "10-year"), ("2y", "2-year")):
            pts = y.get(k, {}).get("points", [])
            if len(pts) > 20:
                (d0, v0), (d, v) = pts[-21], pts[-1]
                add("prices", f"The {label} Treasury yield was {v:.2f}% on {d}, {_signed(round(100 * (v - v0)), '{:d} bp')} from {d0}.", ["yields"], d)
    if ok("dollar"):
        pts = ds["dollar"].data["series"].get("broad", {}).get("points", [])
        if len(pts) > 20:
            (d0, v0), (d, v) = pts[-21], pts[-1]
            add("prices", f"The Fed's broad dollar index was {v:.2f} on {d}, {_signed(100 * (v / v0 - 1), '{:.1f}%')} from {d0}.", ["dollar"], d)
    if ok("commodity_prices"):
        px = ds["commodity_prices"].data["series"]
        parts = []
        for k, label, unit in (("gold", "Gold", "/oz"), ("brent", "Brent", "/bbl"), ("copper", "Copper", "/t")):
            pts = px.get(k, {}).get("points", [])
            if len(pts) > 1:
                (m0, v0), (m, v) = pts[-2], pts[-1]
                parts.append(f"{label} ${v:,.0f}{unit} ({_signed(100 * (v / v0 - 1), '{:.1f}%')} vs {m0})")
        if parts:
            add("prices", f"IMF monthly average prices, {ds['commodity_prices'].as_of}: " + "; ".join(parts) + ".", ["commodity_prices"], ds["commodity_prices"].as_of)
    cal = derived.get("srf_calendar")
    if cal and cal["top"]:
        lt = cal["latest"]
        when = "the last weekday" if lt["weekdays_left"] == 0 else "the second-to-last weekday" if lt["weekdays_left"] == 1 else f"{lt['weekdays_left']} weekdays before the end"
        add("plumbing", f"{cal['near_month_end']} of the 10 largest Standing Repo take-ups in the window fell on the last two weekdays of a month; "
            f"{lt['date']} was {when} of its month.", ["srf"], lt["date"])
    if ok("fdic_banks"):
        a = ds["fdic_banks"].data["groups"]["all"][-1]
        if a.get("unrealized") is not None and a.get("EQ"):
            word = "losses" if a["unrealized"] < 0 else "gains"
            add("banks", f"At {a['quarter']}, U.S. banks carried ${abs(a['unrealized']) / 1e6:,.1f}bn of unrealized {word} on securities, "
                f"{abs(100 * a['unrealized'] / a['EQ']):.0f}% of their equity; uninsured deposits were {100 * a['DEPUNINS'] / a['DEP']:.0f}% of deposits.",
                ["fdic_banks"], a["quarter"])
    if ok("target2"):
        s = ds["target2"].data["series"]
        parts = []
        for code, name in (("DE", "Germany"), ("IT", "Italy"), ("ES", "Spain")):
            if code in s and len(s[code]["points"]) > 12:
                (m0, v0), (m, v) = s[code]["points"][-13], s[code]["points"][-1]
                parts.append(f"{name} {_signed(v / 1000, '€{:,.0f}bn', plus=False)} ({_signed((v - v0) / 1000, '€{:,.0f}bn')} vs {m0})")
        if parts:
            add("euro", f"TARGET balances at {ds['target2'].as_of}: " + "; ".join(parts) + ".", ["target2"], ds["target2"].as_of)

    return out
