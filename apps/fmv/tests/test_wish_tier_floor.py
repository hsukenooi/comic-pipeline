"""BUI-1497: the 0.80 x fmv_high minimum bid for Must-Have and Want books."""
from __future__ import annotations

import pytest

import fmv_math as fm
import fmv_runner


def _row(wish_tier="want", **fmv):
    base = {"fmv_low": 60, "fmv_high": 100, "median": 70, "max_bid": 60,
            "bid_basis": "high", "grade_confidence": "high"}
    return {"input": {"title": "Batman", "issue": "227", "wish_tier": wish_tier},
            "source": "fresh", "fmv": {**base, **fmv}}


def _bid(row):
    fmv_runner._apply_wish_tier_floor(row)
    return row["fmv"]["max_bid"], row["fmv"].get("default_max_bid")


@pytest.mark.parametrize("tier", ["must_have", "want"])
def test_wanted_book_gets_the_floor(tier):
    assert _bid(_row(tier)) == (80, 60)


@pytest.mark.parametrize("tier", ["fill_in", None, "grail", ["want"]])
def test_other_tiers_keep_todays_bid(tier):
    assert _bid(_row(tier)) == (60, None)


def test_floor_never_lowers_a_bid():
    assert _bid(_row(max_bid=90, bid_basis="median")) == (90, None)


def test_floor_lifts_a_median_bid_and_drops_the_median_label():
    row = _row(max_bid=70, bid_basis="median")
    assert _bid(row) == (80, 70)
    assert row["fmv"]["bid_basis"] == "high"


@pytest.mark.parametrize("grade_confidence", ["medium-low", "low", "garbage", 3])
def test_shaky_photo_grade_gets_no_floor(grade_confidence):
    assert _bid(_row(grade_confidence=grade_confidence)) == (60, None)


@pytest.mark.parametrize("grade_confidence", ["high", "medium", None, ""])
def test_solid_or_absent_photo_grade_gets_the_floor(grade_confidence):
    assert _bid(_row(grade_confidence=grade_confidence)) == (80, 60)


@pytest.mark.parametrize("fmv", [
    {"flag_reason": "one_sided"}, {"graded": True}, {"cgc_proxy": True},
    {"ledger_advisory": True}, {"max_bid": None}, {"fmv_high": None},
])
def test_rows_without_their_own_raw_band_are_left_alone(fmv):
    row = _row(**fmv)
    before = dict(row["fmv"])
    fmv_runner._apply_wish_tier_floor(row)
    assert row["fmv"] == before


def test_row_without_an_fmv_is_left_alone():
    fmv_runner._apply_wish_tier_floor({"input": {"wish_tier": "want"}, "fmv": None})


def test_floor_never_passes_fmv_high():
    # clean_round(0.80 x 3) is 0 and clean_round(0.80 x 4) is 5, above the band.
    assert fm.wish_tier_floor("want", 4, None) == 4


def test_real_thin_pool_with_a_solid_photo_grade():
    comps = [{"price": p, "grade": 8.0, "product_id": str(p), "title": ""} for p in (60, 100, 140)]
    fmv = fm.compute_fmv(comps, 8.0, grade_confidence="high")
    assert fmv["bid_factor"] == 0.70
    row = {"input": {"wish_tier": "must_have"}, "fmv": fmv}
    assert _bid(row) == (fm.clean_round(0.80 * fmv["fmv_high"]), fm.clean_round(0.70 * fmv["fmv_high"]))


def test_brief_and_table_show_both_bids(capsys):
    row = _row("must_have")
    fmv_runner._apply_wish_tier_floor(row)
    brief = fmv_runner._brief_row(row)
    assert (brief["max_bid"], brief["default_max_bid"], brief["wish_tier"]) == (80, 60, "must_have")
    fmv_runner._print_table([row])
    assert "$80 must-have ($60)" in capsys.readouterr().out


def test_input_summary_carries_the_tier():
    assert fmv_runner._input_summary({"wish_tier": "want"}) == {"wish_tier": "want"}


def test_raised_row_no_longer_reads_as_cut():
    row = _row(bid_factor=0.60, confidence="LOW", n=3)
    assert "haircut" in fmv_runner._provenance(row)
    fmv_runner._apply_wish_tier_floor(row)
    assert "haircut" not in fmv_runner._provenance(row)
