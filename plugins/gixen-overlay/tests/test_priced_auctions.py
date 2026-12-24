"""BUI-1638: every priced auction, its final price, and the live test."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

FMV_SRC = Path(__file__).resolve().parents[3] / "apps" / "fmv" / "src"
URL = "/api/comics/priced-auctions"
NOW = datetime.now(timezone.utc)


def iso(**ago):
    return (NOW - timedelta(**ago)).isoformat()


def _row(item_id="111111", **kw):
    return {"item_id": item_id, "run_id": "a", "comic_id": 1, "fmv_id": 2, "grade": 6.0,
            "low": 40, "high": 60, "median": 50, "comps": 5, "confidence": "high",
            "source": "fresh", "seller": "shop", "listing_type": "Auction",
            "end_date": iso(hours=-2), **kw}


def _log(api, *rows):
    r = api.post(URL, json={"auctions": list(rows)})
    assert r.status_code == 200, r.text
    return r.json()


def _final(api, item_id="111111", price=50.0, **kw):
    body = {"item_id": item_id, "final_status": "sold", "final_price": price,
            "final_checked_at": iso(), **kw}
    return api.post(URL + "/items", json={"items": [body]})


def _report(api, **params):
    r = api.get("/api/comics/accuracy", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_scores_an_auction_that_had_no_bid(api):
    assert _log(api, _row()) == {"logged": 1, "duplicates": 0}
    assert _report(api)["priced_auctions"]["scored"]["n"] == 0
    assert _final(api).json() == {"updated": 1, "ignored": 0}
    rep = _report(api, include_rows="true")
    assert rep["overall"]["n"] == 0  # no bid, so the bid report is unchanged
    live = rep["priced_auctions"]
    assert (live["tracked"], live["scored"]["n"], live["scored"]["in_band_pct"]) == (1, 1, 100)
    assert live["rows"][0]["price"] == 50 and live["rows"][0]["seller"] == "shop"
    assert rep["target"]["in_band_pct"] == 50


def test_a_repeat_is_not_logged_twice_but_a_new_range_is(api):
    _log(api, _row())
    assert _log(api, _row(run_id="b")) == {"logged": 0, "duplicates": 1}
    assert _log(api, _row(run_id="c", high=80))["logged"] == 1
    _final(api, price=75)
    assert _report(api)["priced_auctions"]["scored"]["in_band_pct"] == 100  # the last range


def test_a_range_shown_after_the_end_does_not_count(api):
    _log(api, _row())
    _log(api, _row(run_id="b", high=80, end_date=iso(hours=1)))
    assert _report(api)["priced_auctions"]["tracked"] == 0


def test_a_lot_is_left_out_but_a_corrected_book_is_not(api):
    _log(api, _row(), _row(comic_id=2))
    _log(api, _row("222222"))
    _log(api, _row("222222", run_id="b", comic_id=3))
    live = _report(api)["priced_auctions"]
    assert (live["lots_left_out"], live["tracked"]) == (1, 1)


def test_refusals_count_and_are_not_scored(api):
    _log(api, _row(), _row("222222", low=None, high=None, flag_reason="too_wide"),
         _row("333333", certifier="cgc"), _row("444444", listing_type="BIN"),
         _row("555555", source="skipped_hand_priced"))
    for item in ("111111", "222222", "333333", "444444", "555555"):
        _final(api, item)
    live = _report(api)["priced_auctions"]
    assert (live["tracked"], live["refused_pct"], live["scored"]["n"]) == (2, 50, 1)


def test_a_range_from_zero_is_a_range_not_a_refusal(api):
    _log(api, _row(low=0, high=5))
    _final(api, price=4)
    live = _report(api)["priced_auctions"]
    assert (live["refused_pct"], live["scored"]["in_band_pct"]) == (0, 100)


@pytest.mark.parametrize("low,high,hits,meets", [
    (43, 57, 5, True), (43, 57, 8, False), (30, 70, 5, False)])
def test_target_needs_both_the_share_and_the_width(api, low, high, hits, meets):
    for i in range(10):
        _log(api, _row(f"10000{i}", low=low, high=high))
        _final(api, f"10000{i}", 50 if i < hits else 200)
    assert _report(api)["priced_auctions"]["scored"]["meets_target"] is meets


def test_pending_can_add_running_auctions(api):
    _log(api, _row(end_date="2999-01-01T00:00:00+00:00"))
    assert api.get(URL + "/pending").json()["count"] == 0
    (item,) = api.get(URL + "/pending?running=true").json()["items"]
    assert item["over"] is False


def test_pending_lists_ended_and_unknown_end_only(api):
    _log(api, _row("111111", end_date=iso(hours=-2)), _row("222222", end_date=None))
    items = api.get(URL + "/pending").json()["items"]
    assert [(i["item_id"], i["over"]) for i in items] == [("222222", False)]
    api.post(URL + "/items", json={"items": [{"item_id": "222222", "end_date": iso(hours=3)}]})
    items = api.get(URL + "/pending").json()["items"]
    assert [(i["item_id"], i["over"]) for i in items] == [("222222", True)]
    _final(api, "222222")
    assert api.get(URL + "/pending").json()["count"] == 0


def test_a_stored_final_price_never_changes(api):
    _log(api, _row())
    _final(api, price=50)
    assert _final(api, price=99).json() == {"updated": 0, "ignored": 1}
    assert _final(api, "999999").json() == {"updated": 0, "ignored": 1}
    assert _report(api, include_rows="true")["priced_auctions"]["rows"][0]["price"] == 50


@pytest.mark.parametrize("bad", [
    {"final_status": "sold"}, {"final_price": 5}, {"final_status": "unsold", "final_price": 5},
    {"final_status": "maybe"}, {"end_date": "soon"}])
def test_contradictory_finals_are_refused(api, bad):
    assert api.post(URL + "/items", json={"items": [{"item_id": "111111", **bad}]}).status_code == 422


def test_overdue_shows_a_stopped_collector(api):
    from gixen_overlay.priced_auctions import record_priced_auctions
    from server.db import write_transaction
    from server.main import _get_db_path
    with write_transaction(_get_db_path()) as conn:
        record_priced_auctions(conn, [{**_row(end_date=iso(days=5)), "certifier": "none",
                                       "label": "universal"}], NOW - timedelta(days=8))
    assert _report(api)["priced_auctions"]["overdue"] == 1


def test_comic_fmv_rows_are_accepted_by_the_real_route(api, monkeypatch):
    """The client's own payload against the real server (BUI-673)."""
    monkeypatch.syspath_prepend(str(FMV_SRC))
    sys.modules.pop("fmv_runner", None)
    import fmv_runner

    def post(url, json, timeout):
        return api.post(url.removeprefix("http://srv"), json=json)
    monkeypatch.setattr(fmv_runner.requests, "post", post)
    inp = {"item_id": "111111", "title": "X", "issue": "1", "grade": "6.0", "seller": "shop",
           "end_date": iso(hours=-2)}
    fmv = {"fmv_low": 40, "fmv_high": 60, "n": 5, "confidence": "high", "cv_pct": 10,
           "median": 50, "flag_reason": None}
    rows = [{"input": inp, "fmv": fmv, "source": "fresh", "comic_id": 1, "fmv_id": 2},
            {"input": {**inp, "item_id": "222222", "listing_type": "BIN"}, "fmv": fmv,
             "source": "fresh", "comic_id": 1, "fmv_id": 2},
            {"input": {**inp, "item_id": "333333"}, "fmv": None, "source": "error"},
            {"input": {"title": "no listing"}, "fmv": fmv, "source": "fresh"}]
    fmv_runner._record_priced_auctions("http://srv", rows, "run")
    monkeypatch.setattr(fmv_runner, "_PROBE_MODE", True)
    fmv_runner._record_priced_auctions("http://srv", [{**rows[0], "comic_id": 9}], "run2")
    _final(api)
    live = _report(api, include_rows="true")["priced_auctions"]
    assert [(r["item_id"], r["seller"], r["comic_id"]) for r in live["rows"]] == [
        ("111111", "shop", 1)]
