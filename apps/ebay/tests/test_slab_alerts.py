"""Tests for slab_alerts.py (BUI-1419): pricing, gates, seen-set, Telegram,
and the scan wiring with every network edge faked."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import ebay_fetch
import slab_alerts as sa

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
CFG = {"margin": 0.10, "tax_rate": 0.0, "default_shipping": 15.0, "max_books": 0,
       "max_item_fetches": 40}
BOOK = {"comic_id": 7, "title": "Amazing Spider-Man", "issue": "23", "year": 1965,
        "min_grade": 6.0, "ceiling": 1500.0, "wish_tier": "must_have"}


def summary(item_id="111111111111", title="Amazing Spider-Man #23 CGC 6.5 1965",
            price="900.00", options=("FIXED_PRICE",), ship="10.00", end=None):
    raw = {"itemId": f"v1|{item_id}|0", "title": title, "buyingOptions": list(options),
           "price": {"value": price, "currency": "USD"},
           "seller": {"username": "s1"}}
    if ship is not None:
        raw["shippingOptions"] = [{"shippingCost": {"value": ship, "currency": "USD"}}]
    if end:
        raw["itemEndDate"] = end
        raw["currentBidPrice"] = {"value": price, "currency": "USD"}
    return ebay_fetch.parse_item_summary(raw)


def full_item(returns=True, pct="99.9", score=900):
    return {"seller": {"feedbackPercentage": pct, "feedbackScore": score},
            "returnTerms": {"returnsAccepted": returns},
            "localizedAspects": [{"name": "Certification Number", "value": "123"}]}


def fmv(median=1200.0, conf="MEDIUM", flag=None, max_bid=1100):
    return {"median": median, "confidence": conf, "flag_reason": flag, "max_bid": max_bid}


ITEM_INPUT = {"item_id": "111111111111", "title": "Amazing Spider-Man", "issue": "23",
              "year": 1965, "grade": 6.5, "certifier": "cgc", "label": "universal"}


def error_row():
    """fmv_runner._graded_error_row with the BUI-536 fetch-err message."""
    return {"input": ITEM_INPUT, "fmv": None, "comp_count_total": 0, "queries_used": [],
            "db_row": None, "comic_id": None, "fmv_id": None, "source": "error",
            "breaker_tripped": False,
            "error": "fetch-err: all tiers failed; fmv DB row left untouched (BUI-536)"}


def advisory_row():
    """The graded BUI-663 advisory row (fmv_runner ~3180): the error row,
    re-sourced, with a priced band whose max_bid is withheld."""
    band = dict(fmv(conf="MEDIUM", max_bid=None), fmv_low=1000.0, fmv_high=1400.0,
                ledger_advisory=True, live_slab_count=0, ledger_slab_count=4)
    return {**error_row(), "fmv": band, "source": "ledger-advisory",
            "ledger_comic_id": 7, "ledger_rows": 4,
            "error": "fetch-err: all tiers failed; fmv DB row left untouched (BUI-536). "
                     "ADVISORY band priced from the SLAB comps ledger instead "
                     "(BUI-663/930): NOT a live price, NOT persisted, and it carries "
                     "NO max_bid."}


# --- parse + pricing -------------------------------------------------------


def test_summary_parse_tolerates_missing_fields():
    s = ebay_fetch.parse_item_summary({"itemId": "v1|123456|0"})
    assert s["shipping"] is None and s["best_offer"] is False
    s = summary(options=("FIXED_PRICE", "BEST_OFFER"), ship=None)
    assert s["best_offer"] and s["shipping"] is None
    bad = {"shippingOptions": [{"shippingCost": {"value": "x"}}, "junk",
                               {"shippingCost": {"value": "5", "currency": "GBP"}}]}
    assert ebay_fetch.summary_shipping_usd(bad) is None


def test_calculated_shipping_is_not_free():
    calc = {"shippingCostType": "CALCULATED",
            "shippingCost": {"value": "0.00", "currency": "USD"}}
    assert ebay_fetch.summary_shipping_usd({"shippingOptions": [calc]}) is None
    assert ebay_fetch.summary_shipping_usd({"shippingOptions": [
        calc, {"shippingCostType": "FIXED"},
        {"shippingCostType": "FIXED", "shippingCost": {"value": "12.50", "currency": "USD"}},
    ]}) == 12.5
    # a calculated-only copy falls back to the default shipping estimate
    raw = {"itemId": "v1|123456|0", "price": {"value": "100", "currency": "USD"},
           "shippingOptions": [calc]}
    s = ebay_fetch.parse_item_summary(raw)
    assert s["shipping"] is None
    assert sa.expected_price({"price": 100.0, "shipping": s["shipping"],
                              "listing_type": "BIN"}, CFG) == (115.0, 15.0)


def test_expected_price_bin_best_offer_tax_and_default_shipping():
    cfg = dict(CFG, tax_rate=0.10)
    assert sa.expected_price({"price": 100.0, "shipping": 10.0, "listing_type": "BIN"},
                             cfg) == (121.0, 10.0)
    assert sa.expected_price({"price": 100.0, "shipping": None, "best_offer": True,
                              "listing_type": "BIN"}, cfg) == (114.4, 15.0)
    # an auction's best_offer never scales its current bid
    assert sa.expected_price({"price": 100.0, "shipping": 0.0, "best_offer": True,
                              "listing_type": "Auction"}, CFG)[0] == 100.0
    assert sa.item_cap(121.0, 10.0, cfg) == 100.0


@pytest.mark.parametrize("row,ok", [
    (fmv(), True), (fmv(conf="MEDIUM-HIGH"), True), (fmv(conf="high"), True),
    (fmv(conf="MEDIUM-LOW"), False), (fmv(conf="LOW"), False), (fmv(conf=None), False),
    (fmv(flag="too_wide"), False), (fmv(median=None), False), (fmv(median=0), False),
    (fmv(max_bid=None), False), (dict(fmv(), ledger_advisory=True), False),
    (dict(fmv(max_bid=None), bin_listing=True), True),
    (dict(fmv(max_bid=None, conf="LOW"), bin_listing=True), False),
    (dict(fmv(max_bid=None), bin_listing=True, ledger_advisory=True), False),
    ({}, False),
])
def test_market_gate(row, ok):
    assert (sa.market_of(row)[0] is not None) is ok


def bin_row():
    """fmv_runner._graded_upsert_row for a BIN listing: `_apply_bin_rule` (R34)
    nulls max_bid and sets bin_listing; the band and confidence stand."""
    inp = dict(ITEM_INPUT, listing_type="BIN")
    band = dict(fmv(conf="MEDIUM", max_bid=None), fmv_low=1000.0, fmv_high=1400.0,
                graded=True, bin_listing=True)
    return {"input": inp, "fmv": band, "comp_count_total": 6, "queries_used": [],
            "db_row": {"id": 1}, "comic_id": 7, "fmv_id": 1, "source": "fresh",
            "breaker_tripped": False, "slab_comps": [], "comps_posted": 0}


def test_bin_row_is_priced_without_max_bid(monkeypatch):
    """BUI-1423: a real BIN row shape through run_fmv prices and alerts."""
    class P:
        returncode, stderr = 0, ""

    def run(cmd, **k):
        with open(cmd[cmd.index("--out") + 1], "w") as f:
            json.dump([bin_row()], f)
        return P()
    monkeypatch.setattr(sa.subprocess, "run", run)
    fmvs = sa.run_fmv([{"item_id": "111111111111"}], probe=False)
    assert sa.market_of(fmvs["111111111111"]) == (1200.0, "MEDIUM", None)
    c = {"item_id": "111111111111", "expected": 500.0, "ceiling": 1500.0,
         "price": 485.0, "ship_used": 15.0}
    assert sa.gate([c], fmvs, CFG) == [c] and c["market"] == 1200.0


@pytest.mark.parametrize("row", [advisory_row(), error_row(),
                                 dict(advisory_row(), fmv=dict(fmv(), ledger_advisory=False)),
                                 dict(error_row(), fmv=fmv())])
def test_degraded_fmv_rows_are_unpriced(row, monkeypatch, tmp_path):
    """Real comic-fmv row shapes through run_fmv: an advisory or error row
    exits 0 yet never prices, even when its band looks alertable."""
    class P:
        returncode, stderr = 0, ""

    def run(cmd, **k):
        out = cmd[cmd.index("--out") + 1]
        with open(out, "w") as f:
            json.dump([row], f)
        return P()
    monkeypatch.setattr(sa.subprocess, "run", run)
    fmvs = sa.run_fmv([{"item_id": "111111111111"}], probe=False)
    market, _conf, skip = sa.market_of(fmvs["111111111111"])
    assert market is None and skip.startswith("comic-fmv ")
    c = {"item_id": "111111111111", "expected": 10.0, "ceiling": 1500.0}
    assert sa.gate([c], fmvs, CFG) == [] and c["unpriced"] and c["fmv_failed"]


def test_good_fmv_row_prices(monkeypatch):
    good = {"input": ITEM_INPUT, "fmv": fmv(), "source": "fresh", "error": None}
    assert sa.market_of(sa.fmv_of_row(good))[0] == 1200.0


def test_failed_fmv_never_reads_cheap():
    c = {"item_id": "1", "expected": 10.0, "ceiling": 1500.0}
    assert sa.gate([c], {}, CFG) == []


def test_margin_gate_boundary():
    mk = lambda e: {"item_id": "1", "expected": e, "ceiling": 1500.0,  # noqa: E731
                    "ship_used": 0.0, "price": e}
    assert sa.gate([mk(1080.0)], {"1": fmv()}, CFG)[0]["discount"] == 0.1
    assert sa.gate([mk(1080.01)], {"1": fmv()}, CFG) == []
    assert sa.gate([mk(900.0)], {"1": fmv()}, dict(CFG, margin=0.3)) == []


# --- seen-set --------------------------------------------------------------


def test_needs_alert_rules():
    c = {"expected": 1000.0, "best_offer": False, "listing_type": "BIN"}
    assert sa.needs_alert(c, None, NOW)
    assert sa.needs_alert(c, {"last_alerted_at": None}, NOW)
    prev = {"last_alerted_at": "x", "alerted_expected": 1000.0,
            "alerted_best_offer": 0, "alerted_last_day": 0}
    assert not sa.needs_alert(c, prev, NOW)
    assert sa.needs_alert(dict(c, expected=990.0), prev, NOW)
    assert not sa.needs_alert(dict(c, expected=1010.0), prev, NOW)
    assert sa.needs_alert(dict(c, best_offer=True), prev, NOW)
    auction = dict(c, listing_type="Auction",
                   end_date=(NOW + timedelta(hours=5)).isoformat())
    assert sa.needs_alert(auction, prev, NOW)
    assert not sa.needs_alert(auction, dict(prev, alerted_last_day=1), NOW)
    far = dict(auction, end_date=(NOW + timedelta(days=3)).isoformat())
    assert not sa.needs_alert(far, prev, NOW)


def test_scan_book_ended_and_reseen():
    prev = {"222222222222": {"comic_id": 7, "ended_at": None},
            "111111111111": {"comic_id": 7, "ended_at": "2026-11-10T00:00:00Z"},
            "333333333333": {"comic_id": 8, "ended_at": None}}
    obs, elig, ended = sa.scan_book(BOOK, CFG, prev, NOW, search=lambda *a, **k: [summary()])
    assert [o["item_id"] for o in obs] == ["111111111111"]
    assert "ended_at" in obs[0] and obs[0]["ended_at"] is None
    assert ended == [{"item_id": "222222222222", "ended_at": NOW.isoformat()}]
    assert [e["item_id"] for e in elig] == ["111111111111"]


def test_scan_book_capped_search_ends_nothing(monkeypatch):
    monkeypatch.setattr(sa.slab_deals, "DEFAULT_MAX_RESULTS", 1)
    prev = {"222222222222": {"comic_id": 7, "ended_at": None}}
    _, _, ended = sa.scan_book(BOOK, CFG, prev, NOW, search=lambda *a, **k: [summary()])
    assert ended == []


def test_scan_book_grade_and_ceiling_filters():
    low = summary(title="Amazing Spider-Man #23 CGC 5.5 1965")
    pricey = summary("111111111112", price="1600.00")
    _, elig, _ = sa.scan_book(BOOK, CFG, {}, NOW, search=lambda *a, **k: [low, pricey])
    assert elig == []


# --- checks + render -------------------------------------------------------


def _passed(**kw):
    c = {"item_id": "111111111111", "book": "Amazing Spider-Man #23", "grade": 6.5,
         "listing_type": "BIN", "best_offer": False, "price": 900.0, "shipping": 10.0,
         "ship_used": 10.0, "expected": 910.0, "market": 1200.0, "threshold": 1080.0,
         "ceiling": 1500.0, "confidence": "MEDIUM", "discount": 0.2417,
         "url": "https://www.ebay.com/itm/111111111111",
         "title": "Amazing Spider-Man #23 CGC 6.5 1965", "series": "Amazing Spider-Man",
         "issue": "23", "year": 1965}
    c.update(kw)
    return c


def test_checks_flag_no_returns_and_drop_weak_seller():
    a = _passed()
    b = _passed(item_id="111111111112", discount=0.5)
    fetched = {"111111111111": full_item(returns=False), "111111111112": full_item(pct="90")}
    out = sa.check_copies([a, b], CFG, fetched.get)
    assert [c["item_id"] for c in out] == ["111111111111"]
    ((shown, message),) = sa.render(out, NOW)
    assert shown is out[0] and "No returns" in message["text"]


def test_checks_failed_fetch_never_alerts():
    stats = {}
    assert sa.check_copies([_passed()], CFG, lambda _id: None, stats=stats) == []
    assert stats["fetch_failed"] == 1

    def boom(_id):
        raise ConnectionError("eBay down")
    assert sa.check_copies([_passed()], CFG, boom, stats=stats) == []
    assert stats["fetch_failed"] == 2


@pytest.mark.parametrize("aspect,kept", [
    ("6.5", True), ("FN+ 6.5", True), ("6.5 FN+", True), (None, True), ("Ungraded", True),
    ("7.0", False), ("VF 8.0", False),
])
def test_checks_grade_aspect_must_match_title_grade(aspect, kept):
    item = full_item()
    if aspect is not None:
        item["localizedAspects"].append({"name": "Grade", "value": aspect})
    stats = {}
    out = sa.check_copies([_passed()], CFG, lambda _id: item, stats=stats)
    assert bool(out) is kept and stats["grade_mismatch"] == (0 if kept else 1)


def test_aspect_grade_parse():
    assert sa.aspect_grade("NM/M 9.8") == 9.8 and sa.aspect_grade("10") == 10.0
    assert sa.aspect_grade("9.8 / 9.6") is None and sa.aspect_grade("") is None


def test_checks_reprice_from_item_shipping_regates_seen_set():
    c = _passed(shipping=None, ship_used=15.0, expected=915.0)
    item = dict(full_item(), shippingOptions=[{"shippingCost": {"value": "25.00"}}])
    prev = {"111111111111": {"last_alerted_at": "x", "alerted_expected": 925.0,
                             "alerted_best_offer": 0, "alerted_last_day": 0}}
    assert sa.check_copies([dict(c)], CFG, lambda _id: item, prev, NOW) == []
    out = sa.check_copies([dict(c)], CFG, lambda _id: item, {}, NOW)
    assert out[0]["expected"] == 925.0


# --- messages (BUI-1561) ------------------------------------------------------


def _ready(**kw):
    """A copy as render() sees it: gated and checked."""
    flags = kw.pop("flags", [])
    c = _passed(checks={"verdict": "pass", "flags": flags})
    c.update(max_bid=1070, **kw)
    return c


def _auction(hours=7.5, **kw):
    end = (NOW + timedelta(hours=hours)).isoformat()
    return _ready(listing_type="Auction", end_date=end, **kw)


def test_buy_it_now_message_and_buttons():
    ((_, m),) = sa.render([_ready()], NOW)
    assert m["text"] == (
        '<a href="https://www.ebay.com/itm/111111111111">Amazing Spider-Man #23</a>'
        " · CGC 6.5 · Buy It Now\n$910 all-in · market $1,200 · 24% under")
    assert m["parse_mode"] == "HTML" and m["disable_web_page_preview"] is True
    assert m["reply_markup"]["inline_keyboard"] == [[
        {"text": "Open on eBay", "url": "https://www.ebay.com/itm/111111111111"},
        {"text": "Skip", "callback_data": "sa:pass:111111111111"}]]


def test_auction_message_has_no_deal_wording():
    ((_, m),) = sa.render([_auction(price=304.0, flags=["returns not accepted"])], NOW)
    assert m["text"].split("\n")[0].endswith(" · CGC 6.5 · auction ends in 7h")
    assert m["text"].split("\n")[1] == (
        "Snipe up to $1,070 · market $1,200 · current bid $304 · No returns")
    assert "under" not in m["text"] and "all-in" not in m["text"]
    assert m["reply_markup"]["inline_keyboard"] == [[
        {"text": "Snipe $1,070", "callback_data": "sa:act:111111111111"},
        {"text": "Skip", "callback_data": "sa:pass:111111111111"}]]
    ((_, m),) = sa.render([_auction(hours=0.5, price=401.6)], NOW)
    assert "ends in under 1h" in m["text"] and "current bid $401.60" in m["text"]


def test_best_offer_message_shows_the_offer_not_the_ask():
    c = _ready(best_offer=True, price=1000.0, expected=900.0, discount=0.25,
               flags=["returns unknown"])
    ((_, m),) = sa.render([c], NOW)
    assert m["text"].split("\n")[1] == (
        "Offer $890 (ask $1,000) · about $900 all-in · market $1,200 · 25% under")


def test_message_escapes_html():
    c = _ready(book="Tales & <Suspense> #39", url='https://e.com/i?a=1&b="2"')
    ((_, m),) = sa.render([c], NOW)
    assert m["text"].startswith(
        '<a href="https://e.com/i?a=1&amp;b=&quot;2&quot;">Tales &amp; &lt;Suspense&gt; #39</a>')


def test_send_only_keyboard_keeps_only_the_url_button():
    (_, bin_m), (_, auction_m) = sa.render(
        [_ready(), _auction(item_id="111111111112")], NOW, buttons=False)
    assert [b["text"] for b in bin_m["reply_markup"]["inline_keyboard"][0]] == ["Open on eBay"]
    assert "reply_markup" not in auction_m


def test_send_order_and_cap_keeps_auctions(monkeypatch):
    alerts = [_auction(hours=20, item_id="late"), _ready(item_id="small", discount=0.1),
              _auction(hours=2, item_id="soon"), _ready(item_id="big", discount=0.5)]
    assert [c["item_id"] for c, _ in sa.render(alerts, NOW)] == ["big", "small", "soon", "late"]
    monkeypatch.setattr(sa, "MAX_PER_SCAN", 3)  # a Buy It Now waits, not an auction
    assert [c["item_id"] for c, _ in sa.render(alerts, NOW)] == ["big", "soon", "late"]


@pytest.mark.parametrize("bid,alerts", [(976.0, True), (990.0, False), (1000.0, False)])
def test_auction_gate_is_current_bid_below_whole_dollar_max_bid(bid, alerts):
    # cap (0.9 x 1200) / 1.08 - 10 = 990.00
    cfg = dict(CFG, tax_rate=0.08)
    c = _passed(listing_type="Auction", price=bid, expected=(bid + 10) * 1.08)
    assert bool(sa.gate([c], {c["item_id"]: fmv()}, cfg)) is alerts
    assert c["max_bid"] == 990


def test_max_bid_rounds_down():
    c = _passed()  # (1080 / 1.07) - 10 = 999.35
    sa.gate([c], {c["item_id"]: fmv()}, dict(CFG, tax_rate=0.07))
    assert c["max_bid"] == 999


def test_reprice_from_item_shipping_recomputes_max_bid():
    c = _passed(listing_type="Auction", price=900.0, shipping=None, ship_used=15.0,
                expected=915.0, max_bid=1065)
    item = dict(full_item(), shippingOptions=[{"shippingCost": {"value": "25.00"}}])
    (out,) = sa.check_copies([c], CFG, lambda _id: item, {}, NOW)
    assert out["max_bid"] == 1055


# --- Telegram ---------------------------------------------------------------


class Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


def test_telegram_429_retry_then_ok(monkeypatch):
    calls = iter([Resp(429, {"ok": False, "parameters": {"retry_after": 2}}),
                  Resp(200, {"ok": True, "result": 5})])
    monkeypatch.setattr(sa.requests, "post", lambda *a, **k: next(calls))
    slept = []
    assert sa.telegram_call("T", "sendMessage", {}, sleep=slept.append) == 5
    assert slept == [2]


def test_telegram_long_429_and_errors_hide_token(monkeypatch):
    monkeypatch.setattr(sa.requests, "post",
                        lambda *a, **k: Resp(429, {"parameters": {"retry_after": 600}}))
    with pytest.raises(sa.SlabAlertError):
        sa.telegram_call("T", "sendMessage", {}, sleep=lambda s: None)

    def boom(url, **k):
        raise sa.requests.exceptions.ConnectionError(f"failed {url}")
    monkeypatch.setattr(sa.requests, "post", boom)
    with pytest.raises(sa.SlabAlertError) as e:
        sa.telegram_call("SECRET123", "getUpdates", {})
    assert "SECRET123" not in str(e.value)
    monkeypatch.setattr(sa.requests, "post", lambda *a, **k: Resp(502, ValueError()))
    with pytest.raises(sa.SlabAlertError):
        sa.telegram_call("T", "getUpdates", {})


def test_telegram_creds_reads_only_two_lines(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    f = tmp_path / "env"
    f.write_text('LINEAR_KEY=x\nTELEGRAM_BOT_TOKEN="abc"\nexport TELEGRAM_CHAT_ID=42\n')
    assert sa.telegram_creds(f) == ("abc", "42")
    f.write_text("LINEAR_KEY=x\n")
    with pytest.raises(sa.SlabAlertError):
        sa.telegram_creds(f)


def test_bad_env_is_error(monkeypatch):
    monkeypatch.setenv("SLAB_ALERT_MARGIN", "1.5")
    with pytest.raises(sa.SlabAlertError):
        sa.config()


# --- scan wiring --------------------------------------------------------------


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("COMICS_SERVER_URL", "http://srv")
    monkeypatch.setenv("SLAB_ALERT_TAX_RATE", "0")
    monkeypatch.setenv("SLAB_ALERT_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "T")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(sa.slab_deals, "_health_gate", lambda base: None)
    monkeypatch.setattr(sa, "check_price_key", lambda: None)
    monkeypatch.setattr(sa, "ping_heartbeat", lambda *a, **k: None)
    rec = {"posts": [], "tg": [], "prev": []}

    def get(base, path, params=None):
        if path == "/api/comics/slab-watch":
            return {"items": [BOOK, dict(BOOK, comic_id=8, min_grade=None)]}
        if path == "/api/comics/slab-alerts":
            return {"copies": rec["prev"]}
        raise AssertionError(path)
    monkeypatch.setattr(sa, "_get", get)
    monkeypatch.setattr(sa, "_post", lambda base, path, body: rec["posts"].append((path, body)) or {})

    def tg(token, method, payload, **k):
        rec["tg"].append((method, payload))
        return [] if method == "getUpdates" else {"message_id": 1}
    monkeypatch.setattr(sa, "telegram_call", tg)
    return rec


def _scan(rec, *, dry_run=False, fmv_fn=None, **kw):
    out = []
    summary_ = sa.scan(dry_run=dry_run, now=NOW, search=lambda *a, **k: [summary()],
                       fetch=lambda _id: full_item(returns=False),
                       fmv=fmv_fn or (lambda rows, probe: {r["item_id"]: fmv() for r in rows}),
                       out=out.append, **kw)
    return summary_, out


def test_scan_sends_a_message_then_marks_alerted(server):
    s, _ = _scan(server)
    assert s["books"] == 1 and s["alerts"] == 1
    methods = [m for m, _ in server["tg"]]
    assert methods == ["sendMessage"]  # ebay-slab-buttons alone reads getUpdates
    message = server["tg"][0][1]
    assert message["chat_id"] == "42" and "No returns" in message["text"]
    assert s["deferred"] == 0
    paths = [p for p, _ in server["posts"]]
    assert paths == ["/api/comics/slab-alerts", "/api/comics/slab-alerts"]
    mark = server["posts"][1][1]["copies"][0]
    assert mark["alerted_expected"] == 910.0 and mark["last_alerted_at"]
    assert mark["alerted_max_bid"] is None  # Buy It Now: a tap must never bid


def test_auction_stamp_stores_the_button_price(server):
    end = (NOW + timedelta(hours=5)).isoformat()
    sa.scan(dry_run=False, now=NOW, out=lambda *_: None, fetch=lambda _id: full_item(),
            search=lambda *a, **k: [summary(options=("AUCTION",), end=end)],
            fmv=lambda rows, probe: {r["item_id"]: fmv() for r in rows})
    text = server["tg"][0][1]["reply_markup"]["inline_keyboard"][0][0]["text"]
    bid = server["posts"][-1][1]["copies"][0]["alerted_max_bid"]
    assert isinstance(bid, int) and text == f"Snipe ${bid:,}"


def test_old_server_without_max_bid_column_warns(server, capsys, monkeypatch):
    monkeypatch.setattr(sa, "_lock", lambda path: None)  # the real lock lives per process
    server["prev"] = [{"item_id": "999999999999", "comic_id": 9}]
    s, _ = _scan(server)
    assert any("alerted_max_bid" in w for w in s["warnings"])
    assert "alerted_max_bid" in capsys.readouterr().err
    server["prev"] = [{"item_id": "999999999999", "comic_id": 9, "alerted_max_bid": None}]
    assert _scan(server)[0]["warnings"] == []


def test_send_only_mode_has_no_buttons(server, monkeypatch):
    monkeypatch.setenv("SLAB_ALERT_READ_BUTTONS", "0")
    s, _ = _scan(server)
    assert s["alerts"] == 1
    assert [m for m, _ in server["tg"]] == ["sendMessage"]
    assert "callback_data" not in json.dumps(server["tg"][0][1])


def test_read_buttons_rejects_garbage(monkeypatch):
    monkeypatch.setenv("SLAB_ALERT_READ_BUTTONS", "maybe")
    with pytest.raises(sa.SlabAlertError):
        sa.read_buttons()


def test_scan_does_not_realert_unchanged_copy(server):
    server["prev"] = [{"item_id": "111111111111", "comic_id": 7, "ended_at": None,
                       "last_alerted_at": "x", "alerted_expected": 910.0,
                       "alerted_best_offer": 0, "alerted_last_day": 0}]
    priced = []
    s, _ = _scan(server, fmv_fn=lambda rows, probe: priced.extend(rows) or {})
    assert s["alerts"] == 0 and priced == []
    assert [m for m, _ in server["tg"]] == []


def test_send_failure_leaves_copy_unalerted(server, monkeypatch):
    def tg(token, method, payload, **k):
        if method == "sendMessage":
            raise sa.SlabAlertError("telegram sendMessage rate-limited")
        return []
    monkeypatch.setattr(sa, "telegram_call", tg)
    with pytest.raises(sa.SlabAlertError):
        _scan(server)
    assert all("last_alerted_at" not in c for _, b in server["posts"] for c in b["copies"])


def test_failure_midway_stamps_only_sent_copies_and_keeps_drops(server, monkeypatch):
    ids = ["111111111111", "111111111112", "111111111113"]
    sends = []

    def tg(token, method, payload, **k):
        if method != "sendMessage":
            return []
        sends.append(payload)
        if len(sends) == 2:
            raise sa.SlabAlertError("telegram sendMessage rate-limited")
    monkeypatch.setattr(sa, "telegram_call", tg)
    weak = "111111111114"
    with pytest.raises(sa.SlabAlertError):
        sa.scan(dry_run=False, now=NOW,
                search=lambda *a, **k: [summary(i) for i in [*ids, weak]],
                fetch=lambda i: full_item(pct="90" if i == weak else "99.9"),
                fmv=lambda rows, probe: {r["item_id"]: fmv() for r in rows},
                out=lambda *_: None)
    assert len(sends) == 2
    copies = [c for _, b in server["posts"] for c in b["copies"]]
    assert [c["item_id"] for c in copies if c.get("last_alerted_at")] == ids[:1]
    assert [c["item_id"] for c in copies if c.get("dropped_reason")] == [weak]


def test_fmv_failure_is_hard(server):
    def bad(rows, probe):
        raise sa.SlabAlertError("comic-fmv exited 1")
    with pytest.raises(sa.SlabAlertError):
        _scan(server, fmv_fn=bad)
    assert not any(m == "sendMessage" for m, _ in server["tg"])


def test_dry_run_writes_nothing(server):
    probes = []
    s, out = _scan(server, dry_run=True,
                   fmv_fn=lambda rows, probe: probes.append(probe) or
                   {r["item_id"]: fmv() for r in rows})
    assert server["posts"] == [] and server["tg"] == [] and probes == [True]
    assert "Buy It Now" in out[0] and s["alerts"] == 1


def test_low_confidence_sends_nothing(server):
    s, _ = _scan(server, fmv_fn=lambda rows, probe: {r["item_id"]: fmv(conf="LOW")
                                                     for r in rows})
    assert s["alerts"] == 0 and [m for m, _ in server["tg"]] == []
    assert len(server["posts"]) == 1  # observations only


def test_unreachable_server_hard_fails(monkeypatch):
    monkeypatch.setenv("COMICS_SERVER_URL", "http://srv")

    def down(base):
        raise sa.slab_deals.SlabDealsError("not responding")
    monkeypatch.setattr(sa.slab_deals, "_health_gate", down)
    with pytest.raises(sa.SlabAlertError):
        sa.scan(dry_run=True)


def test_run_fmv_nonzero_exit_is_hard(monkeypatch):
    class P:
        returncode, stderr = 2, "boom"
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: P())
    with pytest.raises(sa.SlabAlertError):
        sa.run_fmv([{"item_id": "1"}], probe=True)
    assert sa.run_fmv([], probe=False) == {}


# --- price key preflight (BUI-1657) --------------------------------------------

REAL_CHECK_PRICE_KEY = sa.check_price_key


def test_missing_key_stops_the_scan_before_any_search_and_sends_the_notice(
        server, monkeypatch):
    class P:
        returncode, stderr = 2, "Error: SOLD_COMPS_KEY not found."
    cmds, searches = [], []
    monkeypatch.setattr(sa, "check_price_key", REAL_CHECK_PRICE_KEY)
    monkeypatch.setattr(sa.subprocess, "run", lambda cmd, **k: cmds.append(cmd) or P())
    real_scan = sa.scan
    code = _main(monkeypatch, lambda **k: real_scan(
        search=lambda *a, **kw: searches.append(a) or [], **k))
    assert code == 1 and searches == [] and server["posts"] == []
    assert cmds == [["ebay-sold-comps", "--check-key"]]
    (method, payload), = server["tg"]
    assert method == "sendMessage"
    assert payload["text"].startswith("Slab alerts scan failed.")
    assert "SOLD_COMPS_KEY not found" in payload["text"]


def test_price_key_check_passes_and_handles_a_missing_command(monkeypatch):
    class P:
        returncode, stderr = 0, ""
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: P())
    REAL_CHECK_PRICE_KEY()

    def gone(*a, **k):
        raise FileNotFoundError("ebay-sold-comps")
    monkeypatch.setattr(sa.subprocess, "run", gone)
    with pytest.raises(sa.SlabAlertError):
        REAL_CHECK_PRICE_KEY()


# --- failure notice -----------------------------------------------------------


def _main(monkeypatch, scan_fn, argv=()):
    monkeypatch.setattr(sa, "scan", scan_fn)
    with pytest.raises(SystemExit) as e:
        sa.main(list(argv))
    return e.value.code


def _summary(**kw):
    s = {"books": 3, "copies": 4, "eligible": 2, "unpriced": 0, "fmv_failed": 0,
         "priced_pass": 1, "fetch_failed": 0, "grade_mismatch": 0, "alerts": 1,
         "ratings": 0, "errors": [], "warnings": []}
    s.update(kw)
    return s


@pytest.mark.parametrize("exc", [sa.SlabAlertError("GET /api/comics/slab-watch HTTP 500"),
                                 SystemExit(1), KeyError("copies")])
def test_failed_scan_sends_notice(server, monkeypatch, exc):
    def bad(**k):
        raise exc
    assert _main(monkeypatch, bad) == 1
    (method, payload), = server["tg"]
    assert method == "sendMessage" and payload["text"].startswith("Slab alerts scan failed.")
    assert "reply_markup" not in payload


def test_partial_scan_notice_has_counts(server, monkeypatch):
    s = _summary(errors=["X #1: browse 503"], fetch_failed=2, unpriced=3, fmv_failed=1,
                 warnings=["1 ratings not stored: down"])
    assert _main(monkeypatch, lambda **k: s) == 2
    text = server["tg"][0][1]["text"]
    for part in ("ran partial", "1 of 3 searches failed", "browse 503", "2 getItem failed",
                 "1 comic-fmv failed", "3 unpriced", "ratings not stored", "1 alerts sent"):
        assert part in text


def test_clean_scan_sends_no_notice(server, monkeypatch):
    monkeypatch.setattr(sa, "scan", lambda **k: _summary(unpriced=2, grade_mismatch=1))
    sa.main([])
    assert server["tg"] == []


def _boom(**k):
    raise sa.SlabAlertError("boom")


@pytest.mark.parametrize("scan_fn,argv,pings,code", [
    (lambda **k: _summary(alerts=0), [], [True], None),
    (lambda **k: _summary(fetch_failed=1), [], [False], 2),
    (_boom, [], [False], 1),
    (lambda **k: _summary(), ["--dry-run"], [], None),
    (lambda **k: _summary(), ["--max-books", "1"], [], None),
    (_boom, ["--dry-run"], [], 1)])
def test_main_heartbeat(server, monkeypatch, scan_fn, argv, pings, code):
    seen = []
    monkeypatch.setattr(sa, "ping_heartbeat",
                        lambda base, ok, detail, path: seen.append((ok, path)))
    if code:
        assert _main(monkeypatch, scan_fn, argv) == code
    else:
        monkeypatch.setattr(sa, "scan", scan_fn)
        sa.main(argv)
    assert seen == [(ok, "/api/heartbeat/slab-alerts") for ok in pings]


def test_failure_ping_survives_a_broken_notice(server, monkeypatch):
    seen = []
    monkeypatch.setattr(sa, "ping_heartbeat", lambda base, ok, detail, path: seen.append(ok))
    monkeypatch.setattr(sa, "scan", _boom)

    def notice(text):
        raise PermissionError("tasks-to-linear.env")
    monkeypatch.setattr(sa, "notify_failure", notice)
    with pytest.raises(PermissionError):
        sa.main([])
    assert seen == [False]


def test_notice_send_failure_goes_to_stderr(server, monkeypatch, capsys):
    def tg(*a, **k):
        raise sa.SlabAlertError("telegram sendMessage HTTP 401: Unauthorized")
    monkeypatch.setattr(sa, "telegram_call", tg)

    def bad(**k):
        raise sa.SlabAlertError("comic-fmv exited 1")
    assert _main(monkeypatch, bad) == 1
    err = capsys.readouterr().err
    assert "comic-fmv exited 1" in err and "failure notice not sent" in err


def test_dry_run_failure_sends_no_notice(server, monkeypatch):
    def bad(**k):
        raise sa.SlabAlertError("boom")
    assert _main(monkeypatch, bad, ["--dry-run"]) == 1
    assert server["tg"] == []


def test_scan_counts_unpriced_and_fetch_failed(server):
    s, _ = _scan(server, fmv_fn=lambda rows, probe: {
        r["item_id"]: sa.fmv_of_row(advisory_row()) for r in rows})
    assert s["unpriced"] == 1 and s["fmv_failed"] == 1 and s["alerts"] == 0
    assert [m for m, _ in server["tg"]] == []
    assert sa.partial_problems(s)
    # dry run: the first scan still holds the process lock
    s = sa.scan(dry_run=True, now=NOW, search=lambda *a, **k: [summary("111111111119")],
                fetch=lambda _id: None, out=lambda *_: None,
                fmv=lambda rows, probe: {r["item_id"]: fmv() for r in rows})
    assert s["fetch_failed"] == 1 and s["alerts"] == 0


# --- BUI-1437: edition drops, vintage price guard, auction hold ---------------


def test_scan_book_drops_variant_title_and_logs(capsys):
    stats = {}
    bad = summary("111111111113", title="Amazing Spider-Man #23 CGC 6.5 Sig Series 1965")
    good = summary()
    obs, elig, _ = sa.scan_book(BOOK, CFG, {}, NOW, search=lambda *a, **k: [bad, good],
                                stats=stats)
    assert [o["item_id"] for o in obs] == ["111111111111"]
    assert [e["item_id"] for e in elig] == ["111111111111"]
    assert stats["edition_dropped"] == {"signature": 1}
    err = capsys.readouterr().err
    assert "111111111113" in err and "Amazing Spider-Man #23" in err and "signature:" in err


def test_check_copies_drops_on_publication_year_specifics(capsys):
    item = full_item()
    item["localizedAspects"].append({"name": "Publication Year", "value": "1990"})
    stats = {}
    assert sa.check_copies([_passed()], CFG, lambda _id: item, stats=stats) == []
    assert stats["edition_dropped"] == {"pubyear": 1}
    assert "pubyear" in capsys.readouterr().err
    item["localizedAspects"][-1]["value"] = "1965"
    assert len(sa.check_copies([_passed()], CFG, lambda _id: item)) == 1


def test_vintage_price_rule_only_pre_1975_with_market(capsys):
    old = _passed(grade=9.8, price=400.0, market=1200.0)
    stats = {}
    assert sa.check_copies([old], CFG, lambda _id: full_item(), stats=stats) == []
    assert stats["edition_dropped"] == {"vintage_price": 1}
    for price, kept in ((540.0, False), (720.0, True)):  # 45% drops, 60% alerts
        c = _passed(grade=9.8, price=price, market=1200.0)
        assert bool(sa.check_copies([c], CFG, lambda _id: full_item())) is kept
    newer = _passed(grade=9.8, price=400.0, market=1200.0, year=1980)
    assert len(sa.check_copies([newer], CFG, lambda _id: full_item())) == 1
    unpriced = _passed(grade=9.8, price=400.0, market=None)
    assert len(sa.check_copies([unpriced], CFG, lambda _id: full_item())) == 1


@pytest.mark.parametrize("prev", [
    [],
    # Stamped by the floor before BUI-1592, at an unchanged bid.
    [{"item_id": "111111111111", "comic_id": 7, "dropped_reason": "vintage_price: 9.8",
      "dropped_at": NOW.isoformat(), "dropped_price": 100.0}],
])
def test_scan_vintage_price_floor_skips_auctions(server, monkeypatch, prev):
    monkeypatch.setitem(BOOK, "year", 1974)
    server["prev"] = prev
    title = "Amazing Spider-Man #23 CGC 9.8 1974"
    end = (NOW + timedelta(hours=20)).isoformat().replace("+00:00", "Z")
    auction = summary(title=title, price="100.00", options=("AUCTION",), end=end)
    bin_copy = summary("111111111112", title=title, price="100.00")
    s = sa.scan(dry_run=False, now=NOW, search=lambda *a, **k: [auction, bin_copy],
                fetch=lambda _id: full_item(),
                fmv=lambda rows, probe: {r["item_id"]: fmv() for r in rows},
                out=lambda _s: None)
    assert s["alerts"] == 1 and s["edition_dropped"] == {"vintage_price": 1}
    assert len(server["tg"]) == 1 and "111111111111" in server["tg"][0][1]["text"]
    assert [d["item_id"] for d in _drop_posts(server) if d["dropped_reason"]] == ["111111111112"]


def _auction_book_scan(hours, stats):
    end = (NOW + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
    s = summary(options=("AUCTION",), end=end)
    return sa.scan_book(BOOK, CFG, {}, NOW, search=lambda *a, **k: [s], stats=stats)


def test_auction_hold_30h_held_20h_eligible_stays_observed():
    stats = {}
    obs, elig, _ = _auction_book_scan(30, stats)
    assert len(obs) == 1 and elig == [] and stats["auction_held"] == 1
    obs, elig, _ = _auction_book_scan(20, stats)
    assert len(elig) == 1 and stats["auction_held"] == 1


def test_auction_unknown_end_held_and_bin_far_end_alerts():
    stats = {}
    s = summary(options=("AUCTION",), end=None)
    _, elig, _ = sa.scan_book(BOOK, CFG, {}, NOW, search=lambda *a, **k: [s], stats=stats)
    assert elig == [] and stats["auction_held"] == 1
    bin_copy = summary()
    bin_copy["end_date"] = (NOW + timedelta(days=20)).isoformat()
    _, elig, _ = sa.scan_book(BOOK, CFG, {}, NOW, search=lambda *a, **k: [bin_copy], stats=stats)
    assert len(elig) == 1 and stats["auction_held"] == 1


def test_held_auction_alerts_once_in_last_day():
    """First alert inside the last day: seen-set lets it through, then marks it."""
    prev = {"111111111111": {"comic_id": 7, "ended_at": None, "last_alerted_at": None}}
    end = (NOW + timedelta(hours=20)).isoformat().replace("+00:00", "Z")
    s = summary(options=("AUCTION",), end=end)
    _, elig, _ = sa.scan_book(BOOK, CFG, prev, NOW, search=lambda *a, **k: [s])
    assert len(elig) == 1 and sa.in_last_day(elig[0], NOW)


def test_dry_run_summary_counts_drops_and_holds(server):
    end = (NOW + timedelta(hours=30)).isoformat().replace("+00:00", "Z")
    listings = [summary("111111111113", title="Amazing Spider-Man #23 CGC 6.5 Sig Series"),
                summary("111111111114", options=("AUCTION",), end=end), summary()]
    out = []
    s = sa.scan(dry_run=True, now=NOW, search=lambda *a, **k: listings,
                fetch=lambda _id: full_item(),
                fmv=lambda rows, probe: {r["item_id"]: fmv() for r in rows}, out=out.append)
    assert s["edition_dropped"] == {"signature": 1}
    assert s["auction_held"] == 1 and s["eligible"] == 1 and s["alerts"] == 1
    assert json.loads(out[-1])["edition_dropped"] == {"signature": 1}


def test_drop_tally_is_per_rule_not_per_value():
    stats = {}
    for reason in ("pubyear 1990", "pubyear 1991", "mmyy 05/95", "series absent",
                   "no adjacent series+issue", "lot", "signature:SS", "marker:Edition",
                   "vintage_price: 9.8 at $1 under $2 floor"):
        sa._log_drop("1", "b", reason, stats)
    assert stats["edition_dropped"] == {"pubyear": 2, "mmyy": 1, "adjacency": 2, "lot": 1,
                                        "signature": 1, "marker": 1, "vintage_price": 1}


def test_leading_article_in_book_title_is_not_a_drop():
    book = dict(BOOK, title="The Amazing Spider-Man")
    stats = {}
    _, elig, _ = sa.scan_book(book, CFG, {}, NOW, search=lambda *a, **k: [summary()], stats=stats)
    assert len(elig) == 1 and not stats.get("edition_dropped")
    c = _passed(series="The Amazing Spider-Man")
    assert len(sa.check_copies([c], CFG, lambda _id: full_item())) == 1


def test_held_auction_alerts_in_last_day_marks_it_and_does_not_realert(server, monkeypatch):
    monkeypatch.setattr(sa, "_lock", lambda path: None)  # the real lock lives per process
    far = (NOW + timedelta(hours=30)).isoformat().replace("+00:00", "Z")
    near = (NOW + timedelta(hours=20)).isoformat().replace("+00:00", "Z")

    def run(end, now):
        return sa.scan(dry_run=False, now=now,
                       search=lambda *a, **k: [summary(options=("AUCTION",), end=end)],
                       fetch=lambda _id: full_item(),
                       fmv=lambda rows, probe: {r["item_id"]: fmv() for r in rows},
                       out=lambda *_: None)
    s = run(far, NOW)
    assert s["alerts"] == 0 and s["auction_held"] == 1
    server["posts"].clear()
    s = run(near, NOW + timedelta(hours=10))  # 10h later: 10h left
    assert s["alerts"] == 1
    mark = server["posts"][-1][1]["copies"][0]
    assert mark["alerted_last_day"] is True
    server["prev"] = [{"item_id": "111111111111", "comic_id": 7, "ended_at": None,
                       "last_alerted_at": mark["last_alerted_at"],
                       "alerted_expected": mark["alerted_expected"],
                       "alerted_best_offer": 0, "alerted_last_day": 1}]
    assert run(near, NOW + timedelta(hours=10))["alerts"] == 0


def test_live_edition_drop_is_not_marked_ended():
    prev = {"111111111113": {"comic_id": 7, "ended_at": None}}
    bad = summary("111111111113", title="Amazing Spider-Man #23 CGC 6.5 Sig Series 1965")
    obs, elig, ended = sa.scan_book(BOOK, CFG, prev, NOW, search=lambda *a, **k: [bad])
    assert obs == [] and elig == [] and ended == []


# --- BUI-1449: remember check_copies drops ------------------------------------


def _scan_with(rec, item, calls, price="900.00"):
    def fetch(_id):
        calls["fetch"].append(_id)
        return item

    def fmv_fn(rows, probe):
        calls["fmv"] += [r["item_id"] for r in rows]
        return {r["item_id"]: fmv() for r in rows}
    return sa.scan(dry_run=False, now=NOW, search=lambda *a, **k: [summary(price=price)],
                   fetch=fetch, fmv=fmv_fn, out=lambda _s: None)


def _drop_posts(rec):
    return [c for _, b in rec["posts"] for c in b["copies"] if "dropped_reason" in c]


def test_dropped_copy_is_not_refetched_until_price_changes(server, monkeypatch):
    monkeypatch.setattr(sa, "_lock", lambda path: None)  # three scans in one process
    wrong_grade = full_item()
    wrong_grade["localizedAspects"].append({"name": "Grade", "value": "7.0"})
    calls = {"fetch": [], "fmv": []}
    s1 = _scan_with(server, wrong_grade, calls)
    assert calls["fetch"] == ["111111111111"] and s1["grade_mismatch"] == 1
    (stamp,) = _drop_posts(server)
    assert stamp["item_id"] == "111111111111" and stamp["dropped_reason"] == "grade_mismatch"
    assert stamp["dropped_price"] == 900.0 and stamp["dropped_at"] == NOW.isoformat()
    # Scan 2: the server returns the stamp; same price, so no fmv and no getItem.
    server["prev"] = [{"item_id": "111111111111", "comic_id": 7, "ended_at": None, **{
        k: stamp[k] for k in ("dropped_reason", "dropped_at", "dropped_price")}}]
    calls2 = {"fetch": [], "fmv": []}
    s2 = _scan_with(server, wrong_grade, calls2)
    assert calls2 == {"fetch": [], "fmv": []} and s2["drop_remembered"] == 1
    assert s2["copies"] == 1  # still observed
    # Scan 3: a new price makes it eligible again.
    calls3 = {"fetch": [], "fmv": []}
    _scan_with(server, wrong_grade, calls3, price="850.00")
    assert calls3["fetch"] == ["111111111111"] and calls3["fmv"] == ["111111111111"]


def test_old_server_rows_without_drop_keys_mean_no_drop(server):
    server["prev"] = [{"item_id": "111111111111", "comic_id": 7, "ended_at": None}]
    calls = {"fetch": [], "fmv": []}
    _scan_with(server, full_item(returns=False), calls)
    assert calls["fetch"] == ["111111111111"]


def test_failed_fetch_is_not_stamped(server):
    calls = {"fetch": [], "fmv": []}
    s = _scan_with(server, None, calls)
    assert s["fetch_failed"] == 1 and _drop_posts(server) == []


def test_dry_run_stamps_nothing(server):
    wrong_grade = full_item()
    wrong_grade["localizedAspects"].append({"name": "Grade", "value": "7.0"})
    sa.scan(dry_run=True, now=NOW, search=lambda *a, **k: [summary()],
            fetch=lambda _id: wrong_grade,
            fmv=lambda rows, probe: {r["item_id"]: fmv() for r in rows}, out=lambda _s: None)
    assert server["posts"] == []


def test_drop_memory_expires_after_ttl(server, monkeypatch):
    monkeypatch.setattr(sa, "_lock", lambda path: None)
    stamp = {"dropped_reason": "slab_checks", "dropped_price": 900.0}
    row = {"item_id": "111111111111", "comic_id": 7, "ended_at": None, **stamp}
    for age_days, skipped in ((6, True), (8, False)):
        server["prev"] = [dict(row, dropped_at=(NOW - timedelta(days=age_days)).isoformat())]
        calls = {"fetch": [], "fmv": []}
        _scan_with(server, full_item(returns=False), calls)
        assert bool(calls["fetch"]) is not skipped
    server["prev"] = [dict(row)]  # no dropped_at: no skip
    calls = {"fetch": [], "fmv": []}
    _scan_with(server, full_item(returns=False), calls)
    assert calls["fetch"] == ["111111111111"]


def test_alerted_copy_clears_drop_fields_and_drops_post_last(server, monkeypatch):
    monkeypatch.setattr(sa, "_lock", lambda path: None)
    calls = {"fetch": [], "fmv": []}
    s = _scan_with(server, full_item(returns=False), calls)
    assert s["alerts"] == 1
    mark = server["posts"][-1][1]["copies"][0]
    assert mark["last_alerted_at"] and mark["dropped_reason"] is None
    assert mark["dropped_at"] is None and mark["dropped_price"] is None


def test_drop_stamps_post_after_alert_stamps(server):
    wrong = full_item()
    wrong["localizedAspects"].append({"name": "Grade", "value": "7.0"})
    _scan_with(server, wrong, {"fetch": [], "fmv": []})
    assert "dropped_reason" in server["posts"][-1][1]["copies"][0]


# --- Must-Have books only ---------------------------------------------------


def _hunt(monkeypatch, *books):
    real = sa._get
    monkeypatch.setattr(sa, "_get", lambda base, path, params=None: (
        {"items": list(books)} if path == "/api/comics/slab-watch"
        else real(base, path, params)))


def test_scan_searches_must_have_books_only(server, monkeypatch):
    _hunt(monkeypatch, BOOK, *(dict(BOOK, comic_id=20 + i, title=f"Other {i}", wish_tier=t)
                               for i, t in enumerate(("want", "fill_in", None))))
    searched = []
    s = sa.scan(dry_run=True, now=NOW, fetch=lambda _id: full_item(),
                search=lambda kw, **k: searched.append(kw) or [],
                fmv=lambda rows, probe: {}, out=lambda _t: None)
    assert searched == ["Amazing Spider-Man #23 CGC"]
    assert s["books"] == 1 and s["not_must_have"] == 3


@pytest.mark.parametrize("book,message", [
    ({k: v for k, v in BOOK.items() if k != "wish_tier"}, "deploy it first"),
    (dict(BOOK, wish_tier="want"), "none of the 1"),
])
def test_scan_with_no_usable_tier_fails_instead_of_going_quiet(server, monkeypatch, book, message):
    _hunt(monkeypatch, book)
    with pytest.raises(sa.SlabAlertError, match=message):
        _scan(server)
    assert server["tg"] == [] and server["posts"] == []


# --- Later printings named only in eBay's "Variant Type" field ---------------


@pytest.mark.parametrize("field,title,variant,kept", [
    ("2nd Printing Variant Cover", "", None, False),  # eBay 377730008515
    ("Third Print", "", None, False),
    (None, "", None, True),
    ("Variant Cover", "", None, True),
    ("Direct Edition", "", None, True),
    ("1st Printing", "", None, True),
    ("1st or 2nd Printing", "", None, True),  # names two: unclear
    ("2nd Printing", " 1st Print", None, True),  # the title contradicts it
    ("2nd Printing Variant Cover", "", "2nd Printing", True),
    ("3rd Printing", "", "2nd Printing", False),
    ("2nd Printing", "", "Newsstand", False),
])
def test_variant_type_drops_only_a_clearly_different_printing(field, title, variant, kept):
    c = _passed(variant=variant)
    c["title"] += title
    item = full_item()
    if field:
        item["localizedAspects"].append({"name": "Variant Type", "value": field})
    stats = {}
    assert bool(sa.check_copies([c], CFG, lambda _id: item, stats=stats)) is kept
    assert stats.get("edition_dropped", {}) == ({} if kept else {"printing": 1})


def test_scan_counts_and_remembers_a_printing_drop(server, monkeypatch):
    item = full_item()
    item["localizedAspects"].append({"name": "Variant Type", "value": "2nd Printing Variant Cover"})
    s = _scan_with(server, item, {"fetch": [], "fmv": []})
    assert s["alerts"] == 0 and s["edition_dropped"] == {"printing": 1}
    assert [d["dropped_reason"] for d in _drop_posts(server)] == ["printing: 2"]
    _hunt(monkeypatch, dict(BOOK, variant="2nd Printing"))  # carried from the hunt list
    monkeypatch.setattr(sa, "_lock", lambda path: None)
    assert _scan_with(server, item, {"fetch": [], "fmv": []})["alerts"] == 1
