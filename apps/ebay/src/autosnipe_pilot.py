"""One-book pilot for Watchlist Sniper (BUI-1566): search, check, snipe one copy.

Off unless AUTOSNIPE_PILOT is set. The setting holds the book, the lowest photo
grade, and the all-in deal price (item, shipping, and tax):

  AUTOSNIPE_PILOT=Amazing Spider-Man #149 (1975) | 6.0 | 40

The pilot runs after the watched books are sniped and recorded, on what is left
of the run's time and grading and spend caps. Nothing it does can fail the
watched run. It reuses that run's steps through a second Autosnipe whose books
are the copies found by an eBay search.

ONE COPY EVER. Every pilot snipe goes into one Gixen bid group. What that gives:

- Gixen cancels the group's other bids once one wins. Its FAQ warns that auctions
  ending within about 2 minutes can both be bid. See docs/solutions/conventions/
  bid-group-purge-is-hygiene-not-safety-net.md. A sibling ending 37 minutes after
  a win was not bid, though it closed below its max bid (items 800411934143 and
  318638423240). So pilot auctions must end at least SPACING apart.
- Nothing documents what Gixen does with a snipe that joins a group AFTER the
  group's win (server/fallback.py, _group_won_before). So the pilot never relies on
  it: a copy is added only when no earlier pilot snipe has won, has an unknown
  result, or ends within SPACING. That is read again just before every add.
- The statuses come from /api/bids. A win counts from the moment Gixen reports it,
  blocks every add, and stops the pilot once eBay's check has run (BUI-1346).
- Any other live or won snipe that may be this book also blocks every add.

State is pilot.json beside the skip state: the group, every item tried, and what
has been reported. An item is written there before its snipe is added. An item with
no row on the server stays "unknown" and holds the pilot. If Gixen does not have
it, delete that item from pilot.json to continue.
"""

from __future__ import annotations

import html
import json
import math
import re
import sys
import time
from datetime import timedelta
from pathlib import Path

import slab_alerts
import slab_deals
from autosnipe import (LANDED, YEAR, Autosnipe, Book, last_error_line, lot_prose, money, parse_time,
                       snipe_books)
from condition_defects import grade_value
from ebay_fetch import usd_price

SPACING = timedelta(minutes=60)     # between two pilot auctions, and before a result is trusted
CONFIRM_WAIT = timedelta(days=2)    # a win eBay's check has not reached by then counts as won
MAX_SEARCH = 200                    # one Browse page
MAX_FETCH = 15                      # listings opened in one night
# The nightly step kills the run at 600 s. Grading 5 books took under 348 s.
RUN_BUDGET = 540
FINISH_TIME = 90                    # kept back from grading for pricing and adding
GRADE_TIME = 360
ADD_TIME = 60
# A token and one eBay call, each with 3 tries of 15 s and backoff.
NETWORK_TIME = 120

SETTING = re.compile(r"^(?P<series>.+?)\s+#(?P<issue>\d+)\s+\((?P<year>\d{4})\)$")
FILLER = {"the", "marvel", "dc", "comics", "comic", "book", "group", "magazine"}
# Not an original US copy, or photos that may show a different copy.
NOT_ORIGINAL = re.compile(
    r"\b(?:reprint\w*|facsimiles?|replicas?|reproductions?|repro|photocop\w+|marvel\s+tales|"
    r"golden\s+record|milestone|coverless|incomplete|restored|restoration|trimmed|married|"
    r"colou?r\s+touch\w*|(?:2nd|second|3rd|third)\s+print\w*|stock\s+(?:photos?|images?|pictures?)|"
    r"cover\s+only)\b", re.I)
NOT_ORIGINAL_TITLE = re.compile(
    r"\b(?:variants?|uk|pence|british|canadian|mexican|spanish|french|german|italian|brazilian|"
    r"australian|dutch|foreign|lot|set|pick|choose|choice|signed|cgc|cbcs|pgx|slab\w*)\b", re.I)
SHORT_NAMES = {"amazing spider-man": "ASM"}


class Pause(Exception):
    """Add nothing tonight. key and text, when given, are reported once."""

    def __init__(self, reason, key=None, text=None):
        super().__init__(reason)
        self.key, self.text = key, text


def parse_setting(raw):
    """(series, issue, year, min_grade, price), or ValueError."""
    parts = [p.strip() for p in raw.split("|")]
    book = SETTING.match(parts[0])
    if len(parts) != 3 or not book:
        raise ValueError("expected: Series #Issue (Year) | lowest grade | deal price")
    grade, price = float(parts[1]), float(parts[2].lstrip("$"))
    if not 0.5 <= grade <= 10 or not (math.isfinite(price) and price > 0):
        raise ValueError("the grade or the deal price is out of range")
    return book["series"], book["issue"].lstrip("0"), int(book["year"]), grade, price


def words(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def series_key(series):
    return "".join(w for w in words(series) if w not in FILLER)


def bid_state(row):
    """The row's status, with a tombstone read as what it replaced."""
    status = row.get("status")
    if status in ("REMOVED", "PURGED"):
        # PENDING before: removed or cancelled while live, so it never bid.
        return "REMOVED" if row.get("prior_status") == "PENDING" else row.get("prior_status")
    return status


def fetch_pilot(item_ids):
    """Parsed listings, plus the shipping and country autosnipe's fetch leaves out."""
    import ebay_fetch
    client_id, client_secret, base_url = ebay_fetch.load_config()
    token = ebay_fetch.get_token(client_id, client_secret, base_url)
    out = {}
    for iid in item_ids:
        data = ebay_fetch.fetch_item(iid, token, base_url)
        if data:
            out[iid] = {**ebay_fetch.parse_item(data, with_body=True),
                        "shipping": ebay_fetch.summary_shipping_usd(data),
                        "country": (data.get("itemLocation") or {}).get("country")}
    return out


class Pilot:
    def __init__(self, snipe, *, search=None, fetch=None, get=None, clock=time.monotonic):
        self.snipe, self.clock = snipe, clock
        self.started = clock()
        self.search = search or (lambda keyword: slab_deals.search_listings(
            keyword, max_results=MAX_SEARCH, buying_options="AUCTION"))
        self.fetch = fetch or fetch_pilot
        self.get = get or (lambda path: slab_alerts._get(
            snipe.cfg["COMICS_SERVER_URL"].rstrip("/"), path))
        self.path = Path(snipe.cfg["AUTOSNIPE_SKIP_STATE"]).with_name("pilot.json")
        self.raw = snipe.cfg["AUTOSNIPE_PILOT"].strip()
        self.series = self.problem = None
        try:
            self.series, self.issue, self.year, self.min_grade, self.price = parse_setting(self.raw)
        except ValueError as e:
            self.problem = str(e)
        self.books: list[Book] = []
        self.chosen: list[Book] = []    # passed every check
        self.claimed: list[Book] = []   # watched listings of this book
        self.state: dict = {}
        self.entry: dict = {}
        self.rows: list[dict] = []      # every /api/bids row
        self.notes: list[str] = []
        self.counts: dict[str, int] = {}
        self.outcome = "not run"
        self.raised: dict[str, str] = {}
        self.reserve = 0

    # ---------- small helpers ----------

    @property
    def short(self):
        return f"{SHORT_NAMES.get(self.series.lower(), self.series)} #{self.issue}"

    def elapsed(self):
        return self.clock() - self.started

    def left(self):
        return RUN_BUDGET - self.elapsed()

    def now(self):
        return self.snipe.now + timedelta(seconds=self.elapsed())

    def run_cmd(self, argv, *, timeout=1800, **kw):
        """The run's command runner, held inside the time that is left."""
        room = self.left() - self.reserve
        if room < 5:
            raise Pause("out of time")
        return self.snipe.run(argv, timeout=min(timeout, room), **kw)

    def tell(self, key, text):
        self.raised.setdefault(key, text)

    def names_book(self, text):
        """Whether a title may be this book. Errs toward yes."""
        squashed = "".join(words(text))
        core = "".join(w for w in words(self.series) if w not in FILLER | {"amazing"})
        years = [int(y) for y in YEAR.findall(text)]
        # An earlier year may be the series start. A later one is another book.
        if years and not any(y <= self.year + 2 for y in years):
            return False
        try:
            if any(n.lstrip("0") == self.issue and core in "".join(words(series))
                   for series, n, _ in snipe_books(text)):
                return True
        except Exception as e:  # noqa: BLE001 -- the plain title match below still runs
            self.notes.append(f"could not read a title: {e}")
        if core not in squashed and not re.search(r"\basm\b", text, re.I):
            return False
        if re.search(rf"(?<!\d)0*{self.issue}(?!\d)", text):
            return True
        return any(int(a) <= int(self.issue) <= int(b) for a, b in
                   re.findall(r"(?<!\d)(\d{1,3})\s*(?:-|to|thru|through)\s*#?\s*(\d{1,3})(?!\d)", text))

    def max_bid(self, shipping):
        """Whole-dollar bid that keeps item, shipping, and tax at or under the deal price."""
        cfg = slab_alerts.config()
        bid = math.floor(slab_alerts.item_cap(self.price, shipping, cfg))
        while bid > 0 and (bid + shipping) * (1 + cfg["tax_rate"]) > self.price + 1e-9:
            bid -= 1
        return bid

    # ---------- state ----------

    def load_state(self):
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as e:
            raise Pause(f"state unreadable ({e})", "state",
                        "The pilot's record of its snipes is unreadable, so it adds nothing.") from e
        if not isinstance(data, dict) or not isinstance(data.get("books", {}), dict):
            raise Pause("state is not the expected shape", "state",
                        "The pilot's record of its snipes is unreadable, so it adds nothing.")
        self.state = data
        if self.series:
            key = f"{series_key(self.series)} #{self.issue} ({self.year})"
            self.entry = data.setdefault("books", {}).setdefault(key, {})
            self.entry.setdefault("attempts", {})

    def save_state(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        tmp.replace(self.path)

    def commit(self):
        """Called once the message is written: what it said is not said again."""
        if self.snipe.dry_run or "state" in self.raised:
            return
        told = set(self.raised) | {k for k in self.state.get("told", []) if k.startswith("won:")}
        if not self.entry and not told and not self.state.get("told"):
            return
        self.state["told"] = sorted(told)
        try:
            self.save_state()
        except Exception as e:  # noqa: BLE001 -- the watched run is already done
            print(f"could not save the pilot state: {e}", file=sys.stderr)

    # ---------- the run ----------

    def claim_watched(self):
        """Take this book off the watched run, which would snipe it ungrouped."""
        if self.problem:
            return
        for b in self.snipe.live():
            if b.lot or b.issue.lstrip("0") != self.issue:
                continue
            try:
                mine = self.names_book(f"{b.title} {b.series} #{b.issue} {b.year or ''}")
            except Exception as e:  # noqa: BLE001 -- unsure, so not sniped ungrouped
                self.notes.append(f"could not check {b.item_id} against the pilot book: {e}")
                mine = True
            if mine:
                b.drop("pilot_book", "Pilot – the one-book pilot handles this book")
                self.claimed.append(b)

    def run(self):
        """Never raises: a pilot failure must not fail the watched run."""
        try:
            self.outcome = self._run() or "done"
        except Pause as e:
            self.outcome = f"paused: {e}"
            if e.key:
                self.tell(e.key, e.text)
        except Exception as e:  # noqa: BLE001
            self.outcome = f"failed: {type(e).__name__}: {e}"
            self.tell("failed", "The one-book pilot failed tonight. Watched books were not "
                                "affected. Check the log.")
        for b in self.books:
            if not b.skip and b not in self.chosen:
                b.drop("pilot", "Pilot – the run ended before every check")

    def _run(self):
        self.load_state()
        if self.problem:
            self.tell(f"setting:{self.raw}", "The one-book pilot is off: its setting is not valid. "
                                             "Check AUTOSNIPE_PILOT.")
            return f"off: {self.problem}"
        if self.left() < ADD_TIME:
            raise Pause("the watched books used the run's time")
        live, won = self.standing()
        if won:
            return self.stop(won)
        self.check_owned()
        if self.left() < NETWORK_TIME + FINISH_TIME:
            raise Pause("not enough time left to search eBay")
        books = self.candidates(live)
        if books:
            self.screen(books, live)
            self.grade()
            self.price_books()
            self.chosen = self.choose(live)
            self.place(self.chosen)
        return None

    # ---------- is a copy already won, or may one still be? ----------

    def standing(self):
        """({item: end} of live pilot snipes, the won row or None). Pauses when unsure."""
        rows = self.get("/api/bids")
        if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("item_id")
                                                 for r in rows):
            raise Pause("the snipe records were unreadable")
        self.rows = rows
        now = self.now()
        attempts, live, unconfirmed, unknown, stray = self.entry["attempts"], {}, None, None, None
        for iid, tried in attempts.items():
            mine = [r for r in rows if str(r["item_id"]) == iid]
            ends = [t for t in [parse_time(tried.get("end")),
                                *[parse_time(r.get("end_date_iso")) for r in mine]] if t]
            end = min(ends) if ends else None
            if not mine:
                unknown = (iid, end, True)
            for r in mine:
                status = bid_state(r)
                if status == "WON":
                    if r.get("ebay_bid_checked_at") or (end and end < now - CONFIRM_WAIT):
                        return live, r
                    unconfirmed = iid
                elif status == "PENDING" and end and end > now + SPACING:
                    live[iid] = end
                    if self.entry.get("group") is None or r.get("snipe_group") != self.entry["group"]:
                        stray = iid
                elif status not in ("LOST", "FAILED", "REMOVED"):
                    unknown = (iid, end, False)
        if self.entry.get("won"):
            return live, self.entry["won"]
        if unconfirmed:
            raise Pause(f"{unconfirmed} was won, waiting for eBay's confirmation")
        if unknown:
            iid, end, missing = unknown
            late = missing or not end or end < now - timedelta(days=1)
            raise Pause(f"the result of {iid} is not known yet", *(
                (f"unknown:{iid}", f"The {self.short} pilot is on hold: the result of item {iid} "
                                   "is unknown. Check Gixen.") if late else ()))
        if stray:
            raise Pause(f"{stray} is not in the pilot's bid group", f"group:{stray}",
                        f"The {self.short} pilot is on hold: item {stray} is not in its bid group.")
        self.check_other_snipes()
        return live, None

    def check_other_snipes(self):
        """Pause when any snipe outside the pilot may be, or may have won, this book."""
        checked = {b.item_id for b in self.snipe.books}
        for r in self.rows:
            iid, status = str(r["item_id"]), bid_state(r)
            if iid in self.entry["attempts"] or status in ("LOST", "FAILED", "REMOVED"):
                continue
            title = r.get("title")
            if not title and status == "PENDING" and iid not in checked:
                raise Pause(f"live snipe {iid} has no title yet")
            if title and self.names_book(title):
                raise Pause(f"snipe {iid} ({status}) may be this book", f"other:{iid}",
                            f"The {self.short} pilot is on hold: another snipe or win may be this "
                            f"book (item {iid}).")
        lots = [(v["series"], v["issues"], v.get("year")) for v in self.snipe.lots.values()]
        lots += [(b.series, b.lot, b.year) for b in self.snipe.sniped() if b.lot]
        for series, issues, year in lots:
            if any(str(n).lstrip("0") == self.issue for n in issues) and self.names_book(
                    f"{series} #{self.issue} ({year or self.year})"):
                raise Pause("a sniped lot holds this book")

    def stop(self, won):
        """A copy is won: report it once, and take the other pilot snipes off Gixen."""
        iid = str(won["item_id"])
        self.entry["won"] = {k: won.get(k) for k in ("item_id", "winning_bid")}
        paid = won.get("winning_bid")
        self.tell(f"won:{iid}", f"{self.short} won{f' at {money(paid)}' if paid else ''}, "
                                "pilot stopped.")
        for r in self.rows:
            other = str(r["item_id"])
            if (other in self.entry["attempts"] and other != iid and r.get("status") == "PENDING"
                    and not self.snipe.dry_run):
                self.remove(other)
        return f"stopped: won {iid}"

    def remove(self, iid):
        rc, _, err = self.run_cmd(["gixen", "remove", iid], env=self.snipe.env)
        if rc != 0:
            self.notes.append(f"could not remove {iid}: {last_error_line(err)}")
            self.tell(f"remove:{iid}", f"A leftover {self.short} snipe (item {iid}) could not be "
                                       "removed. Remove it from the dashboard.")

    def check_owned(self):
        book = {"series": self.series, "issue": self.issue}
        path = self.snipe.write("pilot_items.json", {"items": [{**book, "year": self.year}, book]})
        rc, out, err = self.run_cmd(["locg", "collection", "check-batch", path], env=self.snipe.env)
        if rc != 0:
            raise Pause(f"collection check failed: {last_error_line(err)}", "collection",
                        f"The {self.short} pilot could not check your collection, so it adds nothing.")
        results = json.loads(out).get("results") or []
        if len(results) != 2:
            raise Pause("the collection check returned a different row count")
        for r in results:
            if r.get("match_status") == "in_collection":
                raise Pause("already owned", "owned",
                            f"You already own {self.short}, so the pilot adds nothing.")
            if r.get("match_status") != "not_in_cache" or r.get("flags"):
                raise Pause("the collection check is unsure", "maybe_owned",
                            f"You may already own {self.short}, so the pilot adds nothing.")
            if "stale" in str(r.get("verdict", "")):
                raise Pause("collection data is out of date", "stale",
                            f"The {self.short} pilot is on hold: your collection data is out of "
                            "date. Sync it to start the pilot.")

    # ---------- candidates ----------

    def count(self, why):
        self.counts[why] = self.counts.get(why, 0) + 1

    def timing_problem(self, end, live):
        if not end:
            return "no end time"
        if end < self.now() + timedelta(hours=float(self.snipe.cfg["AUTOSNIPE_MIN_HOURS"])):
            return "ends too soon"
        if any(abs(end - other) < SPACING for other in live.values()):
            return "ends too close to another pilot snipe"
        return None

    def candidates(self, live):
        """Copies worth opening, soonest-ending first: the watched ones, then the search's."""
        # Any item with a snipe row was tried or removed before: never again.
        known = {str(r["item_id"]) for r in self.rows} | set(self.entry["attempts"])
        known |= {b.item_id for b in self.snipe.books} | self.snipe.passed_on()
        found = [Book(b.item_id, b.url, b.title, b.end) for b in self.claimed
                 if b.item_id not in {str(r["item_id"]) for r in self.rows}]
        for item in self.search(f"{self.series} {self.issue}"):
            iid, title = str(item.get("item_id")), item.get("title") or ""
            end, price = parse_time(item.get("end_date_iso")), usd_price(item)
            if iid in known:
                self.count("already seen")
                continue
            known.add(iid)
            ship = item.get("shipping")
            why = (self.timing_problem(end, live) if item.get("listing_type") == "Auction"
                   else "not an auction")
            if not why and not self.names_book(title):
                why = "another book"
            if not why and ship is None:
                why = "no shipping cost shown"
            if not why and (price is None or price >= self.max_bid(ship)):
                why = "bid at or above the max bid"
            if why:
                self.count(why)
                continue
            found.append(Book(iid, f"https://www.ebay.com/itm/{iid}", title, end,
                              listing={"shipping": ship}))
        found.sort(key=lambda b: b.end or self.now())
        for _ in found[MAX_FETCH:]:
            self.count("over the nightly listing limit")
        return found[:MAX_FETCH]

    def fetch_copies(self, ids):
        got = {}
        for iid in ids:
            if self.left() < FINISH_TIME:
                break
            item = self.fetch([iid]).get(iid)
            if item:
                got[iid] = item
        return got

    def screen(self, books, live):
        shown = {b.item_id: b.listing.get("shipping") for b in books}
        run = self.runner = Autosnipe(
            {**self.snipe.cfg, "AUTOSNIPE_PILOT": ""}, run=self.run_cmd, fetch=self.fetch_copies,
            now=self.snipe.now, workdir=self.snipe.workdir / "pilot")
        run.workdir.mkdir(parents=True, exist_ok=True)
        run.books = self.books = books
        run.fetch_and_identify()
        for b in run.live():
            problem = self.listing_problem(b, live, shown[b.item_id])
            if problem:
                b.drop("pilot", f"Pilot – {problem}")
                continue
            # One spelling, so every copy prices as the same book.
            b.series, b.issue, b.year = self.series, self.issue, self.year

    def listing_problem(self, b, live, shown):
        item = b.listing
        text = f"{b.title} . {lot_prose(item)}"
        if b.lot:
            return "a lot"
        if item.get("certifier"):
            return "a graded slab"
        if series_key(b.series) != series_key(self.series) or b.issue.lstrip("0") != self.issue:
            return "another book"
        # Every year the listing states must be the pilot's, and it must state one.
        stated = {int(y) for y in YEAR.findall(
            f"{b.title} {(item.get('item_specifics') or {}).get('Publication Year', '')}")}
        if stated | {int(item.get("cover_year") or self.year)} != {self.year} or not (
                stated or item.get("cover_year")):
            return f"the listing does not confirm {self.year}"
        if item.get("variant") or NOT_ORIGINAL_TITLE.search(b.title) or NOT_ORIGINAL.search(text):
            return "may not be an original copy"
        if item.get("text_truncated"):
            return "the listing text was cut off"
        if item.get("country") != "US":
            return "does not ship from the US"
        if item.get("shipping") is None:
            return "no shipping cost shown"
        b.listing["shipping"] = max(float(item["shipping"]), float(shown or 0))
        problem = self.timing_problem(b.end, live)
        if problem:
            return problem
        if b.price is None or b.price >= self.max_bid(b.listing["shipping"]):
            return "bid at or above the max bid"
        seller = grade_value(b.seller_grade) if b.seller_grade else None
        if seller is not None and seller < self.min_grade:
            return f"seller grade is under {self.min_grade:g}"
        return None

    # ---------- grade, price, choose ----------

    def grade(self):
        """Photo-grade every copy, on what the watched books left of the nightly cap."""
        run = self.runner
        cap = max(int(run.cfg["AUTOSNIPE_GRADE_MAX"]) - self.snipe.graded_new, 0)
        if self.left() < GRADE_TIME + FINISH_TIME:
            self.notes.append("no time left to photo-grade new copies tonight")
            cap = 0
        run.cfg["AUTOSNIPE_GRADE_MAX"] = str(cap)
        run.needs_grade = lambda b: True
        self.reserve = FINISH_TIME
        try:
            run.grade()
        finally:
            self.reserve = 0
            self.notes += run.notes
            for alert in run.alerts:
                self.tell(f"grading:{alert}", alert)
        for b in run.live():
            if b.photo_grade is None or float(b.photo_grade) < self.min_grade:
                b.drop("pilot", f"Pilot – photo grade {b.photo_grade} is under {self.min_grade:g}")
            elif b.grade_confidence not in ("high", "medium", "medium-low"):
                b.drop("pilot", "Pilot – low grade confidence")

    def price_books(self):
        run = self.runner
        run.price()
        for b in run.live():
            low, high, median = (b.fmv.get(k) for k in ("fmv_low", "fmv_high", "median"))
            if low is None or high is None:
                b.drop("pilot", "Pilot – no price band")
                continue
            # The strict comparison: the all-in deal price against the lower of the
            # median and the middle of the band, which are item prices.
            market = min(float(x) for x in (median, (float(low) + float(high)) / 2) if x is not None)
            cap = float(b.fmv["max_bid"])
            bid = min(self.max_bid(b.listing["shipping"]), math.floor(cap))
            if self.price > market:
                b.drop("pilot", f"Pilot – the ${self.price:g} deal price is above the ${market:g} market")
            elif bid <= 0 or b.price >= bid:
                b.drop("pilot", f"Pilot – current bid is at or above the ${bid:g} max bid")
            else:
                b.fmv = {**b.fmv, "fmv_max_bid": cap, "max_bid": bid}

    def choose(self, live):
        """Soonest first, spaced apart, under what the watched books left of the spend cap."""
        room = float(self.snipe.cfg["AUTOSNIPE_SPEND_CAP"]) - sum(
            float(b.fmv.get("max_bid") or 0) for b in self.snipe.books
            if not b.skip or b.status == "indeterminate")
        taken, out = dict(live), []
        for b in sorted(self.runner.live(), key=lambda x: x.end):
            problem = self.timing_problem(b.end, taken)
            if problem:
                b.drop("pilot", f"Pilot – {problem}")
            elif b.fmv["max_bid"] > room:
                b.drop("spend_cap", "Pilot – over the nightly spend cap")
            else:
                room -= b.fmv["max_bid"]
                taken[b.item_id] = b.end
                out.append(b)
        return out

    # ---------- add ----------

    def pick_group(self, live):
        """The pilot's group: kept while a pilot snipe is live, else one nobody is using."""
        attempts, group = self.entry["attempts"], self.entry.get("group")
        recent = self.now() - timedelta(days=30)
        busy, spent = set(), set()
        for r in self.rows:
            n, status = r.get("snipe_group"), bid_state(r)
            if not n:
                continue
            if str(r["item_id"]) in attempts:
                if r.get("ebay_bid_status") == "OUTBID":  # Gixen thinks this group has won
                    spent.add(n)
            elif status == "WON" and (parse_time(r.get("end_date_iso")) or self.now()) > recent:
                spent.add(n)
            elif status not in ("WON", "LOST", "FAILED", "REMOVED"):
                busy.add(n)
        if live:
            if group in busy | spent:
                raise Pause(f"bid group {group} holds another snipe", f"shared:{group}",
                            f"The {self.short} pilot is on hold: its bid group {group} also holds "
                            "another snipe or a win.")
            return group
        # /comic:snipe-add counts up from 1, so count down from 10.
        for n in [group, *range(10, 0, -1)]:
            if n and n not in busy | spent:
                return n
        raise Pause("no free bid group", "no_group",
                    f"The {self.short} pilot is on hold: no Gixen bid group is free.")

    def place(self, chosen):
        try:
            for b in chosen:
                if self.snipe.dry_run:
                    continue
                if self.left() < ADD_TIME:
                    raise Pause("out of time before adding every snipe")
                self.add(b)
        finally:
            for b in chosen:
                if not self.snipe.dry_run and not b.skip and b.status not in LANDED:
                    b.drop("pilot", "Pilot – not added")

    def add(self, b):
        """Add one snipe, after reading every earlier one again."""
        env, run = self.snipe.env, self.runner
        rc, _, err = self.run_cmd(["gixen", "list", "--json"], env=env)  # syncs the records
        if rc != 0:
            raise Pause(f"the Gixen snipe list could not be read: {last_error_line(err)}")
        live, won = self.standing()
        if won:
            self.stop(won)
            raise Pause("a copy was won during the run")
        problem = self.timing_problem(b.end, live)
        if problem or any(str(r["item_id"]) == b.item_id for r in self.rows):
            b.drop("pilot", f"Pilot – {problem or 'already has a snipe'}")
            return
        if b.item_id in self.snipe.passed_on():
            b.drop("pilot", "Pilot – dropped during the run")
            return
        group, bid = self.pick_group(live), b.fmv["max_bid"]
        brief = run.workdir / "one_brief.json"
        brief.write_text(json.dumps({"rows": [{
            "item_id": b.item_id, "comic_id": b.fmv["comic_id"], "max_bid": bid,
            "flag_reason": None}]}))
        working = run.write("one_working.json", [{**run.working_row(b), "group": group}])
        rows, results = run.workdir / "one_rows.json", run.workdir / "one_results.json"
        results.unlink(missing_ok=True)
        run.call(["gixen", "build-batch", str(brief), working, "--out", str(rows)],
                 "gixen build-batch")
        built = json.loads(rows.read_text())
        if [(str(r.get("item_id")), r.get("max_bid"), r.get("group")) for r in built] != [
                (b.item_id, bid, group)]:
            raise Pause("gixen build-batch changed the bid or the group")
        # Saved before the add: a lost result may still have placed the snipe.
        self.entry["group"] = group
        self.entry["attempts"][b.item_id] = {"end": b.end.isoformat(), "bid": bid,
                                             "grade": b.photo_grade}
        self.save_state()
        rc, _, err = self.run_cmd(["gixen", "add-batch", str(rows), "--verify", "--json-out",
                                   str(results)], env=env)
        try:
            result = json.loads(results.read_text())["rows"][0]
            b.status = result.get("status") or "indeterminate"
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            result, b.status = {"error": last_error_line(err)}, "indeterminate"
        if b.status in LANDED:
            self.check_group(b, group)
            return
        b.drop("add_failed", f"Pilot – {b.status}: {result.get('error')}", status=b.status)
        if b.status in ("failed", "blocked", "not_attempted"):
            del self.entry["attempts"][b.item_id]
            self.save_state()
            return
        raise Pause(f"the add of {b.item_id} is uncertain", f"unknown:{b.item_id}",
                    f"Gixen may or may not have the {self.short} snipe on item {b.item_id}. "
                    "Check Gixen.")

    def check_group(self, b, group):
        """A snipe that landed outside the group could win a second copy: remove it."""
        landed = [r.get("snipe_group") for r in self.get("/api/bids")
                  if str(r.get("item_id")) == b.item_id and r.get("status") == "PENDING"]
        if landed != [group]:
            b.drop("pilot", f"Pilot – landed in group {landed}, not {group}")
            self.remove(b.item_id)
            raise Pause(f"{b.item_id} landed outside bid group {group}")

    # ---------- output ----------

    def sniped(self):
        return [b for b in self.chosen if not b.skip and (b.status in LANDED or self.snipe.dry_run)]

    def lines(self, md=False):
        """New snipes, and what has not been said before. Copies that failed a check
        are in the JSON summary only."""
        e, out = str if md else html.escape, []
        for b in self.sniped():
            hours = (b.end - self.now()).total_seconds() / 3600
            ends = f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"
            verb = "Would snipe" if self.snipe.dry_run else "Sniping"
            name = (f"[{self.short}]({b.url})" if md
                    else f"<a href=\"{e(b.url)}\">{e(self.short)}</a>")
            out.append(f"{verb} {name} (photo grade "
                       f"{float(b.photo_grade):.1f}) at {money(b.fmv['max_bid'])}, ends in {ends}")
        told = set(self.state.get("told", []))
        return out + [e(text) for key, text in self.raised.items() if key not in told]

    def summary(self):
        """JSON-ready. Never raises: the watched books share the file."""
        try:
            return json.loads(json.dumps(self._summary()))
        except Exception as e:  # noqa: BLE001
            return {"outcome": self.outcome, "error": f"{type(e).__name__}: {e}"}

    def _summary(self):
        return {"setting": self.raw, "outcome": self.outcome, "group": self.entry.get("group"),
                "attempts": self.entry.get("attempts", {}), "dropped_from_search": self.counts,
                "notes": self.notes,
                "books": [{**b.as_json(), "photo_grade": b.photo_grade} for b in self.books]}
