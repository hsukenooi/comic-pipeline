"""Tests for slab_buttons.py (BUI-1562). Every network edge and every command
is faked: nothing here can place a bid or call Telegram."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import slab_alerts as sa
import slab_buttons as sb

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
ITEM = "111111111111"
OTHER = "222222222222"  # another copy of the same book


def press(uid, action="act", item=ITEM, text="Snipe $402", chat=42, message_id=7, markup=True):
    data = f"sa:{action}:{item}"
    message = {"chat": {"id": chat}, "message_id": message_id}
    if markup:
        message["reply_markup"] = {"inline_keyboard": [[
            {"text": text, "callback_data": f"sa:act:{item}"},
            {"text": "Skip", "callback_data": f"sa:pass:{item}"}]]}
    return {"update_id": uid, "callback_query": {"id": f"cq{uid}", "data": data,
                                                 "message": message}}


def ebay_item(**kw):
    item = {"buyingOptions": ["AUCTION"], "seller": {"username": "s1"},
            "itemEndDate": (NOW + timedelta(hours=3)).isoformat(),
            "currentBidPrice": {"value": "300.00", "currency": "USD"}}
    return {**item, **kw}


class World:
    """The fakes, plus what they saw. `snipes` is the Gixen queue."""

    def __init__(self, tmp_path):
        self.state_path = tmp_path / "buttons.json"
        self.scan_state = tmp_path / "scan.json"
        self.updates, self.replies, self.ratings = [], [], []
        self.offsets, self.answered, self.adds, self.snipes = [], [], [], []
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
        self.server_down = self.telegram_down = self.replies_down = False
        self.attempt_when_added = None

    def tg(self, token, method, payload, **k):
        if method == "getUpdates":
            if self.telegram_down:
                raise sa.SlabAlertError("telegram down")
            self.offsets.append(payload.get("offset"))
            return [u for u in self.updates if u["update_id"] >= payload.get("offset", 0)]
        if method == "answerCallbackQuery":
            self.answered.append(payload["callback_query_id"])
            return True
        assert method == "sendMessage"
        if self.replies_down:
            raise sa.SlabAlertError("send failed")
        self.replies.append(payload)
        return {"message_id": 99}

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

    def go(self, *updates, dry_run=False, now=NOW, fetch=None):
        self.updates += updates
        lines = []
        problems = sb.run_once(dry_run=dry_run, run=self.run, now=lambda: now,
                               out=lines.append, fetch=fetch or (lambda _id: self.item))
        self.lines = lines
        return problems

    def state(self):
        return json.loads(self.state_path.read_text())

    @property
    def texts(self):
        return [r["text"] for r in self.replies]


@pytest.fixture
def w(monkeypatch, tmp_path):
    world = World(tmp_path)
    for k, v in {"COMICS_SERVER_URL": "http://srv", "TELEGRAM_BOT_TOKEN": "T",
                 "TELEGRAM_CHAT_ID": "42", "SLAB_BUTTONS_STATE_FILE": str(world.state_path),
                 "SLAB_ALERT_STATE_FILE": str(world.scan_state)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("SLAB_ALERT_READ_BUTTONS", raising=False)
    monkeypatch.setattr(sa, "telegram_call", world.tg)
    monkeypatch.setattr(sa, "_get", world.get)
    monkeypatch.setattr(sa, "_post", world.post)
    return world


# --- the tap ----------------------------------------------------------------


def test_snipe_tap_adds_at_the_stored_bid_and_replies_under_the_alert(w):
    assert w.go(press(5)) == []
    (row,) = w.adds
    assert (row["item_id"], row["max_bid"], row["certifier"], row["group"]) == (ITEM, 402, "cgc", 0)
    assert w.attempt_when_added["state"] == "started"  # recorded before the add ran
    assert w.texts == ["Snipe added at $402"]
    assert w.replies[0]["reply_parameters"]["message_id"] == 7
    assert w.ratings == [(ITEM, "act")] and w.answered == ["cq5"]
    assert w.state()["queue"] == [] and w.state()["telegram_offset"] == 6


def test_skip_tap_records_pass_and_says_nothing(w):
    assert w.go(press(5, "pass")) == []
    assert w.ratings == [(ITEM, "pass")] and w.adds == [] and w.replies == []


def test_quiet_run_writes_no_output_and_no_reply(w, capsys):
    w.go()
    w.go()
    assert w.lines == [] and w.replies == [] and w.ratings == []
    assert capsys.readouterr() == ("", "")


def test_presses_from_other_chats_and_formats_are_passed_over(w):
    w.go(press(5, chat=99), {"update_id": 6, "message": {"text": f"sa:act:{ITEM}"}},
         {"update_id": 7, "callback_query": {"id": "x", "data": "other"}},
         {"update_id": 8, "callback_query": {"id": "y", "data": f"sa:act:{ITEM}",
                                             "message": None}})
    assert w.adds == [] and w.ratings == [] and w.replies == []
    assert w.state()["telegram_offset"] == 9


# --- one snipe only ---------------------------------------------------------


def test_double_tap_and_a_later_tap_add_once(w):
    w.go(press(5), press(6))
    assert len(w.adds) == 1 and w.texts == ["Snipe added at $402"]
    w.go(press(7, message_id=8))
    assert len(w.adds) == 1 and w.texts[-1] == "Snipe already added at $402"


def test_removed_snipe_is_not_added_again(w):
    w.go(press(5))
    w.snipes.clear()
    w.go(press(6))
    assert len(w.adds) == 1
    assert w.texts[-1] == ("This snipe was added earlier at $402 and isn't on Gixen now. "
                           "Run /comic:buy.")


def test_later_tap_with_an_unreadable_list_claims_nothing(w):
    w.go(press(5))
    w.list_rc = 1
    w.go(press(6))
    assert len(w.adds) == 1 and "could not be read" in w.texts[-1]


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
    w.go(press(5))
    saved = w.state()
    assert saved["attempts"][ITEM]["comic_id"] == 7
    saved["attempts"][ITEM]["state"] = state
    w.state_path.write_text(json.dumps(saved))
    w.bids = rows
    w.go(press(6, item=OTHER))
    assert len(w.adds) == (1 if blocked else 2)
    if blocked:
        assert "another copy" in w.texts[-1]
        assert w.texts[-1].endswith("Run /comic:buy to bid on both.")
    else:
        assert w.texts[-1] == "Snipe added at $402"


def test_two_copies_tapped_together_add_one(w):
    w.bids = [bid_row("PENDING")]
    w.go(press(5), press(6, item=OTHER))
    assert [a["item_id"] for a in w.adds] == [ITEM]


def test_unreadable_first_copy_refuses_and_another_book_does_not_block(w):
    w.go(press(5))
    w.bids = [{"item_id": ITEM}]  # malformed
    w.go(press(6, item=OTHER))
    assert len(w.adds) == 1 and "could not be checked" in w.texts[-1]
    saved = w.state()
    saved["attempts"][ITEM]["comic_id"] = 8
    w.state_path.write_text(json.dumps(saved))
    w.go(press(7, item=OTHER))
    assert len(w.adds) == 2


def test_replayed_update_adds_once(w):
    w.go(press(5))
    state = w.state()
    state["telegram_offset"] = 5  # as if the offset write was lost
    w.state_path.write_text(json.dumps(state))
    w.go()
    assert len(w.adds) == 1


class Killed(BaseException):
    pass


@pytest.mark.parametrize("landed,reply", [
    (True, "Snipe added at $402"), (False, "Snipe uncertain")])
def test_crash_during_the_add_is_settled_from_the_list(w, landed, reply):
    w.add_lands, w.add_raises = landed, Killed()
    with pytest.raises(Killed):
        w.go(press(5))
    w.add_raises = None
    w.go()
    assert len(w.adds) == 1 and w.texts[0].startswith(reply)


def test_crash_between_the_add_and_the_reply_does_not_add_again(w, monkeypatch):
    real = sb.Buttons.send_reply

    def die(*a):
        raise Killed
    monkeypatch.setattr(sb.Buttons, "send_reply", die)
    with pytest.raises(Killed):
        w.go(press(5))
    monkeypatch.setattr(sb.Buttons, "send_reply", real)
    w.go()
    assert len(w.adds) == 1 and w.texts == ["Snipe added at $402"]


def test_failed_reply_is_retried_without_a_second_add(w):
    w.replies_down = True
    assert w.go(press(5)) and w.replies == []
    w.replies_down = False
    assert w.go() == []
    assert len(w.adds) == 1 and w.texts == ["Snipe added at $402"]


def test_reply_retries_are_bounded(w):
    w.replies_down = True
    w.go(press(5))
    for _ in range(sb.MAX_REPLY_TRIES):
        w.go()
    assert w.state()["queue"] == [] and len(w.adds) == 1


@pytest.mark.parametrize("result", [
    None, {"status": "indeterminate", "max_bid": 402.0, "error": "timed out"},
    {"status": "failed", "max_bid": 402.0, "error": "Server returned 503"},
    {"status": "updated", "max_bid": 402.0}, {"status": "new-status"}])
def test_unclear_result_is_settled_from_the_list_and_never_retried(w, result):
    w.add_result, w.add_rc = result, 1
    w.go(press(5))
    assert w.texts == ["Snipe added at $402"]
    w.state_path.unlink()
    w.snipes.clear()
    w.updates.clear()
    w.add_lands = False
    w.go(press(6))
    assert w.texts[-1].startswith("Snipe uncertain")
    adds = len(w.adds)
    w.go(press(7))
    assert len(w.adds) == adds and w.texts[-1].startswith("Snipe uncertain")


def test_unclear_result_with_an_unreadable_list_is_uncertain(w, monkeypatch):
    w.add_result = {"status": "indeterminate", "max_bid": 402.0}
    real = w.run

    def run(argv, **k):
        out = real(argv, **k)
        if argv[1] == "add-batch":
            w.list_rc = 1
        return out
    w.run = run
    w.go(press(5))
    assert w.texts[0].startswith("Snipe uncertain") and len(w.adds) == 1


@pytest.mark.parametrize("result", [
    {"status": "blocked", "max_bid": 402.0, "error": "over FMV"},
    {"status": "not_attempted", "max_bid": None},
    {"status": "failed", "max_bid": None, "error": "auction already ended"}])
def test_result_that_never_reached_gixen_allows_a_new_tap(w, result):
    good, w.add_result, w.add_lands = w.add_result, result, False
    w.go(press(5))
    assert w.texts[0].startswith("No snipe added:") and "Run /comic:buy" in w.texts[0]
    w.add_result, w.add_lands = good, True
    w.go(press(6))
    assert w.texts[-1] == "Snipe added at $402"


def test_command_that_cannot_run_is_not_uncertain(w):
    w.add_raises, w.add_lands = PermissionError("no"), False
    w.go(press(5))
    assert w.texts[0].startswith("No snipe added") and w.state()["attempts"] == {}


def test_no_add_when_the_attempt_cannot_be_recorded(w, monkeypatch):
    w.go()
    real = sa.save_state

    def full(path, state):
        if state["attempts"]:
            raise OSError("disk full")
        real(path, state)
    monkeypatch.setattr(sa, "save_state", full)
    with pytest.raises(sb.StateError):
        w.go(press(5))
    assert w.adds == [] and w.replies == []
    monkeypatch.setattr(sa, "save_state", real)
    w.go()
    assert len(w.adds) == 1


# --- the price --------------------------------------------------------------


@pytest.mark.parametrize("row,tap", [
    ({"alerted_max_bid": None}, {}),
    ({"listing_type": "BIN"}, {}),
    ({"alerted_max_bid": 450}, {}),          # re-alerted higher: old button, old price
    ({"alerted_max_bid": 350}, {}),          # re-alerted lower
    ({"alerted_max_bid": 402.5}, {}),
    ({}, {"text": "Act"}),
    ({}, {"markup": False}),                 # a message Telegram no longer returns
])
def test_no_snipe_without_a_matching_stored_price(w, row, tap):
    w.row.update(row)
    w.go(press(5, **tap))
    assert w.adds == [] and w.ratings == [(ITEM, "act")]
    assert w.texts[0].startswith("No snipe added:") and w.texts[0].endswith("Run /comic:buy.")


def test_missing_row_and_old_server_row_add_nothing(w):
    del w.row["alerted_max_bid"]
    w.go(press(5))
    w.row = None
    w.go(press(6))
    assert w.adds == [] and "no stored max bid" in w.texts[0]
    assert "not on the comics server" in w.texts[1]


def test_thousands_separator_on_the_button(w):
    w.row["alerted_max_bid"] = 1402
    w.go(press(5, text="Snipe $1,402"))
    assert w.adds[0]["max_bid"] == 1402 and w.texts == ["Snipe added at $1,402"]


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
    w.go(press(5))
    assert w.adds == [] and why in w.texts[0]


def test_ebay_failure_refuses_even_when_it_exits(w):
    def boom(_id):
        raise SystemExit(1)
    w.go(press(5), fetch=boom)
    assert w.adds == [] and "eBay could not be read" in w.texts[0]


@pytest.mark.parametrize("owned,why", [
    ({"match_status": "in_collection"}, "already own"),
    ({"match_status": "ambiguous_cross_volume", "verdict": "Which <volume>?"},
     "Which &lt;volume&gt;?"),
    ({"match_status": "not_in_cache", "flags": [{"message": "Pattern A"}]}, "Pattern A"),
    ({"match_status": "not_in_cache", "verdict": "Not in cache (cache 20 days stale)"},
     "out of date"),
    ({}, "unsure"),
])
def test_only_a_clean_not_owned_verdict_passes(w, owned, why):
    w.owned = owned
    w.go(press(5))
    assert w.adds == [] and why in w.texts[0]


def test_failed_collection_check_or_missing_book_refuses(w):
    w.owned_rc = 1
    w.go(press(5))
    w.owned_rc, w.books = 0, []
    w.go(press(6))
    assert w.adds == []
    assert "collection check failed" in w.texts[0] and "hunt list" in w.texts[1]


def test_existing_snipe_or_unreadable_list_refuses(w):
    w.snipes = [{"item_id": ITEM, "status": "PENDING", "max_bid": "250.00 USD"}]
    w.go(press(5))
    w.snipes, w.list_rc = [], 1
    w.go(press(6))
    assert w.adds == []
    assert "already has a snipe" in w.texts[0] and "could not be read" in w.texts[1]


# --- isolation and order ----------------------------------------------------


def test_server_down_replies_adds_nothing_and_keeps_the_rating(w):
    w.server_down = True
    assert w.go(press(5))
    assert w.adds == [] and "comics server could not be read" in w.texts[0]
    assert w.state()["queue"] == [] and w.state()["telegram_offset"] == 6
    w.server_down = False
    assert w.go() == []
    assert w.ratings == [(ITEM, "act")] and w.adds == []


def test_one_bad_tap_does_not_block_the_next(w):
    other = "222222222222"

    def fetch(item_id):
        return ebay_item()
    rows = [dict(w.row, comic_id=["unhashable"], alerted_max_bid=402),
            dict(w.row, item_id=other)]

    def get(base, path, params=None):
        return {"copies": rows} if path.endswith("alerts") else {"items": w.books}
    sa._get = get  # restored by the fixture's monkeypatch
    w.go(press(5), press(6, item=other), fetch=fetch)
    assert [a["item_id"] for a in w.adds] == [other]
    assert len(w.replies) == 2


def test_unexpected_error_is_isolated(w, monkeypatch):
    real = sb.Buttons.check_not_owned

    def boom(self, row):
        monkeypatch.setattr(sb.Buttons, "check_not_owned", real)
        raise RuntimeError("bug")
    monkeypatch.setattr(sb.Buttons, "check_not_owned", boom)
    w.go(press(5), press(6, message_id=8))
    assert "internal error" in w.texts[0] and w.texts[1] == "Snipe added at $402"


def test_skip_after_snipe_cancels_and_snipe_after_skip_adds(w):
    w.go(press(5), press(6, "pass"))
    assert w.adds == [] and "Skip after Snipe" in w.texts[0]
    assert w.ratings == [(ITEM, "pass")]
    w.go(press(7), press(8, "pass"), press(9))
    assert len(w.adds) == 1


def test_skip_after_an_add_says_the_snipe_stays(w):
    w.go(press(5))
    w.go(press(6, "pass"))
    assert "does not cancel the $402 snipe" in w.texts[-1]


def test_failed_read_still_finishes_the_queue(w):
    w.replies_down = True
    w.go(press(5))
    w.replies_down, w.telegram_down = False, True
    assert w.go() == ["taps not read: telegram down"]
    assert w.texts == ["Snipe added at $402"]


# --- offset, locks, switches ------------------------------------------------


def test_first_run_carries_the_scan_offset_over_once(w):
    w.scan_state.write_text('{"telegram_offset": 50}')
    stamp = NOW.timestamp() - 3600
    os.utime(w.scan_state, (stamp, stamp))
    w.go()
    w.scan_state.write_text('{"telegram_offset": 10}')
    w.go()
    assert w.offsets == [50, 50]
    assert json.loads(w.scan_state.read_text()) == {"telegram_offset": 10}


def test_first_run_waits_for_a_running_scan(w):
    held = sa.try_lock(w.scan_state)
    assert w.go(press(5)) is None and w.offsets == []
    held.close()
    assert w.go() == [] and len(w.adds) == 1


def test_old_offset_is_dropped_in_case_telegram_restarted_its_ids(w):
    w.go(press(500, "pass"))
    w.updates.clear()
    w.go(press(5), now=NOW + timedelta(days=8),
         fetch=lambda _id: ebay_item(itemEndDate=(NOW + timedelta(days=9)).isoformat()))
    assert w.offsets == [None, None] and len(w.adds) == 1
    assert w.state()["telegram_offset"] == 6


def test_second_run_is_skipped_while_one_is_active(w):
    held = sa.try_lock(w.state_path)
    assert w.go(press(5)) is None and w.offsets == [] and w.adds == []
    held.close()


def test_buttons_off_reads_nothing(w, monkeypatch):
    monkeypatch.setenv("SLAB_ALERT_READ_BUTTONS", "0")
    assert w.go(press(5)) == [] and w.offsets == [] and not w.state_path.exists()


def test_no_server_url_is_an_error_before_any_read(w, monkeypatch):
    monkeypatch.setattr(sb, "_server_base", lambda: "")
    with pytest.raises(sa.SlabAlertError):
        w.go(press(5))
    assert w.offsets == [] and w.adds == []


def test_corrupt_state_stops_the_run(w):
    w.state_path.write_text("{")
    with pytest.raises(sa.SlabAlertError):
        w.go(press(5))
    assert w.offsets == [] and w.adds == []


def test_dry_run_changes_nothing(w):
    w.scan_state.write_text('{"telegram_offset": 3}')
    assert w.go(press(5), dry_run=True) == []
    assert w.lines == [f"{ITEM} act: Would add a snipe at $402"]
    assert w.offsets == [None]  # no offset sent, so nothing is confirmed
    assert w.adds == w.replies == w.ratings == w.answered == []
    assert not w.state_path.exists()
    w.go()
    assert len(w.adds) == 1  # the live run still sees the tap


@pytest.mark.parametrize("result,argv,pings,code", [
    ([], [], [True], None), (["x"], [], [False], 1), (None, [], [], None),
    ([], ["--dry-run"], [], None), (["x"], ["--dry-run"], [], 1)])
def test_main_heartbeat_and_exit_code(w, monkeypatch, result, argv, pings, code):
    seen = []
    monkeypatch.setattr(sb, "ping_heartbeat",
                        lambda base, ok, detail, path: seen.append(ok))
    monkeypatch.setattr(sb, "run_once", lambda **k: result)
    if code:
        with pytest.raises(SystemExit) as e:
            sb.main(argv)
        assert e.value.code == code
    else:
        sb.main(argv)
    assert seen == pings


# --- ebay-slab-decide (BUI-1680) ----------------------------------------------


def decide(w, action, bid=None, **kw):
    kw.setdefault("fetch", lambda _id: w.item)
    return sb.decide(action, ITEM, bid, run=w.run, now=lambda: NOW, sleep=lambda s: None, **kw)


def test_decide_snipe_adds_once_and_never_calls_telegram(w, monkeypatch):
    monkeypatch.setattr(sa, "telegram_call", lambda *a, **k: pytest.fail("called Telegram"))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    assert decide(w, "snipe", 402) == (0, "Snipe added at $402")
    assert w.attempt_when_added["state"] == "started" and w.ratings == [(ITEM, "act")]
    assert decide(w, "snipe", 402) == (0, "Snipe already added at $402")
    assert len(w.adds) == 1


def test_decide_and_a_tap_share_one_attempt(w):
    decide(w, "snipe", 402)
    w.go(press(5))
    assert len(w.adds) == 1 and w.texts == ["Snipe already added at $402"]


def test_decide_refuses_another_price_and_a_failed_check(w):
    code, text = decide(w, "snipe", 450)
    assert code == 3 and "you were shown $450, but the latest alert for this copy says $402" in text
    w.owned = {"match_status": "in_collection", "verdict": "Owned", "flags": []}
    code, text = decide(w, "snipe", 402)
    assert code == 3 and "you already own this book" in text and w.adds == []


def test_decide_uncertain_add_is_not_success(w):
    w.add_result, w.add_lands = None, False
    code, text = decide(w, "snipe", 402)
    assert code == 3 and text.startswith("Snipe uncertain")


def test_decide_skip_and_bought_only_rate(w):
    assert decide(w, "skip") == (0, "Recorded: skip")
    assert decide(w, "bought") == (0, "Recorded: bought")
    assert w.ratings == [(ITEM, "pass"), (ITEM, "act")] and w.adds == []


def test_decide_says_when_the_rating_was_not_stored(w):
    w.server_down = True
    code, text = decide(w, "skip")
    assert code == 1 and "not stored yet" in text and ITEM in w.state()["ratings"]


def test_decide_waits_for_the_lock_then_gives_up(w):
    lock = sa.try_lock(w.state_path)
    with pytest.raises(sa.SlabAlertError, match="run is active"):
        decide(w, "snipe", 402, wait=10)
    lock.close()
    assert w.adds == []


def test_decide_dry_run_changes_nothing(w):
    assert decide(w, "snipe", 402, dry_run=True) == (0, "Would add a snipe at $402")
    assert w.adds == [] and w.ratings == [] and not w.state_path.exists()


@pytest.mark.parametrize("argv", [["snipe", ITEM], ["skip", ITEM, "--max-bid", "5"],
                                  ["snipe", "https://x", "--max-bid", "5"]])
def test_decide_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit) as e:
        sb.decide_main(argv)
    assert e.value.code == 2
