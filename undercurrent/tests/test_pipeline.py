"""Offline tests. Parser fixtures are trimmed excerpts of real publisher responses.

Numbers in the Dataset objects built below are test inputs only; they never reach a snapshot.
"""

from datetime import date
from pathlib import Path

import pytest

from undercurrent import derive
from undercurrent.build import PLACEHOLDER, write
from undercurrent.http import build_url
from undercurrent.model import Dataset, parse_period_end
from undercurrent.sources import comtrade, fed_h41, imf, tic

FIX = Path(__file__).parent / "fixtures"


def ds(**kw):
    base = dict(id="x", title="x", source="fed_h41", unit="", frequency="", max_age_days=10)
    return Dataset(**{**base, **kw})


def test_period_end_handles_every_label_we_emit():
    assert parse_period_end("2026-11-25") == date(2026, 11, 25)
    assert parse_period_end("2026-02") == date(2026, 2, 28)
    assert parse_period_end("2026-Q2") == date(2026, 6, 30)
    assert parse_period_end("2026") == date(2026, 12, 31)
    assert parse_period_end("FY2027") == date(2027, 6, 30)


def test_staleness_flags_old_data_and_says_why():
    d = ds(as_of="2026-09-01", max_age_days=30)
    d.staleness_check(date(2026, 11, 30))
    assert d.status == "stale" and "90 days old" in d.notes[-1]
    fresh = ds(as_of="2026-11-25", max_age_days=7)
    fresh.staleness_check(date(2026, 11, 30))
    assert fresh.status == "ok"


def test_build_url_keeps_brackets_encoded():
    # The IMF API returns 400 for raw '[' / ']'.
    u = build_url("https://x/y", {"c[TIME_PERIOD]": "ge:2024-01", "$where": "a in('1')", "k": "a+b"})
    assert "c%5BTIME_PERIOD%5D=ge:2024-01" in u
    assert "$where=a+in(%271%27)" in u  # space becomes '+'
    assert "k=a%2Bb" in u  # a literal plus must not be read back as a space


def test_parse_fed_ddp_csv_reads_ids_units_and_points():
    out = fed_h41.parse_ddp_csv((FIX / "h41_table6_excerpt.csv").read_bytes())
    assert set(out) == {"RESPPA_N.WW", "RESPPLLDT_N.WW"}
    tga = out["RESPPLLDT_N.WW"]
    assert tga["multiplier"] == "1000000"
    assert tga["points"][-1] == ["2026-11-25", 923563.0]


def test_parse_ddp_rejects_unexpected_layout():
    with pytest.raises(ValueError):
        fed_h41.parse_ddp_csv(b"<html>maintenance</html>")


def test_parse_tic_table5():
    months, rows, notes = tic.parse_table5((FIX / "tic_slt_table5.txt").read_text())
    assert len(months) == 13 and months[0] > months[-1]  # file is newest first
    names = [r["name"] for r in rows]
    assert "Japan" in names and "Grand Total" in names
    assert next(r for r in rows if r["name"] == "Grand Total")["aggregate"]
    assert not next(r for r in rows if r["name"] == "Japan")["aggregate"]
    assert notes and "custodians" in notes[0]


def test_net_liquidity_uses_only_dates_present_in_all_inputs():
    h41 = ds(data={"series": {
        "total_assets": {"points": [["2026-11-11", 100.0], ["2026-11-18", 110.0], ["2026-11-25", 120.0]]},
        "tga": {"points": [["2026-11-11", 10.0], ["2026-11-18", 20.0], ["2026-11-25", 30.0]]},
        "rrp_others": {"points": [["2026-11-18", 1.0], ["2026-11-25", 2.0]]},
    }})
    nl = derive.net_liquidity(h41)
    assert nl["points"] == [["2026-11-18", 89.0], ["2026-11-25", 88.0]]  # 2026-11-11 dropped, not filled


def test_reconciliation_reports_differences_without_correcting():
    h41 = ds(data={"series": {"tga": {"points": [["2026-11-18", 892310.0], ["2026-11-25", 923563.0]]}}})
    dts = ds(source="fiscaldata", data={"points": [["2026-11-18", 892310.0], ["2026-11-24", 958390.0], ["2026-11-25", 923560.0]]})
    c = derive.reconcile_tga(h41, dts)
    assert c["dates_compared"] == 2 and c["matches_within_tolerance"] == 1 and c["max_abs_diff"] == 3.0


def test_percentile_rank():
    assert derive.percentile_rank([1, 2, 3, 4], 4) == 100.0
    assert derive.percentile_rank([1, 2, 3, 4], 1) == 25.0
    with pytest.raises(ValueError):
        derive.percentile_rank([], 1)


def test_imf_changes_need_the_exact_prior_month():
    series = {"AAA": [["2025-09", 10.0], ["2026-08", 11.0], ["2026-09", 13.0]], "BBB": [["2026-08", 5.0], ["2026-09", 6.0]]}
    rows = {r["code"]: r for r in imf._summarise(series, {"AAA": "A"}, lambda v: v)}
    assert rows["AAA"]["chg_1m"] == 2.0 and rows["AAA"]["chg_12m"] == 3.0
    assert rows["BBB"]["chg_12m"] is None  # no value 12 months earlier, so no change is claimed
    assert imf._shift("2026-01", 12) == "2025-01" and imf._shift("2026-01", 1) == "2025-12"


def test_troy_ounce_conversion_constant():
    assert round(imf.TROY_OZ_PER_TONNE, 4) == 32150.7466


def test_comtrade_month_walk():
    assert comtrade._months_back(date(2026, 2, 10), 3) == ["202602", "202601", "202512"]


def test_write_embeds_snapshot_safely(tmp_path, monkeypatch):
    tpl = tmp_path / "t.html"
    tpl.write_text(f"<script id=s type=application/json>{PLACEHOLDER}</script>")
    monkeypatch.setattr("undercurrent.build.TEMPLATE", tpl)
    _, html = write({"x": "</script><b>"}, tmp_path / "out")
    text = html.read_text()
    assert "</script><b>" not in text and "<\\/script>" in text


def test_make_public_withholds_restricted_sources_and_their_readings():
    from undercurrent.build import make_public

    snap = {
        "sources": {"spdr": {"redistribution": False, "terms_summary": "no"}, "imf": {"redistribution": True, "terms_summary": "ok"}},
        "datasets": {
            "gld": {"source": "spdr", "status": "ok", "data": {"points": [["2026-11-27", 1.0]]}, "fetches": [{}], "as_of": "2026-11-27"},
            "cb_gold": {"source": "imf", "status": "ok", "data": {"x": 1}, "fetches": [{}], "as_of": "2026-10"},
        },
        "readings": [{"datasets": ["gld"], "text": "a"}, {"datasets": ["cb_gold"], "text": "b"}],
    }
    pub = make_public(snap)
    assert pub["datasets"]["gld"]["status"] == "withheld" and pub["datasets"]["gld"]["data"] == {}
    assert pub["datasets"]["cb_gold"]["data"] == {"x": 1}
    assert [r["text"] for r in pub["readings"]] == ["b"]
    assert snap["datasets"]["gld"]["status"] == "ok"  # original untouched


def test_ordinal():
    assert [derive.ordinal(x) for x in (1, 2, 3, 4, 11, 12, 13, 21, 22, 20.5, 42, 101, 111)] == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "21st", "42nd", "101st", "111th"]


def test_antimeridian_split_keeps_rings_on_the_map():
    import importlib.util

    spec = importlib.util.spec_from_file_location("vg", Path(__file__).parent.parent / "tools" / "vendor_geo.py")
    vg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vg)
    # A square straddling 180°, stored the way Natural Earth does it (jumping from +180 to -180).
    ring = [(178.0, 60.0), (180.0, 60.0), (-180.0, 60.0), (-178.0, 60.0), (-178.0, 62.0), (-180.0, 62.0), (180.0, 62.0), (178.0, 62.0)]
    pieces = vg.split_antimeridian([[ring]])
    assert len(pieces) == 2
    for poly in pieces:
        xs = [x for x, _ in poly[0]]
        assert min(xs) >= -180 and max(xs) <= 180
        assert max(xs) - min(xs) <= 2.0001  # no stripe across the map


def test_geo_joins_by_code_and_lists_what_it_cannot_place():
    from undercurrent import geo

    countries = ds(id="countries", source="worldbank", data={"countries": {
        "SGP": {"iso2": "SG", "name": "Singapore", "lon": 103.85, "lat": 1.29},
        "XKX": {"iso2": "XK", "name": "Kosovo", "lon": 20.9, "lat": 42.6},
    }})
    imf = ds(id="imf_credit", source="imf", data={"members": [
        {"code": "KOS", "name": "Kosovo, Republic of", "usd": 1.0, "sdr_chg_12m": None, "as_of": "2026-10"},
        {"code": "ARG", "name": "Argentina", "usd": 5.0, "sdr_chg_12m": 1.0, "as_of": "2026-10"},
    ]})
    gold = ds(id="cb_gold", source="imf", data={"entities": [
        {"code": "BIS", "name": "Bank for International Settlements (BIS)", "value": 317.0, "chg_12m": 162.0, "chg_1m": 0.0, "as_of": "2026-10"},
        {"code": "SGP", "name": "Singapore", "value": 200.0, "chg_12m": 0.0, "chg_1m": 0.0, "as_of": "2026-10"},
    ]})
    tic = ds(id="tic_holders", source="ticdata", data={"months": ["2025-09", "2026-09"], "rows": [
        {"name": "Korea, South", "aggregate": False, "values": [140.0, 142.0]},
        {"name": "Atlantis", "aggregate": False, "values": [1.0, 2.0]},
    ]})
    g = geo.build({"countries": countries, "imf_credit": imf, "cb_gold": gold, "tic_holders": tic})
    assert set(g["layers"]["imf_credit"]) == {"XKX", "ARG"}  # KOS joined through the explicit equivalence
    assert g["anchors"]["SGP"]["from"].startswith("capital")  # too small for the 1:110m map
    assert g["anchors"]["ARG"]["from"] == "shape"
    assert "Bank for International Settlements (BIS)" in g["unplaced"]["cb_gold"]  # institution, not guessed
    assert g["layers"]["tic"]["KOR"]["chg_bn"] == 2.0
    assert g["unplaced"]["tic_holders"] == ["Atlantis"]


# ---------- history ----------

def test_history_records_new_then_only_changes_and_revisions(tmp_path):
    from undercurrent import history

    run1 = {"tic_holders": [("tic/Japan", "2026-08", 1068.3), ("tic/Japan", "2026-09", 1063.1)]}
    s1 = history.record(tmp_path, "2026-11-30T09:00:00Z", run1, {"datasets": {"tic_holders": {"status": "ok", "n_obs": 2}}})
    assert s1["first_run"] and s1["datasets"][0]["new"] == 2

    # Next run: September revised, October published, August unchanged.
    run2 = {"tic_holders": [("tic/Japan", "2026-08", 1068.3), ("tic/Japan", "2026-09", 1065.0), ("tic/Japan", "2026-10", 1070.0)]}
    s2 = history.record(tmp_path, "2026-12-01T09:00:00Z", run2, {"datasets": {"tic_holders": {"status": "ok", "n_obs": 3}}})
    d = s2["datasets"][0]
    assert not s2["first_run"] and s2["previous_run"] == "2026-11-30T09:00:00Z"
    assert d["new"] == 1 and d["new_periods"] == ["2026-10"]
    assert d["revised"] == 1 and d["revisions"][0] == {"s": "tic/Japan", "p": "2026-09", "v": 1065.0, "prev": 1063.1}

    # Point in time: on 30 Nov the September value was 1063.1 and October did not exist yet.
    csv_before = history.export(tmp_path, "tic/*", as_known_on="2026-11-30")
    assert "2026-09,1063.1" in csv_before and "2026-10" not in csv_before
    csv_after = history.export(tmp_path, "tic/*")
    assert "2026-09,1065.0,2026-11-30T090000Z,2" in csv_after


def test_history_ignores_values_falling_out_of_the_fetch_window(tmp_path):
    from undercurrent import history

    history.record(tmp_path, "2026-11-30T09:00:00Z", {"x": [("s", "2026-01", 1.0), ("s", "2026-02", 2.0)]}, {"datasets": {}})
    s = history.record(tmp_path, "2026-12-07T09:00:00Z", {"x": [("s", "2026-02", 2.0)]}, {"datasets": {}})
    assert s["datasets"] == []  # 2026-01 dropping out of the window is not a change


def test_observations_cover_every_time_series_dataset():
    from undercurrent import history

    o = history.observations("fed_balance_sheet", {"series": {"reserves": {"points": [["2026-11-25", 2928659.0]]}}})
    assert o == [("h41/reserves", "2026-11-25", 2928659.0)]
    assert history.observations("countries", {"countries": {"USA": {}}}) == []


# ---------- loud failures ----------

def test_integrity_turns_empty_or_collapsed_data_into_errors():
    from undercurrent.build import integrity

    empty = ds(id="tga_daily", source="fiscaldata", data={"points": []})
    shrunk = ds(id="target2", source="ecb", data={"series": {"DE": {"points": [["2026-09", 1.0]]}}})
    fine = ds(id="srf", source="nyfed", data={"points": [["2026-11-27", 1.0]], "min_bid_rate": []})
    prev = {"datasets": {"target2": {"n_obs": 2600}, "srf": {"n_obs": 1}}}
    obs = integrity({"tga_daily": empty, "target2": shrunk, "srf": fine}, prev)
    assert empty.status == "error" and "no observations" in empty.error
    assert shrunk.status == "error" and "down from 2600" in shrunk.error
    assert fine.status == "ok" and set(obs) == {"srf"}


def test_health_status_and_exit_rules():
    from undercurrent.build import health

    ok = ds(id="a", source="nyfed", status="ok")
    stale = ds(id="b", source="fiscaldata", status="stale", as_of="2026-10-08")
    bad = ds(id="c", source="imf", status="error", error="HTTP 500")
    assert health({"a": ok}, {})["status"] == "ok"
    assert health({"a": ok, "b": stale}, {})["status"] == "degraded"
    assert health({"a": ok, "b": stale, "c": bad}, {})["status"] == "failed"
    mismatch = {"check_tga": {"title": "t", "dates_compared": 5, "matches_within_tolerance": 4, "max_abs_diff": 3.0}}
    assert health({"a": ok}, mismatch)["status"] == "degraded"


def test_health_issue_decisions():
    import importlib.util

    spec = importlib.util.spec_from_file_location("hi", Path(__file__).parent.parent / "tools" / "health_issue.py")
    hi = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hi)
    assert hi.decide("failed", False) == "open" and hi.decide("failed", True) == "comment"
    assert hi.decide("degraded", False) == "none" and hi.decide("degraded", True) == "comment"
    assert hi.decide("ok", True) == "close" and hi.decide("ok", False) == "none"


def test_build_command_exits_nonzero_when_a_source_failed(tmp_path, monkeypatch):
    import sys as _sys

    import undercurrent.__main__ as cli

    def fake_run(status):
        return lambda **kw: {"health": {"status": status, "errors": [{"id": "x", "title": "x", "error": "boom"}] if status == "failed" else [],
                                        "stale": [], "failed_checks": []}, "changes": None, "built_at": "2026-11-30T00:00:00Z"}

    monkeypatch.setattr(cli, "write", lambda snap, out: (tmp_path / "s.json", tmp_path / "i.html"))
    for status, expected in (("failed", 1), ("degraded", 0), ("ok", 0)):
        monkeypatch.setattr(cli, "run", fake_run(status))
        monkeypatch.setattr(_sys, "argv", ["undercurrent", "build", "--no-history", "--out", str(tmp_path)])
        assert cli.main() == expected, status
    monkeypatch.setattr(cli, "run", fake_run("failed"))
    monkeypatch.setattr(_sys, "argv", ["undercurrent", "build", "--no-history", "--allow-errors", "--out", str(tmp_path)])
    assert cli.main() == 0


# ---------- prices, research, calendar, cache ----------

def test_spearman_and_permutation_p():
    from undercurrent import research

    x = list(range(30))
    assert research.spearman(x, [2 * v for v in x]) == 1.0
    assert research.spearman(x, [-v for v in x]) == -1.0
    assert research.spearman([1, 2, 3], [1, 2, 3]) is None  # too few observations to say anything
    assert research.perm_p(x, x) < 0.01
    noise = [(v * 7919) % 31 for v in x]  # a fixed scramble, unrelated to x
    assert research.perm_p(x, noise) > 0.05


def test_weekly_test_uses_only_prices_after_release():
    from undercurrent import research

    weds = ["2026-01-07", "2026-01-14", "2026-01-21", "2026-01-28", "2026-02-04"]
    signal = [[d, float(i)] for i, d in enumerate(weds)]
    # Daily prices that jump only on the Wednesday itself: a test that peeked at release day would see it.
    days = [f"2026-{m:02d}-{d:02d}" for m in (1, 2, 3) for d in range(1, 29)]
    price = [[d, 100.0 + (50.0 if d == "2026-02-04" else 0.0)] for d in days]
    r = research.weekly_test(signal, price, lag_days=2, window_days=28)
    assert r["x"] == [4.0] and r["y"] == [0.0]  # window starts on Friday 6 Feb, after the spike


def test_month_end_calendar():
    from datetime import date

    from undercurrent import derive

    assert derive.weekdays_left_in_month(date(2026, 11, 27)) == 1  # Friday; only Monday 30 Nov remains
    assert derive.weekdays_left_in_month(date(2026, 11, 30)) == 0
    srf = ds(id="srf", source="nyfed", data={"points": [["2026-11-12", 1e9], ["2026-11-27", 2.3e10], ["2026-12-31", 7.4e10]]})
    cal = derive.srf_calendar(srf)
    assert cal["near_month_end"] == 2 and cal["latest"]["weekdays_left"] == 0


def test_gold_unit_value_check_uses_measured_weights_only():
    from undercurrent import derive

    oz = 1000 / 31.1034768  # troy ounces per kg
    gold = ds(id="gold_trade", source="comtrade", data={"flows": {"swiss_exports": {"months": [{"period": "2026-09", "partners": [
        {"usd": 4000 * oz * 100, "kg": 100.0, "kg_estimated": False},
        {"usd": 1e9, "kg": 1.0, "kg_estimated": True},  # an estimated weight must be ignored
    ]}]}}})
    prices = ds(id="commodity_prices", source="imf_pcps", data={"series": {"gold": {"points": [["2026-09", 4000.0]]}}})
    c = derive.check_gold_unit_value(gold, prices)
    assert c["recent"][0][1] == 4000.0 and c["recent"][0][3] == 0.0 and c["matches_within_tolerance"] == 1


def test_comtrade_cache_keeps_original_provenance(tmp_path):
    from undercurrent.http import FetchRecord
    from undercurrent.sources import comtrade

    comtrade.CACHE_DIR = tmp_path
    try:
        rec = FetchRecord(url="u", final_url="u", status=200, retrieved_at="2099-01-01T00:00:00Z", sha256="abc", bytes=3, content_type=None)
        comtrade._cache_put("https://x/y?a=1", [{"k": 1}], rec)
        comtrade._cache_put("https://x/y?a=2", [], rec)  # empty answers are never cached
        data, hit = comtrade._cache_get("https://x/y?a=1")
        assert data == [{"k": 1}] and hit.sha256 == "abc" and hit.retrieved_at == rec.retrieved_at and hit.cached_at
        assert comtrade._cache_get("https://x/y?a=2") is None
    finally:
        comtrade.CACHE_DIR = None


def test_fdic_helpers():
    from undercurrent.sources import fdic

    assert fdic._q("20260930") == "2026-Q3" and fdic._q("20260331") == "2026-Q1"
    assert fdic._unrealized({"SCHF": 90, "SCHA": 100, "SCAF": 45, "SCAA": 50}) == -15
    assert fdic._unrealized({"SCHF": 90, "SCHA": 100, "SCAF": None, "SCAA": 50}) is None
