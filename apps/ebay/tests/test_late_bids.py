"""ebay-late-bids (BUI-1656)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import late_bids as lb

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)


def row(item_id="1", minutes=300.0, **kw):
    return {"item_id": item_id, "title": "X-Men", "issue": "99", "certifier": "none",
            "low": 60.0, "high": 100.0, "listing_type": "Auction", "final_status": None,
            "end_date": (NOW + timedelta(minutes=minutes)).isoformat(), **kw}


def go(rows, path, *, item=None, status=200, search=None):
    calls = []

    def fetch(i):
        calls.append(i)
        return ({"bidCount": 4, "currentBidPrice": {"value": "61"}} if item is None else item or None,
                status)
    counts = lb.run({"priced_auctions": {"rows": rows}}, NOW, path, fetch=fetch,
                    search=search or (lambda w: [{"item_id": "1"}, {"item_id": "9"}]))
    return counts, calls


def saved(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


@pytest.mark.parametrize("minutes,mark", [
    (361, None), (360, 360), (61, 360), (60, 60), (16, 60), (15, 15), (1, 15)])
def test_each_mark_has_its_own_window(minutes, mark):
    assert lb.due_mark(NOW + timedelta(minutes=minutes), NOW) == mark


@pytest.mark.parametrize("change", [
    {"high": 49.0}, {"high": None}, {"certifier": "cgc"}, {"listing_type": "BIN"},
    {"final_status": "sold"}, {"end_date": None}, {"minutes": -1}])
def test_other_auctions_are_left_alone(change):
    assert lb.watched({"priced_auctions": {"rows": [row(**change)]}}, NOW) == []


def test_saves_once_per_mark_and_once_per_book(tmp_path):
    p = tmp_path / "new" / "x.jsonl"
    assert go([row()], p) == ({"watched": 1, "bids": 1, "copies": 1}, ["1"])
    assert go([row()], p) == ({"watched": 1, "bids": 0, "copies": 0}, [])
    assert go([row(minutes=50)], p)[0]["bids"] == 1
    bid, copies, later = saved(p)
    assert (bid["mark"], bid["bidCount"], later["mark"]) == (360, 4, 60)
    assert [c["item_id"] for c in copies["copies"]] == ["9"]  # not the auction itself


def test_a_failed_lookup_saves_nothing_and_stops_the_run(tmp_path):
    p = tmp_path / "x.jsonl"
    with pytest.raises(lb.EbayFailed):
        go([row(), row("2")], p, item={}, status=429)
    assert not p.exists()


def test_a_removed_listing_does_not_stop_the_run(tmp_path):
    counts, calls = go([row(), row("2")], tmp_path / "x.jsonl", item={}, status=404)
    assert calls == ["1", "2"] and counts["bids"] == 0


def test_searches_are_bounded_per_run(tmp_path):
    rows = [row(str(i), minutes=5000) for i in range(9)]
    assert go(rows, tmp_path / "x.jsonl")[0]["copies"] == lb.MAX_SEARCHES


def test_a_half_written_line_is_ignored(tmp_path):
    p = tmp_path / "x.jsonl"
    go([row()], p)
    p.write_text(p.read_text() + '{"kind": "bi\n')
    assert go([row()], p)[1] == []


def test_the_real_search_returns_copies_and_reports_a_failure(monkeypatch):
    import ebay_fetch
    monkeypatch.setattr(lb, "load_config", lambda: ("a", "b", "https://x"))
    monkeypatch.setattr(lb, "get_token", lambda *a: "t")
    monkeypatch.setattr(ebay_fetch.time, "sleep", lambda s: None)

    class Resp:
        text, headers = "", {}

        def __init__(self, code):
            self.status_code = code

        def json(self):
            return {"itemSummaries": [{"itemId": "v1|9|0", "title": "X-Men 99"}], "total": 1}

    monkeypatch.setattr(ebay_fetch.requests, "get", lambda *a, **k: Resp(200))
    _, search = lb._ebay()
    assert [c["item_id"] for c in search("X-Men 99")] == ["9"]
    monkeypatch.setattr(ebay_fetch.requests, "get", lambda *a, **k: Resp(500))
    with pytest.raises(lb.EbayFailed):
        search("X-Men 99")
