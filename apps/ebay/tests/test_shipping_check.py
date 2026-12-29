"""ebay-shipping-check: the /comic:buy shipping rule."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import shipping_check as sc

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
YES = "We combine shipping on multiple wins."


def listing(seller="bob", shipping=6.0, text=YES, price=1.0):
    options = [] if shipping is None else [
        {"shippingCostType": "FIXED", "shippingCost": {"value": str(shipping), "currency": "USD"}}]
    return {"itemId": "v1|1|0", "title": "x", "seller": {"username": seller},
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": str(price), "currency": "USD"},
            "shippingOptions": options, "description": f"<p>{text}</p>"}


def check(bids, listings=None, tiers=None, snipes=(), stated=None, fmv=None):
    """`bids` is {item_id: max_bid} or {item_id: (max_bid, group)}.
    A book's FMV is far above its bid unless `fmv` says otherwise."""
    rows = []
    for i, b in bids.items():
        bid, group = b if isinstance(b, tuple) else (b, None)
        rows.append({"item_id": i, "max_bid": bid, "title": f"Book {i}", "seller": "bob",
                     **({"group": group} if group else {})})
    working = [{"item_id": i, "wish_tier": (tiers or {}).get(i)} for i in bids]

    def fetch(item_id):
        got = (listings or {}).get(item_id, listing())
        return (None, got) if isinstance(got, int) else (got, 200)
    planned, live = sc.load_bids(rows, working, list(snipes), NOW, fetch=fetch,
                                 stated=stated or {},
                                 fmv={i: 1000.0 for i in bids} if fmv is None else fmv)
    return {b["item_id"]: b for b in sc.judge(planned, live)}


def verdicts(*args, **kw):
    return {i: b["verdict"] for i, b in check(*args, **kw).items()}


def snipe(item_id="90", max_bid=20.0, **kw):
    return {"item_id": item_id, "title": "live", "seller": "bob", "max_bid_numeric": max_bid,
            "snipe_group": 0, "end_date_iso": (NOW + timedelta(days=1)).isoformat(),
            "removal_pending": False, "blocked_reason": None, **kw}


def test_the_book_that_started_this_is_dropped():
    # Amazing Spider-Man #334: $5 max, alone with the seller, shipping not given.
    got = check({"1": 5}, {"1": listing(shipping=None)})["1"]
    assert (got["verdict"], got["why"]) == ("DROP", "shipping unknown")


@pytest.mark.parametrize("fmv,verdict", [(43.6, "DROP"), (43.7, "KEEP")])
def test_a_one_off_needs_shipping_under_a_fifth_of_its_expected_price(fmv, verdict):
    # $6 shipping needs a price over $30: 0.825 x FMV - $6.
    assert verdicts({"1": 100}, fmv={"1": fmv}) == {"1": verdict}
    assert verdicts({"1": 100, "2": 1}, fmv={"1": fmv})["1"] == verdict  # two bids: no group


@pytest.mark.parametrize("bid,verdict", [(30, "DROP"), (30.01, "KEEP")])
def test_the_expected_price_is_never_above_the_max_bid(bid, verdict):
    assert verdicts({"1": bid}) == {"1": verdict}


@pytest.mark.parametrize("bid,verdict", [(30, "DROP"), (31, "CHECK")])
def test_a_one_off_with_no_fmv_is_for_the_user(bid, verdict):
    assert verdicts({"1": bid}, fmv={}) == {"1": verdict}


def test_a_big_enough_book_passes_in_a_group_on_its_max_bid():
    got = check({"1": 24, "2": 5, "3": 5}, fmv={})
    assert (got["1"]["verdict"], got["1"]["why"]) == ("KEEP", "covers 4x its shipping")


def test_sellers_below_the_target_are_listed_with_the_bids_that_stand():
    rows = [{"item_id": str(i), "max_bid": 10, "group": 0, "seller": "bob", "verdict": "KEEP",
             "outbid": False} for i in range(8)]
    live = [{**rows[0], "item_id": "90"}]
    assert sc.below_target(rows, live) == [("bob", 9)]
    assert sc.below_target(rows + [{**rows[0], "item_id": "8"}], live) == []
    dropped = [{**rows[0], "seller": "ann", "verdict": "DROP"}]
    assert sc.below_target(dropped, []) == []


def test_free_shipping_always_passes():
    assert verdicts({"1": 1}, {"1": listing(shipping=0)}) == {"1": "KEEP"}


@pytest.mark.parametrize("bids,verdict", [
    ({"1": 10, "2": 10, "3": 10}, "KEEP"),
    ({"1": 10, "2": 10, "3": 9}, "DROP"),      # $29 of $30
    ({"1": 15, "2": 15}, "DROP"),              # two bids
])
def test_group_needs_three_bids_and_five_times_shipping(bids, verdict):
    assert set(verdicts(bids).values()) == {verdict}


def test_a_book_that_passes_alone_counts_toward_the_group():
    assert verdicts({"1": 40, "2": 5, "3": 5}) == {"1": "KEEP", "2": "KEEP", "3": "KEEP"}


def test_other_sellers_do_not_count():
    got = verdicts({"1": 10, "2": 10, "3": 10}, {"3": listing(seller="ann")})
    assert set(got.values()) == {"DROP"}


def test_highest_shipping_is_the_sellers_cost():
    got = verdicts({"1": 10, "2": 10, "3": 10}, {"3": listing(shipping=6.5)})
    assert set(got.values()) == {"DROP"}


def test_linked_copies_count_once_at_the_lowest_bid():
    assert set(verdicts({"1": (20, 1), "2": (20, 1), "3": 10}).values()) == {"DROP"}
    got = check({"1": (20, 1), "2": (10, 1), "3": 10, "4": 10})
    assert "3 bids with this seller, $30 total" in got["3"]["why"]


def test_live_snipes_count():
    assert verdicts({"1": 5, "2": 5}, snipes=[snipe()]) == {"1": "KEEP", "2": "KEEP"}
    unnamed = snipe(seller=None)  # the listing names the seller
    assert verdicts({"1": 5, "2": 5}, snipes=[unnamed]) == {"1": "KEEP", "2": "KEEP"}


@pytest.mark.parametrize("change", [
    {"seller": "ann"}, {"removal_pending": True}, {"blocked_reason": "seller refused"},
    {"end_date_iso": (NOW - timedelta(hours=1)).isoformat()},
    {"item_id": "1"},  # a re-run: the planned bid replaces the live one
])
def test_live_snipes_that_cannot_help_are_ignored(change):
    assert set(verdicts({"1": 5, "2": 5}, snipes=[snipe(**change)]).values()) == {"DROP"}


def test_a_live_snipe_ebay_no_longer_lists_is_ignored():
    assert set(verdicts({"1": 5, "2": 5}, {"90": 404}, snipes=[snipe()]).values()) == {"DROP"}


@pytest.mark.parametrize("text,verdict", [
    ("Great book.", "CHECK"),
    ("Sorry, we do not combine shipping.", "DROP"),
])
def test_group_needs_the_seller_to_combine(text, verdict):
    items = {i: listing(text=text) for i in "123"}
    assert set(verdicts({"1": 10, "2": 10, "3": 10}, items).values()) == {verdict}


def test_a_seller_who_does_not_combine_can_still_pass_book_by_book():
    items = {i: listing(text="No combined shipping.") for i in "123"}
    assert verdicts({"1": 24, "2": 24, "3": 5}, items) == {"1": "KEEP", "2": "KEEP", "3": "DROP"}


def test_a_dropped_book_does_not_carry_the_others():
    got = verdicts({"1": 10, "2": 10, "3": 10}, {"3": listing(shipping=None)})
    assert set(got.values()) == {"DROP"}


def test_must_have_is_kept_and_counts():
    got = check({"1": 2, "2": 10, "3": 20}, tiers={"1": "must_have", "2": "want"})
    assert [b["verdict"] for b in got.values()] == ["KEEP"] * 3
    assert "| $2 | $6 | $8 | Must-Have |" in sc.render(list(got.values()))


def test_must_have_with_unknown_shipping_is_kept_but_leaves_the_group_in_doubt():
    got = check({"1": 20, "2": 10, "3": 10}, {"1": listing(shipping=None)},
                tiers={"1": "must_have"})
    assert (got["1"]["verdict"], got["1"]["why"]) == ("KEEP", "Must-Have; shipping unknown")
    assert got["2"]["verdict"] == got["3"]["verdict"] == "CHECK"


def test_shipping_the_user_gives_replaces_unknown():
    assert verdicts({"1": 24}, {"1": listing(shipping=None)}, stated={"1": 6.0}) == {"1": "DROP"}
    assert verdicts({"1": 31}, {"1": listing(shipping=None)}, stated={"1": 6.0}) == {"1": "KEEP"}


def test_an_ebay_failure_stops_the_check():
    with pytest.raises(sc.CheckError):
        check({"1": 5}, {"1": 500})


@pytest.mark.parametrize("text,answer", [
    ("Combined shipping available!", "yes"),
    ("Shipping is $6. I will combine multiple wins to save on postage.", "yes"),
    ("Items ship combined in one box.", "yes"),
    ("We don\u2019t combine shipping.", "no"),
    ("Combined shipping is not available.", "no"),
    ("Combined shipping yes. We cannot combine shipping on slabs.", "no"),
    ("Not a problem to combine shipping", None),  # shown to the user, never guessed
    ("A combined grade of 9.0. Free shipping.", None),
    ("", None), (None, None),
    # BUI-1672: one flat price for any number of books.
    ("SHIPPING RATES USA: $6.99 for single comics with no limit Canada: $15", "yes"),
    ("Flat shipping $5 for any number of books.", "yes"),
    ("USA: $6.99 for single comics.", None),
    ("USA: $6.99 per comic with no limit.", None),
    ("USA: $6.99 for single comics with no limit, not slabs.", None),
    ("Canada: $15.99 for single comics with no limit.", None),
    ("Bids start at $1 for all comics with no limit.", None),
    ("USA: $6.99 for single comics with no limit. We do not combine shipping.", "no"),
])
def test_combining_reads_the_sellers_words(text, answer):
    assert sc.combining(text)[0] == answer


def test_a_live_snipe_above_its_max_does_not_count():
    got = check({"1": 10, "2": 10}, {"90": listing(price=22.5)}, snipes=[snipe()])
    assert got["1"]["verdict"] == "DROP"
    assert "2 bids with this seller, $20 total, not counting 1 already above its max" in got["1"]["why"]
    assert verdicts({"1": 10, "2": 10}, {"90": listing(price=20)}, snipes=[snipe()])["1"] == "KEEP"


def test_a_planned_bid_above_its_max_is_dropped_and_does_not_count():
    got = check({"1": 10, "2": 10, "3": 50}, {"3": listing(price=60)})
    assert (got["3"]["verdict"], got["3"]["why"]) == ("DROP", "already at $60, above its $50 max")
    assert got["1"]["verdict"] == got["2"]["verdict"] == "DROP"


def test_an_outbid_must_have_is_for_the_user_and_does_not_count():
    got = check({"1": 10, "2": 10, "3": 50}, {"3": listing(price=60)}, tiers={"3": "must_have"})
    assert (got["3"]["verdict"], got["3"]["why"]) == (
        "CHECK", "Must-Have; already at $60, above its $50 max")
    assert got["1"]["verdict"] == "DROP"


def test_drops_come_first_and_cells_are_escaped():
    out = sc.render(list(check({"1": 40, "2": 5}).values()))
    assert out.index("| DROP |") < out.index("| KEEP |")
    assert "[Book 2](https://www.ebay.com/itm/2)" in out
    assert out.endswith("1 keep, 0 check, 1 drop")


def run_main(tmp_path, monkeypatch, *extra, get=lambda *a: []):
    (tmp_path / "r.json").write_text(json.dumps([{"item_id": "1", "max_bid": 5}]))
    (tmp_path / "w.json").write_text(json.dumps([{"item_id": "1", "wish_tier": None}]))
    (tmp_path / "f.json").write_text('a table line\n' + json.dumps(
        {"item_id": "1", "fmv_low": 20, "fmv_high": 40}) + "\n" + json.dumps(
        {"item_id": "2", "fmv_low": None, "fmv_high": None}))
    monkeypatch.setenv("COMICS_SERVER_URL", "http://s")
    monkeypatch.setattr(sc.sa, "_get", get)
    monkeypatch.setattr(sc, "load_config", lambda: ("a", "b", "c"))
    monkeypatch.setattr(sc, "get_token", lambda *a: "t")
    monkeypatch.setattr(sc, "fetch_item_with_status", lambda *a: (listing(), 200))
    sc.main([str(tmp_path / "r.json"), "--working-list", str(tmp_path / "w.json"),
             "--fmv", str(tmp_path / "f.json"), *extra])


def test_main_prints_the_table(tmp_path, monkeypatch, capsys):
    run_main(tmp_path, monkeypatch, "--shipping", "1=0.5", "--plan-out", str(tmp_path / "p.json"))
    out = capsys.readouterr().out
    assert "1 keep, 0 check, 0 drop" in out and "- bob: 1" in out
    [saved] = json.loads((tmp_path / "p.json").read_text())
    assert (saved["verdict"], saved["fmv"], saved["shipping"]) == ("KEEP", 30, 0.5)


@pytest.mark.parametrize("extra", [("--shipping", "2=1"), ("--shipping", "1=free")])
def test_main_rejects_a_bad_shipping_value(tmp_path, monkeypatch, capsys, extra):
    with pytest.raises(SystemExit) as e:
        run_main(tmp_path, monkeypatch, *extra)
    assert e.value.code == 1 and not capsys.readouterr().out


def test_main_fails_without_the_live_snipes(tmp_path, monkeypatch, capsys):
    def down(*a):
        raise sc.sa.SlabAlertError("down")
    with pytest.raises(SystemExit) as e:
        run_main(tmp_path, monkeypatch, get=down)
    assert e.value.code == 1 and not capsys.readouterr().out
