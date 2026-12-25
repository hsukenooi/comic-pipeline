"""Tests for slab_finals.py (BUI-1563). Every lookup is mocked: no test, and no
run while building this, called sold-comps.com or eBay."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import requests

import slab_alerts as sa
import slab_finals as sf
import sold_comps

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
ID = "111111111111"


def row(item_id=ID, ended_hours_ago=5.0, **kw):
    end = NOW - timedelta(hours=ended_hours_ago)
    return {"item_id": item_id, "comic_id": 7, "listing_type": "Auction",
            "last_alerted_at": "2026-12-23T12:00:00+00:00", "alerted_max_bid": 400,
            "end_date": end.isoformat().replace("+00:00", "Z"),
            "final_price": None, "final_checked_at": None, **kw}


def browse_item(price="350.00", bids=9, end=None, **kw):
    return {"itemId": f"v1|{ID}|0", "title": "ASM #23 CGC 6.5", "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": price, "currency": "USD"}, "bidCount": bids,
            "itemEndDate": end or row()["end_date"], **kw}


def sold_item(item_id=ID, price="$350.00", **kw):
    return {"itemId": item_id, "title": "ASM #23 CGC 6.5", "listingType": "sold",
            "soldPrice": price, "soldCurrency": "USD", "endedAt": "2026-12-24", **kw}


def record(rows, *, sold=None, browse=None, max_lookups=10, dry_run=False):
    posts, calls = [], []

    def source(name, answer):
        def look(r):
            calls.append((name, r["item_id"]))
            return answer
        return look
    counts = sf.record_finals(rows, NOW, max_lookups=max_lookups, dry_run=dry_run,
                              post=posts.extend, sold=source("sold", sold or (None, True)),
                              browse=source("browse", browse or (None, True)))
    return counts, posts, calls


# --- which auctions ----------------------------------------------------------


@pytest.mark.parametrize("r,due", [
    (row(), True),
    (row(ended_hours_ago=-1), False),                          # still running
    (row(listing_type="BIN"), False),
    (row(last_alerted_at=None), False),
    (row(alerted_max_bid=None), False),
    (row(end_date=None), False),
    (row(final_price=350.0), False),
    (row(final_checked_at=NOW.isoformat()), True),             # checked too soon to settle
    (row(ended_hours_ago=30, final_checked_at=(NOW - timedelta(hours=1)).isoformat()), False),
    (row(ended_hours_ago=24 * 15), False),
])
def test_pending(r, due):
    assert bool(sf.pending([r], NOW)) is due


def test_pending_takes_never_checked_first_then_oldest():
    rows = [row("1", 20, final_checked_at=(NOW - timedelta(hours=12)).isoformat()),
            row("2", 3), row("3", 9)]
    assert [r["item_id"] for r in sf.pending(rows, NOW)] == ["3", "2", "1"]


# --- sources -----------------------------------------------------------------


@pytest.mark.parametrize("item,price", [
    (browse_item(), 350.0),
    (browse_item(bids=0), None),                               # opening price, unsold
    (browse_item(reservePriceMet=False), None),
    (browse_item(reservePriceMet=True), 350.0),
    (browse_item(end=(NOW + timedelta(hours=1)).isoformat()), None),
    (browse_item(end=(NOW - timedelta(hours=9)).isoformat()), None),  # ended early
    (browse_item(currentBidPrice={"value": "350", "currency": "GBP"}), None),
    ({"itemId": f"v1|{ID}|0"}, None),
])
def test_browse_price_only_from_a_proven_sale(item, price):
    assert sf.browse_price(item, row(), NOW) == price


@pytest.mark.parametrize("items,price", [
    ([sold_item("222222222222", "$9.00"), sold_item()], 350.0),
    ([sold_item("222222222222")], None),                       # never a near match
    ([sold_item(bestOfferAccepted=True)], None),               # list price, not paid
    ([sold_item(soldCurrency="GBP")], None),
    ([], None),
])
def test_fetch_sold_item_matches_the_exact_id(monkeypatch, tmp_path, items, price):
    seen = []

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"items": items}
    monkeypatch.setattr(sold_comps, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(sold_comps.requests, "get", lambda url, **k: seen.append(url) or Resp())
    assert sold_comps.fetch_sold_item(ID, "k") == price
    assert len(seen) == 1 and f"keyword={ID}" in seen[0]


def test_sold_source_stops_after_a_transport_failure(monkeypatch):
    calls = []

    def down(item_id, key):
        calls.append(item_id)
        raise requests.ConnectionError("down")
    monkeypatch.setenv("SOLD_COMPS_KEY", "k")
    monkeypatch.setattr(sold_comps, "fetch_sold_item", down)
    look = sf.sold_source()
    assert look(row("1")) == look(row("2")) == (None, False)
    assert calls == ["1"]


def test_sold_source_bad_response_is_one_item_only(monkeypatch):
    def fetch(item_id, key):
        if item_id == "1":
            raise sold_comps.SoldCompsError("shape")
        return 350.0
    monkeypatch.setenv("SOLD_COMPS_KEY", "k")
    monkeypatch.setattr(sold_comps, "fetch_sold_item", fetch)
    look = sf.sold_source()
    assert look(row("1")) == (None, True) and look(row("2")) == (350.0, True)


def test_sold_source_without_a_key_does_not_exit(monkeypatch):
    def no_key():
        raise SystemExit(2)
    monkeypatch.setattr(sold_comps, "load_sold_comps_key", no_key)
    assert sf.sold_source()(row()) == (None, False)


@pytest.mark.parametrize("answer,expected", [
    ((browse_item(), 200), (350.0, True)), ((None, 404), (None, True)),
    ((None, 500), (None, False)), ((None, None), (None, False)),
])
def test_browse_source(monkeypatch, answer, expected):
    monkeypatch.setattr(sf, "load_config", lambda: ("a", "b", "http://ebay"))
    monkeypatch.setattr(sf, "get_token", lambda *a: "tok")
    monkeypatch.setattr(sf, "fetch_item_with_status", lambda *a: answer)
    assert sf.browse_source(NOW)(row()) == expected


# --- recording ---------------------------------------------------------------


@pytest.mark.parametrize("price,below", [(399.99, 1), (400.0, 0), (650.0, 0)])
def test_sold_price_is_stored_without_browse(price, below):
    counts, posts, calls = record([row()], sold=(price, True))
    assert posts == [{"item_id": ID, "final_price": price, "final_checked_at": NOW.isoformat()}]
    assert (counts["final_known"], counts["ended_below_max"]) == (1, below)
    assert calls == [("sold", ID)]


def test_browse_is_the_fallback():
    counts, posts, calls = record([row()], browse=(350.0, True))
    assert posts[0]["final_price"] == 350.0 and counts["ended_below_max"] == 1
    assert [c[0] for c in calls] == ["sold", "browse"]


def test_neither_source_has_it_stores_null():
    counts, posts, _ = record([row()])
    assert posts[0]["final_price"] is None and posts[0]["final_checked_at"]
    assert counts["final_known"] == counts["ended_below_max"] == 0


@pytest.mark.parametrize("answers", [{"browse": (None, False)}, {"sold": (None, False)}])
def test_failed_lookup_stays_unchecked(answers):
    """One source down and no price from the other proves nothing."""
    counts, posts, _ = record([row()], **answers)
    assert posts == [] and counts["final_failed"] == 1


def test_default_is_browse_only_and_capped(monkeypatch):
    monkeypatch.delenv("SLAB_ALERT_MAX_FINAL_LOOKUPS", raising=False)
    default = sa.config()["max_final_lookups"]
    assert default == 0
    rows = [row(str(i)) for i in range(sf.MAX_CHECKS + 5)]
    counts, posts, calls = record(rows, max_lookups=default)
    assert [c[0] for c in calls] == ["browse"] * sf.MAX_CHECKS == ["browse"] * 10
    assert len(posts) == 10 and counts["final_pending"] == 15


@pytest.mark.parametrize("paid,checked", [(2, 2), (10, 10), (99, 10)])
def test_paid_lookups_are_capped(paid, checked):
    _, posts, calls = record([row(str(i)) for i in range(15)], max_lookups=paid)
    assert len(posts) == checked
    assert [c[0] for c in calls] == ["sold", "browse"] * checked


def test_paid_setting_above_the_cap_is_an_error(monkeypatch):
    monkeypatch.setenv("SLAB_ALERT_MAX_FINAL_LOOKUPS", "11")
    with pytest.raises(sa.SlabAlertError):
        sa.config()


def test_dry_run_and_old_server_look_up_nothing(capsys):
    counts, posts, calls = record([row()], dry_run=True)
    assert (posts, calls, counts["final_pending"]) == ([], [], 1)
    old = {k: v for k, v in row().items() if not k.startswith("final_")}
    counts, posts, calls = record([old])
    assert (posts, calls) == ([], []) and "deploy it" in capsys.readouterr().err


# --- scan wiring ---------------------------------------------------------------


@pytest.fixture
def scan(monkeypatch, tmp_path):
    monkeypatch.setenv("COMICS_SERVER_URL", "http://srv")
    monkeypatch.setenv("SLAB_ALERT_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(sa, "_lock", lambda path: None)
    monkeypatch.setattr(sa.slab_deals, "_health_gate", lambda base: None)
    monkeypatch.setattr(sa, "check_price_key", lambda: None)
    monkeypatch.setattr(sa, "_get", lambda base, path, params=None:
                        {"items": []} if path.endswith("slab-watch") else {"copies": [row()]})
    monkeypatch.setattr(sf, "browse_source", lambda now: lambda r: (None, True))
    posts = []
    monkeypatch.setattr(sa, "_post", lambda base, path, body: posts.append(body) or {})

    def run(dry_run=False):
        out = []
        return sa.scan(dry_run=dry_run, now=NOW, fmv=lambda rows, probe: {},
                       out=out.append), out, posts
    return run


def test_scan_logs_final_counts(scan, monkeypatch):
    monkeypatch.setenv("SLAB_ALERT_MAX_FINAL_LOOKUPS", "10")
    monkeypatch.setattr(sf, "sold_source", lambda: lambda r: (350.0, True))
    summary, out, posts = scan()
    assert summary["final_known"] == summary["ended_below_max"] == 1
    assert '"final_known": 1' in out[-1] and '"ended_below_max": 1' in out[-1]
    assert posts[-1]["copies"][0]["final_price"] == 350.0
    assert sa.partial_problems(summary) == []


def test_scan_survives_a_final_price_crash(scan, monkeypatch, capsys):
    def boom(r):
        raise RuntimeError("boom")
    monkeypatch.setattr(sf, "browse_source", lambda now: boom)
    summary, out, posts = scan()
    assert summary["final_known"] == 0 and posts == [] and out
    assert "final prices not recorded" in capsys.readouterr().err
    assert sa.partial_problems(summary) == []


def test_scan_at_the_default_makes_no_paid_lookup(scan, monkeypatch):
    def paid(r):
        raise AssertionError("paid lookup at the default setting")
    monkeypatch.setattr(sf, "sold_source", lambda: paid)
    monkeypatch.setattr(sf, "browse_source", lambda now: lambda r: (350.0, True))
    summary, _, posts = scan()
    assert summary["final_known"] == 1 and posts[-1]["copies"][0]["final_price"] == 350.0


def test_dry_run_scan_makes_no_lookup(scan, monkeypatch):
    def paid(r):
        raise AssertionError("paid lookup on a dry run")
    monkeypatch.setenv("SLAB_ALERT_MAX_FINAL_LOOKUPS", "10")
    monkeypatch.setattr(sf, "sold_source", lambda: paid)
    monkeypatch.setattr(sf, "browse_source", lambda now: paid)
    summary, _, posts = scan(dry_run=True)
    assert summary["final_pending"] == 1 and posts == []
