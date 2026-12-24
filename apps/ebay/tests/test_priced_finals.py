"""BUI-1638: the free final-price collector. Every lookup is mocked."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import priced_finals as pf
from ebay_bid_status import SourceUnavailable

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
ID = "111111111111"


def iso(hours_ago):
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def row(item_id=ID, over=True, end=5.0, first=48.0, **kw):
    return {"item_id": item_id, "over": over, "end_date": iso(end) if end else None,
            "first_priced_at": iso(first), **kw}


def item(price="50.00", bids=4, end=5.0, options=("AUCTION",), currency="USD", **kw):
    return {"itemId": f"v1|{ID}|0", "title": "ASM #50", "buyingOptions": list(options),
            "currentBidPrice": {"value": price, "currency": currency}, "bidCount": bids,
            "seller": {"username": "shop"}, "itemEndDate": iso(end), **kw}


def run(rows, browse=(None, 404), bid=None):
    posts, asked = [], []

    def bids(item_id):
        asked.append(item_id)
        if isinstance(bid, Exception):
            raise bid
        return bid
    counts = pf.collect(lambda path: {"items": rows}, lambda path, body: posts.extend(body["items"]),
                        NOW, browse=lambda i: browse, bids=bids)
    return counts, posts, asked


def bid(price=61.0, resolved=True, currency="USD"):
    return {"resolved": resolved, "status": None, "final_price": price, "currency": currency}


@pytest.mark.parametrize("listing,status,price", [
    (item(), "sold", 50.0),
    (item(bids=0), "unsold", None),
    (item(reservePriceMet=False), "unsold", None),
    (item(end=30.0), "unsold", None),                       # the seller ended it early
    (item(currency="GBP"), "unknown", None),
    (item(options=("FIXED_PRICE",)), "not_auction", None),
])
def test_browse_settles_an_ended_listing(listing, status, price):
    counts, (got,), asked = run([row()], browse=(listing, 200))
    assert (got["final_status"], got.get("final_price")) == (status, price)
    assert got["final_checked_at"] == NOW.isoformat()
    assert counts["priced_settled"] == 1 and not asked


def test_a_running_auction_gets_only_its_facts():
    counts, posts, asked = run([row(over=False, end=None)], browse=(item(end=-20.0), 200))
    assert posts == [{"item_id": ID, "seller": "shop", "listing_type": "Auction",
                      "end_date": iso(-20.0)}]
    assert counts["priced_settled"] == 0 and not asked


@pytest.mark.parametrize("answer,status,price", [
    (bid(), "sold", 61.0),
    (bid(price=None), "unsold", None),
    (bid(currency="GBP"), "unknown", None),
])
def test_the_bid_record_answers_when_browse_no_longer_can(answer, status, price):
    _, (got,), asked = run([row()], bid=answer)
    assert (got["final_status"], got.get("final_price"), asked) == (status, price, [ID])


def test_a_bid_on_an_auction_not_known_to_be_over_is_never_a_final_price():
    counts, posts, asked = run([row(over=False, end=None)], bid=bid())
    assert not posts and not asked and counts["priced_failed"] == 0


@pytest.mark.parametrize("browse,answer", [
    ((None, 500), bid()),                                   # Browse is down, not 404
    ((None, 404), bid(resolved=False)),
    ((None, 404), SourceUnavailable("scope")),
])
def test_a_failed_lookup_stores_nothing(browse, answer):
    counts, posts, _ = run([row()], browse=browse, bid=answer)
    assert not posts and counts["priced_failed"] == 1


def test_gives_up_after_the_window():
    _, (got,), _ = run([row(first=81 * 24)], bid=bid(resolved=False))
    assert got["final_status"] == "unknown"


def test_ended_listings_come_first_and_the_scan_is_bounded(monkeypatch):
    monkeypatch.setattr(pf, "MAX_CHECKS", 1)
    _, (got,), _ = run([row("222222222222", over=False, end=None), row()], bid=bid())
    assert got["item_id"] == ID


def test_nothing_pending_needs_no_credentials():
    assert pf.collect(lambda p: {"items": []}, None, NOW)["priced_pending"] == 0


def _collect(browse, archive):
    return pf.collect(lambda p: {"items": [row(over=False, end=-20.0)]}, lambda p, b: None, NOW,
                      browse=lambda i: browse, bids=None, archive=archive)


def test_a_running_auctions_details_are_saved_each_scan(tmp_path):
    out = tmp_path / "new" / "listings.jsonl"
    for price in ("10.00", "25.00"):
        _collect((item(price=price, end=-20.0), 200), out)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["item"]["currentBidPrice"]["value"] for r in rows] == ["10.00", "25.00"]
    assert (rows[0]["item_id"], rows[0]["seen_at"]) == (ID, NOW.isoformat())


def test_an_unwritable_archive_costs_only_the_archive(tmp_path, capsys):
    counts = _collect((item(end=-20.0), 200), tmp_path)  # a folder, not a file
    assert counts["priced_failed"] == 0 and "not saved" in capsys.readouterr().err


def test_a_failed_lookup_saves_no_details(tmp_path):
    _collect((None, 404), tmp_path / "x.jsonl")
    assert not (tmp_path / "x.jsonl").exists()


def test_unknown_end_times_come_before_running_auctions(monkeypatch):
    monkeypatch.setattr(pf, "MAX_CHECKS", 1)
    _, (got,), _ = run([row("222222222222", over=False, end=-20.0), row(over=False, end=None)],
                       browse=(item(end=-20.0), 200))
    assert got["item_id"] == ID
