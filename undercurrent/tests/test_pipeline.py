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
