#!/usr/bin/env python3
"""ebay-slab-buttons: act on the Snipe and Skip taps on slab alerts (BUI-1562).

`com.comics.slab-buttons` runs this every five minutes. A Snipe tap places a
REAL bid: it adds a Gixen snipe at the max bid the tapped button showed. This is
the only job that calls Telegram `getUpdates`; `ebay-slab-alerts` only sends.

One run:

  1. Read. New taps and the next Telegram offset are saved to the state file in
     one atomic write, before anything acts on them. A crash after that resumes
     from the local queue, so one bad tap never holds the offset.
  2. Ratings. Every tap records act or pass on the comics server. A rating the
     server did not take stays queued for the next run.
  3. Snipe. The bid is `alerted_max_bid` from the comics server, and only when
     it equals the dollar amount on the tapped button. Then: book not owned,
     auction live with MIN_TIME_LEFT or more, current bid under the max bid, no
     snipe on Gixen. Any failed or unreadable check adds nothing.
  4. Reply under the alert, and retry a failed reply on later runs.

At most one add per eBay item, ever. `attempts[item_id]` is saved before
`gixen add-batch` starts. While that record exists this job never adds the item
again: a crash, a timeout, or an unclear failure is settled by reading
`gixen list`, and reported as uncertain when the list does not settle it. Only a
result that proves nothing reached Gixen (a policy block, a server that was down
before the add, a row rejected before the network) clears the record.

The cost: when Gixen definitely rejects an add, `add-batch` reports the same
`failed` it reports for a lost response, so the reply says uncertain and that
item's button never adds again. Run /comic:buy for it.

One copy per book: a tap is refused while an earlier tap's snipe on another copy
(same `comic_id`) is live, uncertain, won, or ended with an unknown result. A
lost or removed copy does not block. /comic:buy can bid on both.

`--dry-run` runs the read-only checks and prints the outcome. It adds nothing,
sends nothing, writes nothing, and sends no offset, so no tap is confirmed.

Exit codes: 0 ok (a refused snipe is ok), 1 the run failed or left a rating or
a reply for the next run.

`ebay-slab-decide` (BUI-1680) is the same decision without Telegram. Hsu Ken
answers a slab post in the Comics project in words, and a session on the Mac Mini
runs one of these. It shares the state file, the lock, and every check above:

    ebay-slab-decide snipe <item id> --max-bid <dollars in the post>
    ebay-slab-decide bought <item id>      rating act, no bid
    ebay-slab-decide skip <item id>        rating pass

It prints the result. Exit 0: done. Exit 3: the snipe was not added, or is
uncertain; the text says which. Exit 1: it could not run, or the rating was not
stored.

Env: COMICS_SERVER_URL (required), SLAB_ALERT_READ_BUTTONS (0 = do nothing),
SLAB_BUTTONS_STATE_FILE (default ~/.comics-server/slab-buttons-state.json),
SLAB_ALERT_STATE_FILE (the scan's file, read once to carry the offset over),
TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID as in slab_alerts.py.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn

import slab_alerts as sa
from autosnipe import last_error_line, parse_time, run_cmd
from seller_scan import _server_base
from shipped_submit import ping_heartbeat

HEARTBEAT_PATH = "/api/heartbeat/slab-buttons"
CALLBACK_RE = re.compile(r"^sa:(act|pass):(\d{6,20})$")
BUTTON_RE = re.compile(r"^Snipe \$(\d[\d,]*)$")
# Gixen has no add cutoff, but an add can take a few minutes to land.
MIN_TIME_LEFT = timedelta(minutes=5)
ADD_TIMEOUT = 420  # above add-batch's own worst case (four 60 s calls + settle)
CHECK_TIMEOUT = 180
# Telegram may restart update ids at a random, lower number after a week
# without updates. An offset this old was confirmed long ago, so it is dropped.
OFFSET_TTL = timedelta(days=3)
RATING_TTL = timedelta(days=7)
ATTEMPT_TTL = timedelta(days=90)
MAX_REPLY_TRIES = 24  # about two hours of runs
BUY = "Run /comic:buy."
# How outcome() starts when the snipe is there, for ebay-slab-decide's exit code.
DONE = ("Snipe added at ", "Snipe already added", "Would add a snipe")


class Refused(Exception):
    """Nothing was added, and why. The message goes into the reply."""

    def __init__(self, why: str, then: str = BUY):
        super().__init__(why)
        self.then = then


class StateError(Exception):
    """The state file could not be written. The run stops: without it nothing
    prevents a second add."""


def _state_file() -> Path:
    raw = os.environ.get("SLAB_BUTTONS_STATE_FILE")
    return Path(raw) if raw else Path.home() / ".comics-server" / "slab-buttons-state.json"


def money(value: Any) -> str:
    return sa._usd(float(value))


def button_bid(message: dict, data: str) -> int | None:
    """Whole dollars on the tapped button, from the message Telegram returned.
    None for an old "Act" button or a message Telegram no longer returns."""
    markup = message.get("reply_markup")
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    for row in rows if isinstance(rows, list) else []:
        for b in row if isinstance(row, list) else []:
            if isinstance(b, dict) and b.get("callback_data") == data:
                m = BUTTON_RE.match(str(b.get("text") or ""))
                return int(m.group(1).replace(",", "")) if m else None
    return None


def parse_taps(updates: Any, chat_id: str,
               offset: int | None) -> tuple[list[dict], list[str], int | None]:
    """(taps, callback ids to answer, next offset). Only an `sa:act|pass:<item
    id>` press from our chat is a tap; every other update is passed over."""
    taps: list[dict] = []
    answers: list[str] = []
    last = None
    for u in updates if isinstance(updates, list) else []:
        if not isinstance(u, dict) or not isinstance(u.get("update_id"), int):
            continue
        if offset is not None and u["update_id"] < offset:
            continue  # handled before (a dry run reads without the offset)
        last = max(last if last is not None else u["update_id"], u["update_id"])
        cq = u.get("callback_query")
        if not isinstance(cq, dict):
            continue
        if cq.get("id"):
            answers.append(str(cq["id"]))
        message = cq.get("message") if isinstance(cq.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        data = str(cq.get("data") or "")
        m = CALLBACK_RE.match(data)
        if m is None or str(chat.get("id")) != str(chat_id):
            continue
        taps.append({"action": m.group(1), "item_id": m.group(2),
                     "message_id": message.get("message_id"),
                     "button_bid": button_bid(message, data)})
    return taps, answers, (last + 1 if last is not None else None)


class Buttons:
    def __init__(self, base: str, token: str, chat_id: str, state_path: Path, *,
                 dry_run: bool = False, run=run_cmd, fetch=None, now=None, out=print):
        self.base, self.token, self.chat_id = base, token, chat_id
        self.state_path, self.dry_run = state_path, dry_run
        self.run_cmd, self.fetch, self.out = run, fetch, out
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.env = dict(os.environ, COMICS_SERVER_URL=base)
        self.state: dict[str, Any] = {}
        self.problems: list[str] = []

    def call(self, argv: list[str], timeout: int) -> tuple[int, str, str]:
        try:
            return self.run_cmd(argv, env=self.env, timeout=timeout)
        except OSError as e:  # found but not runnable, so nothing ran
            return 126, "", f"{argv[0]}: {e}"

    # --- state -------------------------------------------------------------

    def save(self) -> None:
        if self.dry_run:
            return
        try:
            sa.save_state(self.state_path, self.state)
        except OSError as e:
            raise StateError(f"state file {self.state_path} not written: {e}") from e

    def load(self) -> bool:
        """Load the state, carrying the offset over from the scan's file on the
        first run. False when an older scan may still be reading Telegram: it
        holds its lock from before its read until it exits."""
        self.state = sa.load_state(self.state_path)
        for key, kind in (("queue", list), ("attempts", dict), ("ratings", dict)):
            if not isinstance(self.state.setdefault(key, kind()), kind):
                raise sa.SlabAlertError(f"state file {self.state_path} has a bad {key!r}")
        if self.state.get("seeded"):
            return True
        scan_path = sa._state_file()
        lock = None
        if not self.dry_run:
            lock = sa.try_lock(scan_path)
            if lock is None:
                return False
        try:
            offset = sa.load_state(scan_path).get("telegram_offset")
            if isinstance(offset, int):
                self.state["telegram_offset"] = offset
                self.state["offset_at"] = datetime.fromtimestamp(
                    scan_path.stat().st_mtime, timezone.utc).isoformat()
            self.state["seeded"] = True
            self.save()
        finally:
            if lock is not None:
                lock.close()
        return True

    def _younger(self, stamp: Any, ttl: timedelta) -> bool:
        at = parse_time(stamp)
        return at is not None and self.now() - at < ttl

    def offset(self) -> int | None:
        value = self.state.get("telegram_offset")
        fresh = self._younger(self.state.get("offset_at"), OFFSET_TTL)
        return value if isinstance(value, int) and fresh else None

    # --- Telegram ----------------------------------------------------------

    def read(self) -> None:
        """Queue the new taps and advance the offset in one write."""
        offset = self.offset()
        payload: dict[str, Any] = {"timeout": 0}
        if offset is not None and not self.dry_run:  # an offset confirms older updates
            payload["offset"] = offset
        updates = sa.telegram_call(self.token, "getUpdates", payload)
        taps, answers, following = parse_taps(updates, self.chat_id, offset)
        if following is None:
            return
        stamp = self.now().isoformat()
        for tap in taps:
            self.state["ratings"][tap["item_id"]] = {"rating": tap["action"], "at": stamp}
            previous = next((q for q in reversed(self.state["queue"])
                             if q["item_id"] == tap["item_id"]), None)
            if previous == tap:
                continue  # a double tap
            self.state["queue"].append(tap)
        self.state["telegram_offset"], self.state["offset_at"] = following, stamp
        self.save()
        if self.dry_run:
            return
        for cq_id in answers:
            try:  # best effort: Telegram refuses to answer an old press
                sa.telegram_call(self.token, "answerCallbackQuery",
                                 {"callback_query_id": cq_id, "text": "Received"}, retries=1)
            except sa.SlabAlertError:
                pass

    def send_reply(self, tap: dict) -> bool:
        payload: dict[str, Any] = {"chat_id": self.chat_id, "parse_mode": "HTML",
                                   "text": html.escape(tap["reply"][:1000], quote=False),
                                   "disable_web_page_preview": True}
        if tap.get("message_id"):
            payload["reply_parameters"] = {"message_id": tap["message_id"],
                                           "allow_sending_without_reply": True}
        try:
            sa.telegram_call(self.token, "sendMessage", payload)
            return True
        except sa.SlabAlertError as e:
            tap["tries"] = tap.get("tries", 0) + 1
            self.problems.append(f"reply for {tap['item_id']} not sent: {e}")
            if tap["tries"] >= MAX_REPLY_TRIES:
                self.problems.append(f"gave up on the reply for {tap['item_id']}: "
                                     f"{tap['reply']}")
                return True
            return False

    # --- ratings -----------------------------------------------------------

    def store_ratings(self) -> None:
        ratings = {i: r for i, r in self.state["ratings"].items()
                   if self._younger(r.get("at"), RATING_TTL)}
        if ratings:
            if self.dry_run:
                return
            try:
                sa._post(self.base, "/api/comics/slab-alerts/ratings", {"ratings": [
                    {"item_id": i, "rating": r["rating"], "rated_at": r["at"]}
                    for i, r in ratings.items()]})
                ratings = {}
            except (sa.SlabAlertError, ValueError) as e:
                self.problems.append(f"{len(ratings)} ratings not stored yet: {e}")
        if ratings != self.state["ratings"]:
            self.state["ratings"] = ratings
            self.save()

    # --- checks ------------------------------------------------------------

    def alert_row(self, item_id: str) -> dict:
        try:
            copies = sa._get(self.base, "/api/comics/slab-alerts").get("copies") or []
        except (sa.SlabAlertError, ValueError, AttributeError) as e:
            print(f"error: {e}", file=sys.stderr)
            raise Refused("the comics server could not be read") from e
        for r in copies:
            if isinstance(r, dict) and str(r.get("item_id")) == item_id:
                return r
        raise Refused("this alert is not on the comics server")

    def max_bid(self, tap: dict, row: dict) -> int:
        """The stored max bid, only when the tapped button showed the same one."""
        if row.get("listing_type") != "Auction":
            raise Refused("this is a Buy It Now listing, not an auction")
        bid = row.get("alerted_max_bid")
        if not isinstance(bid, (int, float)) or isinstance(bid, bool) or bid < 1 or bid != int(bid):
            raise Refused("this alert has no stored max bid")
        shown = tap.get("button_bid")
        if shown is None:
            raise Refused("the max bid on the button could not be read")
        if shown != bid:
            raise Refused(f"you were shown {money(shown)}, but the latest alert "
                          f"for this copy says {money(bid)}")
        return int(bid)

    def check_not_owned(self, row: dict) -> None:
        """Fails closed: only a clean "not in collection" verdict passes (R11)."""
        try:
            items = sa._get(self.base, "/api/comics/slab-watch").get("items") or []
        except (sa.SlabAlertError, ValueError, AttributeError) as e:
            print(f"error: {e}", file=sys.stderr)
            raise Refused("the hunt list could not be read") from e
        book = next((b for b in items if isinstance(b, dict) and b.get("title")
                     and b.get("issue") is not None
                     and b.get("comic_id") == row.get("comic_id")), None)
        if book is None:
            raise Refused("the book is no longer on the hunt list")
        item = {"series": book["title"], "issue": str(book["issue"])}
        if book.get("year"):
            item["year"] = book["year"]
        with tempfile.TemporaryDirectory(prefix="slab-buttons-") as d:
            path = Path(d) / "items.json"
            path.write_text(json.dumps({"items": [item]}))
            rc, out, err = self.call(["locg", "collection", "check-batch", str(path)],
                                     CHECK_TIMEOUT)
        if rc != 0:
            raise Refused(f"the collection check failed ({last_error_line(err)})")
        try:
            (result,) = json.loads(out)["results"]
            status, verdict = result.get("match_status"), str(result.get("verdict") or "")
            flags = result.get("flags") or []
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise Refused("the collection check gave no readable result") from e
        if status == "in_collection":
            raise Refused("you already own this book")
        if status != "not_in_cache":
            raise Refused(f"the collection check is unsure ({verdict or status})")
        if flags:
            note = flags[0].get("message") if isinstance(flags[0], dict) else None
            raise Refused(f"the collection check is unsure ({note or 'possible false match'})")
        if "stale" in verdict.lower():
            raise Refused("the collection data is out of date, so ownership is unsure")

    def check_auction(self, item_id: str, bid: int) -> dict:
        try:
            self.fetch = self.fetch or sa._default_fetch()
            item = self.fetch(item_id)
        except (Exception, SystemExit) as e:  # noqa: BLE001 - load_config exits
            raise Refused(f"eBay could not be read ({type(e).__name__})") from e
        if not isinstance(item, dict):
            raise Refused("eBay did not return the listing, so it may have ended")
        if "AUCTION" not in (item.get("buyingOptions") or []):
            raise Refused("the listing is not an auction now")
        end = parse_time(item.get("itemEndDate"))
        if end is None:
            raise Refused("eBay shows no end time")
        left = end - self.now()
        if left <= timedelta(0):
            raise Refused("the auction has ended", then="")
        if left < MIN_TIME_LEFT:
            raise Refused("the auction ends in under 5 minutes, too late to add a snipe",
                          then="")
        price = item.get("currentBidPrice") or item.get("price") or {}
        try:
            current = float(price["value"])
        except (KeyError, TypeError, ValueError):
            current = math.nan
        if not math.isfinite(current):
            raise Refused("eBay shows no current bid")
        if price.get("currency") != "USD":
            raise Refused("the current bid is not in US dollars")
        if current >= bid:
            raise Refused(f"the current bid is {money(current)}, at or above "
                          f"your {money(bid)} max")
        return item

    def find_snipe(self, item_id: str) -> dict | None:
        """This item's row in `gixen list`, or None. Raises Refused when the
        command fails. The rows come from the comics server's database: when the
        server cannot pull from Gixen it still answers, with its last state. So
        a snipe added on gixen.com, or an add whose response was lost, can be
        missing here. None is not proof that Gixen has nothing."""
        rc, out, err = self.call(["gixen", "list", "--json"], CHECK_TIMEOUT)
        if rc != 0:
            raise Refused(f"the Gixen snipe list could not be read ({last_error_line(err)})")
        try:
            rows = json.loads(out)
            mine = [r for r in rows if str(r["item_id"]) == item_id]
        except (ValueError, KeyError, TypeError) as e:
            raise Refused("the Gixen snipe list was unreadable") from e
        # Newest first; a live row outranks the history of an earlier snipe.
        return next((r for r in mine if r.get("status") == "PENDING"), mine[0] if mine else None)

    def check_other_copies(self, item_id: str, comic_id: Any) -> None:
        """Refuse when an earlier tap may still win, or has won, another copy
        of this book. A win reaches the collection days later, so the ownership
        check alone does not catch it."""
        for other, attempt in self.state["attempts"].items():
            if other == item_id or attempt.get("comic_id") != comic_id:
                continue
            try:
                rows = sa._get(self.base, "/api/bids", {"item_id": other})
                rows = sorted(rows, key=lambda r: (r["status"] == "PENDING", r["id"]))
                bid = rows[-1] if rows else {}
                status = bid.get("status")
                if status in ("REMOVED", "PURGED"):  # PENDING before: he removed it
                    before = bid.get("prior_status")
                    status = "REMOVED" if before == "PENDING" else before
                paid = bid.get("winning_bid")
                outbid = (status == "ENDED" and paid is not None
                          and float(paid) > float(bid["max_bid"]))
            except (sa.SlabAlertError, ValueError, KeyError, TypeError, AttributeError) as e:
                print(f"error: {e}", file=sys.stderr)
                raise Refused("your snipe on another copy of this book "
                              "could not be checked") from e
            if status in ("LOST", "FAILED", "REMOVED") or outbid:
                continue
            what = {"PENDING": "you already have", "WON": "you won"}.get(
                status, "you may already have")
            raise Refused(f"{what} a {money(attempt['max_bid'])} snipe on another copy of "
                          f"this book (item {other})", then="Run /comic:buy to bid on both.")

    # --- the add -----------------------------------------------------------

    @staticmethod
    def _bid_of(snipe: dict) -> float | None:
        try:
            return float(str(snipe.get("max_bid")).split()[0].replace(",", ""))
        except (ValueError, IndexError):
            return None

    def settle(self, item_id: str, why: str) -> str:
        """Report an attempt whose result is unknown, from `gixen list`. Never
        adds. The attempt record stays, so no later tap adds either."""
        attempt = self.state["attempts"][item_id]
        bid = attempt["max_bid"]
        try:
            snipe = self.find_snipe(item_id)
        except Refused as e:
            snipe, why = None, f"{why}; {e}"
        if snipe is not None and snipe.get("status") == "FAILED":
            why = f"{why}; Gixen shows it as FAILED"
        elif snipe is not None:
            live = self._bid_of(snipe)
            if live is not None and abs(live - bid) < 0.005:
                attempt["state"] = "added"
                self.save()
                return f"Snipe added at {money(bid)}"
            why = f"{why}; Gixen shows a snipe at {snipe.get('max_bid')}, not {money(bid)}"
        attempt["state"] = "uncertain"
        self.save()
        return (f"Snipe uncertain: the {money(bid)} snipe may or may not be on Gixen "
                f"({why}). Check the dashboard first. If it is not there, run /comic:buy.")

    def add(self, item_id: str, bid: int, row: dict, item: dict) -> str:
        attempts = self.state["attempts"]
        attempts[item_id] = {"state": "started", "max_bid": bid, "at": self.now().isoformat(),
                             "comic_id": row.get("comic_id")}
        try:
            self.save()  # durable before the add starts
        except BaseException:
            del attempts[item_id]
            raise

        def refuse(why: str) -> NoReturn:
            """Nothing reached Gixen: clear the record so a new tap can retry."""
            del attempts[item_id]
            self.save()
            raise Refused(why)

        entry = {"item_id": item_id, "max_bid": bid, "title": row.get("title"),
                 "comic_id": row.get("comic_id"), "grade": row.get("grade"),
                 "certifier": "cgc", "label": "universal", "group": 0,
                 "end_date_iso": item.get("itemEndDate")}
        seller = (item.get("seller") or {}).get("username")
        if seller:
            entry["seller"] = seller
        with tempfile.TemporaryDirectory(prefix="slab-buttons-") as d:
            rows, results = Path(d) / "rows.json", Path(d) / "results.json"
            rows.write_text(json.dumps([entry]))
            rc, _, err = self.call(
                ["gixen", "add-batch", str(rows), "--json-out", str(results)], ADD_TIMEOUT)
            if rc in (126, 127):
                refuse("the gixen command could not run")
            try:
                (result,) = json.loads(results.read_text())["rows"]
                status, error = result["status"], result.get("error")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return self.settle(item_id, f"gixen gave no result: {last_error_line(err)}")
        if status == "added":
            attempts[item_id]["state"] = "added"
            self.save()
            return f"Snipe added at {money(bid)}"
        if status == "blocked":
            refuse(f"a bidding rule blocked it ({error})")
        if status == "not_attempted":
            refuse("the comics server is not responding")
        if status == "failed" and result.get("max_bid") is None:
            refuse(str(error))  # add-batch rejected the row before any request
        return self.settle(item_id, str(error or f"gixen reported {status}"))

    def snipe(self, tap: dict, later: list[dict]) -> str:
        item_id = tap["item_id"]
        attempt = self.state["attempts"].get(item_id)
        if attempt:
            if attempt["state"] == "added":
                if self.find_snipe(item_id) is None:
                    return (f"This snipe was added earlier at {money(attempt['max_bid'])} "
                            f"and isn't on Gixen now. {BUY}")
                return f"Snipe already added at {money(attempt['max_bid'])}"
            if self.dry_run:
                return "An earlier add is unsettled; a live run would check gixen list"
            return self.settle(item_id, "an earlier add did not finish cleanly")
        last = next((t for t in reversed(later) if t["item_id"] == item_id), None)
        if last is not None and last["action"] == "pass":
            raise Refused("you tapped Skip after Snipe", then="")
        row = self.alert_row(item_id)
        bid = self.max_bid(tap, row)
        self.check_not_owned(row)
        item = self.check_auction(item_id, bid)
        existing = self.find_snipe(item_id)  # last, so it is as fresh as it can be
        if existing is not None:
            raise Refused(f"Gixen already has a snipe for this item at "
                          f"{existing.get('max_bid')} ({existing.get('status')})", then="")
        self.check_other_copies(item_id, row.get("comic_id"))
        if self.dry_run:
            return f"Would add a snipe at {money(bid)}"
        return self.add(item_id, bid, row, item)

    def outcome(self, tap: dict, later: list[dict]) -> str | None:
        """The reply for one tap, or None when a Skip needs none."""
        attempt = self.state["attempts"].get(tap["item_id"])
        if tap["action"] == "pass":
            if attempt is None:
                return None
            return (f"Skip does not cancel the {money(attempt['max_bid'])} snipe. "
                    "Remove it on the dashboard.")
        try:
            return self.snipe(tap, later)
        except Refused as e:
            return f"No snipe added: {str(e).rstrip('.')}. {e.then}".strip()
        except StateError:
            raise  # stop here; the next run resumes from the queue
        except Exception as e:  # noqa: BLE001 - one bad tap must not block the rest
            print(f"error: tap for {tap['item_id']}: {type(e).__name__}: {e}", file=sys.stderr)
            if tap["item_id"] in self.state["attempts"]:
                return self.settle(tap["item_id"], f"internal error {type(e).__name__}")
            return f"No snipe added: internal error ({type(e).__name__}). {BUY}"

    # --- one run -----------------------------------------------------------

    def run(self) -> None:
        try:
            self.read()
        except sa.SlabAlertError as e:
            self.problems.append(f"taps not read: {e}")
        self.store_ratings()
        queue = self.state["queue"]
        taps = list(queue)
        for i, tap in enumerate(taps):
            if not tap.get("reply"):
                reply = self.outcome(tap, taps[i + 1:])
                self.out(f"{tap['item_id']} {tap['action']}: {reply or 'recorded'}")
                if reply:
                    tap["reply"] = reply
                    self.save()  # settled: a later run only resends the reply
            if self.dry_run:
                continue
            if not tap.get("reply") or self.send_reply(tap):
                queue.remove(tap)
            self.save()
        old = [i for i, a in self.state["attempts"].items()
               if not self._younger(a.get("at"), ATTEMPT_TTL)]
        if old:
            for i in old:
                del self.state["attempts"][i]
            self.save()


def run_once(*, dry_run: bool, **kw: Any) -> list[str] | None:
    """One run. Returns its problems, or None when another run holds the lock."""
    if not sa.read_buttons():
        return []
    base = _server_base()
    if not base:  # without it `gixen` would bypass the server and its checks
        raise sa.SlabAlertError("COMICS_SERVER_URL is not set")
    token, chat_id = sa.telegram_creds()
    state_path = _state_file()
    lock = sa.try_lock(state_path)
    if lock is None:
        print("another ebay-slab-buttons run is active; skipped", file=sys.stderr)
        return None
    try:
        job = Buttons(base, token, chat_id, state_path, dry_run=dry_run, **kw)
        if not job.load():
            print("a slab scan is running; the first read waits for it", file=sys.stderr)
            return None
        job.run()
        return job.problems
    finally:
        lock.close()


def decide(action: str, item_id: str, bid: int | None = None, *, dry_run: bool = False,
           wait: float = 120, sleep=time.sleep, **kw: Any) -> tuple[int, str]:
    """(exit code, what to tell him) for one answer given in words."""
    base = _server_base()
    if not base:
        raise sa.SlabAlertError("COMICS_SERVER_URL is not set")
    state_path = _state_file()
    while (lock := sa.try_lock(state_path)) is None:  # the button job, every 5 minutes
        if wait <= 0:
            raise sa.SlabAlertError("another slab snipe run is active; try again in a few minutes")
        sleep(5)
        wait -= 5
    try:
        job = Buttons(base, "", "", state_path, dry_run=dry_run, **kw)
        if not job.load():
            raise sa.SlabAlertError("a slab scan is running; try again in a few minutes")
        rating = "pass" if action == "skip" else "act"
        job.state["ratings"][item_id] = {"rating": rating, "at": job.now().isoformat()}
        job.save()
        job.store_ratings()
        text = (None if action == "bought" else
                job.outcome({"action": rating, "item_id": item_id, "button_bid": bid}, []))
        done = text is None or text.startswith(DONE)
        text = text or f"Recorded: {action}"
        if job.problems:
            text += f" ({'; '.join(job.problems)})"
        return (3 if not done else 1 if job.problems else 0), text
    finally:
        lock.close()


def _item_id(raw: str) -> str:
    if not re.fullmatch(r"\d{6,20}", raw):
        raise argparse.ArgumentTypeError(f"{raw!r} is not an eBay item ID")
    return raw


def decide_main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="ebay-slab-decide",
        description="Act on Hsu Ken's answer to a slab post. `snipe` places a REAL bid, so "
                    "run it only when he said so for this item.")
    p.add_argument("action", choices=("snipe", "bought", "skip"))
    p.add_argument("item_id", type=_item_id, help="the number in the post's eBay link")
    p.add_argument("--max-bid", type=int, help="the max bid in the post (snipe only)")
    p.add_argument("--dry-run", action="store_true",
                   help="run the checks and print the outcome; add and record nothing")
    args = p.parse_args(argv)
    if (args.action == "snipe") != (args.max_bid is not None):
        p.error("--max-bid goes with snipe, and only with snipe")
    try:
        code, text = decide(args.action, args.item_id, args.max_bid, dry_run=args.dry_run)
    except (sa.SlabAlertError, StateError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    print(text)
    sys.exit(code)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="ebay-slab-buttons",
        description="Read the Snipe and Skip taps on slab alerts. A Snipe tap adds a real "
                    "Gixen snipe at the max bid the button showed.",
        epilog="Env: COMICS_SERVER_URL, SLAB_ALERT_READ_BUTTONS (0 = do nothing), "
               "SLAB_BUTTONS_STATE_FILE, TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.")
    p.add_argument("--dry-run", action="store_true",
                   help="Run the checks and print each outcome; add nothing, send nothing, "
                        "write nothing, and leave the taps unread")
    args = p.parse_args(argv)
    try:
        problems = run_once(dry_run=args.dry_run)
    except Exception as e:  # noqa: BLE001 - every failure reaches the log and the watchdog
        problems = [str(e) if isinstance(e, (sa.SlabAlertError, StateError))
                    else f"{type(e).__name__}: {e}"]
    if problems is None:
        return
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if not args.dry_run:
        ping_heartbeat(_server_base(), not problems, "; ".join(problems) or "ok",
                       path=HEARTBEAT_PATH)
    if problems:
        sys.exit(1)


if __name__ == "__main__":
    main()
