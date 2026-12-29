#!/usr/bin/env python3
"""ebay-slab-decide: act on Hsu Ken's answer to a slab post (BUI-1562, BUI-1680).

He answers a post in the Comics project in words, and a session on the Mac Mini
runs one of these. `snipe` places a REAL bid:

    ebay-slab-decide snipe <item id> --max-bid <dollars in the post>
    ebay-slab-decide bought <item id>      rating act, no bid
    ebay-slab-decide skip <item id>        rating pass

It records the rating (act or pass) on the comics server. A snipe then needs all
of these, and any failed or unreadable check adds nothing: --max-bid equals the
`alerted_max_bid` on the comics server, the book is not owned, the auction is live
with MIN_TIME_LEFT or more, the current bid is under the max bid, and Gixen has no
snipe on it.

At most one add per eBay item, ever. `attempts[item_id]` is saved before
`gixen add-batch` starts. While that record exists the item is never added again:
a crash, a timeout, or an unclear failure is settled by reading `gixen list`, and
reported as uncertain when the list does not settle it. Only a result that proves
nothing reached Gixen (a policy block, a server that was down before the add, a
row rejected before the network) clears the record.

The cost: when Gixen definitely rejects an add, `add-batch` reports the same
`failed` it reports for a lost response, so the answer is uncertain and that item
is never added here again. Run /comic:buy for it.

One copy per book: a snipe is refused while an earlier snipe on another copy
(same `comic_id`) is live, uncertain, won, or ended with an unknown result. A
lost or removed copy does not block. /comic:buy can bid on both.

It prints the result. Exit 0: done. Exit 3: the snipe was not added, or is
uncertain; the text says which. Exit 1: it could not run, or the rating was not
stored. A rating the server did not take is sent again by the next run.

Env: COMICS_SERVER_URL (required), SLAB_BUTTONS_STATE_FILE (default
~/.comics-server/slab-buttons-state.json, named for the retired Telegram button
job. Its records still stop a second add).
"""
from __future__ import annotations

import argparse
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

# Gixen has no add cutoff, but an add can take a few minutes to land.
MIN_TIME_LEFT = timedelta(minutes=5)
ADD_TIMEOUT = 420  # above add-batch's own worst case (four 60 s calls + settle)
CHECK_TIMEOUT = 180
RATING_TTL = timedelta(days=7)
ATTEMPT_TTL = timedelta(days=90)
BUY = "Run /comic:buy."
# How snipe() starts when the snipe is there, for the exit code.
DONE = ("Snipe added at ", "Snipe already added", "Would add a snipe")


class Refused(Exception):
    """Nothing was added, and why."""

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


class Decision:
    def __init__(self, base: str, state_path: Path, *, dry_run: bool = False,
                 run=run_cmd, fetch=None, now=None):
        self.base, self.state_path, self.dry_run = base, state_path, dry_run
        self.run_cmd, self.fetch = run, fetch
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

    def load(self) -> None:
        self.state = sa.load_state(self.state_path)
        for key in ("attempts", "ratings"):
            if not isinstance(self.state.setdefault(key, {}), dict):
                raise sa.SlabAlertError(f"state file {self.state_path} has a bad {key!r}")
        self.state["attempts"] = {i: a for i, a in self.state["attempts"].items()
                                  if self._younger(a.get("at"), ATTEMPT_TTL)}

    def _younger(self, stamp: Any, ttl: timedelta) -> bool:
        at = parse_time(stamp)
        return at is not None and self.now() - at < ttl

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

    def max_bid(self, shown: int, row: dict) -> int:
        """The stored max bid, only when the post showed the same one."""
        if row.get("listing_type") != "Auction":
            raise Refused("this is a Buy It Now listing, not an auction")
        bid = row.get("alerted_max_bid")
        if not isinstance(bid, (int, float)) or isinstance(bid, bool) or bid < 1 or bid != int(bid):
            raise Refused("this alert has no stored max bid")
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
        with tempfile.TemporaryDirectory(prefix="slab-decide-") as d:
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
        """Refuse when an earlier snipe may still win, or has won, another copy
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
        adds. The attempt record stays, so no later run adds either."""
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
            """Nothing reached Gixen: clear the record so a new run can retry."""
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
        with tempfile.TemporaryDirectory(prefix="slab-decide-") as d:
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

    def add_or_settle(self, item_id: str, shown: int) -> str:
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
        row = self.alert_row(item_id)
        bid = self.max_bid(shown, row)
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

    def snipe(self, item_id: str, shown: int) -> str:
        """What to tell him. Raises StateError when the record can't be written."""
        try:
            return self.add_or_settle(item_id, shown)
        except Refused as e:
            return f"No snipe added: {str(e).rstrip('.')}. {e.then}".strip()
        except StateError:
            raise
        except Exception as e:  # noqa: BLE001 - an add may have started
            print(f"error: {item_id}: {type(e).__name__}: {e}", file=sys.stderr)
            if item_id in self.state["attempts"]:
                return self.settle(item_id, f"internal error {type(e).__name__}")
            return f"No snipe added: internal error ({type(e).__name__}). {BUY}"


def decide(action: str, item_id: str, bid: int | None = None, *, dry_run: bool = False,
           wait: float = 120, sleep=time.sleep, **kw: Any) -> tuple[int, str]:
    """(exit code, what to tell him) for one answer given in words."""
    base = _server_base()
    if not base:
        raise sa.SlabAlertError("COMICS_SERVER_URL is not set")
    state_path = _state_file()
    while (lock := sa.try_lock(state_path)) is None:  # another answer
        if wait <= 0:
            raise sa.SlabAlertError("another slab snipe run is active; try again in a few minutes")
        sleep(5)
        wait -= 5
    try:
        job = Decision(base, state_path, dry_run=dry_run, **kw)
        job.load()
        rating = "pass" if action == "skip" else "act"
        job.state["ratings"][item_id] = {"rating": rating, "at": job.now().isoformat()}
        job.save()
        job.store_ratings()
        if action == "snipe":
            text = job.snipe(item_id, bid)
        else:
            text = f"Recorded: {action}"
            attempt = job.state["attempts"].get(item_id)
            if action == "skip" and attempt:
                text += (f". This does not cancel the {money(attempt['max_bid'])} snipe. "
                         "Remove it on the dashboard.")
        done = action != "snipe" or text.startswith(DONE)
        if job.problems:
            text += f" ({'; '.join(job.problems)})"
        return (3 if not done else 1 if job.problems else 0), text
    finally:
        lock.close()


def _item_id(raw: str) -> str:
    if not re.fullmatch(r"\d{6,20}", raw):
        raise argparse.ArgumentTypeError(f"{raw!r} is not an eBay item ID")
    return raw


def main(argv: list[str] | None = None) -> None:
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


if __name__ == "__main__":
    main()
