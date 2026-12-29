"""ebay-leftovers: what it may cancel, and everything that must stop it."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import leftovers as lo
from tests.test_shipping_check import listing

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)


def at(**ago):
    return (NOW - timedelta(**ago)).isoformat()


def bid(item_id, status="PENDING", ends=None, **kw):
    ends = ends or (at(hours=1) if status != "PENDING" else at(hours=-5))
    return {"id": int(item_id) + 100, "item_id": item_id, "title": f"Book {item_id}",
            "max_bid": 10.0, "snipe_group": 0, "end_date_iso": ends, "added_at": at(days=2),
            "status": status, "prior_status": None, "seller": "bob", **kw}


def entry(item_id, **kw):
    return {"item_id": item_id, "title": f"Book {item_id}", "seller": "bob", "max_bid": 10.0,
            "shipping": 6.0, "fmv": 15.0, "must_have": False, "tier_known": True,
            "verdict": "KEEP", "group": 0, "bid_id": int(item_id) + 100, "at": at(days=2), **kw}


class World:
    """Four $10 bids with bob, a passing group. Books 1 and 2 are lost."""

    def __init__(self, tmp_path):
        self.log = tmp_path / "leftovers.jsonl"
        self.plan = {i: entry(i) for i in "1234"}
        self.bids = [bid("1", "LOST"), bid("2", "LOST"), bid("3"), bid("4")]
        self.listings, self.removed, self.answer = {}, [], ("canceled", "")
        self.on_remove = lambda item_id: None

    def get(self, path):
        if path == "/api/bids":
            return [dict(b) for b in self.bids]
        assert path == "/api/comics/snipes"
        return [{**b, "max_bid_numeric": b["max_bid"], "removal_pending": b.get("removing", False),
                 "blocked_reason": None} for b in self.bids if b["status"] == "PENDING"]

    def fetch(self, item_id):
        got = self.listings.get(item_id, listing())
        return (None, got) if isinstance(got, int) else (got, 200)

    def remove(self, item_id):
        self.removed.append(item_id)
        self.on_remove(item_id)
        return self.answer

    def run(self, live=True):
        return lo.run(self.plan, self.log, live=live, get=self.get, fetch=self.fetch,
                      remove=self.remove, clock=lambda: NOW)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_losses_that_break_the_group_cancel_the_rest(world):
    lines = world.run()
    assert world.removed == ["3", "4"]
    assert [x["action"] for x in lines] == ["canceled", "canceled"]
    assert "2 bids with this seller, $20 total" in lines[0]["why"]
    assert [json.loads(x) for x in world.log.read_text().splitlines()] == lines


def test_a_dry_run_cancels_nothing_and_records_each_once(world):
    assert [x["action"] for x in world.run(live=False)] == ["would_cancel"] * 2
    assert world.run(live=False) == [] and world.removed == []
    assert len(world.log.read_text().splitlines()) == 2
    assert [x["action"] for x in world.run()] == ["canceled"] * 2  # a dry line is no bar


def nothing(world):
    assert world.run() == [] and world.removed == []


def test_a_group_that_still_passes_is_left_alone(world):
    world.bids[0] = bid("1")
    nothing(world)


@pytest.mark.parametrize("won", [
    {"status": "WON"},
    {"status": "REMOVED", "prior_status": "WON"},          # swept by a purge
    {"status": "WON", "item_id": "9", "id": 9},            # not from a buy run
    {"status": "WON", "item_id": "9", "id": 9, "seller": None},  # eBay names the seller
    {"status": "WON", "item_id": "9", "id": 9, "end_date_iso": at(days=6)},
])
def test_a_win_with_the_seller_stops_it(world, won):
    world.bids.append({**bid("1", "WON"), **won})
    nothing(world)


def test_an_old_win_or_one_with_another_seller_does_not_stop_it(world):
    world.bids += [bid("8", "WON", at(days=30)), bid("9", "WON", seller="ann")]
    assert len(world.run()) == 2


@pytest.mark.parametrize("unread", [
    bid("1", "ENDED"), bid("1", "FAILED"), bid("1", ends=at(minutes=1)),
    bid("9", "ENDED", seller=None), {**bid("9"), "end_date_iso": None},
])
def test_a_result_that_cannot_be_read_stops_it(world, unread):
    world.bids.append(unread)
    nothing(world)


def test_a_win_ebay_cannot_name_the_seller_of_stops_it(world):
    world.bids.append(bid("9", "WON", seller=None))
    world.listings["9"] = 404
    nothing(world)


def test_nothing_happens_before_a_loss(world):
    world.bids = [bid("3"), bid("4")]  # a group that never passed, or was cut by hand
    nothing(world)
    world.bids.append(bid("1", "LOST", at(days=3)))  # lost before these were placed
    nothing(world)


@pytest.mark.parametrize("change", [
    {"must_have": True}, {"tier_known": False}, {"shipping": None},
    {"verdict": "DROP"},   # the user kept it against the check
    {"fmv": None, "max_bid": 40.0},  # no expected price: the check says CHECK
])
def test_books_it_may_never_cancel(world, change):
    world.plan["3"].update(change)
    world.bids[2]["max_bid"] = world.plan["3"]["max_bid"]
    world.run()
    assert "3" not in world.removed


@pytest.mark.parametrize("change", [
    {"max_bid": 12.0}, {"snipe_group": 7}, {"id": 999}, {"removing": True},
    {"end_date_iso": at(minutes=-1)},  # too late to be sure of the cancel
])
def test_a_snipe_changed_since_or_nearly_over_is_left_alone(world, change):
    world.bids[2].update(change)
    world.run()
    assert "3" not in world.removed


def test_a_snipe_it_never_registered_is_left_alone_but_counts(world):
    world.bids.append(bid("9"))  # added by hand: 3 bids again, $30
    nothing(world)
    world.bids[-1]["max_bid"] = 5.0
    world.run()
    assert world.removed == ["3", "4"]


def test_an_outbid_snipe_is_left_to_lose(world):
    world.listings["3"] = listing(price=50)
    world.run()
    assert world.removed == ["4"]


def test_an_ebay_failure_cancels_nothing(world):
    world.listings["4"] = 500
    with pytest.raises(lo.sc.CheckError):
        world.run()
    assert world.removed == []


def test_a_listing_that_is_gone_is_not_canceled(world):
    world.listings["3"] = 404
    world.run()
    assert "3" not in world.removed


def test_a_win_that_lands_midway_stops_the_next_cancel(world):
    world.on_remove = lambda item_id: world.bids.append(bid("1", "WON"))
    assert len(world.run()) == 1 and world.removed == ["3"]


def test_a_failed_cancel_is_logged_once_and_reported_every_time(world):
    world.answer = ("failed", "HTTP 503")
    assert len(world.run()) == len(world.run()) == 2
    assert len(world.log.read_text().splitlines()) == 2


def test_nothing_is_read_from_gixen_or_ebay_without_a_registered_snipe(world):
    world.plan = {}
    world.fetch = None
    get, asked = world.get, []
    world.get = lambda path: asked.append(path) or get(path)
    nothing(world)
    assert asked == ["/api/bids"]


def test_register_takes_only_what_this_batch_created():
    judged = [{**entry(i), "price": 1} for i in "12345"]
    judged[3]["max_bid"] = 20.0  # not the bid that was placed
    results = {"rows": [
        {"item_id": "1", "status": "added", "created": True},
        {"item_id": "2", "status": "updated", "created": False},  # live before the batch
        {"item_id": "3", "status": "failed", "created": None},
        {"item_id": "4", "status": "added", "created": True}]}
    old = {"7": entry("7", at=at(days=31)), "8": entry("8")}
    plan, n = lo.register(judged, results, [bid(i, snipe_group=2) for i in "12345"], old, NOW)
    assert (sorted(plan), n) == (["1", "8"], 1)
    assert (plan["1"]["bid_id"], plan["1"]["group"], plan["1"]["at"]) == (101, 2, NOW.isoformat())


class Response:
    def __init__(self, code, body):
        self.status_code, self.body = code, body

    def json(self):
        return self.body


@pytest.mark.parametrize("answer,action", [
    (Response(200, {"status": "REMOVED"}), "canceled"),
    (Response(202, {"status": "REMOVAL_PENDING"}), "pending"),
    (Response(503, {}), "failed"),
    (lo.requests.exceptions.ReadTimeout(), "failed"),
])
def test_cancel_reports_what_the_server_said(monkeypatch, answer, action):
    def delete(url, timeout):
        assert url == "http://s/api/bids/3"
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(lo.requests, "delete", delete)
    assert lo.cancel("http://s", "3")[0] == action


@pytest.mark.parametrize("env,argv,live", [
    (None, [], False), ("0", [], False), ("1", [], True), (None, ["--live"], True)])
def test_main_is_a_dry_run_unless_told_otherwise(monkeypatch, tmp_path, env, argv, live):
    monkeypatch.setenv("COMICS_SERVER_URL", "http://s")
    monkeypatch.delenv("LEFTOVERS_LIVE", raising=False)
    if env:
        monkeypatch.setenv("LEFTOVERS_LIVE", env)
    monkeypatch.setattr(lo, "PLAN", tmp_path / "none.json")
    got = {}
    monkeypatch.setattr(lo, "run", lambda *a, **k: got.update(k) or [])
    lo.main(argv)
    assert got["live"] is live


def test_main_registers(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COMICS_SERVER_URL", "http://s")
    monkeypatch.setattr(lo, "PLAN", tmp_path / "plan.json")
    monkeypatch.setattr(lo.sa, "_get", lambda base, path: [bid("1")])
    (tmp_path / "j.json").write_text(json.dumps([entry("1")]))
    (tmp_path / "r.json").write_text(json.dumps(
        {"rows": [{"item_id": "1", "status": "added", "created": True}]}))
    lo.main(["--register", str(tmp_path / "j.json"), "--results", str(tmp_path / "r.json")])
    assert capsys.readouterr().out == "registered 1 of 1 checked bids\n"
    assert list(lo.read_plan(lo.PLAN)) == ["1"]
