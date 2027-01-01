"""comic-autosnipe: snipe watched eBay auctions unattended (BUI-1340).

The user-facing name is Watchlist Sniper (BUI-1558).

The nightly routine in ~/.claude runs this once a night. It is /comic:buy with
every user gate replaced by a fixed skip rule, so a book is sniped only when
every check passes. Anything uncertain is skipped and listed with its reason.

Flow (each step shells out to the same console script /comic:buy uses):

  1. ebay-watchlist --type auction --json   live watched auctions
  2. gixen list --json                      drop items that already have a snipe
  3. timing                                 skip auctions ending within 6 hours
  4. ebay_fetch (import)                    fetch each listing fresh
  5. identify, BIN, defect, duplicate gates. A single is a duplicate when another
     listing tonight, a live snipe, or a recent win or unresolved auction covers the
     same book (BUI-1594)
  6. locg collection check-batch            skip owned, flagged, or stale rows (R11)
  7. grade-photos + grade-seats             photo-grade raw books with no stated
                                            grade or a price above $100
  8. comic-fmv --batch --brief              skip needs-manual, ledger, lookup errors
  9. price and spend-cap gates

A lot (BUI-1559) is priced from its issues and never photo-graded. Its max bid
is 0.85 x the summed caps of the books you do not own. As for a single book,
shipping is not taken off.
It is added with no FMV link: one bid covers several comics. Its books are kept in
lots.json beside the skip state until the auction ends, so no later run bids on
one of them again.
 10. gixen build-batch + add-batch --verify (skipped in a dry run)
 11. ebay-watchlist --record                sniped, owned, and defect rows only
 12. price watched items that are not comics (BUI-1560, see autosnipe_price.py):
     at most three a night, recommended under "Needs You", never bid on

To drop an item for good: `ebay-watchlist --record ITEM_ID --outcome skipped`. Step 1
no longer returns it, so it is never priced, sniped, or reported. The list is read
again before the snipes go in, and the pilot reads it too. `ebay-watchlist --forget
ITEM_ID` undoes it. Neither cancels a snipe that is already on Gixen.

Config: KEY=VALUE lines in ~/.config/comic-autosnipe/env (override the path with
AUTOSNIPE_CONFIG). An environment variable wins over the file.

  AUTOSNIPE_DRY_RUN=1       report the snipes it would add and add none
  AUTOSNIPE_SPEND_CAP=300   total max bid for one run, in dollars
  AUTOSNIPE_MIN_HOURS=6     skip auctions ending sooner than this
  AUTOSNIPE_GRADE_OVER=100  photo-grade a stated-grade raw book above this price
  AUTOSNIPE_GRADE_MAX=5     photo-grade at most this many new books a run (BUI-1350)
  AUTOSNIPE_GRADE_CACHE     grade verdicts kept by item ID until the auction ends
                            (default ~/.local/state/comic-autosnipe/grades.json)
  AUTOSNIPE_SKIP_STATE      skips already reported, kept until the auction ends
                            (default ~/.local/state/comic-autosnipe/skips.json)
  AUTOSNIPE_REPO            repo root for grade-seats (default ~/Projects/comic-pipeline)
  AUTOSNIPE_DASHBOARD_URL   link printed in the message
  AUTOSNIPE_PILOT           one book to search eBay for and snipe one copy of, off
                            when empty (BUI-1566, see autosnipe_pilot.py):
                            Amazing Spider-Man #149 (1975) | 6.0 | 40

The message lists new snipes and the skips not reported before (or whose reason
or price changed). On a night with nothing new it is one short line, or empty
with --quiet-ok. A dry run never writes the skip state.

Output: the plain-text message on stdout (or --message-out), the full JSON
summary at --json-out. Exit 0 ok, 2 needs attention (a row failed to land),
1 failed (the run could not complete; the message says why).
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from condition_defects import (DEFECT_LABELS, GRADE_FLOOR, GRADE_FLOOR_CODE, below_grade_floor,
                               grade_value)
from ebay_fetch import usd_price
from slab_post import SGT

CONFIG_DEFAULT = Path.home() / ".config" / "comic-autosnipe" / "env"
DEFAULTS = {
    "AUTOSNIPE_DRY_RUN": "0",
    "AUTOSNIPE_SPEND_CAP": "300",
    "AUTOSNIPE_MIN_HOURS": "6",
    "AUTOSNIPE_GRADE_OVER": "100",
    "AUTOSNIPE_GRADE_MAX": "5",
    "AUTOSNIPE_GRADE_CACHE": str(Path.home() / ".local" / "state" / "comic-autosnipe" / "grades.json"),
    "AUTOSNIPE_SKIP_STATE": str(Path.home() / ".local" / "state" / "comic-autosnipe" / "skips.json"),
    "AUTOSNIPE_REPO": str(Path.home() / "Projects" / "comic-pipeline"),
    "AUTOSNIPE_DASHBOARD_URL": "http://mac-mini.tail9b7fa5.ts.net:8080/comics",
    "AUTOSNIPE_PILOT": "",
    "COMICS_SERVER_URL": "http://localhost:8080",
}
ALLOWED_EDITIONS = {"single-issue", "annual", "giant-size", "king-size"}
SLAB_REASON = re.compile(r"slab|cgc|cbcs", re.I)
STATED_LOT = re.compile(r"\blot\s+of\s+(\d{1,3})\b", re.I)
CONF_RANK = {"HIGH": 4, "MEDIUM-HIGH": 3.5, "MEDIUM": 3, "MEDIUM-LOW": 2, "LOW": 1}
CONF_MAP = {"HIGH": "high", "MEDIUM-HIGH": "medium", "MEDIUM": "medium",
            "MEDIUM-LOW": "medium-low", "LOW": "low"}
LANDED = {"added", "updated"}
SPLIT = "graders split by a full grade or more"
NO_VERDICT = "grading did not return a result"
TOO_FEW_SEATS = "too few grader seats returned a grade"
# Raise it when the graders check for a new defect, so a grade cached before is
# graded again. 1 (stored as true): tape and missing pieces. 2: spine roll.
GRADE_RULES = 2
GRADE_SKIP_CODES = {SPLIT: "graders_split", NO_VERDICT: "grading_failed",
                    TOO_FEW_SEATS: "grading_failed"}

# Lots (BUI-1559). Anything these cannot read for certain skips the lot.
LOT_FACTOR = 0.85  # lots sell below the sum of their parts
LOT_MAX_BOOKS = 12
# The one "#"-anchored issue range or list in a lot title.
_NUM = r"\d{1,3}(?!\.?\d)"
LOT_SPAN = re.compile(rf"#\s*{_NUM}(?:\s*(?:-|,|/|&|through)\s*#?\s*{_NUM})*", re.I)
LOT_COUNT = re.compile(r"\b(?:lot|set)(?:\s+of)?\s+(\d{1,3})\b(?!\.\d)"
                       r"|(?<![\d.#])\b(\d{1,3})[\s-]*(?:comic\s+)?(?:lot|comics?|books?|issues?)\b",
                       re.I)
LOT_PARTIAL = re.compile(r"\b(?:pick|choose|choice|each|missing|except|incomplete|minus|skips?)\b", re.I)
# Words left in the series text mean the series was not read cleanly, or there
# is more than one series.
LOT_SERIES_NOISE = re.compile(
    r"[&+/,#\d]|\b(?:and|plus|lot|run|set|complete|full|collection|books|issues|vintage|"
    r"bronze|silver|copper|key|huge)\b|\bcomics\b(?!\s+presents)", re.I)
_GRADE_WORD = (r"(?:near\s+mint|very\s+fine|very\s+good|mint|fine|good|fair|poor|"
               r"nm|vfn|vf|fn|vg|gd|fr|pr|\d\.\d)")
_GRADE_SPAN = (rf"(?<![a-z\d.]){_GRADE_WORD}[+-]?\s*(?:to|thru|through|or|-|–|—|~|/)\s*"
               rf"{_GRADE_WORD}(?![a-z\d])")
LOT_GRADE_SPAN = re.compile(_GRADE_SPAN, re.I)
LOT_GRADE_RANGE = re.compile(_GRADE_SPAN + r"|\b(?:mixed|varied|various|varying|average|avg|up\s+to)\b",
                             re.I)
# Every grade token, bare letters included ("F", "G+"), for a title or description.
LOT_GRADE_TOKEN = re.compile(
    r"(?<![a-z\d.'’])(?:near\s+mint|very\s+fine|very\s+good|mint|fine|good|fair|poor|"
    r"nm|vfn|vf|fn|vg|gd|fr|pr|f|g|m|\d\.\d)(?:\+|-(?![a-z\d]))?(?![a-z\d'’])", re.I)
# In a listing body a grade word ("good", "fine") is a grade only near an issue
# number or in a sentence about condition. These forms are grades anywhere.
LOT_GRADE_PLAIN = re.compile(
    r"(?<![A-Za-z\d.'’])(?:NM|VFN|VF|FN|VG|GD|FR|PR|(?i:near\s+mint|very\s+fine))"
    r"(?:\+|-(?![A-Za-z\d]))?(?![A-Za-z\d'’])"
    r"|(?<![$\d.])(?:10\.0|\d\.\d)(?![\d.%\"]|\s*(?i:in|inch|inches|lbs?|oz|days?|mm|cm)\b)")
LOT_GRADE_CONTEXT = re.compile(r"\b(?:grades?|graded|grading|condition|cond|shape)\b", re.I)
LOT_GRADE_IDIOM = re.compile(r"\bgood\s+(?:luck|day)\b|\bfine\s+print\b", re.I)
# The only words a lot title may hold besides its series, issues, count, grade
# and year. An unknown word may change what is in the lot.
LOT_WORDS = frozenset(
    "lot of comics comic book books issues run set group bundle consecutive complete full "
    "marvel dc bronze silver copper golden age key keys vintage the a".split())
# Never benign, even where identify reads them as part of the series name.
LOT_EDITION = re.compile(
    r"\b(?:annuals?|specials?|giant|king|treasury|milestone|editions?|penney|mexican|spanish|"
    r"french|german|italian|brazilian|canadian|australian|foreign|uk|pence|whitman|variants?|"
    r"reprints?|facsimile|covers?|coverless|only|no|not|without|"
    r"replica|reproductions?|repro|photocopy|custom|restored|restoration|restore|trimmed|"
    r"repaired|repairs?|cleaned|pressed|conserved|recolou?red|colou?r\s+touch(?:ed)?|married|"
    r"rebound|bound|detached|incomplete|low[\s-]*grade|poor|damaged?|water|worn|stained|torn|"
    r"ripped|taped|tape|rust(?:y)?|brittle|mold(?:y)?|creased|clipped|loose|readers?|beater|filler|"
    r"dutch|japanese|chinese|korean|portuguese|swedish|norwegian|danish|finnish|greek|turkish|"
    r"arabic|hebrew|israeli|indian|filipino|russian|polish|european|british|argentin\w+|"
    r"colombian)\b", re.I)
LOT_LEFT_OUT = re.compile(r"\b(?:not\s+included|without|missing|except)\b|\bgrades?\b[^.]*\brang", re.I)
# Prose (condition note, snippet, listing body) that changes what is in the lot.
# Narrower than LOT_EDITION: store text says "no", "only" and "cover" freely.
LOT_PROSE = re.compile(
    r"\b(?:reprint(?:s|ed)?|facsimiles?|replicas?|reproductions?|photocop\w+|variants?|annuals?|"
    r"restored|restoration|trimmed|married|colou?r\s+touch(?:ed)?|low[\s-]*grade|coverless|"
    r"foreign|mexican|spanish|french|german|italian|brazilian|canadian|australian|dutch|pence|"
    r"whitman|incomplete|excluding|sold\s+separately|you\s+pick|pick\s+your|your\s+choice|"
    r"choose)\b"
    r"|\b(?:2nd|3rd|[4-9]th|second|third|fourth|later)\s+print"
    r"|\bnot\s+incl|(?:\bnot|n['’]t)\s+(?:in|part\s+of)\s+(?:this|the)\s+(?:lot|set|sale|listing|auction)\b"
    r"|\bonly\s+#?\s*\d{1,3}\b(?!\s*(?:-\s*)?(?:business|days?|hours?))|\b\d{1,3}\s+only\b"
    r"|\b(?:just|only)\s+the\b|\b(?:a\s+reader|reader\s+cop(?:y|ies)|lower\s+grade|rough|coupons?|"
    r"lack(?:s|ing)?)\b"
    r"|\b(?:receiv(?:e|ing)|get|bidding\s+on)\s+(?:just\s+|only\s+)?(?:one|1|a\s+single|that\s+one)\b"
    r"|\bcovers?\s+only\b|\b(?:no|lacks?|lacking|without)\s+(?:(?:front|back|the|its|a)\s+)*covers?\b"
    r"|(?:\bnot|n['’]t)\s+(?:include|contain)|\bno\s+(?:#|issues?\b)"
    r"|\b(?:price|bid|listing)\s+(?:is\s+)?(?:for|per)\s+(?:each|one|1|a\s+single)\b"
    r"|\b(?:per|for\s+each)\s+(?:comic|book|issue)\b|\beach\s+(?:comic|book|issue)\s+(?:is\s+)?sold\b"
    r"|\b(?:grades?|conditions?)\b[^.!?]{0,40}\b(?:var(?:y|ies|ied|ious|ying)|rang\w*|mixed|differ\w*|"
    r"average|avg|up\s+to)\b"
    r"|\b(?:var(?:y|ies|ied|ious|ying)|mixed|average|avg)\b[^.!?]{0,20}\b(?:grades?|conditions?)\b",
    re.I)
# Issue numbers a body names: "#299", "#298-300", "issues 298, 299".
LOT_NAMED = re.compile(
    r"(?:#|\bissues?\s*#?)\s*\d+(?![.\d])(?:\s*(?:-|,|/|&|through|to|and)\s*#?\s*\d+(?![.\d]))*", re.I)
_COUNT_WORDS = ("two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
                "twelve")
LOT_WORD_COUNT = re.compile(
    rf"\b({'|'.join(_COUNT_WORDS)}|both)\s+(?:comic\s+)?(?:comics?|books?|issues?)\b", re.I)
YEAR = re.compile(r"(?<![#\d])(?:19[3-9]\d|20\d\d)(?!\d)")
# A win, or an ended auction with no result yet, this recent still blocks a second
# copy (BUI-1594). The collection check covers older wins, once recorded there.
JUST_WON_DAYS = 30
# Words too common to show that two series names are the same book.
SERIES_STOPWORDS = frozenset(
    "the of a and marvel dc comics comic limited series mini super heroes uncanny incredible "
    "mighty invincible amazing vol volume annual".split())

# Report wording (BUI-1558). Each skip code maps to (reason, next step). Neither
# may carry seller text or a code name. A function gets the skip params and the
# current bid.
DEFECT_WORDS = {"moisture": "Water damage", "rust": "Rust", "loose_staple": "Loose staple",
                "tape": "Tape", "missing_piece": "Missing piece",
                "spine_roll": "Serious spine roll"}
EDITION_WORDS = {"facsimile": "A facsimile reprint", "reprint": "A later printing",
                 "collected": "A collected edition, not a single issue",
                 "treasury": "A treasury edition"}
BUY = "price it with /comic:buy"
NOTHING = "nothing to do"
ADD_WORDS = {"indeterminate": "Gixen may or may not have this snipe",
             "blocked": "A bidding rule blocked the snipe",
             "not_attempted": "The snipe was not tried"}


def money(v):
    return f"${float(v):,.0f}" if v is not None else "?"


def _defects(p):
    words = [DEFECT_WORDS.get(c, "A condition problem") for c in p.get("defects", [])]
    return " and ".join(words) or "A condition problem"


SKIP_MESSAGES = {
    "no_end_time": ("eBay shows no end time", "check the listing"),
    "ends_soon": (lambda p, now: f"Ends in under {p['hours']} hours", "bid by hand if you want it"),
    "fetch_failed": ("The listing did not load", "check the listing"),
    "buy_it_now": ("Buy It Now, not an auction", "buy it by hand if you want it"),
    "lot": (lambda p, now: f"Lot of {p['count']} books" if p.get("count") else "A lot of several books", BUY),
    "unclear_book": ("Not clear which comic this is", BUY),
    "year_unconfirmed": ("The title starts with a year the listing data does not confirm", BUY),
    "not_comic": ("Not a comic", "remove it from your watchlist"),
    "edition": (lambda p, now: EDITION_WORDS.get(p.get("edition"), "Not a standard issue"), BUY),
    "slab": ("A graded slab the listing data does not confirm", BUY),
    "digital": ("A digital copy", "remove it from your watchlist"),
    "foreign": ("A foreign edition", NOTHING),
    "listing_rejected": ("The listing title did not pass the checks", BUY),
    "seller_defect": (lambda p, now: f"{_defects(p)} (you cut these)", NOTHING),
    "low_grade": (f"Graded {GRADE_FLOOR:g} or lower (you cut these)", NOTHING),
    "photo_defect": (lambda p, now: f"{_defects(p)} in the photos (you cut these)", NOTHING),
    "low_confidence": ("The photos are not enough to grade it", BUY),
    "graders_split": ("The graders disagree on the grade", BUY),
    "grading_failed": ("Photo grading failed", BUY),
    "no_photos": ("The listing photos did not load", BUY),
    "grade_cap": ("Still waiting for a photo grade", "price it with /comic:buy if it ends soon"),
    "lot_size": (f"A lot of more than {LOT_MAX_BOOKS} books", BUY),
    "lot_count": ("The lot's book count does not match its issue numbers", BUY),
    "lot_year": ("The lot's year is missing or unclear", BUY),
    "lot_words": ("The lot listing says more than the run can read", BUY),
    "lot_grade": ("The lot states no single grade", BUY),
    "lot_owned": ("You already own half or more of this lot", NOTHING),
    "duplicate": ("Another listing, snipe, or recent win already covers this book", NOTHING),
    "pilot_book": ("May be the pilot book, which the pilot snipes on its own",
                   "price it with /comic:buy if it is a different book"),
    "owned": ("You already own it", NOTHING),
    "maybe_owned": ("You may already own it", "check your collection"),
    "collection_stale": ("Your collection data is out of date", "sync it, then check this book"),
    "needs_manual": ("Sales are too thin or mixed to price it", BUY),
    "no_price": ("No price could be worked out", BUY),
    "over_max": (lambda p, now: f"Bidding is at {money(now)}, max bid is {money(p['max_bid'])}", NOTHING),
    "spend_cap": (lambda p, now: f"Over the {money(p['cap'])} nightly spend limit", "snipe it by hand if you want it"),
    "add_failed": (lambda p, now: ADD_WORDS.get(p.get("status"), "The snipe was not added"), "check Gixen"),
}


def _priced(advice):
    """A recommendation's line (BUI-1560). "why" is model text, escaped with the rest."""
    def line(p, now):
        sold = f"{p['count']} sold {'copy' if p['count'] == 1 else 'copies'}"
        return f"{advice(p)} ({sold}{', ' + p['why'] if p['why'] else ''})"
    return line


SKIP_MESSAGES.update({
    "non_comic_unpriced": ("Not a comic", "price it by hand if you want it"),
    "no_comps": ("Not a comic, and no sold comps found", "price it by hand if you want it"),
    "price_bid": (_priced(lambda p: f"Bid up to {money(p['price'])}"), "bid by hand if you want it"),
    "price_offer": (_priced(lambda p: f"Offer {money(p['price'])}"),
                    "send the offer by hand if you want it"),
    "price_buy": (_priced(lambda p: "Buy it"), "buy it by hand if you want it"),
    "price_skip": (_priced(lambda p: "Do not buy it"), NOTHING),
})
# Skips that mean the title was not read as a comic. Outside eBay's comic
# category they mean "not a comic"; a book the run can read stays a comic.
UNREAD_CODES = {"unclear_book", "not_comic", "lot"}
COMIC_CATEGORY = "259104"  # Comics & Graphic Novels
UNKNOWN_SKIP = ("Skipped for an unlisted reason", "check the listing")


# A refused price is reported with its research, not as a bare question (BUI-1687).
UNPRICED_CODES = {"needs_manual", "no_price"}
SALES_SHOWN = 3


def ends_text(end):
    return f"ends {end.astimezone(SGT):%a %b %-d, %-I:%M %p} Singapore time"


def closest_sales(rows, grade, certifier=None):
    """(the stored sales nearest `grade`, how many state a grade), newest first
    within a grade. One listing can be stored by two providers, so it counts once."""
    seen = {}
    for r in rows:
        if r.get("grade") is None or not r.get("price"):
            continue
        if certifier and r.get("certifier") != certifier:
            continue
        seen.setdefault(str(r.get("product_id")), r)
    sales = sorted(seen.values(), key=lambda r: str(r.get("observed_at") or ""), reverse=True)
    if grade is not None:
        sales.sort(key=lambda r: abs(float(r["grade"]) - grade))
    return sales[:SALES_SHOWN], len(sales)


def research_text(book, link):
    """What is known about a book with no price: bid, end, grade, sales, and the
    suggested max or why there is none. `link(text, url)` formats a sale."""
    info = book.research
    out = [", ".join(x for x in (
        f"Bidding is at {money(book.price)}" if book.price is not None else "",
        ends_text(book.end) if book.end else "") if x)]
    if book.photo_grade is not None:
        out.append(f"Photo grade {float(book.photo_grade):.1f}"
                   f" ({book.grade_confidence or 'unknown'} confidence)")
    elif book.grade:
        out.append(f"{'Slab' if book.listing.get('certifier') else 'Seller'} grade {book.grade}")
    what = f"stored sales{info['of']}"
    if info["sales"] is None:
        out.append(f"The {what} could not be read")
    elif not info["sales"]:
        out.append(f"No {what} with a stated grade")
    else:
        shown = []
        for r in info["sales"]:
            iid = str(r.get("product_id") or "")
            price = money(r["price"])
            if iid.isdecimal():
                price = link(price, f"https://www.ebay.com/itm/{iid}")
            date = f" ({r['sold_date']})" if r.get("sold_date") else ""
            shown.append(f"{price} at {float(r['grade']):g}{date}")
        out.append(f"Closest of {info['count']} {what}: {'; '.join(shown)}")
    out.append(f"Suggested max {money(info['max'])}: {info['why']}" if info["max"]
               else f"No suggested max: {info['why']}")
    return ". ".join(x.rstrip(".") for x in out if x)


def skip_line(book, link=lambda text, url: text):
    """(the full report text of a skipped book, next step)."""
    reason, step = plain_skip(book)
    if not book.research:
        return reason, step
    cap = book.research["max"]
    if cap and book.price is not None and book.price >= cap:
        step = NOTHING
    elif cap:
        step = f"say snipe at {money(cap)}, or drop it"
    else:
        step = "leave it, or " + BUY
    return f"{reason}. {research_text(book, link)}", step


def plain_skip(book):
    """(reason, next step) in plain words for a skipped book."""
    reason, step = SKIP_MESSAGES.get(book.skip_code, UNKNOWN_SKIP)
    if callable(reason):
        try:
            reason = reason(book.skip_params, book.price)
        except (KeyError, TypeError, ValueError):
            reason, step = UNKNOWN_SKIP
    return reason, step


def outside_comics(item):
    """True or False from eBay's category, None when the listing gives none."""
    path = item.get("category_id_path")
    return COMIC_CATEGORY not in str(path).split("|") if path else None


def issue_list(issues):
    return ", ".join(f"#{n}" for n in issues)


def fmv_problem(r):
    """(code, text) when one comic-fmv row gives no usable cap, else None."""
    if not r:
        return "no_price", "FMV – no result row"
    if r.get("source") == "ledger-advisory":
        return "no_price", "FMV – live comps fetch failed (ledger advisory only)"
    if str(r.get("source") or "").startswith("skipped_"):
        return "no_price", f"FMV – lookup failed ({r['source']})"
    if r.get("flag_reason"):
        return "needs_manual", f"FMV – needs manual pricing ({r['flag_reason']})"
    if not r.get("max_bid") or not r.get("comic_id"):
        return "no_price", "FMV – no max bid computed"
    return None


def no_max_reason(r):
    """Why one comic-fmv row carries no suggested max, in plain words."""
    source = str(r.get("source") or "")
    if source == "ledger-advisory":
        return "the live sales lookup failed tonight"
    if source.startswith("skipped_"):
        return "the comics server could not price it tonight"
    evidence = (r.get("proposal") or {}).get("evidence")
    if evidence:
        return evidence
    return ("the sales are too thin or mixed" if r.get("flag_reason")
            else "the pricer returned no max bid")


def same_book(a, b):
    """Whether two (series, issue, year) may be one book. Errs toward yes, for lots."""
    if a[1].lstrip("0") != b[1].lstrip("0"):
        return False
    if a[2] and b[2] and abs(int(a[2]) - int(b[2])) > 2:
        return False
    one, two = (set(re.findall(r"[a-z0-9]+", x[0].lower())) for x in (a, b))
    if ("annual" in one) != ("annual" in two):
        return False
    return bool(((one - SERIES_STOPWORDS) or one) & ((two - SERIES_STOPWORDS) or two))


# Words a seller puts around a series name. They never name a series.
SERIES_NOISE = re.compile(
    r"\b(?:(?:golden|silver|bronze|copper|modern)\s+age|gold\s+key|dark\s+horse|high\s+grade|full\s+run"
    r"|(?:volume|vol|v)\s*(?:\d+|one|two|three)|(?:1st|first)\s+(?:series|print(?:ing)?)"
    r"|19[3-9]\d|20[0-3]\d|the|of|and|a|marvel|dc|image|comics?|books?|issues?|no|key|keys|hot|rare|vintage"
    r"|original|classic(?!\s+x\b)|limited|mini|series|vol|volume|lot|cgc|cbcs|pgx|graded|slab|signed|newsstand"
    r"|direct|edition|variant|nm|vf|fn|vg|gd|mint|wow|nice|beautiful|huge|mega|major|grail)\b")
SERIES_ALIASES = {"asm": "amazing spider man", "uxm": "uncanny x men", "ff": "fantastic four",
                  "gsxm": "giant size x men", "tmnt": "teenage mutant ninja turtles",
                  "dr": "doctor", "tec": "detective"}
SERIES_ADJECTIVES = re.compile(r"\b(?:amazing|uncanny|incredible|mighty|invincible)\b")


def series_core(series):
    """A series name with seller noise, spacing, and punctuation removed."""
    text = " ".join(re.findall(r"[a-z0-9]+", re.sub(r"['’.]", "", series.lower())))
    text = re.sub(r"\w+", lambda m: SERIES_ALIASES.get(m[0], m[0]), text)
    # "Marvel Comics Presents" is not "DC Comics Presents".
    clean = text if "presents" in text else SERIES_NOISE.sub(" ", text)
    core = SERIES_ADJECTIVES.sub(" ", clean)
    return next(("".join(t.split()) for t in (core, clean, text) if t.strip()), "")


def same_single(mine, sniped):
    """Whether a watched book and one a snipe's title names are one book.

    The series must be equal once seller noise is gone, so X-Men is not X-Force.
    An earlier year in the title may be the series start: "Amazing Spider-Man
    (1963) #300". Six issues a year is the slowest it can have run.
    """
    # "300A" and "300NM" are issue 300.
    number, other = (re.sub(r"(?<=\d)[a-z]+$", "", b[1].lower()).lstrip("0") for b in (mine, sniped))
    if number != other:
        return False
    if mine[2] and sniped[2]:
        gap = int(mine[2]) - int(sniped[2])
        run = int(re.match(r"\d*", number)[0] or 0) / (1 if "annual" in mine[0].lower() else 6)
        if not -2 <= gap <= run + 2:
            return False
    return series_core(mine[0]) == series_core(sniped[0])


def snipe_books(title, *, mark_annual=False):
    """The (series, issue, year) books a snipe's eBay title names, if readable.

    identify leaves "Annual" out of the series. mark_annual puts it back, as a
    watched Book's series has it.
    """
    from comic_identity import identify_comic
    ident = identify_comic(title)
    issues = ident.constituent_issues if ident.is_lot else [ident.issue]
    series = ident.series
    if mark_annual and series and ident.edition == "annual":
        series = f"{series} Annual"
    return [(series, str(n), ident.year) for n in issues if series and n]


def publication_year(item):
    """eBay's Publication Year as a number, or None."""
    found = re.search(r"(?:19|20)\d\d", str((item.get("item_specifics") or {}).get("Publication Year", "")))
    return int(found.group()) if found else None


def lot_year(item, title):
    """(year, ok). Not ok when the title and eBay's Publication Year disagree."""
    published = publication_year(item)
    years = {int(y) for y in YEAR.findall(title)}
    cover = item.get("cover_year")
    if len(years) > 1:
        return None, False
    for year in years:
        if any(other and abs(year - int(other)) > 1 for other in (published, cover)):
            return None, False
        # A parenthesized year alone is the series start year, not this run's.
        if not published and YEAR.search(" ".join(re.findall(r"\(([^)]*)\)", title))):
            return None, False
    return cover or next(iter(years), None), True


def lot_prose(item):
    """The seller's text outside the title."""
    return " . ".join(str(item.get(k) or "") for k in
                      ("condition_description", "description_snippet", "description_text"))


def prose_grade_ok(text, value, issues):
    """No sentence of the listing's text states another grade, or a range."""
    numbers = re.compile(rf"#\s*\d|(?<![\d.$])(?:{'|'.join(issues)})(?![\d.])|\d\.\d")
    for sentence in re.split(r"(?<!\d)[.!?;]+|[.!?;]+(?!\d)", LOT_GRADE_IDIOM.sub(" ", text)):
        if LOT_GRADE_SPAN.search(sentence):
            return False
        about = LOT_GRADE_CONTEXT.search(sentence)
        found = [m.group() for m in LOT_GRADE_PLAIN.finditer(sentence)]
        found += [m.group() for m in LOT_GRADE_TOKEN.finditer(sentence)
                  if about or numbers.search(sentence[max(0, m.start() - 25):m.end() + 12])]
        if any(grade_value(g) != value for g in found):
            return False
    return True


def lot_prose_problem(item, issues):
    """(code, text) when the listing's text disagrees with the title's lot, else None."""
    text = lot_prose(item)
    words = ("lot_words", "Identify – lot title or description says more than can be read")
    if item.get("text_truncated") or LOT_PROSE.search(text) or LOT_LEFT_OUT.search(text):
        return words
    named = {int(n) for span in LOT_NAMED.findall(text) for n in re.findall(r"\d+", span)}
    if named - {int(n) for n in issues}:
        return words
    rest = LOT_NAMED.sub(" ", text)
    counts = [int(a or b) for a, b in LOT_COUNT.findall(rest)]
    counts += [2 if w.lower() == "both" else _COUNT_WORDS.index(w.lower()) + 2
               for w in LOT_WORD_COUNT.findall(rest)]
    if any(c != len(issues) for c in counts):
        return "lot_count", "Identify – lot count does not match its issues"
    return None


def lot_grade_ok(item, title, grade, issues):
    """One grade, the same everywhere the listing states one."""
    value = grade_value(grade)
    if value is None or LOT_GRADE_RANGE.search(f"{title} | {grade}"):
        return False
    # The title and the condition note are about these books: read every token.
    if any(LOT_GRADE_RANGE.search(text)
           or any(grade_value(g) != value for g in LOT_GRADE_TOKEN.findall(text))
           for text in (title, LOT_GRADE_IDIOM.sub(" ", item.get("condition_description") or ""))):
        return False
    return prose_grade_ok(lot_prose(item), value, issues)


def lot_extra_words(title, series):
    """Title words that are not the series, issues, count, grade, year or benign."""
    rest = LOT_GRADE_TOKEN.sub(" ", YEAR.sub(" ", LOT_COUNT.sub(" ", LOT_SPAN.sub(" ", title))))
    words = re.findall(r"[a-z0-9]+", rest.lower())
    for word in re.findall(r"[a-z0-9]+", series.lower()):
        if word in words:
            words.remove(word)
    return [w for w in words if w not in LOT_WORDS]


def lot_issues(title, ident):
    """(issues, None) for a lot whose issue list is certain, else (None, (code, text, params)).

    The list is identify's. It counts only when the title states it as one
    "#" range or list and every stated count agrees.
    """
    from comic_identity import lot_count_mismatch
    listed = [str(n) for n in ident.constituent_issues]
    stated = STATED_LOT.search(title)
    count = int(stated.group(1)) if stated else len(listed)
    unread = (None, ("lot", "Identify – lot listing, issue list uncertain",
                     {"count": count if count > 1 else None}))
    spans = LOT_SPAN.findall(title)
    if len(spans) != 1 or title.count("#") != len(re.findall("#", spans[0])) or LOT_PARTIAL.search(title):
        return unread
    numbers = [int(n) for n in re.findall(r"\d+", spans[0])]
    seps = re.findall(r"-|,|/|&|through", spans[0], re.I)
    if len(numbers) == 2 and seps[0].lower() in ("-", "through"):
        numbers = list(range(numbers[0], numbers[1] + 1))
    elif len(set(seps)) != 1 or seps[0].lower() == "through":
        return unread  # a range mixed into a list
    if len(numbers) < 2 or len(numbers) != len(set(numbers)):
        return unread
    if len(numbers) > LOT_MAX_BOOKS or count > LOT_MAX_BOOKS:
        return None, ("lot_size", f"Identify – lot listing of over {LOT_MAX_BOOKS} books", {})
    rest = title.replace(spans[0], " ")
    counts = [int(a or b) for a, b in LOT_COUNT.findall(rest)]
    if lot_count_mismatch(title) or any(c != len(numbers) for c in counts):
        return None, ("lot_count", "Identify – lot count does not match its issues", {})
    if [int(n) for n in listed] != numbers:
        return unread
    return [str(n) for n in numbers], None


def reject_code(reason):
    """Skip code for one identify_comic reject reason."""
    text = reason.lower()
    return next((code for needle, code in REJECT_CODES if needle in text), "listing_rejected")


REJECT_CODES = (("trading card", "not_comic"), ("slab", "slab"), ("digital", "digital"),
                ("foreign", "foreign"), ("no series text", "unclear_book"),
                ("no issue number", "unclear_book"))


class RunError(Exception):
    """The run cannot continue. Nothing after this point is trusted."""


@dataclass
class Book:
    item_id: str
    url: str
    title: str
    end: datetime | None
    listing: dict = field(default_factory=dict)
    series: str | None = None
    issue: str | None = None
    year: int | None = None
    grade: object = None          # what comic-fmv prices (seller or photo grade)
    seller_grade: object = None
    photo_grade: float | None = None
    grade_confidence: str | None = None
    grade_cached: bool = False    # the photo grade came from an earlier run
    fmv: dict = field(default_factory=dict)
    skip: str | None = None       # debug reason, once a gate drops the book
    skip_code: str | None = None  # stable key into SKIP_MESSAGES
    skip_params: dict = field(default_factory=dict)
    record: str | None = None     # watchlist outcome to record (live runs only)
    status: str | None = None     # add-batch row status
    lot: list = field(default_factory=list)    # a lot's issue numbers
    owned: list = field(default_factory=list)  # the lot issues already owned
    watch_price: str | None = None  # set for a watched Buy It Now item (BUI-1560)
    research: dict | None = None  # what is known about a book with no price (BUI-1687)

    def drop(self, code, text, **params):
        self.skip_code, self.skip, self.skip_params = code, text, params

    @property
    def name(self):
        if self.lot:
            year = f" ({self.year})" if self.year else ""
            return f"Lot of {len(self.lot)}: {self.series} {issue_list(self.lot)}{year}"
        if self.series and self.issue:
            return f"{self.series} #{self.issue}" + (f" ({self.year})" if self.year else "")
        return self.title

    @property
    def price(self):
        """The current bid in dollars, or None when unknown."""
        return usd_price(self.listing)

    def as_json(self):
        return {"item_id": self.item_id, "name": self.name, "url": self.url,
                "end": self.end.isoformat() if self.end else None, "grade": self.grade,
                "grade_confidence": self.grade_confidence,
                "grade_cached": self.grade_cached, "fmv": self.fmv,
                "skip": self.skip, "skip_code": self.skip_code,
                "skip_params": self.skip_params,
                "status": self.status,
                **({"research": self.research} if self.research else {}),
                **({"lot": self.lot, "owned": self.owned} if self.lot else {})}


# ---------- config and process helpers ----------

def load_config(path=None, environ=None):
    environ = os.environ if environ is None else environ
    path = Path(path or environ.get("AUTOSNIPE_CONFIG") or CONFIG_DEFAULT)
    cfg = dict(DEFAULTS)
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in list(cfg):
        if environ.get(k):
            cfg[k] = environ[k]
    return cfg


def truthy(value):
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def run_cmd(argv, *, cwd=None, env=None, timeout=1800):
    """Run a console script. Returns (returncode, stdout, stderr)."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, cwd=cwd, env=env,
                           timeout=timeout)
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not on PATH (run ./scripts/install.sh)"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: timed out after {timeout}s"
    return p.returncode, p.stdout, p.stderr


def parse_time(text):
    if not text:
        return None
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def json_lines(text):
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            rows.append(json.loads(line))
    return rows


def last_error_line(stderr):
    lines = [x for x in (stderr or "").strip().splitlines() if x.strip()]
    return lines[-1][:200] if lines else "no error text"


# ---------- the pipeline ----------

class Autosnipe:
    def __init__(self, cfg, *, run=run_cmd, fetch=None, now=None, workdir=None, pricer=None,
                 get=None):
        self.cfg = cfg
        self.get = get or self.server_get
        self.started = time.monotonic()
        self.pricer = pricer  # None: built when the run reaches it
        self.run = run
        self.fetch = fetch or fetch_listings
        self.now = now or datetime.now(timezone.utc)
        self.workdir = Path(workdir or tempfile.mkdtemp(prefix="autosnipe-"))
        self.dry_run = truthy(cfg["AUTOSNIPE_DRY_RUN"])
        self.books: list[Book] = []
        self.snipe_rows: list[dict] = []  # live, ended and won snipes from gixen list
        # Lots sniped by earlier runs, kept until each auction ends.
        self.lots_path = Path(cfg["AUTOSNIPE_SKIP_STATE"]).with_name("lots.json")
        self.lots: dict = {}
        self.notes: list[str] = []
        self.alerts: list[str] = []  # plain-word problems that always send a message
        self.env = dict(os.environ, COMICS_SERVER_URL=cfg["COMICS_SERVER_URL"])
        self.graded_new = 0  # new photo grades this run, counted against the cap
        self.pilot = None
        if cfg["AUTOSNIPE_PILOT"].strip():
            try:
                from autosnipe_pilot import Pilot
                self.pilot = Pilot(self)
            except Exception as e:  # noqa: BLE001 -- the watched run goes on without it
                self.notes.append(f"pilot not started: {type(e).__name__}: {e}")
                self.alerts.append("The one-book pilot could not start. Check the log.")

    # helpers
    def live(self):
        return [b for b in self.books if not b.skip]

    def server_get(self, path):
        from slab_alerts import _get
        return _get(self.cfg["COMICS_SERVER_URL"].rstrip("/"), path)

    def call(self, argv, what, **kw):
        rc, out, err = self.run(argv, env=self.env, **kw)
        if rc != 0:
            raise RunError(f"{what} failed (exit {rc}): {last_error_line(err)}")
        return out

    def write(self, name, data):
        path = self.workdir / name
        path.write_text(json.dumps(data, indent=2))
        return str(path)

    def passed_on(self):
        """Items recorded as skipped: by the user, or by an earlier run for good."""
        from ebay_watchlist import WatchlistError, load_seen, seen_path
        try:
            return {i for i, v in load_seen(seen_path()).items() if v["outcome"] == "skipped"}
        except WatchlistError as e:
            raise RunError(str(e)) from e

    # steps
    def read_watchlist(self):
        out = self.call(["ebay-watchlist", "--type", "auction", "--json"], "ebay-watchlist")
        try:
            items = json.loads(out)
        except json.JSONDecodeError as e:
            raise RunError(f"ebay-watchlist returned unreadable JSON ({e})") from e
        out = self.call(["gixen", "list", "--json"], "gixen list")
        try:
            rows = json.loads(out)
            sniped = {str(r.get("item_id")) for r in rows}
        except (json.JSONDecodeError, AttributeError) as e:
            raise RunError(f"gixen list returned unreadable JSON ({e})") from e
        self.snipe_rows = [r for r in rows if r.get("status") in (None, "PENDING", "ENDED", "WON")]
        min_end = self.now + timedelta(hours=float(self.cfg["AUTOSNIPE_MIN_HOURS"]))
        for it in items:
            iid = str(it.get("item_id"))
            if iid in sniped:
                continue
            b = Book(iid, it.get("url") or f"https://www.ebay.com/itm/{iid}",
                     it.get("title") or iid, parse_time(it.get("end_time")))
            if b.end and b.end <= self.now:
                continue
            if b.end is None:
                b.drop("no_end_time", "Timing – no end time on the watchlist")
            elif b.end < min_end:
                hours = self.cfg["AUTOSNIPE_MIN_HOURS"]
                b.drop("ends_soon", f"Timing – ends within {hours} hours", hours=hours)
            self.books.append(b)

    def fetch_and_identify(self):
        from comic_identity import identify_comic
        todo = self.live()
        if not todo:
            return
        got = self.fetch([b.item_id for b in todo])
        for b in todo:
            item = got.get(b.item_id)
            if not item:
                b.drop("fetch_failed", "Identify – listing fetch failed")
                continue
            b.listing = item
            b.title = item.get("title") or b.title
            b.end = parse_time(item.get("end_date_iso")) or b.end
            if item.get("listing_type") == "BIN":
                b.drop("buy_it_now", "Identify – Buy It Now, not an auction")
                continue
            ident = identify_comic(b.title)
            reasons = [r for r in (ident.reject_reasons or [])
                       if not (item.get("certifier") and SLAB_REASON.search(r))]
            not_comic = any(reject_code(r) == "not_comic" for r in reasons)
            if ident.is_lot:
                self.identify_lot(b, item, ident, reasons, not_comic)
                self.divert_non_comic(b, item)
                continue
            elif not ident.series or not ident.issue or (ident.confidence or 0) < 0.8:
                b.drop("not_comic" if not_comic else "unclear_book",
                       "Identify – series or issue uncertain")
            elif ident.edition not in ALLOWED_EDITIONS:
                b.drop("edition", f"Identify – {ident.edition} edition", edition=ident.edition)
            elif reasons:
                b.drop(reject_code(reasons[0]), f"Identify – {reasons[0]}")
            elif ident._leading_year_dropped and not item.get("cover_year"):
                # BUI-1695: without its year, the series would price on every volume's sales.
                b.drop("year_unconfirmed", "Identify – the year in the title is not confirmed")
            if b.skip:
                b.record = "non_comic" if "trading card" in b.skip.lower() else None
                self.divert_non_comic(b, item)
                continue
            b.series = f"{ident.series} Annual" if ident.edition == "annual" else ident.series
            b.issue = str(ident.issue)
            b.year = item.get("cover_year")
            b.grade = item.get("grade") or item.get("grade_from_description")
            b.seller_grade = b.grade
            self.drop_defects(b, item)

    def divert_non_comic(self, b, item):
        """Mark an unread item outside the comic category for a price (BUI-1560).

        It is not recorded as seen, so it is still watched when its price changes.
        """
        if b.skip_code in UNREAD_CODES and outside_comics(item):
            b.drop("non_comic_unpriced", f"{b.skip} (not in the comic category)")
            b.record = None

    def price_non_comics(self):
        """Never raises, and adds nothing to Gixen."""
        try:
            if self.pricer is None:
                from autosnipe_price import Pricer
                self.pricer = Pricer(self)
            self.pricer.run()
        except Exception as e:  # noqa: BLE001 -- the watched message still goes out
            self.notes.append(f"price stage failed: {type(e).__name__}: {e}")

    def drop_defects(self, b, item):
        defects = item.get("condition_defects") or []
        if not defects:
            return
        d = defects[0]
        if d.get("code") == GRADE_FLOOR_CODE:
            # BUI-1496: the seller grade is at or below the floor.
            b.drop("low_grade",
                   f"Grade – seller grade \"{d.get('phrase', '')}\" is {GRADE_FLOOR:g} or lower")
        else:
            b.drop("seller_defect",
                   f"Grade – seller notes {d.get('code', 'a defect')}: \"{d.get('phrase', '')}\"",
                   defects=[d.get("code")])
        b.record = "skipped"

    def identify_lot(self, b, item, ident, reasons, not_comic):
        """Set the lot's books and grade, or drop it (BUI-1559)."""
        issues, problem = lot_issues(b.title, ident)
        other = [r for r in reasons if not r.lower().startswith("lot ")]
        if not_comic:
            b.drop("not_comic", "Identify – lot listing, not comics")
            b.record = "non_comic"
        elif ident.edition != "single-issue":
            b.drop("edition", f"Identify – lot of {ident.edition} books", edition=ident.edition)
        elif item.get("certifier"):
            b.drop("slab", "Identify – lot of slabs")
        elif other:
            b.drop(reject_code(other[0]), f"Identify – lot listing, {other[0]}")
        elif problem:
            code, text, params = problem
            b.drop(code, text, **params)
        elif (not ident.series or LOT_SERIES_NOISE.search(ident.series)
              or (ident.confidence or 0) < 0.5 or item.get("variant")):
            b.drop("lot", "Identify – lot listing, series uncertain", count=len(issues))
        if b.skip:
            return
        b.series, b.lot = ident.series, issues
        b.grade = b.seller_grade = item.get("grade")
        self.drop_defects(b, item)
        if b.skip:
            return
        b.year, year_ok = lot_year(item, b.title)
        problem = lot_prose_problem(item, issues)
        if not lot_grade_ok(item, b.title, b.grade, issues):
            b.drop("lot_grade", "Grade – the lot states no single grade")
        elif below_grade_floor(b.grade):
            b.drop("low_grade", f"Grade – seller grade is {GRADE_FLOOR:g} or lower")
            b.record = "skipped"
        elif not year_ok or not b.year:
            b.drop("lot_year", "Identify – lot year missing or unclear")
        elif (LOT_EDITION.search(b.title) or LOT_LEFT_OUT.search(b.title)
              or lot_extra_words(b.title, b.series)):
            b.drop("lot_words", "Identify – lot title or description says more than can be read")
        elif problem:
            b.drop(*problem)

    def books_in_snipe(self, row, **kw):
        """snipe_books for one gixen row. A row that names no book is noted once."""
        iid = row.get("item_id")
        try:
            books = snipe_books(row.get("title") or "", **kw)
            note = None if books else f"could not read a book from the title of snipe {iid}"
        except Exception as e:  # noqa: BLE001 -- one bad title must not stop the run
            books, note = [], f"could not read the title of snipe {iid}: {e}"
        if note and note not in self.notes:
            self.notes.append(note)
        return books

    def blocks_second_copy(self, row):
        """A live snipe, or one just won or ended. An undated one counts as recent."""
        if row.get("status") not in ("WON", "ENDED"):  # ENDED: result not known yet
            return True
        end = parse_time(row.get("end_date_iso"))
        return end is None or self.now - end <= timedelta(days=JUST_WON_DAYS)

    def drop_duplicates(self):
        """One copy of a single: across tonight's list and earlier nights' snipes."""
        # Lots are compared book by book, after pricing (apply_spend_cap).
        singles = [b for b in self.live() if not b.lot]
        if not singles:
            return
        sniped = [(book, str(r.get("item_id"))) for r in self.snipe_rows
                  if self.blocks_second_copy(r)
                  for book in self.books_in_snipe(r, mark_annual=True)]
        seen = []
        for b in sorted(singles, key=lambda x: x.end or self.now):
            mine = (b.series, b.issue, b.year)
            hit = next((iid for other, iid in sniped
                        if iid != b.item_id and same_single(mine, other)), None)
            if hit:
                b.drop("duplicate", f"Duplicate – a snipe already covers this book ({hit})")
                continue
            first = next((iid for other, iid in seen if same_single(mine, other)), None)
            if first:
                b.drop("duplicate",
                       f"Duplicate – another listing of this book ends first ({first})")
            else:
                seen.append((mine, b.item_id))

    def check_collection(self):
        todo = self.live()
        if not todo:
            return
        items, asked = [], []
        for b in todo:
            if not b.lot:
                items.append({"series": b.series, "issue": b.issue,
                              **({"year": b.year} if b.year else {}),
                              **({"variant": b.listing["variant"]} if b.listing.get("variant") else {})})
                asked.append((b, None, True))
                continue
            # A lot has one year for several books, and the year gate hides an
            # owned book released further off. So each book is asked both ways.
            for issue in b.lot:
                for dated in (True, False):
                    items.append({"series": b.series, "issue": issue,
                                  **({"year": b.year} if dated else {})})
                    asked.append((b, issue, dated))
        path = self.write("items.json", {"items": items})
        out = self.call(["locg", "collection", "check-batch", path],
                        "Collection check (comics server unreachable?)")
        payload = json.loads(out)
        results = payload.get("results") or []
        if len(results) != len(asked):
            raise RunError("Collection check returned a different row count; no verdicts trusted")
        owned = set()
        for (b, issue, dated), r in zip(asked, results):
            if b.skip:
                continue
            status = r.get("match_status")
            stale = "stale" in str(r.get("verdict", ""))
            if b.lot:
                if status not in ("in_collection", "not_in_cache"):
                    b.drop("maybe_owned", f"Collection – #{issue}: {r.get('verdict') or status}")
                elif r.get("flags"):
                    b.drop("maybe_owned", f"Collection – #{issue}: check flagged a possible false match")
                elif stale:
                    b.drop("collection_stale", "Collection – collection cache is stale")
                elif dated and status == "in_collection":
                    owned.add((b.item_id, issue))
                    b.owned.append(issue)
                elif not dated and status == "in_collection" and (b.item_id, issue) not in owned:
                    b.drop("maybe_owned", f"Collection – #{issue} may be owned under another year")
            elif status == "in_collection":
                b.drop("owned", "Collection – already owned")
                b.record = "skipped"
            elif status != "not_in_cache":
                b.drop("maybe_owned", f"Collection – {r.get('verdict') or status}")
            elif r.get("flags"):
                b.drop("maybe_owned", "Collection – check flagged a possible false match")
            elif stale:
                b.drop("collection_stale", "Collection – collection cache is stale")
        for b in todo:
            if b.lot and not b.skip and 2 * len(b.owned) >= len(b.lot):
                b.drop("lot_owned", f"Collection – owns {len(b.owned)} of {len(b.lot)} lot books")
                b.record = "skipped"

    def needs_grade(self, b):
        if b.lot or b.listing.get("certifier"):
            return False
        price = b.price or 0
        return not b.grade or price > float(self.cfg["AUTOSNIPE_GRADE_OVER"])

    def load_grade_cache(self):
        """Unexpired verdicts by item ID. An unreadable cache means grade again."""
        path = Path(self.cfg["AUTOSNIPE_GRADE_CACHE"])
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as e:
            self.notes.append(f"grade cache unreadable, grading again ({e})")
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items()
                if isinstance(v, dict) and (parse_time(v.get("end")) or self.now) > self.now
                and ("skip" in v or v.get("rules") == GRADE_RULES)}

    def save_grade_cache(self, cache):
        path = Path(self.cfg["AUTOSNIPE_GRADE_CACHE"])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, indent=2, sort_keys=True))
            tmp.replace(path)
        except OSError as e:
            self.notes.append(f"could not save the grade cache: {e}")
            self.alerts.append("Photo grades could not be saved, so books will be graded again.")

    def apply_grade(self, b, entry):
        if "skip" in entry:
            text = str(entry["skip"])
            if text.startswith("grader reports "):
                seen = text.split(" in the photos")[0]
                b.drop("photo_defect", f"Grade – {text}",
                       defects=[c for c, label in DEFECT_LABELS.items() if label in seen])
            else:
                b.drop(GRADE_SKIP_CODES.get(text, "grading_failed"), f"Grade – {text}")
            if entry.get("record"):
                b.record = "skipped"
        elif entry["confidence"] == "LOW":
            b.drop("low_confidence", f"Grade – photo grade {entry['grade']} has low confidence")
        elif below_grade_floor(entry["grade"]):
            # BUI-1496: the photo grade outranks the seller's.
            b.drop("low_grade",
                   f"Grade – photo grade {float(entry['grade']):.1f} is {GRADE_FLOOR:g} or lower")
            b.record = "skipped"
        else:
            b.photo_grade = b.grade = entry["grade"]
            b.grade_confidence = CONF_MAP.get(entry["confidence"], "medium-low")

    def grade(self):
        todo = [b for b in self.live() if self.needs_grade(b)]
        if not todo:
            return
        cache = self.load_grade_cache()
        fresh = []
        for b in todo:
            if b.item_id in cache:
                b.grade_cached = True
                self.apply_grade(b, cache[b.item_id])
            else:
                fresh.append(b)
        fresh.sort(key=lambda b: b.end or self.now)
        cap = int(self.cfg["AUTOSNIPE_GRADE_MAX"])
        for b in fresh[cap:]:
            b.drop("grade_cap", f"Grade – over the {cap}-book grading cap for one run")
        self.graded_new = len(fresh[:cap])
        self.grade_fresh(fresh[:cap], cache)
        self.save_grade_cache(cache)

    def grade_fresh(self, todo, cache):
        """Photo-grade books with no cached verdict, and cache each real verdict."""
        if not todo:
            return
        gdir = self.workdir / "grading"
        rc, _, err = self.run(["grade-photos", *[b.item_id for b in todo], "--workdir", str(gdir)],
                              env=self.env)
        books, spec_books = [], []
        for n, b in enumerate(todo, 1):
            folder = gdir / f"comic-{n}"
            if not any(folder.glob("img-*.jpg")):
                b.drop("no_photos", "Grade – listing photos could not be downloaded")
                continue
            books.append(b)
            spec_books.append({"item_id": b.item_id, "comic": b.name, "folder": str(folder),
                               "seats": [f"grader-c{n}-a", f"grader-c{n}-b", f"grader-c{n}-c"],
                               "seller_grade": b.seller_grade, "policy": "two-first"})
        if not books:
            if rc != 0:
                self.notes.append(f"grade-photos failed: {last_error_line(err)}")
                self.alerts.append("Photo grading failed. Check the log.")
            return
        spec = self.write("seats.json", {"workdir": str(gdir), "books": spec_books})
        rc, out, err = self.run(["grade-seats", spec, "--json"], cwd=self.cfg["AUTOSNIPE_REPO"],
                                env=self.env, timeout=3600)
        try:
            report = {bk["item_id"]: bk for bk in json.loads(out).get("books", [])}
        except (json.JSONDecodeError, AttributeError, KeyError):
            report = {}
            self.notes.append(f"grade-seats failed (exit {rc}): {last_error_line(err)}")
            self.alerts.append("Photo grading failed. Check the log.")
        for b in books:
            verdict = consensus(report.get(b.item_id))
            rule = rule_defect(report.get(b.item_id))
            if rule:
                entry = {"skip": rule, "record": True}
                cacheable = True
            elif isinstance(verdict, str):
                entry = {"skip": verdict}
                cacheable = verdict == SPLIT   # a failed grader run is retried next night
            else:
                entry = {"grade": verdict[0], "confidence": verdict[1],
                         "rules": GRADE_RULES}
                cacheable = True
            if cacheable and b.end:
                cache[b.item_id] = {**entry, "end": b.end.isoformat(),
                                    "graded_at": self.now.isoformat()}
            self.apply_grade(b, entry)

    def fmv_row(self, b, key, issue):
        it = b.listing
        row = {"item_id": key, "title": b.series, "issue": issue, "grade": b.grade}
        if b.year:
            row["year"] = b.year
        elif published := publication_year(it):
            # Not confirmed by the title, so comic-fmv uses it only to file a
            # cover name ("Invincible Iron Man") under the usual record (BUI-1687).
            row["publication_year"] = published
        pub = (it.get("item_specifics") or {}).get("Publisher")
        if pub:
            row["publisher"] = pub
        if it.get("variant"):
            row["variant"] = it["variant"]
        if b.grade_confidence:
            row["grade_confidence"] = b.grade_confidence
        for k in ("certifier", "label", "page_quality", "cert_number"):
            if it.get(k):
                row[k] = it[k]
        if it.get("certifier"):
            row["listing_type"] = it.get("listing_type")
        return row

    def price(self):
        todo = self.live()
        if not todo:
            return
        rows = []
        for b in todo:
            if b.lot:
                # Only the unowned books. comic-fmv echoes item_id and stores
                # nothing under it, so this key cannot touch a real item.
                rows += [self.fmv_row(b, f"lot:{b.item_id}:{n}", n)
                         for n in b.lot if n not in b.owned]
            else:
                rows.append(self.fmv_row(b, b.item_id, b.issue))
        path = self.write("fmv_in.json", rows)
        out = self.call(["comic-fmv", "--batch", path, "--out", str(self.workdir / "fmv_out.json"),
                         "--brief", "--quiet"], "comic-fmv", timeout=3600)
        brief = {str(r.get("item_id")): r for r in json_lines(out)}
        lot_rows = []
        for b in todo:
            if b.lot:
                self.price_lot(b, brief)
            else:
                b.fmv = brief.get(b.item_id) or {}
                problem = fmv_problem(b.fmv)
                if problem:
                    b.drop(*problem)
            if b.skip:
                continue
            if b.price is not None and b.price >= float(b.fmv["max_bid"]):
                b.drop("over_max",
                       f"Price – current bid ${b.price:g} is at or above max bid ${b.fmv['max_bid']:g}",
                       max_bid=float(b.fmv["max_bid"]))
                b.record = "over_cap"
            elif b.lot:
                # build-batch needs one row per item. No comic_id: no FMV link.
                lot_rows.append({"item_id": b.item_id, "comic_id": None,
                                 "max_bid": b.fmv["max_bid"], "flag_reason": None})
        # A "rows" object: build-batch rejects a lone JSON line, a night with one book.
        self.write("fmv_brief.json", {"rows": [*brief.values(), *lot_rows]})

    def research_unpriced(self):
        """Attach the sales and the suggested max to each book with no price.

        Reads only the comics server's stored sales: no paid lookup. Never raises.
        """
        for b in self.books:
            if b.skip_code not in UNPRICED_CODES:
                continue
            issue, row = None, b.fmv
            if b.lot:
                issue, row = next(((n, r) for n, r in (b.fmv.get("books") or {}).items()
                                   if fmv_problem(r)), (None, {}))
            of = f" of #{issue}" if issue else ""
            info = {"of": of, "sales": None, "count": 0, "max": None, "why": no_max_reason(row)}
            proposal = row.get("proposal") or {}
            if proposal.get("max_bid") and row.get("flag_reason"):
                if b.lot:  # a cap for one book is not a cap for the lot
                    info["why"] = f"only #{issue} has a rough cap, {money(proposal['max_bid'])}"
                else:
                    info["max"] = float(proposal["max_bid"])
                    info["why"] = proposal.get("evidence") or "the pricer's rough cap"
            try:
                if row.get("comic_id"):
                    certifier = b.listing.get("certifier")
                    pool = "slab" if certifier else "raw"
                    rows = self.get(f"/api/comics/comps?comic_id={int(row['comic_id'])}"
                                    f"&pool={pool}&limit=500")
                    info["sales"], info["count"] = closest_sales(rows, grade_value(b.grade), certifier)
            except Exception as e:  # noqa: BLE001 -- the line still says what is known
                self.notes.append(f"stored sales not read for {b.item_id}: {type(e).__name__}: {e}")
            b.research = info

    def price_lot(self, b, brief):
        books = {n: brief.get(f"lot:{b.item_id}:{n}") or {} for n in b.lot if n not in b.owned}
        b.fmv = {"books": books}
        for issue, r in books.items():
            problem = fmv_problem(r)
            if problem:
                b.drop(problem[0], f"{problem[1]} for #{issue}")
                return
        total = sum(float(r["max_bid"]) for r in books.values())
        b.fmv.update(max_bid=math.floor(round(LOT_FACTOR * total, 6)), cap_total=total)

    def load_lots(self):
        """An unreadable file stops the run: it may hide a book already bid on."""
        try:
            data = json.loads(self.lots_path.read_text())
            return {k: v for k, v in data.items()
                    if (parse_time(v.get("end")) or self.now + timedelta(1)) > self.now}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError) as e:
            raise RunError(f"could not read the sniped lots file {self.lots_path} ({e})") from e

    def save_lots(self):
        try:
            self.lots_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.lots_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.lots, indent=2, sort_keys=True))
            tmp.replace(self.lots_path)
        except OSError as e:
            raise RunError(f"could not save the sniped lots file {self.lots_path} ({e})") from e

    def apply_spend_cap(self):
        """The nightly cap, and one snipe per book across lots and singles."""
        cap = float(self.cfg["AUTOSNIPE_SPEND_CAP"])
        total = 0.0
        self.lots = self.load_lots()
        # (book, item_id, from a lot). Lots sniped earlier block lots and singles.
        claimed = [((v["series"], n, v.get("year")), iid, True)
                   for iid, v in self.lots.items() for n in v["issues"]]
        # A live or won snipe on anything, or a recently ended one, blocks a lot.
        # drop_duplicates did singles.
        if any(b.lot for b in self.live()):
            claimed += [(book, str(r.get("item_id")), False) for r in self.snipe_rows
                        if r.get("status") != "ENDED" or self.blocks_second_copy(r)
                        for book in self.books_in_snipe(r)]
        for b in sorted(self.live(), key=lambda x: x.end or self.now):
            books = [(b.series, n, b.year) for n in (b.lot or [b.issue]) if n not in b.owned]
            # Two singles are left to drop_duplicates.
            hit = next((iid for other, iid, from_lot in claimed
                        if (b.lot or from_lot) and iid != b.item_id
                        and any(same_book(book, other) for book in books)), None)
            bid = float(b.fmv["max_bid"])
            if hit:
                b.drop("duplicate", f"Duplicate – shares a book with another snipe ({hit})")
            elif total + bid > cap:
                b.drop("spend_cap", f"Spend cap – ${bid:g} would pass the ${cap:g} run cap", cap=cap)
            else:
                total += bid
                claimed += [(book, b.item_id, bool(b.lot)) for book in books]

    def working_row(self, b):
        """One gixen build-batch working-list row. The seller grade goes as a number:
        build-batch stops the whole batch on text such as "Very Good+". b.grade is
        already text or a number that comic-fmv, with the same grade map, accepted."""
        seller_grade = None if b.lot or b.listing.get("certifier") else grade_value(b.seller_grade)
        return {
            "item_id": b.item_id, "title": b.name, "grade": None if b.lot else b.grade,
            "listing_type": "Auction", "seller": b.listing.get("seller"),
            **({"seller_grade": seller_grade} if seller_grade is not None else {}),
            **({"photo_grade": b.photo_grade} if b.photo_grade is not None else {}),
            **({"grade_confidence": b.grade_confidence} if b.grade_confidence else {}),
            **{k: b.listing[k] for k in ("certifier", "cert_number", "label") if b.listing.get(k)},
            "end_date_iso": b.listing.get("end_date_iso"),
        }

    def add_snipes(self):
        # A run takes up to an hour, so an item may have been dropped since it began.
        passed = self.passed_on()
        self.books = [b for b in self.books if b.item_id not in passed]
        todo = self.live()
        if not todo or self.dry_run:
            return
        brief = str(self.workdir / "fmv_brief.json")
        wl = self.write("working_list.json", [self.working_row(b) for b in todo])
        rows = str(self.workdir / "rows.json")
        self.call(["gixen", "build-batch", brief, wl, "--out", rows], "gixen build-batch")
        results = str(self.workdir / "add_results.json")
        # Saved before the add: a lost result may still have placed the snipe.
        new_lots = {b.item_id: {"series": b.series, "year": b.year,
                                "issues": [n for n in b.lot if n not in b.owned],
                                "end": b.end.isoformat() if b.end else None}
                    for b in todo if b.lot}
        if new_lots:
            self.lots.update(new_lots)
            self.save_lots()
        rc, _, err = self.run(["gixen", "add-batch", rows, "--verify", "--json-out", results],
                              env=self.env)
        try:
            landed = {str(r.get("item_id")): r for r in json.loads(Path(results).read_text())["rows"]}
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as e:
            raise RunError(f"gixen add-batch gave no readable result (exit {rc}): "
                           f"{last_error_line(err)}") from e
        for b in todo:
            r = landed.get(b.item_id) or {}
            b.status = r.get("status") or "not_attempted"
            if b.status in LANDED:
                b.record = "sniped"
            else:
                error = f": {r['error']}" if r.get("error") else ""
                b.drop("add_failed", f"Snipe add – {b.status}{error}", status=b.status)
        dead = [b.item_id for b in todo
                if b.lot and b.status in ("failed", "blocked", "not_attempted")]
        if dead:
            for iid in dead:
                self.lots.pop(iid, None)
            self.save_lots()

    def record_outcomes(self):
        if self.dry_run:
            return
        for b in self.books:
            if not b.record:
                continue
            rc, _, err = self.run(["ebay-watchlist", "--record", b.item_id, "--outcome", b.record],
                                  env=self.env)
            if rc != 0:
                self.notes.append(f"could not record {b.item_id}: {last_error_line(err)}")

    # skips already reported (BUI-1558)
    def load_skip_state(self):
        """Reported skips for live auctions. Anything unreadable is reported again."""
        try:
            data = json.loads(Path(self.cfg["AUTOSNIPE_SKIP_STATE"]).read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            self.notes.append(f"skip state unreadable, reporting every skip ({e})")
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict)
                and (v.get("end") is None or (parse_time(v["end"]) or self.now) > self.now)}

    def news(self, state):
        """Skipped books to report: new, changed, or a snipe that failed to land."""
        out = []
        for b in self.books:
            if not b.skip:
                continue
            old = state.get(b.item_id)
            if b.status or old is None:
                out.append(b)
            # An already reported book that is now about to end has not changed.
            elif b.skip_code != "ends_soon" and skip_key(b) != {
                    k: old.get(k) for k in ("code", "params", "price")}:
                out.append(b)
        return out

    def save_skip_state(self, state, reported):
        """Record what the written message reported. Never called for a dry run."""
        kept = dict(state)
        for b in self.books:
            if not b.skip:
                kept.pop(b.item_id, None)
        for b in reported:
            kept[b.item_id] = {**skip_key(b), "end": b.end.isoformat() if b.end else None}
        path = Path(self.cfg["AUTOSNIPE_SKIP_STATE"])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(kept, indent=2, sort_keys=True))
            tmp.replace(path)
        except OSError as e:
            print(f"could not save the skip state: {e}", file=sys.stderr)

    def execute(self):
        self.read_watchlist()
        self.fetch_and_identify()
        if self.pilot:
            self.pilot.claim_watched()
        self.drop_duplicates()
        self.check_collection()
        self.grade()
        self.price()
        self.research_unpriced()
        self.apply_spend_cap()
        self.add_snipes()
        self.record_outcomes()
        if self.pilot:  # last, so it cannot hold up or fail the watched books
            self.pilot.run()
        self.price_non_comics()  # after the pilot, on the time it left

    # output
    def sniped(self):
        return [b for b in self.books if not b.skip]

    def failed_adds(self):
        return [b for b in self.books if b.status and b.status not in LANDED]

    def summary(self):
        return {"dry_run": self.dry_run, "workdir": str(self.workdir), "notes": self.notes,
                "books": [b.as_json() for b in self.books],
                **({"pilot": self.pilot.summary()} if self.pilot else {})}


def skip_key(b):
    """What makes a skip the same skip on a later night."""
    # A recommendation carries its own price ("at"), so a bid that moved on a
    # night it was not re-priced does not send the old advice again.
    price = None if "at" in b.skip_params else b.price
    return {"code": b.skip_code, "params": b.skip_params, "price": price}


def consensus(book):
    """(grade, CONFIDENCE) from one grade-seats book, or a skip reason string."""
    if not book:
        return NO_VERDICT
    adj = book.get("adjudicator")
    if adj:
        return float(adj["grade"]), str(adj.get("confidence", "")).upper()
    if book.get("adjudicator_failed") or book.get("split"):
        return SPLIT
    pol = book.get("policy") or {}
    if pol.get("consensus"):
        c = pol["consensus"]
        return float(c["grade"]), str(c.get("confidence", "")).upper()
    seats = [s for s in book.get("seats", []) if not s.get("failed")]
    if len(seats) < 2:
        return TOO_FEW_SEATS
    grade = statistics.median_low([float(s["grade"]) for s in seats])
    conf = min((str(s.get("confidence", "")).upper() for s in seats),
               key=lambda c: CONF_RANK.get(c, 0))
    return grade, conf


def rule_defect(book):
    """A skip reason when any grader seat saw tape, a missing piece, or a serious
    spine roll (BUI-1496).

    Any one seat is enough: keeping a defective book costs real
    money, a wrong cut costs one book, and the reason quotes the seat.
    """
    if not book:
        return None
    adj = book.get("adjudicator")
    # The adjudicator reconciles a split: its block replaces the seats'.
    for seat in [adj] if adj else [s for s in book.get("seats", []) if not s.get("failed")]:
        codes = seat.get("rule_defects") or []
        if codes:
            label = " and ".join(DEFECT_LABELS.get(c, c) for c in codes)
            note = (seat.get("rule_note") or "").strip()
            return f"grader reports {label} in the photos" + (f": \"{note}\"" if note else "")
    return None


def fetch_listings(item_ids):
    """Fetch and parse each listing through ebay_fetch. Missing ids failed."""
    import ebay_fetch
    client_id, client_secret, base_url = ebay_fetch.load_config()
    token = ebay_fetch.get_token(client_id, client_secret, base_url)
    out = {}
    for iid in item_ids:
        data = ebay_fetch.fetch_item(iid, token, base_url)
        if data:
            out[iid] = ebay_fetch.parse_item(data, with_body=True)
    return out


def format_message(snipe, error=None, *, news=None, quiet_ok=False):
    """The --message-out text (HTML, so every field is escaped).

    news is the skips to report (default: all). Nothing to say returns one short
    line, or "" with quiet_ok.
    """
    e = html.escape
    # A failed run lists only the snipes that are known to have landed.
    sniped = [b for b in snipe.sniped() if not error or b.status in LANDED]
    if news is None:
        news = [b for b in snipe.books if b.skip]
    if error:
        news = []
    head = "Watchlist Sniper (dry run, nothing added)" if snipe.dry_run else "Watchlist Sniper"
    pilot = []
    if snipe.pilot:
        try:
            pilot = snipe.pilot.lines()
        except Exception as err:  # noqa: BLE001 -- never lose the watched message
            snipe.notes.append(f"pilot message failed: {type(err).__name__}: {err}")
            pilot = ["The one-book pilot could not report tonight. Check the log."]
    if not (error or sniped or news or snipe.alerts or pilot):
        return "" if quiet_ok else f"{e(head)}: nothing new tonight."

    def link(b):
        return f"<a href=\"{e(b.url)}\">{e(b.name)}</a>"

    lines = [f"<b>{e(head)}</b>"]
    if error:
        lines.append(f"Run failed: {e(error)}")
        lines.append("Next: check Gixen, then the log.")
    if sniped:
        verb = "Would snipe" if snipe.dry_run else "Sniped"
        lines.append(f"\n<b>{verb} ({len(sniped)})</b>")
        for b in sniped:
            ends = b.end.strftime("%a %d %b %H:%M UTC") if b.end else "?"
            own = f", you own {issue_list(b.owned)}" if b.owned else ""
            lines.append(f"• {link(b)} – max bid {money(b.fmv.get('max_bid'))}, ends {e(ends)}{e(own)}")
    if news:
        lines.append(f"\n<b>Needs You ({len(news)})</b>")
        for b in news:
            reason, step = skip_line(b)
            lines.append(f"• {link(b)} – {e(reason)}. Next: {e(step)}.")
    if pilot:
        lines += ["", *pilot]
    for alert in dict.fromkeys(snipe.alerts):
        lines.append(e(alert))
    lines.append(f"\n<a href=\"{e(snipe.cfg['AUTOSNIPE_DASHBOARD_URL'])}\">Dashboard</a>")
    return "\n".join(lines)


def report_lines(snipe, news):
    """[{key, line}] in Markdown for the Comics morning report (BUI-1680): the
    snipes that landed, the skips that need him, the pilot, and the alerts. It goes
    in the JSON summary, which claude-config's comics-items step reads."""
    def md(text, url):
        text = " ".join(str(text).split()).replace("[", "(").replace("]", ")")
        return f"[{text}]({url})"

    def link(b):
        return md(b.name, f"https://www.ebay.com/itm/{b.item_id}")

    out = []
    for b in snipe.sniped():
        ends = f", {ends_text(b.end)}" if b.end else ""
        own = f", you own {issue_list(b.owned)}" if b.owned else ""
        out.append({"key": f"sniped:{b.item_id}", "line":
                    f"{link(b)} – sniped, max bid {money(b.fmv.get('max_bid'))}{ends}{own}."})
    for b in news:
        reason, step = skip_line(b, md)
        if step != NOTHING:  # a book with nothing to do does not need him
            out.append({"key": f"watch:{b.item_id}", "line":
                        f"{link(b)} – not sniped: {reason}. Next: {step}."})
    if snipe.pilot:
        try:
            pilot = snipe.pilot.lines(md=True)
        except Exception:  # noqa: BLE001 -- as in format_message
            pilot = ["The one-book pilot could not report tonight. Check the log."]
        out += [{"key": f"pilot:{n}", "line": line} for n, line in enumerate(pilot, 1)]
    out += [{"key": f"alert:{n}", "line": line}
            for n, line in enumerate(dict.fromkeys(snipe.alerts), 1)]
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="comic-autosnipe", description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="add no snipes and record nothing (overrides the config)")
    parser.add_argument("--quiet-ok", action="store_true",
                        help="write an empty message when there is nothing new")
    parser.add_argument("--message-out", help="write the message here instead of stdout")
    parser.add_argument("--json-out", help="write the JSON summary here")
    parser.add_argument("--config", help="config file (default ~/.config/comic-autosnipe/env)")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.dry_run:
        cfg["AUTOSNIPE_DRY_RUN"] = "1"
    snipe = Autosnipe(cfg)
    error, code = None, 0
    try:
        snipe.execute()
    except RunError as e:
        error, code = str(e), 1
    except Exception as e:  # noqa: BLE001 -- an unattended run must still report
        error, code = f"{type(e).__name__}: {e}", 1
    if code == 0 and snipe.failed_adds():
        code = 2
    state = snipe.load_skip_state()
    news = [] if error else snipe.news(state)
    message = format_message(snipe, error, news=news, quiet_ok=args.quiet_ok)
    if args.message_out:
        Path(args.message_out).write_text(message)
    elif message:
        print(message, flush=True)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(
            {**snipe.summary(), "error": error, "at": datetime.now(timezone.utc).isoformat(),
             "report": [] if error else report_lines(snipe, news)}, indent=2))
    # Last, so a skip counts as reported only once its message is written.
    if not error and not snipe.dry_run:
        snipe.save_skip_state(state, news)
        if snipe.pilot:
            snipe.pilot.commit()
    return code


if __name__ == "__main__":
    sys.exit(main())
