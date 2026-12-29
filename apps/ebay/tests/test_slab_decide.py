"""Tests for slab_decide.py (BUI-1562, BUI-1680). Every network edge and every
command is faked: nothing here can place a bid."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import slab_alerts as sa
import slab_decide as sd

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
ITEM = "111111111111"
OTHER = "222222222222"  # another copy of the same book


def ebay_item(**kw):
    item = {"buyingOptions": ["AUCTION"], "seller": {"username": "s1"},
            "itemEndDate": (NOW + timedelta(hours=3)).isoformat(),
            "currentBidPrice": {"value": "300.00", "currency": "USD"}}
    return {**item, **kw}


class World:
    """The fakes, plus what they saw. `snipes` is the Gixen queue."""

    def __init__(self, tmp_path):
        self.state_path = tmp_path / "state.json"
        self.ratings, self.adds, self.snipes = [], [], []
        self.row = {"item_id": ITEM, "comic_id": 7, "grade": 9.8, "title": "ASM #300 CGC 9.8",
                    "listing_type": "Auction", "alerted_max_bid": 402}
        self.books = [{"comic_id": 7, "title": "Amazing Spider-Man", "issue": "300",
                       "year": 1988}]
        self.item = ebay_item()
        self.owned = {"match_status": "not_in_cache", "verdict": "Not in collection", "flags": []}
        self.owned_rc = self.list_rc = 0
        self.bids = []  # GET /api/bids rows
        self.add_result = {"status": "added", "max_bid": 402.0}
        self.add_lands, self.add_rc, self.add_raises = True, 0, None
        self.server_down = False
        self.attempt_when_added = None

    def get(self, base, path, params=None):
        if self.server_down:
            raise sa.SlabAlertError("GET failed")
        if path == "/api/comics/slab-alerts":
            return {"copies": [self.row, dict(self.row, item_id=OTHER)] if self.row else []}
        if path == "/api/bids":
            return [b for b in self.bids if b["item_id"] == params["item_id"]]
        assert path == "/api/comics/slab-watch"
        return {"items": self.books}

    def post(self, base, path, body):
        if self.server_down:
            raise sa.SlabAlertError("POST failed")
        assert path == "/api/comics/slab-alerts/ratings"
        self.ratings += [(r["item_id"], r["rating"]) for r in body["ratings"]]
        return {}

    def run(self, argv, *, env=None, timeout=None, cwd=None):
        assert env["COMICS_SERVER_URL"] == "http://srv"  # else gixen skips the server
        if argv[:2] == ["gixen", "list"]:
            return self.list_rc, json.dumps(self.snipes), "list broke"
        if argv[:3] == ["locg", "collection", "check-batch"]:
            return self.owned_rc, json.dumps({"results": [self.owned]}), "unreachable"
        assert argv[:2] == ["gixen", "add-batch"]
        (row,) = json.loads(Path(argv[2]).read_text())
        self.adds.append(row)
        if self.state_path.exists():
            self.attempt_when_added = json.loads(
                self.state_path.read_text())["attempts"].get(row["item_id"])
        if self.add_lands:
            self.snipes.append({"item_id": row["item_id"], "status": "PENDING",
                                "max_bid": f"{row['max_bid']:.2f} USD"})
        if self.add_raises:
            raise self.add_raises
        if self.add_result is not None:
            Path(argv[4]).write_text(json.dumps(
                {"rows": [{"item_id": row["item_id"], **self.add_result}]}))
        return self.add_rc, "", "add broke"

    def go(self, action="snipe", item=ITEM, bid=402, **kw):
        """(exit code, text) of one ebay-slab-decide run."""
        kw.setdefault("fetch", lambda _id: self.item)
        return sd.decide(action, item, bid if action == "snipe" else None, run=self.run,
                         now=lambda: NOW, sleep=lambda s: None, **kw)

    def state(self):
        return json.loads(self.state_path.read_text())


@pytest.fixture
def w(monkeypatch, tmp_path):
    world = World(tmp_path)
    monkeypatch.setenv("COMICS_SERVER_URL", "http://srv")
    monkeypatch.setenv("SLAB_BUTTONS_STATE_FILE", str(world.state_path))
    monkeypatch.setattr(sa, "_get", world.get)
    monkeypatch.setattr(sa, "_post", world.post)
    return world


# --- the answer -------------------------------------------------------------


def test_snipe_adds_once_at_the_stored_bid(w):
    assert w.go() == (0, "Snipe added at $402")
    (row,) = w.adds
    assert (row["item_id"], row["max_bid"], row["certifier"], row["group"]) == (ITEM, 402, "cgc", 0)
    assert w.attempt_when_added["state"] == "started"  # recorded before the add ran
    assert w.ratings == [(ITEM, "act")]
    assert w.go() == (0, "Snipe already added at $402") and len(w.adds) == 1


def test_skip_and_bought_only_rate(w):
    assert w.go("skip") == (0, "Recorded: skip")
    assert w.go("bought") == (0, "Recorded: bought")
    assert w.ratings == [(ITEM, "pass"), (ITEM, "act")] and w.adds == []


def test_skip_after_an_add_says_the_snipe_stays(w):
    w.go()
    code, text = w.go("skip")
    assert code == 0 and "does not cancel the $402 snipe" in text


def test_dry_run_changes_nothing(w):
    assert w.go(dry_run=True) == (0, "Would add a snipe at $402")
    assert w.adds == w.ratings == [] and not w.state_path.exists()


# --- one snipe only ---------------------------------------------------------


def test_removed_snipe_is_not_added_again(w):
    w.go()
    w.snipes.clear()
    assert w.go() == (3, "This snipe was added earlier at $402 and isn't on Gixen now. "
                         "Run /comic:buy.")
    assert len(w.adds) == 1


def test_unreadable_list_claims_nothing(w):
    w.go()
    w.list_rc = 1
    code, text = w.go()
    assert code == 3 and "could not be read" in text and len(w.adds) == 1


def test_a_record_from_the_button_job_still_blocks(w):
    """The state file outlives the retired job, with its extra keys."""
    w.state_path.write_text(json.dumps({
        "queue": [], "seeded": True, "telegram_offset": 6, "ratings": {}, "attempts": {
            ITEM: {"state": "added", "max_bid": 402, "at": NOW.isoformat(), "comic_id": 7}}}))
    assert w.go()[0] == 3 and w.adds == []


def bid_row(status, id=1, **kw):
    return {"id": id, "item_id": ITEM, "status": status, "max_bid": 402.0,
            "winning_bid": None, "prior_status": None, **kw}


@pytest.mark.parametrize("rows,blocked", [
    ([bid_row("PENDING")], True),
    ([bid_row("WON")], True),
    ([bid_row("ENDED")], True),                               # result unknown
    ([bid_row("ENDED", winning_bid=402.0)], True),            # a tie is not a loss
    ([bid_row("REMOVED", prior_status="WON")], True),         # swept win, not collected yet
    ([bid_row("REMOVED", prior_status="ENDED")], True),
    ([bid_row("REMOVED")], True),                             # no record of what it was
    ([], True),
    ([bid_row("PENDING"), bid_row("LOST", id=2)], True),
    ([bid_row("LOST")], False),
    ([bid_row("FAILED")], False),
    ([bid_row("ENDED", winning_bid=500.0)], False),
    ([bid_row("REMOVED", prior_status="PENDING")], False),    # he removed it
    ([bid_row("REMOVED", prior_status="LOST")], False),
    ([bid_row("WON"), bid_row("LOST", id=2)], False),
])
@pytest.mark.parametrize("state", ["added", "uncertain"])
def test_second_copy_waits_on_the_first(w, state, rows, blocked):
    w.go()
    saved = w.state()
    assert saved["attempts"][ITEM]["comic_id"] == 7
    saved["attempts"][ITEM]["state"] = state
    w.state_path.write_text(json.dumps(saved))
    w.bids = rows
    code, text = w.go(item=OTHER)
    assert len(w.adds) == (1 if blocked else 2)
    if blocked:
        assert code == 3 and "another copy" in text
        assert text.endswith("Run /comic:buy to bid on both.")
    else:
        assert (code, text) == (0, "Snipe added at $402")


def test_unreadable_first_copy_refuses_and_another_book_does_not_block(w):
    w.go()
    w.bids = [{"item_id": ITEM}]  # malformed
    assert "could not be checked" in w.go(item=OTHER)[1] and len(w.adds) == 1
    saved = w.state()
    saved["attempts"][ITEM]["comic_id"] = 8
    w.state_path.write_text(json.dumps(saved))
    w.go(item=OTHER)
    assert len(w.adds) == 2


class Killed(BaseException):
    pass


@pytest.mark.parametrize("landed,code,reply", [
    (True, 0, "Snipe added at $402"), (False, 3, "Snipe uncertain")])
def test_crash_during_the_add_is_settled_from_the_list(w, landed, code, reply):
    w.add_lands, w.add_raises = landed, Killed()
    with pytest.raises(Killed):
        w.go()
    w.add_raises = None
    got, text = w.go()
    assert got == code and text.startswith(reply) and len(w.adds) == 1


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("result", [
    None, {"status": "indeterminate", "max_bid": 402.0, "error": "timed out"},
    {"status": "failed", "max_bid": 402.0, "error": "Server returned 503"},
    {"status": "updated", "max_bid": 402.0}, {"status": "new-status"}])
def test_unclear_result_is_settled_from_the_list_and_never_retried(w, result, landed):
    w.add_result, w.add_rc, w.add_lands = result, 1, landed
    code, text = w.go()
    if landed:
        assert (code, text) == (0, "Snipe added at $402")
        return
    assert code == 3 and text.startswith("Snipe uncertain")
    assert w.go()[1].startswith("Snipe uncertain") and len(w.adds) == 1


def test_unclear_result_with_an_unreadable_list_is_uncertain(w):
    w.add_result = {"status": "indeterminate", "max_bid": 402.0}
    real = w.run

    def run(argv, **k):
        out = real(argv, **k)
        if argv[1] == "add-batch":
            w.list_rc = 1
        return out
    w.run = run
    code, text = w.go()
    assert code == 3 and text.startswith("Snipe uncertain") and len(w.adds) == 1


@pytest.mark.parametrize("result", [
    {"status": "blocked", "max_bid": 402.0, "error": "over FMV"},
    {"status": "not_attempted", "max_bid": None},
    {"status": "failed", "max_bid": None, "error": "auction already ended"}])
def test_result_that_never_reached_gixen_allows_another_try(w, result):
    good, w.add_result, w.add_lands = w.add_result, result, False
    code, text = w.go()
    assert code == 3 and text.startswith("No snipe added:") and "Run /comic:buy" in text
    w.add_result, w.add_lands = good, True
    assert w.go() == (0, "Snipe added at $402")


def test_command_that_cannot_run_is_not_uncertain(w):
    w.add_raises, w.add_lands = PermissionError("no"), False
    assert w.go()[1].startswith("No snipe added") and w.state()["attempts"] == {}


def test_no_add_when_the_attempt_cannot_be_recorded(w, monkeypatch):
    real = sa.save_state

    def full(path, state):
        if state["attempts"]:
            raise OSError("disk full")
        real(path, state)
    monkeypatch.setattr(sa, "save_state", full)
    with pytest.raises(sd.StateError):
        w.go()
    assert w.adds == []
    monkeypatch.setattr(sa, "save_state", real)
    assert w.go()[0] == 0 and len(w.adds) == 1


# --- the price --------------------------------------------------------------


@pytest.mark.parametrize("row", [
    {"alerted_max_bid": None}, {"listing_type": "BIN"}, {"alerted_max_bid": 402.5},
    {"alerted_max_bid": 450}, {"alerted_max_bid": 350}])  # alerted again since the post
def test_no_snipe_without_a_matching_stored_price(w, row):
    w.row.update(row)
    code, text = w.go()
    assert code == 3 and w.adds == [] and w.ratings == [(ITEM, "act")]
    assert text.startswith("No snipe added:") and text.endswith("Run /comic:buy.")


def test_another_price_names_both(w):
    assert "you were shown $450, but the latest alert for this copy says $402" in w.go(bid=450)[1]


def test_missing_row_and_old_server_row_add_nothing(w):
    del w.row["alerted_max_bid"]
    assert "no stored max bid" in w.go()[1]
    w.row = None
    assert "not on the comics server" in w.go()[1] and w.adds == []


# --- the checks -------------------------------------------------------------


@pytest.mark.parametrize("item,why", [
    (None, "may have ended"),
    (ebay_item(buyingOptions=["FIXED_PRICE"]), "not an auction"),
    (ebay_item(itemEndDate=None), "no end time"),
    (ebay_item(itemEndDate=(NOW - timedelta(minutes=1)).isoformat()), "has ended"),
    (ebay_item(itemEndDate=(NOW + timedelta(minutes=4)).isoformat()), "too late"),
    (ebay_item(currentBidPrice={"value": "402.00", "currency": "USD"}), "at or above"),
    (ebay_item(currentBidPrice={"value": "nan", "currency": "USD"}), "no current bid"),
    (ebay_item(currentBidPrice={"value": "300", "currency": "GBP"}), "US dollars"),
    (ebay_item(currentBidPrice={}), "no current bid"),
])
def test_auction_checks_refuse(w, item, why):
    w.item = item
    code, text = w.go()
    assert code == 3 and w.adds == [] and why in text


def test_ebay_failure_refuses_even_when_it_exits(w):
    def boom(_id):
        raise SystemExit(1)
    assert "eBay could not be read" in w.go(fetch=boom)[1] and w.adds == []


@pytest.mark.parametrize("owned,why", [
    ({"match_status": "in_collection"}, "already own"),
    ({"match_status": "ambiguous_cross_volume", "verdict": "Which <volume>?"},
     "Which <volume>?"),
    ({"match_status": "not_in_cache", "flags": [{"message": "Pattern A"}]}, "Pattern A"),
    ({"match_status": "not_in_cache", "verdict": "Not in cache (cache 20 days stale)"},
     "out of date"),
    ({}, "unsure"),
])
def test_only_a_clean_not_owned_verdict_passes(w, owned, why):
    w.owned = owned
    code, text = w.go()
    assert code == 3 and w.adds == [] and why in text


def test_failed_collection_check_or_missing_book_refuses(w):
    w.owned_rc = 1
    assert "collection check failed" in w.go()[1]
    w.owned_rc, w.books = 0, []
    assert "hunt list" in w.go()[1] and w.adds == []


def test_existing_snipe_or_unreadable_list_refuses(w):
    w.snipes = [{"item_id": ITEM, "status": "PENDING", "max_bid": "250.00 USD"}]
    assert "already has a snipe" in w.go()[1]
    w.snipes, w.list_rc = [], 1
    assert "could not be read" in w.go()[1] and w.adds == []


def test_unexpected_error_adds_nothing(w, monkeypatch):
    def boom(self, row):
        raise RuntimeError("bug")
    monkeypatch.setattr(sd.Decision, "check_not_owned", boom)
    code, text = w.go()
    assert code == 3 and "internal error" in text and w.adds == []


# --- server, lock, arguments --------------------------------------------------


def test_server_down_adds_nothing_and_the_next_run_sends_the_rating(w):
    w.server_down = True
    code, text = w.go()
    assert code == 3 and "comics server could not be read" in text and w.adds == []
    code, text = w.go("skip", item=OTHER)
    assert code == 1 and "not stored yet" in text
    w.server_down = False
    w.go("bought", item="333333333333")
    assert w.ratings == [(ITEM, "act"), (OTHER, "pass"), ("333333333333", "act")]


def test_waits_for_the_lock_then_gives_up(w):
    lock = sa.try_lock(w.state_path)
    with pytest.raises(sa.SlabAlertError, match="run is active"):
        w.go(wait=10)
    lock.close()
    assert w.adds == []


def test_no_server_url_or_a_corrupt_state_file_stops_the_run(w, monkeypatch):
    w.state_path.write_text("{")
    with pytest.raises(sa.SlabAlertError):
        w.go()
    monkeypatch.setattr(sd, "_server_base", lambda: "")
    with pytest.raises(sa.SlabAlertError):
        w.go()
    assert w.adds == []


@pytest.mark.parametrize("argv", [["snipe", ITEM], ["skip", ITEM, "--max-bid", "5"],
                                  ["snipe", "https://x", "--max-bid", "5"]])
def test_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit) as e:
        sd.main(argv)
    assert e.value.code == 2
