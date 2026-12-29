"""watchlist_browse: rows match the Trading reader's shape, gaps are never silent (BUI-1482)."""
import pytest

import ebay_watchlist as ew
import watchlist_browse as wb

AUCTION = {"title": "X-Men #1", "buyingOptions": ["AUCTION"], "itemEndDate": "2026-12-30T03:00:00.000Z",
           "currentBidPrice": {"value": "31.00"}, "price": {"value": "99.00"}, "bidCount": 4,
           "seller": {"username": "shop"}}
BIN = {"title": "Hulk #181", "buyingOptions": ["FIXED_PRICE", "BEST_OFFER"], "price": {"value": "1200.00"},
       "seller": {"username": "shop2"}}


@pytest.fixture
def browse(monkeypatch):
    answers, tokens = {}, []
    monkeypatch.setattr(wb, "load_config", lambda: ("id", "secret", "https://base"))

    def token(*a, force_refresh=False):
        tokens.append(force_refresh)
        return "fresh" if force_refresh else "cached"
    monkeypatch.setattr(wb, "get_token", token)
    monkeypatch.setattr(wb, "fetch_item_with_status", lambda i, tok, base: answers[i](tok)
                        if callable(answers[i]) else answers[i])
    return answers, tokens


def test_rows_keep_order_and_shape(browse):
    browse[0].update({"1": (BIN, 200), "2": (AUCTION, 200)})
    rows, missing = wb.fetch_rows(["2", "1", "2"])
    assert missing == []
    assert rows[0] == {"item_id": "2", "title": "X-Men #1", "listing_type": "Auction",
                       "end_time": "2026-12-30T03:00:00.000Z", "current_price": "31.0", "bid_count": 4,
                       "seller": "shop", "url": "https://www.ebay.com/itm/2"}
    assert rows[1]["listing_type"] == "FixedPriceItem" and rows[1]["current_price"] == "1200.0"
    assert rows[1]["bid_count"] is None and rows[1]["end_time"] is None


def test_auction_with_no_bids_uses_the_start_price(browse):
    browse[0]["1"] = ({**AUCTION, "currentBidPrice": None, "bidCount": 0}, 200)
    assert wb.fetch_rows(["1"])[0][0]["current_price"] == "99.0"


def test_auction_without_a_bid_count_has_zero_bids(browse):
    browse[0]["1"] = ({k: v for k, v in AUCTION.items() if k != "bidCount"}, 200)
    assert wb.fetch_rows(["1"])[0][0]["bid_count"] == 0


def test_live_buy_it_now_without_an_end_time_is_kept(browse):
    browse[0]["1"] = (BIN, 200)
    assert len(ew.filter_items(wb.fetch_rows(["1"])[0], "bin")) == 1


def test_gone_listings_are_named(browse):
    browse[0].update({"1": (AUCTION, 200), "2": (None, 404), "3": (None, 400)})
    rows, missing = wb.fetch_rows(["1", "2", "3"])
    assert [r["item_id"] for r in rows] == ["1"] and missing == ["2", "3"]


@pytest.mark.parametrize("status", [None, 429, 500, 200])
def test_any_other_failure_stops_the_read(browse, status):
    browse[0].update({"1": (AUCTION, 200), "2": (None, status)})
    with pytest.raises(wb.BrowseError, match="1 of 2"):
        wb.fetch_rows(["1", "2"])


def test_expired_token_is_refreshed_once(browse):
    answers, tokens = browse
    answers["1"] = lambda tok: (AUCTION, 200) if tok == "fresh" else (None, 401)
    assert len(wb.fetch_rows(["1"])[0]) == 1 and tokens == [False, True]
    answers["1"] = (None, 401)
    with pytest.raises(wb.BrowseError):
        wb.fetch_rows(["1"])


def test_nothing_watched_makes_no_call(monkeypatch):
    monkeypatch.setattr(wb, "load_config", lambda: pytest.fail("called"))
    assert wb.fetch_rows([]) == ([], [])
