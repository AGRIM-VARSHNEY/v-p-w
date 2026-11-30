"""Do the flows lead prices? A deliberately simple, conservative test.

For each signal/price pair:
  * The signal is used only after its publisher releases it (rules in RELEASE below).
  * Windows do not overlap, so one move is never counted twice.
  * Lead correlation = Spearman rank correlation between the signal's change and the price's change
    in the following window. Same-window correlation is shown alongside for contrast.
  * p-values come from 2,000 random shuffles (two-sided), with a fixed seed so results are reproducible.
  * A result counts as evidence only if it survives a Bonferroni correction for the number of tests run.

Limits, stated on the page: these use today's vintage of the data (revisions are not yet replayed;
the point-in-time history started on the first recorded run will replace this as it accumulates),
samples are small, and correlation in the past is not a promise about the future.
"""

from __future__ import annotations

import bisect
import random
from datetime import date, timedelta

from .model import Dataset

RELEASE = {
    "h41": "H.4.1 Wednesday levels are published Thursday at 4:30 pm ET; the test acts from Friday.",
    "cot": "CFTC positions as of Tuesday are normally published that Friday, later around holidays; the test uses "
           "the month-end report and measures the price change from the following month's average to the month after.",
}
PERMUTATIONS = 2000
ALPHA = 0.05


def _ranks(v: list[float]) -> list[float]:
    order = sorted(range(len(v)), key=lambda i: v[i])
    r = [0.0] * len(v)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return r


def spearman(x: list[float], y: list[float]) -> float | None:
    if len(x) < 8:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx) ** 0.5
    vy = sum((b - my) ** 2 for b in ry) ** 0.5
    return max(-1.0, min(1.0, cov / (vx * vy))) if vx and vy else None


def perm_p(x: list[float], y: list[float], seed: int = 7) -> float | None:
    rho = spearman(x, y)
    if rho is None:
        return None
    rng = random.Random(seed)
    yy = list(y)
    hits = 0
    for _ in range(PERMUTATIONS):
        rng.shuffle(yy)
        r = spearman(x, yy)
        if r is not None and abs(r) >= abs(rho) - 1e-12:
            hits += 1
    return (hits + 1) / (PERMUTATIONS + 1)


def _on_or_after(points: list, d: date):
    dates = [p[0] for p in points]
    i = bisect.bisect_left(dates, d.isoformat())
    return points[i] if i < len(points) else None


def weekly_test(signal: list, price: list, lag_days: int = 2, window_days: int = 28) -> dict:
    """signal: [[Wednesday, value]] weekly; price: [[day, value]] daily. Non-overlapping 4-week windows."""
    sig = dict(signal)
    xs, ys, cx, cy = [], [], [], []
    weds = [p[0] for p in signal]
    for w in weds[::-1][::4][::-1]:  # every 4th Wednesday, ending with the latest
        d = date.fromisoformat(w)
        prev = (d - timedelta(days=window_days)).isoformat()
        if prev not in sig:
            continue
        s = sig[w] - sig[prev]
        start, end = _on_or_after(price, d + timedelta(days=lag_days)), _on_or_after(price, d + timedelta(days=lag_days + window_days))
        before, now = _on_or_after(price, d - timedelta(days=window_days)), _on_or_after(price, d)
        if start and end and end[0] > start[0] and (date.fromisoformat(end[0]) - date.fromisoformat(start[0])).days <= window_days + 5:
            xs.append(s)
            ys.append(end[1] - start[1])
        if before and now:
            cx.append(s)
            cy.append(now[1] - before[1])
    return {"x": xs, "y": ys, "cx": cx, "cy": cy}


def _month_end_values(weeks: list[dict], key: str) -> dict[str, float]:
    out = {}
    for w in weeks:  # weeks are in date order, so the last report of each month wins
        out[w["date"][:7]] = w[key]["net"]
    return out


def _shift(month: str, n: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    t = y * 12 + m - 1 + n
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def monthly_cot_test(weeks: list[dict], price: list) -> dict:
    """Change in managed-money net over month m vs the change in average price from m+1 to m+2."""
    me = _month_end_values(weeks, "managed_money")
    px = dict(price)
    xs, ys, cx, cy = [], [], [], []
    for m in sorted(me):
        prev = _shift(m, -1)
        if prev not in me:
            continue
        s = me[m] - me[prev]
        a, b = px.get(_shift(m, 1)), px.get(_shift(m, 2))
        if a and b:
            xs.append(s)
            ys.append(b / a - 1)
        c0, c1 = px.get(prev), px.get(m)
        if c0 and c1:
            cx.append(s)
            cy.append(c1 / c0 - 1)
    return {"x": xs, "y": ys, "cx": cx, "cy": cy}


def run(datasets: dict[str, Dataset], derived: dict) -> dict | None:
    ok = lambda k: k in datasets and datasets[k].status in ("ok", "stale") and datasets[k].data  # noqa: E731
    tests = []
    if derived.get("net_liquidity") and ok("yields"):
        nl = derived["net_liquidity"]["points"]
        y10 = datasets["yields"].data["series"]["10y"]["points"]
        tests.append(("Fed net liquidity, 4-week change", "10-year Treasury yield, next 4 weeks", "h41", weekly_test(nl, y10)))
        if ok("dollar"):
            usd = datasets["dollar"].data["series"]["broad"]["points"]
            tests.append(("Fed net liquidity, 4-week change", "Broad dollar index, next 4 weeks", "h41", weekly_test(nl, usd)))
    if ok("fed_balance_sheet") and ok("yields"):
        cust = datasets["fed_balance_sheet"].data["series"].get("foreign_custody_treasuries", {}).get("points")
        if cust:
            y10 = datasets["yields"].data["series"]["10y"]["points"]
            tests.append(("Treasuries held for foreign central banks, 4-week change", "10-year Treasury yield, next 4 weeks", "h41", weekly_test(cust, y10)))
        res = datasets["fed_balance_sheet"].data["series"].get("reserves", {}).get("points")
        if res:
            y2 = datasets["yields"].data["series"]["2y"]["points"]
            tests.append(("Bank reserves at the Fed, 4-week change", "2-year Treasury yield, next 4 weeks", "h41", weekly_test(res, y2)))
    if ok("cot") and ok("commodity_prices"):
        px = datasets["commodity_prices"].data["series"]
        for mkt, pk, label in (("gold", "gold", "Gold"), ("wti_crude", "wti", "WTI crude"), ("copper", "copper", "Copper"), ("silver", "silver", "Silver")):
            m = datasets["cot"].data["markets"].get(mkt)
            if m and pk in px:
                tests.append((f"{label} futures: funds' net position, monthly change", f"{label} price (monthly average), the month after next",
                              "cot", monthly_cot_test(m["weeks"], px[pk]["points"])))
    if not tests:
        return None
    n_tests = len(tests)
    rows = []
    for sig, tgt, rule, r in tests:
        rho, p = spearman(r["x"], r["y"]), perm_p(r["x"], r["y"])
        same = spearman(r["cx"], r["cy"])
        if rho is None or p is None:
            verdict = "Too few observations"
        elif p < ALPHA / n_tests:
            verdict = "Evidence of a lead (survives correction)"
        elif p < ALPHA:
            verdict = f"Weak: p < {ALPHA} but not after correcting for {n_tests} tests"
        else:
            verdict = "No evidence of a lead"
        rows.append({"signal": sig, "target": tgt, "release_rule": rule, "n": len(r["x"]),
                     "lead_rho": None if rho is None else round(rho, 3), "p": None if p is None else round(p, 4),
                     "same_window_rho": None if same is None else round(same, 3), "n_same": len(r["cx"]), "verdict": verdict})
    return {
        "tests": rows,
        "n_tests": n_tests,
        "alpha": ALPHA,
        "bonferroni": round(ALPHA / n_tests, 4),
        "permutations": PERMUTATIONS,
        "release_rules": RELEASE,
        "limits": [
            "Uses today's vintage of each series; revisions published since are not replayed. The point-in-time "
            "history recorded from the first run onward will replace this as it accumulates.",
            "Samples are small (a few dozen non-overlapping windows), so only strong relationships can show up.",
            "A past correlation, even a significant one, is not a forecast.",
        ],
    }
