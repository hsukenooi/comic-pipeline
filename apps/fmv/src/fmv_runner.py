"""FMV orchestrator — wires DB cache, ebay-sold-comps, math, and DB upsert together.

Lives separately from fmv_cli.py so it can be tested without invoking Click.
The CLI command in fmv_cli.py is a thin wrapper around fmv_runner.run().

Pipeline per book:
  1. Check Gixen DB for a recent FMV (GET /api/comics?locg_id=&grade=&max_age_days=N)
     — skipped if --force or if the book lacks locg_id/grade
  2. For books needing fresh comps: subprocess to ebay-sold-comps
     (apps/ebay; that command itself caches sold-comps.com responses)
  3. Run IQR + quartiles + confidence rubric (fmv_math, pure functions)
  4. POST /api/comics to upsert FMV; the gixen-overlay route stamps fmv_updated_at
  5. POST /api/comics/comps to record the raw+slab pool that produced the
     price (BUI-658, tier 1 of the comps-data-flywheel plan) — best-effort,
     never blocks pricing; a failure is counted and surfaced in run()'s
     summary rather than swallowed (see _post_comps)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, TypeGuard

import click
import requests

import fmv_math
import pricecharting


EBAY_SOLD_COMPS_BIN = "ebay-sold-comps"
# BUI-954: the active-ask ceiling's fetch. A single keyword search (one
# eBay Browse API call, capped at ~50 results server-side — see
# ebay_fetch.search_active_asks), so a short fixed timeout is enough; no
# per-book scaling like EBAY_SOLD_COMPS_BIN's needs.
EBAY_FETCH_BIN = "ebay-fetch"
_ACTIVE_ASK_SUBPROCESS_TIMEOUT = 30  # seconds

# BUI-184: ebay-sold-comps subprocess timeout, scaled with batch size. Each book
# may run up to 3 provider queries at a 15s HTTP timeout, fanned out across a
# thread pool, so a generous per-book budget plus a fixed base.
_SUBPROCESS_TIMEOUT_BASE = 60       # seconds
_SUBPROCESS_TIMEOUT_PER_BOOK = 60   # seconds per book in the batch


# Wish-list caches sometimes carry letter grades (e.g. "VF+") while sold_comps
# resolves a numeric grade. fmv_math.build_pool() does `abs(c["grade"] - target)`
# and silently returns n=0 if `target` is a string, so we coerce here.
_LETTER_GRADE_MAP: dict[str, float] = {
    "NM/M": 9.8, "NM+": 9.6, "NM": 9.4, "NM-": 9.2,
    "VF/NM": 9.0, "VFNM": 9.0,
    "VF+": 8.5, "VF": 8.0, "VF-": 7.5,
    "FN/VF": 7.0, "FN+": 6.5, "FN": 6.0, "FN-": 5.5,
    "VG/FN": 5.0, "VG+": 4.5, "VG": 4.0, "VG-": 3.5,
    "GD/VG": 3.0, "GD+": 2.5, "GD": 2.0,
    "FR": 1.0, "PR": 0.5,
}


def _coerce_grade(value) -> float | None:
    """Return a numeric grade, or None if the value can't be interpreted."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    s = value.strip()
    try:
        return float(s)
    except ValueError:
        pass
    return _LETTER_GRADE_MAP.get(s.upper())


def _coerce_year(value) -> int | None:
    """Return a cover year as an int, or None if the value isn't a usable year.

    BUI-565: `/comic:identify` emits `year` as a STRING (`"1976"`), but every
    year test downstream compares it against an int — `_is_vintage`'s
    `isinstance(year, (int, float))` here, and `ebay-sold-comps`' vintage gate
    in the subprocess. Duplicated from `apps/ebay/src/sold_comps.py` rather
    than shared, since comic-fmv shells out to ebay-sold-comps rather than
    importing it (same rationale as `_strip_leading_article` below).

    Returns None on anything unreadable, matching `_coerce_grade`'s contract;
    the caller (`_normalize_book_year`) decides what a None means.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return int(value)
        except (ValueError, OverflowError):  # NaN / inf
            return None
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return int(float(s))
    except ValueError:
        return None


# ─── BUI-346: title normalization at the buy→FMV handoff ─────────────────────
#
# The working-list `title` field is passed through from the eBay listing name
# (built by the /comic:buy orchestration, not by deterministic code), so it
# routinely carries a leading article ("The Amazing Spider-Man") and/or an
# embedded "#<issue>" that duplicates the separate `issue` field. Left as-is,
# `ebay-sold-comps`' `build_query` doubles it into a malformed phrase like
# `"The Amazing Spider-Man #50 50"`, which returns 0 results on every tier
# (real incident: ASM #50, 2026-07-13 buy run — see BUI-346).
#
# Normalizing HERE, at the top of `run()` before anything else touches the
# batch, is the deterministic enforcement point for the handoff: every book
# in the working list is cleaned up before it reaches DB-cache lookup, the
# ebay-sold-comps subprocess, or the DB upsert (whose `title` column is
# documented as "series name only, no issue number" — see fmv.md). This is
# belt-and-suspenders with `build_query`'s own defense-in-depth normalization
# (apps/ebay/src/sold_comps.py) — duplicated rather than shared, since
# comic-fmv shells out to ebay-sold-comps rather than importing it (see
# CLAUDE.md's "FMV pipeline shells out across package boundaries").

_LEADING_ARTICLE_RE = re.compile(r'^(?:the|a|an)\s+', re.IGNORECASE)


def _strip_leading_article(title: str) -> str:
    """Strip a leading article ("The"/"A"/"An") from a series title."""
    return _LEADING_ARTICLE_RE.sub('', title or '').strip()


def _strip_embedded_issue(title: str, issue) -> str:
    """Strip an embedded ``#<issue>`` (or a bare trailing issue token) from
    *title* when it duplicates the separate `issue` field. The `(?<!\\d)`
    guard on the trailing-token strip prevents chewing into an unrelated
    longer number (e.g. issue="99" must not touch the "2099" in "X-Men 2099")."""
    issue_str = str(issue).strip() if issue else ""
    if not title or not issue_str:
        return title
    cleaned = re.sub(rf'#\s*{re.escape(issue_str)}\b', '', title, flags=re.IGNORECASE)
    cleaned = re.sub(rf'(?<!\d){re.escape(issue_str)}\s*$', '', cleaned.strip())
    return re.sub(r'\s+', ' ', cleaned).strip()


_LEADING_PUBLISHER_RE = re.compile(
    r'^marvel(?:\s+comics(?:\s+group)?)?(?:\s*[:,\-–—]\s*|\s+)', re.IGNORECASE)


def _normalize_book_title(book: dict) -> None:
    """Normalize `book["title"]` in place — strip a leading article, then an
    embedded/trailing issue number matching `book["issue"]`. A leading
    publisher name goes too, but only off a cover name (BUI-1691) or a usual
    record name (BUI-1694). No-op if title or issue is missing (fails open: an
    un-normalizable book is left as-is, not dropped)."""
    title = book.get("title")
    issue = book.get("issue")
    if not title or issue is None:
        return

    def clean(text: str) -> str:
        return _strip_embedded_issue(_strip_leading_article(text), issue)

    # BUI-1691: "Marvel The Invincible Iron Man" is a cover name, but "Marvel
    # Tales" and "Marvel Team-Up" are series, so anything else keeps the word.
    # The whole remaining name must match (BUI-1694).
    unpublished = clean(_LEADING_PUBLISHER_RE.sub('', title))
    name = " ".join(unpublished.lower().split())
    is_known = any(name in (cover, usual.lower())
                   for cover, usual, *_ in _COVER_NAME_RUNS)
    book["title"] = unpublished if is_known else clean(title)


# BUI-1687: the name on the cover is not always the name the comics server files
# the book under, so one book got two records and each held part of its sales.
# (cover name, usual record name, first issue, its cover year, last issue, its
# cover year). A book is renamed only when its issue AND its year fit the run:
# the year must be within COVER_NAME_YEAR_SLACK of a straight line between the
# ends. That keeps a later series with the same name (Invincible Iron Man 2008,
# Mighty Thor 2016, X-Men 1991, Hulk 2008) under its own record.
_COVER_NAME_RUNS = (
    ("invincible iron man", "Iron Man", 1, 1968, 332, 1996),
    ("mighty thor", "Thor", 126, 1966, 502, 1996),
    ("hulk", "Incredible Hulk", 102, 1968, 474, 1999),
    ("uncanny x-men", "X-Men", 1, 1963, 93, 1975),
    ("uncanny x-men", "X-Men", 94, 1975, 141, 1981),
    ("x-men", "Uncanny X-Men", 142, 1981, 350, 1997),
)
COVER_NAME_YEAR_SLACK = 2


def _usual_series_name(title: str, issue, year: int | None) -> str | None:
    """The usual record name for a cover-name title, or None to leave it alone."""
    number = str(issue).strip()
    if year is None or not number.isdecimal():
        return None
    name, n = " ".join(title.lower().split()), int(number)
    for cover, usual, n1, y1, n2, y2 in _COVER_NAME_RUNS:
        if name == cover and n1 <= n <= n2:
            expected = y1 + (y2 - y1) * (n - n1) / (n2 - n1)
            if abs(year - expected) <= COVER_NAME_YEAR_SLACK:
                return usual
    return None


def _stored_records(server_url: str, title: str, issue: str, certifier: str) -> list[dict] | None:
    """The comics server's rows for one exact title and issue, or None if unread."""
    rows = _get_json_or_warn(
        f"{server_url}/api/comics",
        params={"title": title, "issue": issue,
                **({"certifier": certifier} if certifier != _RAW_CERTIFIER else {})},
        warn=f"usual-record lookup failed ({title} #{issue})", default=None)
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, dict)
            and str(r.get("title") or "").lower() == title.lower()
            and str(r.get("issue")) == issue]


def _use_usual_record(book: dict, server_url: str) -> None:
    """Rename a cover-name title to the series' usual record, in place (BUI-1687).

    Runs after the title and year are normalized. `publication_year` is eBay's
    unconfirmed Publication Year. It is used only when the book has no `year`,
    and only once it fits the run.

    The title stays as it is when the server cannot be read, when the cover-name
    record holds a hand-set price (the rename would step around its protection),
    or when only the cover-name record exists (a rename would split the book). A
    listing's year can be one off the stored one, which would also add a record,
    so the stored year wins when exactly one is within a year.
    """
    stated = _coerce_year(book.pop("publication_year", None))
    cover = book.get("title")
    if not isinstance(cover, str) or not cover:
        return
    year = _coerce_year(book.get("year")) if book.get("year") else stated
    usual = _usual_series_name(cover, book.get("issue"), year)
    if usual is None or year is None:
        return
    issue, certifier = str(book["issue"]).strip(), _book_certifier(book)
    under_usual = _stored_records(server_url, usual, issue, certifier)
    under_cover = _stored_records(server_url, cover, issue, certifier)
    if (under_usual is None or under_cover is None
            or any(_row_is_hand_priced(r) for r in under_cover)):
        return

    def near(rows: list[dict]) -> set[int]:
        years = {_coerce_year(r.get("year")) for r in rows}
        return {y for y in years if y is not None and abs(y - year) <= 1}

    stored = near(under_usual)
    if stored or not near(under_cover):
        book["title"] = usual
    else:
        stored = near(under_cover)
    book["year"] = stored.pop() if year not in stored and len(stored) == 1 else year


# BUI-1225: a `title` that is a full eBay listing title ("X-Men # 97 - 1st
# Lilandra Fine/VF Cond") returns zero comps and used to still write a comic
# stub. Noise = a spaced dash tagline, or a whole-token grade word. Grade
# abbreviations match UPPERCASE only and only as whole tokens, so real series
# names ("Spider-Man", "Giant-Size X-Men", "Vf" inside a word) never match.
_LISTING_TAGLINE_RE = re.compile(r"\s[-\u2013\u2014]\s")
_LISTING_GRADE_CASE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:NM|VF|FN|VG|GD|FR)(?:[+-]|/(?:NM|VF|FN|VG|GD|FR))?"
    r"(?![A-Za-z0-9])"
)
_LISTING_GRADE_WORD_RE = re.compile(
    r"\b(?:Cond(?:ition)?|Near\s+Mint|Very\s+Fine)\b", re.IGNORECASE)


def _listing_title_noise(title) -> str | None:
    """Return a short description of listing noise in `title`, else None."""
    if not isinstance(title, str):
        return None
    if _LISTING_TAGLINE_RE.search(title):
        return "spaced ' - ' tagline"
    m = _LISTING_GRADE_CASE_RE.search(title) or _LISTING_GRADE_WORD_RE.search(title)
    if m:
        return f"grade word {m.group(0)!r}"
    return None


def _normalize_book_year(book: dict) -> None:
    """Coerce `book["year"]` to an int in place (BUI-565).

    Same handoff boundary, and same reasoning, as `_normalize_book_title`: the
    working-list `year` is passed through from `/comic:identify`, which emits
    it as a string. Normalizing here means every downstream consumer — the DB
    cache split, the ebay-sold-comps subprocess payload, the `/api/comics`
    upsert body, and `_is_vintage`'s CGC-proxy gate — sees one type.

    A value that can't be read as a year is deliberately LEFT AS-IS rather
    than dropped. ebay-sold-comps raises on it, and that raise now surfaces as
    a per-book fetch error (see `_compute_and_upsert_one`) — a loud
    needs-manual instead of a silently year-less, silently different search.
    """
    if book.get("year") is None:
        return
    coerced = _coerce_year(book["year"])
    if coerced is not None:
        book["year"] = coerced


# ─── Public entry point ──────────────────────────────────────────────────────

def _fail_mapping(detail: str) -> None:
    """Abort the run loudly on a subprocess result/identity mismatch (BUI-174/187).

    Mapping comps to the wrong comic silently computes a bid cap from another
    book's pool, so this is a hard failure, never a best-effort fallback.
    """
    click.echo(f"Error: {detail}", err=True)
    sys.exit(1)


# ─── Graded (slab) identity + deploy-order probe (BUI-930) ───────────────────

# The raw sentinels. `certifier`/`label` are NOT NULL columns with these
# defaults server-side (plan KTD "Raw is an explicit sentinel"), so absent,
# empty and the literal string all mean the same raw market here too.
_RAW_CERTIFIER = "none"
_RAW_LABEL = "universal"

# The `source` a certified row carries when the comics server cannot describe
# a price's certifier. Its own value, like SOURCE_LEDGER_ADVISORY: this book
# was not priced, not skipped for provenance, and not rejected — it was never
# looked up at all, because the server this run is talking to predates the
# column that tells a slab price apart from a raw one.
SOURCE_SCHEMA_MISMATCH = "skipped_schema_mismatch"
SOURCE_LISTING_TITLE = "skipped_listing_title"

# The certifiers the graded pricing mode can actually price from. `other`
# (PGX and friends) is a real value in the vocabulary and an unpriceable one:
# its sales are too few and too idiosyncratic to build a ladder from, and
# pooling them with CGC's would mix two markets.
_PRICEABLE_CERTIFIERS = ("cgc", "cbcs")

# A non-universal label puts the book outside the pool its own certifier's
# universal sales describe — a Signature Series slab trades on the signature,
# a Restored one against the restoration. Each gets its OWN reason so
# `/comic:verify`'s guidance can name it. Written as literal dicts rather than
# a name→name mapping because `test_flag_reason_contract.py` scans this
# module's SOURCE for `"flag_reason": "<literal>"` and asserts the server's
# validator accepts every one — a reason that validator rejects 422s and the
# server discards the WHOLE upsert (the BUI-588 failure mode).
_GRADED_LABEL_PUNTS: dict[str, dict] = {
    "signature_series": {"flag_reason": "label_signature_series"},
    "qualified": {"flag_reason": "label_qualified"},
    "restored": {"flag_reason": "label_restored"},
    "conserved": {"flag_reason": "label_conserved"},
}
_GRADED_CERTIFIER_PUNT: dict = {"flag_reason": "certifier_other"}
# `label: other` is in the vocabulary but has no producer today
# (`grade_tokens.resolve_label` returns one of the four above or None), and it
# has no reason of its own. It lands on `no_certifier_pool`, which is the
# literal truth for it: there is no pool of same-label slab sales to price
# from. The note names the label so the punt is never mistaken for "this book
# just has no comps".
_GRADED_UNKNOWN_LABEL_PUNT: dict = {"flag_reason": "no_certifier_pool"}


def _identity_token(value: object, default: str) -> str:
    """Normalize one closed-vocabulary identity field off a batch row.

    Mirrors the server's `_coerce_vocabulary` for the two fields this module
    reads: absent, None and blank all mean the raw sentinel, and the value is
    lower-cased because a hand-written batch (or `/comic:identify`'s own
    output, historically) can carry `"CGC"`. Unrecognized values are passed
    through rather than corrected — `_graded_punt_reason` decides what to do
    with them, and silently rewriting an unknown certifier to `none` would
    route a slab onto the RAW pricing path, which is the one outcome this
    whole project exists to prevent.
    """
    if value is None:
        return default
    text = value if isinstance(value, str) else str(value)
    return text.strip().lower() or default


def _book_certifier(book: dict) -> str:
    return _identity_token(book.get("certifier"), _RAW_CERTIFIER)


def _book_label(book: dict) -> str:
    return _identity_token(book.get("label"), _RAW_LABEL)


def _book_page_quality(book: dict) -> str | None:
    """The target slab's page quality, or None when it was never read.

    `"unknown"` is normalized to None here so every downstream test is a
    single `if page_quality:` — see `fmv_math._graded_page_quality_filter`
    for why the absence of a reading must not become a filter.
    """
    value = _identity_token(book.get("page_quality"), "unknown")
    return None if value == "unknown" else value


def _is_certified(book: dict) -> bool:
    """True for a book whose SUBJECT is a slab, i.e. one the graded pricing
    mode owns. Absent/blank/`none` is the raw path, byte-for-byte unchanged."""
    return _book_certifier(book) != _RAW_CERTIFIER


def _graded_punt_reason(book: dict) -> str | None:
    """The `fmv_flag_reason` that refuses this certified book BEFORE any
    provider query, or None when the graded mode can try to price it.

    Returns None for every raw book, so the caller can ask this of the whole
    batch without first splitting it.
    """
    if not _is_certified(book):
        return None
    if _book_certifier(book) not in _PRICEABLE_CERTIFIERS:
        return _GRADED_CERTIFIER_PUNT["flag_reason"]
    label = _book_label(book)
    if label == _RAW_LABEL:
        return None
    punt = _GRADED_LABEL_PUNTS.get(label)
    return (punt or _GRADED_UNKNOWN_LABEL_PUNT)["flag_reason"]


def _probe_certifier_support(server_url: str, *, grade: float | None = None) -> bool:
    """One run-level read that decides whether this server can tell a slab
    price apart from a raw one. THE deploy-order gate (plan R29/KTD
    "Deploy-order guard is a read-side probe before any write").

    Why a READ and not the write's own response echo: an old comics server
    drops the unknown `certifier` key (pydantic ignores extras) and upserts on
    `(comic_id, grade)`, so by the time a response came back without it, the
    slab's price would already have overwritten the raw row. The echo stays as
    a SECOND assertion in `_upsert_fmv`; this is the gate.

    The discriminator is the mere PRESENCE of the `certifier` key on a
    returned row — the same `"variant" in r` pattern BUI-777 established in
    `_db_lookup_by_identity`, and for the same reason: on a value test, an old
    server's silence is indistinguishable from a genuine raw `'none'`. Note
    the key is present even on a comic with no `fmv` row at all (`list_comics`
    LEFT-JOINs and selects `f.certifier` unconditionally), so a NULL value
    still proves the column is served.

    Fails CLOSED on anything else — a failed GET, a non-list body, or an EMPTY
    list. An empty list is genuinely inconclusive (a server with no comics on
    file cannot demonstrate its own schema), and "don't know" is not "yes" on
    the one check standing between a slab price and the raw row it would
    overwrite. The cost of the false refusal is a hand-priced book; the cost
    of a false pass is a wrong four-figure bid cap on a book we then have to
    find and repair.

    `grade` narrows the probe to comics holding an `fmv` row at that grade
    (the first certified book's own grade), which is a few dozen rows instead
    of the whole table; a miss falls back to the unfiltered read, which is the
    only query guaranteed to return a row if the table holds any.
    """
    for params in ({"grade": grade} if grade is not None else None, {}):
        if params is None:
            continue
        rows = _get_json_or_warn(
            f"{server_url}/api/comics",
            params=params,
            warn=("certifier-support probe failed — every certified row in "
                  "this batch will be refused"),
            default=_LOOKUP_FAILED,
        )
        if rows is _LOOKUP_FAILED or not isinstance(rows, list) or not rows:
            continue
        # BUI-1242: `fmv_bid_high` too. A server that predates it drops the
        # field, so a slab row's widened `fmv_high` would be the only number
        # left for a later cache hit (and recomputed_cap) to bid off — a bid
        # up to ~15% higher than the fresh run's. Same presence test, same
        # fail-closed refusal: deploy the server first.
        return all(isinstance(r, dict) and "certifier" in r
                   and "fmv_bid_high" in r for r in rows)
    return False


def run(*, batch_path: str | None, out_path: str | None,
        max_age_days: float, force: bool,
        quiet: bool, server_url: str | None,
        grade_window: float | None = None,
        brief: bool = False,
        probe: bool = False,
        books: list[dict] | None = None,
        announce_cap: bool = True) -> list[dict]:
    """Driver for `comic-fmv`. Exits with sys.exit on hard failures.

    Returns the stitched per-book result rows (the same list `--out` writes);
    the CLI ignores it. `books` (BUI-1080) supplies the batch in memory instead
    of `batch_path`, for `run_unpriced_rerun`, which also passes
    `announce_cap=False` because it prints the ceiling-cap line itself.

    `probe` (BUI-1085) is the no-write mode: the same fetch and the same math
    as a normal run, but every comics-server write (fmv upsert, comic stub,
    comps ledger, exclusion stamps, heartbeat) is suppressed — see
    `_PROBE_MODE`. Reads (cache lookup, hand-priced provenance, certifier
    schema probe) still happen, so the hand-priced guard and the DB-cache
    split behave exactly as on a normal run.

    `grade_window` (BUI-86) caps how far the comp pool may widen; None uses
    fmv_math's default ceiling. It does not bypass the priceability guards.

    `brief` (BUI-362) additionally prints one compact JSON object per row
    (see `_brief_row`) after the human table — the linkage/pricing projection
    an orchestrator needs, without re-reading the full `--out` file.
    """
    global _PROBE_MODE
    _PROBE_MODE = bool(probe)
    if not server_url:
        click.echo("Error: COMICS_SERVER_URL must be set. The fmv command "
                   "needs the server for cache reuse and DB upsert.", err=True)
        sys.exit(1)

    if books is None:
        if not batch_path:
            click.echo("Error: --batch is required (path or '-' for stdin).",
                       err=True)
            sys.exit(2)
        books = _read_batch(batch_path)
    if not books:
        click.echo("Empty batch.", err=True)
        sys.exit(0)

    if announce_cap:
        _announce_ceiling_cap(quiet=quiet)

    # BUI-346: normalize each book's title at the handoff boundary, before
    # anything downstream (DB cache lookup, subprocess, DB upsert) sees it.
    # BUI-565: same for `year` — /comic:identify emits it as a string.
    for book in books:
        _normalize_book_title(book)
        _normalize_book_year(book)
        _use_usual_record(book, server_url)  # BUI-1687

    # 0. BUI-930 (plan U7, R29): the deploy-order gate. ONE read decides
    #    whether this comics server can describe a price's certifier at all;
    #    if it cannot, every CERTIFIED row is refused before ANY of the three
    #    things below sees it — the DB-cache split (whose no-locg_id path
    #    always issues a real hand-priced-provenance GET, BUI-775), the comp
    #    fetch, and the upsert. On such a server the certifier query parameter
    #    is silently dropped, so the cache path would hand a slab target the
    #    RAW row's band and the write would land on that same raw row. Raw
    #    books in the same batch are untouched by all of this.
    #    (This replaces BUI-928's unconditional `graded_mode_unavailable`
    #    punt, which existed only until the graded mode shipped.)
    #    `eligible_idx` records, for each surviving book's position in
    #    `eligible_books`, its ORIGINAL position in `books` — every index-keyed
    #    bucket `_split_by_db_cache` hands back is relative to `eligible_books`
    #    (its own internal `enumerate`), and `_stitch` below walks the ORIGINAL
    #    `books` list, so those indices are translated back immediately after
    #    the call rather than threading two index spaces through the rest of
    #    `run`.
    # BUI-1225: per-row refusal of a listing-style title, before the probe, the
    # cache split, any provider call, or any upsert. Per-row (not an abort)
    # because the sibling skips are per-row and a mixed batch should still
    # price its clean rows.
    listing_title: dict[int, str] = {}
    for i, b in enumerate(books):
        noise = _listing_title_noise(b.get("title"))
        if noise:
            listing_title[i] = noise
    schema_mismatch: dict[int, dict] = {}
    certified_idx = [i for i, b in enumerate(books)
                     if i not in listing_title and _is_certified(b)]
    if certified_idx and not _probe_certifier_support(
            server_url, grade=_coerce_grade(books[certified_idx[0]].get("grade"))):
        schema_mismatch = {i: books[i] for i in certified_idx}
    eligible_books: list[dict] = []
    eligible_idx: list[int] = []
    for i, book in enumerate(books):
        if i in schema_mismatch or i in listing_title:
            continue
        eligible_idx.append(i)
        eligible_books.append(book)

    # 1. DB cache reuse (skipped if --force). Also separates out hand-priced
    #    rows (BUI-533): a default run must skip them entirely (skipped_hand),
    #    while a --force run proceeds but reports what it's about to overwrite
    #    (force_overwrite_notes). BUI-544/BUI-775: when the provenance check
    #    can't reach a verdict — the lookup FAILED, or it answered with several
    #    rows one of which is hand-priced — we can't tell hand-priced from not,
    #    so the book is skipped too, but into its own bucket
    #    (skipped_lookup_error), never folded into the hand-priced count.
    (cached, needs_compute, skipped_hand, force_overwrite_notes,
     skipped_lookup_error) = _split_by_db_cache(
        eligible_books, server_url=server_url, max_age_days=max_age_days,
        force=force,
    )
    # BUI-928/930: translate eligible_books-relative indices back to
    # books-relative ones — see the comment on `eligible_idx` above.
    cached = {eligible_idx[k]: v for k, v in cached.items()}
    skipped_hand = {eligible_idx[k]: v for k, v in skipped_hand.items()}
    force_overwrite_notes = {eligible_idx[k]: v
                             for k, v in force_overwrite_notes.items()}
    skipped_lookup_error = {eligible_idx[k]: v
                            for k, v in skipped_lookup_error.items()}
    for b in needs_compute:
        b["_idx"] = eligible_idx[b["_idx"]]
    if force_overwrite_notes:
        _echo_hand_override_notes(force_overwrite_notes, books)

    # 2. Fetch comps for the books that need fresh compute.
    #    BUI-930: a certified book whose LABEL or CERTIFIER puts it outside the
    #    priceable market is refused HERE, before the payload is built, so it
    #    costs zero provider requests (plan U7: "short-circuit to needs_manual
    #    BEFORE any fetch"). It is still upserted below, exactly like any other
    #    needs-manual book, so it gets a comic_id and `/comic:verify` reports
    #    `needs_manual` rather than the more severe `no_comic`.
    #
    #    Certified books that CAN be priced stay in this same payload and the
    #    same subprocess call: `_fetch_comps` forwards every input field but
    #    `_idx`, so `certifier` rides along and ebay-sold-comps switches itself
    #    into BUI-929's graded mode per book. Splitting the fetch would spend a
    #    second subprocess for nothing.
    graded_punts: dict[int, str] = {}
    fetch_books: list[dict] = []
    for b in needs_compute:
        reason = _graded_punt_reason(b)
        if reason is None:
            fetch_books.append(b)
        else:
            graded_punts[b["_idx"]] = reason

    fresh_results: list[dict] = []
    if fetch_books:
        # Default hard_fail=True: any fetch failure sys.exits inside _fetch_comps,
        # so a return here is always a real list (the None branch is soft-fail
        # only, used by the BUI-348 proxy rescue).
        fresh_results = _fetch_comps(fetch_books, force=force) or []

    # 3. Run FMV math + DB upsert for fresh books, mapped back to inputs by an
    #    explicit id — never by list position (BUI-174/187). The subprocess fans
    #    out across a ThreadPoolExecutor and a dropped/reordered result would
    #    otherwise upsert comic A's comps onto comic B (wrong bid cap, silent).
    #    Each result echoes its _req_id (the original input index); we require an
    #    exact 1:1 id round-trip and fail loud on any mismatch rather than guess.
    fresh_fmvs: dict[int, dict] = {}
    # BUI-639: a THIRD skip bucket, alongside skipped_hand/skipped_lookup_error
    # — a book whose comics-server write was PERMANENTLY rejected (422, e.g. a
    # multi-issue lot listing BUI-625 refuses to mint as its first issue).
    # original input index → the server's rejection detail.
    skipped_rejected: dict[int, str] = {}
    if fetch_books:
        sent_ids = [b["_idx"] for b in fetch_books]
        results_by_id: dict[int, dict] = {}
        for result in fresh_results:
            rid = (result.get("input") or {}).get("_req_id")
            if rid in results_by_id:
                _fail_mapping(
                    f"ebay-sold-comps returned a duplicate result id ({rid!r})."
                )
            results_by_id[rid] = result  # type: ignore[index]  # rid is int at runtime; .get() returns Any
        sent_set = set(sent_ids)
        missing = [i for i in sent_ids if i not in results_by_id]
        unexpected = [k for k in results_by_id if k not in sent_set]
        if len(fresh_results) != len(fetch_books) or missing or unexpected:
            _fail_mapping(
                f"ebay-sold-comps result/identity mismatch: sent "
                f"{len(fetch_books)} books, got {len(fresh_results)} results; "
                f"missing ids={missing}, unexpected ids={unexpected}. Refusing to "
                "map comps positionally (would price the wrong comic)."
            )
        for idx in sent_ids:
            # BUI-639: a 422 on THIS book's write must not abort the rest of
            # the batch — `_UpsertRejected` bubbles up from
            # `_compute_and_upsert_one`'s `_upsert_fmv` call specifically so
            # it can be caught HERE, per book, instead of anywhere further up
            # the call stack (which would still take the whole run down).
            try:
                if _is_certified(books[idx]):
                    # BUI-930: the graded branch. It never calls build_pool,
                    # the proxy rescue, the cross check, the ungraded anchor,
                    # or the first-party merge — each of those would price a
                    # slab off the raw market (the rescue would price it at
                    # 0.5x itself).
                    fresh_fmvs[idx] = _compute_graded_one(
                        results_by_id[idx], books[idx], server_url=server_url,
                    )
                else:
                    fresh_fmvs[idx] = _compute_and_upsert_one(
                        results_by_id[idx], books[idx],
                        server_url=server_url, grade_window=grade_window,
                    )
            except _UpsertRejected as exc:
                skipped_rejected[idx] = str(exc)

        # 3b. BUI-348 CGC-proxy rescue: a freshly-computed book that produced NO
        # bid-able number (raw pool too sparse to price, no §7 interpolation) may
        # be a vintage key priceable off the CGC slab ladder. Fetch graded comps
        # for just those books and, where the ladder is trustworthy and
        # high-value, replace the needs_manual result with a proxy band. Books
        # that already priced are never touched (regression-safe by construction).
        _apply_cgc_proxy_rescue(
            fresh_fmvs, books, server_url=server_url, force=force,
        )

        # 3c. BUI-529: promote the CGC-proxy heuristic from rescue-only to an
        # always-on cross-check — also runs on a vintage book that DID price,
        # when the price is thin/uncertain (n<5 or LOW confidence). Never
        # replaces a priced fmv; only flags a large raw-vs-slab divergence.
        # Must run AFTER the rescue so a book the rescue just promoted
        # (source == "cgc-proxy") is correctly skipped.
        _apply_cgc_cross_check(
            fresh_fmvs, books, server_url=server_url, force=force,
        )

        # 3c'. BUI-1028: the ceiling cap, on unless FMV_CEILING_CAP turns it
        # off (then no row carries a `ceiling` candidate and this is a no-op).
        # After the rescue and the cross-check, for the same reason the
        # rescue's "never changes a priced book" rule exists: a row either tier
        # priced is not a refusal any more.
        _apply_ceiling_cap(fresh_fmvs, server_url=server_url)

    # 3d. BUI-930: the pre-fetch graded punts. Written AFTER the two rescue
    # tiers above so they can never see a graded row (both already refuse one
    # via `_is_unpriced_raw`/`_is_thin_or_low_confidence_priced`; ordering
    # makes it structural as well as conditional).
    for idx, reason in graded_punts.items():
        try:
            fresh_fmvs[idx] = _compute_graded_one(
                None, books[idx], server_url=server_url, punt_reason=reason,
            )
        except _UpsertRejected as exc:
            skipped_rejected[idx] = str(exc)

    # 3e. BUI-954: the active-ask ceiling. Runs LAST, after every pricing
    # decision above (rescue, cross-check, and the graded punts just added)
    # has settled — see `_maybe_attach_active_ask_ceiling`'s docstring for
    # why that ordering is what keeps a priced row from ever being fetched
    # for.
    for row in fresh_fmvs.values():
        _maybe_attach_active_ask_ceiling(row)

    # 4. Stitch cached + fresh + hand-priced-skipped + lookup-error-skipped +
    #    write-rejected-skipped + schema-mismatch-skipped (BUI-930)
    final = _stitch(books, cached, fresh_fmvs, skipped_hand,
                    skipped_lookup_error, skipped_rejected,
                    schema_mismatch, listing_title)
    # BUI-1569: names this run's results file, so `--record-decisions` can tell
    # a cap it saved from this file from one saved from another.
    run_id = uuid.uuid4().hex
    for row in final:
        row["run_id"] = run_id
        _apply_wish_tier_floor(row)
        row["proposal"] = _build_proposal(row)

    if not quiet:
        _print_table(final)
    if _PROBE_MODE:
        click.echo(
            "PROBE (BUI-1085): nothing was written to the comics server. "
            "No fmv rows, comic stubs, or ledger posts exist for these "
            "prices, and no row carries a comic_id/fmv_id to link.",
            err=True,
        )

    # BUI-533: report the skip count unconditionally (not gated by --quiet) so
    # it surfaces whether the caller reads the human table/summary or only
    # consumes --brief — an operator relying on --brief alone must still learn
    # that N hand-priced rows were left untouched, not silently dropped.
    # BUI-549: stderr, not stdout — stdout is the machine-read JSON-Lines
    # surface under --brief, and this line is not JSON.
    if skipped_hand:
        click.echo(
            f"skipped {len(skipped_hand)} hand-priced row(s) "
            "(use --force to overwrite)",
            err=True,
        )

    # BUI-544: the OTHER skip — reported separately, and worded so it can never
    # be read as the hand-priced skip above. Fail-closed turns a comics-server
    # outage into skipped books; that has to be loud, or a transient failure
    # silently under-computes a batch while looking like normal protection.
    # BUI-775 added a second cause with the same not-a-verdict meaning (an
    # ambiguous identity), so the headline names the CATEGORY and each row
    # carries its own reason rather than the headline asserting one cause.
    # Goes to stderr (unconditional, like the count above — both routed there
    # since BUI-549 closed the gap on the count above): it is a failure, and
    # stdout is the machine-read surface under --brief.
    if skipped_lookup_error:
        click.echo(
            f"⚠️  skipped {len(skipped_lookup_error)} book(s) because their "
            "hand-priced provenance could NOT be verified — NOT because they "
            "were hand-priced. These rows were left completely untouched (not "
            "priced, not recomputed, not overwritten) rather than risk "
            "overwriting a hand-priced row; --force does NOT bypass this. "
            "Per-book reasons:",
            err=True,
        )
        for idx, reason in skipped_lookup_error.items():
            book = books[idx]
            click.echo(
                f"    - {book.get('title', '?')} #{book.get('issue', '?')}: "
                f"{reason}",
                err=True,
            )

    # BUI-778: BUI-775 routes EVERY book (not just `locg_id`-bearing ones)
    # through the provenance lookup above, so a comics-server outage that
    # used to leave the `locg_id`-less majority pricing straight through now
    # can, and routinely will (the server is single-process and its event
    # loop blocks for tens of seconds per row during e.g. a backfill —
    # BUI-765), land the WHOLE BATCH in skipped_lookup_error. The per-book
    # loop just above already explains each row, but nothing until now said
    # so at RUN level — an operator scanning for "did this run price
    # anything" has to count bullet points to notice zero did, and the
    # wording never once used the word "outage". Fire ONE unmissable extra
    # line, but ONLY in that total-stoppage case (every single book skipped
    # this exact way — none cached, computed, hand-protected, or rejected
    # either): a PARTIAL skip already has the per-bucket counts above and
    # needs no escalation.
    if books and len(skipped_lookup_error) == len(books):
        click.echo(
            f"⚠️  RUN SUMMARY: priced 0 of {len(books)} book(s) this run — "
            "every book was skipped because its hand-priced provenance could "
            "NOT be verified (see the per-book reasons above), consistent "
            "with the comics server being unreachable for the whole run. "
            "This is NOT \"no comps found\" for these books — nothing was "
            "fetched, computed, or written.",
            err=True,
        )

    # BUI-639: a THIRD skip class, reported separately from both above and
    # worded so it can never be read as either. Unlike skipped_lookup_error
    # (nothing was priced), this book WAS priced in-memory — the write that
    # would have persisted it was permanently REJECTED (422, e.g. a
    # multi-issue lot listing BUI-625 refuses to mint as its first issue).
    # Loud for the same BUI-565/570/593 reasoning as the other two skip
    # classes: a per-book problem must never be able to look like a clean
    # `n=0` or vanish from the summary — this book has no comic_id/fmv_id and
    # is NOT linked, despite having a computed price.
    if skipped_rejected:
        click.echo(
            f"⚠️  skipped {len(skipped_rejected)} book(s): the comics-server "
            "REJECTED the write (422) — a PERMANENT, per-book rejection (e.g. "
            "a multi-issue lot listing, BUI-625), not a transient failure. "
            "Each was priced in-memory but NOT persisted, and is NOT linked "
            "to a comic_id/fmv_id. See each row's `error` for the server's "
            "reason.",
            err=True,
        )

    # BUI-930: a FOURTH skip class, reported separately from the three above.
    # Unlike every other bucket, this book never reached the server for its own
    # sake at all — no hand-priced lookup, no comp fetch, no upsert — because
    # the one run-level probe found a comics server that cannot describe a
    # price's certifier. Loud for the same reason as the others, and with the
    # remedy named: this is a DEPLOY-ORDER problem, not a pricing one.
    if listing_title:
        click.echo(
            f"⚠️  skipped {len(listing_title)} book(s) whose `title` looks "
            "like an eBay listing title, not a series name (BUI-1225): "
            + "; ".join(f"{books[i].get('title')!r} ({why})"
                        for i, why in sorted(listing_title.items()))
            + ". Nothing was fetched or written for them. Pass the "
            "identified series name (no grade, tagline, or ' - ').",
            err=True,
        )
    if schema_mismatch:
        click.echo(
            f"⚠️  skipped {len(schema_mismatch)} certified (CGC/CBCS) book(s): "
            "this comics server does not report a price's `certifier` (or, "
            "since BUI-1242, its `fmv_bid_high`), so it "
            "predates the graded pricing schema (BUI-924/925). Nothing was "
            "fetched or written for them — a slab price written to such a "
            "server would land on the RAW row and set a raw bid cap off a "
            "slab market. Deploy the server (./scripts/deploy.sh) and re-run; "
            "raw books in this batch priced normally.",
            err=True,
        )

    # BUI-663: degraded-mode advisory rows. Reported unconditionally (not
    # gated by --quiet, like the three skip counts above and for the same
    # BUI-549 reason: an operator reading only --brief must still learn this
    # happened). These are a SUBSET of the fetch-err count `_print_table`
    # prints, not a fourth skip class — the fetch really did fail for each of
    # them, and the run must keep saying so. Worded so it can never read as a
    # price the pipeline stands behind: the whole safety argument for shipping
    # this ahead of a long soak is that an advisory-only number cannot overpay
    # by construction, and that only holds while every surface keeps saying so.
    n_advisory = sum(1 for r in final
                     if r.get("source") == SOURCE_LEDGER_ADVISORY)
    if n_advisory:
        click.echo(
            f"⚠️  {n_advisory} book(s) carry a BUI-663 LEDGER ADVISORY band: "
            "the live comp fetch FAILED, so they were priced from STORED "
            "comps instead. These are NOT live prices, they were NOT written "
            "to the comics server (no comic_id, no fmv row, nothing for a "
            "snipe to link to), and they carry NO max_bid. Treat the band as "
            "a starting point for a hand-priced cap, never as one.",
            err=True,
        )

    # BUI-658/KTD5: "a run cannot end clean while its comps went nowhere."
    # `_compute_and_upsert_one` posts each freshly-priced book's raw+slab
    # comps to the comps ledger immediately after the primary upsert, soft-
    # failing like `_db_lookup`/`_get_json_or_warn` — never raises, never
    # touches the priced number or the exit code (see `_post_comps`'s
    # docstring for the full failure-path decision). That silence is exactly
    # the BUI-593 shape ("fetch fine, nothing stored") this ticket exists to
    # close, so the non-fatal half is paired with a mandatory visible half
    # here: count every `comps_posted is False` (an attempted post that
    # failed — `None` means nothing to post and is not a failure, see
    # `_post_comps`) and print unconditionally (not gated by --quiet, same as
    # the three skip counts above) whenever it's non-zero. All-success prints
    # nothing here — no happy-path noise.
    #
    # BUI-674/BUI-676: `_apply_cgc_proxy_rescue` and `_apply_cgc_cross_check`
    # also write into this SAME `comps_posted` field, each for its own
    # second-fetch slab post (`_combine_comps_posted`) — False always wins
    # (never cleared by a later success), and a success upgrades an untouched
    # None but never a pre-existing False. So a book can fail here because of
    # any of up to three posts this run, and this count still catches it.
    comps_post_failures = sum(
        1 for r in fresh_fmvs.values() if r.get("comps_posted") is False
    )
    if comps_post_failures:
        click.echo(
            f"⚠️  {comps_post_failures} book(s) priced successfully, but "
            "their comps ledger POST (BUI-658, POST /api/comics/comps) "
            "FAILED — pricing and comic_id/fmv_id linkage are unaffected, "
            "but the sold-comps pool that produced the price was NOT "
            "recorded in the ledger for this observation. Not retried "
            "automatically (a cached re-run skips these books entirely); "
            "check the comics server and re-run (--force to bypass the "
            "cache) to retry.",
            err=True,
        )

    # BUI-947: the graded merge dropped stored ledger rows this run (BUI-946),
    # and the stamp that makes those drops durable is a separate, soft-failing
    # write. Reported only when the two DISAGREE — an all-stamped run prints
    # nothing (no happy-path noise, same as the block above), but "dropped 4,
    # stamped 0" is exactly the silent-nothing-stored shape this module keeps
    # getting burned by, so it is said out loud.
    # BUI-1282: the PriceCharting append's outcome, counted every run. A
    # failure already warned per book; this line makes the total visible
    # under --quiet too, so a run that silently fell back to ledger-only
    # pricing on every slab cannot read like one that appended (BUI-921).
    pc_rows = [r for r in fresh_fmvs.values() if r.get("pc_status")]
    if pc_rows:
        pc_failed = sum(r["pc_status"] in pricecharting.FAILED_STATUSES
                        for r in pc_rows)
        pc_used = sum(bool((r.get("fmv") or {}).get("pc_slab_count"))
                      for r in pc_rows)
        pc_unresolved = sum(r["pc_status"] == pricecharting.UNRESOLVED
                            for r in pc_rows)
        pc_guarded = sum(bool(r.get("pc_guard_kept_base")) for r in pc_rows)
        if pc_failed or pc_used or pc_unresolved or pc_guarded:
            click.echo(
                f"{'⚠️  ' if pc_failed else ''}PriceCharting: {pc_used} slab "
                f"row(s) priced with PC sales appended, {pc_guarded} kept "
                f"ledger-only by the refusal guard, {pc_unresolved} with no "
                f"verified PC page, {pc_failed} FAILED (scrape/classify/parse;"
                " priced ledger-only).",
                err=True,
            )
    ledger_dropped_total = sum(
        int(r.get("ledger_dropped") or 0) for r in fresh_fmvs.values())
    excluded_stamped_total = sum(
        int(r.get("comps_excluded_posted") or 0) for r in fresh_fmvs.values())
    if ledger_dropped_total and excluded_stamped_total < ledger_dropped_total:
        click.echo(
            f"⚠️  {ledger_dropped_total} stored slab comp(s) were dropped "
            f"from a pool by this run's graded guards, but only "
            f"{excluded_stamped_total} were STAMPED excluded in the ledger "
            "(BUI-947, POST /api/comics/comps/exclude). The unstamped ones "
            "will re-enter the pool on a future run whose live fetch no "
            "longer sees the listing. Check the comics server is running "
            "BUI-947's endpoint, then re-run the "
            "`backfill_comps_ledger.py --sweep-excluded` sweep.",
            err=True,
        )

    # BUI-678: a currency-rejected comp (BUI-675's gate) is a SUCCESSFUL fetch
    # whose parse discarded every result on non-USD currency — the fetch-err
    # signal (`queries_used` all carrying 'error') can't see it, and it is
    # indistinguishable from a genuine no-comps book without this count. Same
    # BUI-565/570/593 invisible-clean-n=0 shape this codebase keeps getting
    # burned by. Reported unconditionally (not gated by --quiet, same as the
    # skip counts and comps-post-failure line above) so an operator relying on
    # --brief alone still learns some rows lost comps to the gate rather than
    # having genuinely no sold history.
    non_usd_dropped_rows = [
        r for r in final if (r.get("fmv") or {}).get("non_usd_dropped")
    ]
    if non_usd_dropped_rows:
        total_non_usd_dropped = sum(
            r["fmv"]["non_usd_dropped"] for r in non_usd_dropped_rows
        )
        click.echo(
            f"⚠️  {len(non_usd_dropped_rows)} book(s) had comps dropped by "
            f"the BUI-675 currency gate ({total_non_usd_dropped} comp(s) "
            "total, non-USD sold listings). This is NOT a fetch error — "
            "check each row's fmv_notes (non_usd_dropped=N) before treating "
            "a resulting 'n/a'/0-comps row as a genuine no-comps book.",
            err=True,
        )

    # BUI-624: the `fmv-refresh` heartbeat. Counted from `fresh_fmvs`, whose
    # `fmv_id` is only ever set by `_extract_ids(upserted)` — i.e. only when
    # `/api/comics` actually returned a row. "comic-fmv exited 0" is NOT the
    # success definition (BUI-593 is exactly a run that exited 0 while the
    # write 422'd), and neither is a fetch that succeeded: every skip bucket
    # reported above (hand-priced, lookup-error, 422-rejected) and every
    # `source: "error"` book leaves `fmv_id` None and contributes nothing here.
    #
    # This reads each row's FINAL `fmv_id`, so a book whose 3b CGC-proxy
    # RE-upsert soft-failed reverts to None even though its first upsert
    # landed. That undercounts, which is the safe direction: at worst the
    # heartbeat goes stale on a batch that did persist something, and a false
    # `stale` is loud and investigable where a false `ok` is neither.
    _ping_fmv_heartbeat(
        server_url,
        persisted=sum(1 for r in fresh_fmvs.values() if r.get("fmv_id") is not None),
    )

    _record_priced_auctions(server_url, final, run_id)

    if brief:
        _print_brief(final)

    if out_path:
        _write_json(out_path, final)
    return final


# Sources where the run failed before it could price the book: not a refusal.
_NOT_PRICED_SOURCES = frozenset({"error", "skipped_lookup_error", "skipped_rejected",
                                 SOURCE_SCHEMA_MISMATCH, SOURCE_LISTING_TITLE})


def _record_priced_auctions(server_url: str, rows: list[dict], run_id: str) -> None:
    """BUI-1638: log the range shown for each listing, so the comics server can
    score it against the final price even when no bid follows. Best-effort: a
    failure warns and changes nothing else. A Buy It Now listing has no final
    bid to score and is left out, and a probe writes nothing."""
    if _PROBE_MODE:
        return
    auctions = []
    for r in rows:
        inp, fmv = r.get("input") or {}, r.get("fmv") or {}
        item_id = str(inp.get("item_id") or "").strip()
        if (not re.fullmatch(r"\d{6,20}", item_id) or inp.get("listing_type") == "BIN"
                or r.get("source") in _NOT_PRICED_SOURCES):
            continue
        b = _brief_row(r)
        end = str(inp.get("end_date") or "")
        auctions.append({
            "item_id": item_id, "run_id": run_id,
            "comic_id": b["comic_id"], "fmv_id": b["fmv_id"],
            "grade": _coerce_grade(inp.get("grade")),
            "certifier": _book_certifier(inp), "label": _book_label(inp),
            "low": b["fmv_low"], "high": b["fmv_high"], "median": b["median"],
            "comps": fmv.get("n"), "confidence": b["confidence"],
            "flag_reason": b["flag_reason"], "source": b["source"],
            "seller": inp.get("seller"), "listing_type": inp.get("listing_type"),
            "end_date": end if re.match(r"\d{4}-\d\d-\d\dT", end) else None,
        })
    if auctions and _post_json(f"{server_url}/api/comics/priced-auctions",
                               {"auctions": auctions}, what="priced-auction log",
                               hard_fail=False) is None:
        click.echo("Warning: this run's ranges were not logged for the accuracy "
                   "report (BUI-1638). Prices are unaffected.", err=True)


def _ping_fmv_heartbeat(server_url: str, *, persisted: int) -> None:
    """Record the `fmv-refresh` heartbeat (BUI-602's contract, BUI-624).

    Best-effort: a failed ping is reported on stderr and never changes this
    command's exit code or its output. The heartbeat is a staleness backstop on
    top of comic-fmv's own reporting, not a second gate in front of it — a
    watchdog that could fail a real FMV batch would be worse than the silence
    it exists to break.

    `persisted == 0` is silence on purpose, and it is the whole point of the
    gate. A batch served entirely from the DB cache, or one where every write
    was rejected, did not refresh anything; pinging for it would report the
    fails-green case (BUI-593: fetch fine, nothing stored) as health. The cost
    is a false `stale` if nothing genuinely needs repricing for two weeks —
    accepted deliberately, because that error direction is loud and
    investigable, and the other one is silent and expensive.
    """
    if persisted <= 0 or _PROBE_MODE:
        return
    try:
        resp = requests.post(
            f"{server_url}/api/heartbeat/fmv-refresh",
            params={"detail": f"{persisted} FMV row(s) persisted"},
            timeout=10,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        click.echo(
            "fmv-refresh heartbeat ping failed (non-fatal, the FMV writes "
            f"above still landed): {e}",
            err=True,
        )


# ─── Hand-priced row protection (BUI-533, widened BUI-759) ────────────────────

# A hand-priced row's fmv_notes OPENS with one of these words — the de-facto
# provenance convention an operator already uses when overriding the CLI's own
# comp-pool result (e.g. Batman #251, 2026-07-24: hand $250-300 anchored on the
# lone real 4.0 sale, after the CLI's pooled $400-425 off 5.0-6.0 comps was
# rejected as pricing the wrong market).
#
# BUI-759: BUI-533 shipped the tuple ("hand §", "hand OVERRIDE") matched with a
# case-SENSITIVE `str.startswith`, having sampled only half the convention.
# Measured against the live rows on 2026-08-12 by calling this very predicate:
# 7 of 12 operator-priced rows were unprotected, because operators also write
# `manual: …` and `Manual: …` (capital M — hence case-insensitive, not just a
# longer tuple). Among the 7 was the ASM #50 (1st Kraven) row hand-priced at
# $600-680 — one default `comic-fmv` run away from being replaced by the pooled
# answer the operator had already rejected.
#
# `manually` is listed because `manual\b` does NOT match it, and the whole
# defect being fixed here is a marker set sampled too narrowly. The two error
# directions are not symmetric: a MISS silently overwrites a human's priced
# number (money lost, no signal), while a false POSITIVE only declines to
# refresh a machine row — and says so, in the run summary's hand-priced skip
# count and the row's `skipped_hand_priced` source. So when in doubt, match.
_HAND_PRICE_MARKERS = ("hand", "manual", "manually")

# Anchored at the START of the notes (`.match`, not `.search`) and terminated by
# a word boundary. Two false-positive directions are closed by that shape:
#   - a note that merely MENTIONS a hand override mid-string ("… see hand
#     OVERRIDE policy doc") is not a provenance claim — the marker is a prefix;
#   - an English word that merely BEGINS with a marker ("handled by …") is not
#     one either, which a bare `startswith("hand")` could not tell apart. The
#     same boundary is why `_build_notes`' own `manual_review=<flag>` token
#     cannot claim a row even if it ever led the string: `_` is a word char.
# Every machine-written note starts with `window=` or `LEDGER-ADVISORY` (see
# `_build_notes`), so neither direction can fire on the pipeline's own output.
#
# The markers above must stay BARE WORDS: they are `re.escape`d (so a stray
# metacharacter can never silently reshape this pattern), but a marker ending
# in punctuation — "manual:" — would put `\b` after a non-word char and then
# only match when a word char FOLLOWS, i.e. the opposite of what it looks like.
# `test_markers_are_bare_words` fails loudly if one is ever added.
_HAND_PRICE_PREFIX_RE = re.compile(
    r"\s*(?:" + "|".join(re.escape(m) for m in _HAND_PRICE_MARKERS) + r")\b",
    re.IGNORECASE,
)


def _is_hand_priced(notes: str | None) -> bool:
    """True when `notes` (a row's persisted fmv_notes) OPENS with a hand-priced
    provenance marker, in any capitalization.

    BUI-769 demoted this from THE provenance test to the FALLBACK one — call
    `_row_is_hand_priced` on a whole row instead, which reads the first-class
    `fmv.provenance` column and only falls back here. This is kept, unchanged
    and still tested against the 12-row live census, because a row whose
    `provenance` is NULL *because it predates the column* must stay protected:
    protection must not depend on the backfill having run.

    Matches the operator conventions actually observed on live rows:
    `hand § …`, `hand OVERRIDE …`, `hand §direct (BUI-720): …`, `manual: …`,
    `Manual: …`, `manual (BUI-720): …`.
    """
    return notes is not None and _HAND_PRICE_PREFIX_RE.match(notes) is not None


# BUI-769: the closed vocabulary of `fmv.provenance` — a CROSS-PACKAGE CONTRACT
# with `gixen_overlay.db.FMV_PROVENANCES`, which owns the CHECK constraint and
# the pydantic validator. apps/fmv is not a workspace member, so there is no
# import edge to enforce it; the values are pinned on both sides by tests.
_PROVENANCE_HAND = "hand"
_PROVENANCE_MACHINE = "machine"
_KNOWN_PROVENANCES = frozenset({_PROVENANCE_HAND, _PROVENANCE_MACHINE})


# The stitched `source` of a row the guard below protected (BUI-533).
SOURCE_HAND_PRICED = "skipped_hand_priced"


def _row_is_hand_priced(row: object) -> bool:
    """True when the stored FMV `row` must be treated as hand-priced — i.e. a
    default batch run must never silently recompute over it (see
    `_split_by_db_cache`).

    BUI-769 — the provenance claim lives in a COLUMN now. `fmv.provenance`
    ('hand' | 'machine' | NULL), served as `fmv_provenance` by
    `GET /api/comics`, replaces reading the claim out of the `fmv_notes`
    prefix. The prefix was a hand-typed marker in a freetext field, and it
    failed OPEN to any reword — `OVERRIDE:`, `priced by hand`, a non-English
    phrase, a well-meaning edit — in the expensive direction: a human's priced
    band replaced by the pooled answer they had already rejected, with no
    signal. Twice the marker set turned out to be a guess at a human
    convention (BUI-533 sampled half of it, BUI-759 found the other half seven
    rows in). A column cannot be lost to a reword, and there is no third guess.

    Three inputs, and every ambiguity resolves toward PROTECT:

    - `provenance == 'hand'` → protected, whatever the notes say. This is the
      regression the column exists to prevent.
    - `provenance` NULL or absent → the BUI-533/759 notes matcher decides.
      NULL is "never claimed", NOT "machine": it is what every row written
      before the column existed carries, and what an older comics-server build
      (which does not select the column at all) returns for every row. Keeping
      the fallback for one release is why a deploy-order skew between
      `comic-fmv` and the server cannot un-protect anything.
    - `provenance` present but UNREADABLE — not a string, or a value outside
      the closed vocabulary — → protected outright. That is BUI-544/775's
      fail-closed posture applied to the new field: "don't know" is "might be
      hand-priced", whether the not-knowing came from an outage, an
      under-specified key, or a claim written in a spelling this build cannot
      read. The cost of being wrong here is a stale machine row that the run
      summary NAMES as a hand-priced skip; the cost of the other direction is
      a destroyed judgment on a book expensive enough to have been priced by
      hand.

    Note the notes fallback is an OR, never a veto: an explicit
    `provenance='machine'` on a row whose notes still open with `hand §` still
    reads as protected. Adding the column can only ever widen protection
    during the grace period, never narrow it.
    """
    if not isinstance(row, dict):
        # Cannot even read the row — the same "don't know" as a failed lookup.
        return True
    provenance = row.get("fmv_provenance")
    if provenance is not None:
        if not isinstance(provenance, str):
            return True
        claim = provenance.strip().lower()
        if claim not in _KNOWN_PROVENANCES:
            return True
        if claim == _PROVENANCE_HAND:
            return True
    return _is_hand_priced(row.get("fmv_notes"))


# ─── Step 1 — DB cache reuse ──────────────────────────────────────────────────

def _split_by_db_cache(books: list[dict], *, server_url: str,
                       max_age_days: float, force: bool
                       ) -> tuple[dict[int, dict], list[dict],
                                  dict[int, dict], dict[int, str],
                                  dict[int, str]]:
    """Bucket each book into (cached, needs_compute, skipped_hand,
    force_overwrite_notes, skipped_lookup_error).

    - cached_by_idx: original input index → a fresh (within max_age_days) DB row.
    - needs_compute_list: books that need a fresh fetch+compute (carries `_idx`).
    - skipped_hand_by_idx (BUI-533): original input index → the existing DB row
      of a hand-priced book that a default (non-`--force`) run must leave
      completely untouched — reused verbatim, like a cache hit, regardless of
      how stale it is. A book only lands here when there was NO fresh
      (max_age_days-eligible) row to reuse normally; a fresh cache hit is
      already never recomputed, hand-priced or not, so it stays in `cached`.
    - force_overwrite_notes_by_idx (BUI-533): original input index → the OLD
      fmv_notes of a hand-priced row that `--force` is about to overwrite, so
      the caller can echo them into the run log before they're lost.
    - skipped_lookup_error_by_idx (BUI-544/BUI-775): original input index → why
      the hand-priced provenance check could not be ANSWERED — a failed lookup
      (BUI-544) or an undecidable one (BUI-775). See below.

    BUI-769 — the provenance CLAIM is read from a column, not a notes prefix.
    `_row_is_hand_priced` (which replaced the bare `_is_hand_priced(notes)`
    call at both decision points below) reads `fmv.provenance` and falls back
    to the BUI-533/759 notes matcher only when no claim is stored. Nothing
    about the bucketing changes; what changes is that an operator rewording
    their own note can no longer silently move a row out of `skipped_hand`.
    Read that function's docstring for the three inputs and why each ambiguity
    resolves toward protection.

    BUI-775 — the provenance check is keyed on the WRITE's key, not on
    `locg_id`. `upsert_comic` keys a comics row on `(title, issue, variant)`;
    `locg_id` is optional metadata that is never identity. So a book carrying
    no `locg_id` still resolves onto — and `upsert_fmv`'s
    `ON CONFLICT(comic_id, grade)` still overwrites — an existing row. The
    guard used to gate its whole lookup behind `bool(book["locg_id"])`, which
    left 11 of the 12 live hand-priced rows (including ASM #50 at $600-680)
    invisible to a guard that was otherwise working: the predicate was correct
    and simply never consulted. The lookup is now keyed on `_write_identity` —
    the same `(title, issue)` the server will store — so the guard sees exactly
    the rows the write can land on. `locg_id`, when present, is still consulted
    FIRST (it survives a title spelling the write itself would not match), but
    it is no longer the gate.

    `grade is None` remains a genuine ineligibility, and is the only one:
    `POST /api/comics` calls `upsert_fmv` only when a grade was supplied, so a
    gradeless book writes no `fmv` row at all and has nothing to overwrite.

    BUI-544 — the provenance check fails CLOSED. The age-unbounded lookup is
    the single chokepoint that decides whether a book is hand-priced, and
    `_db_lookup`'s normal soft-fail posture makes a FAILED lookup look exactly
    like "no row exists" — so a transient comics-server error during that GET
    used to fall through to recompute, and if the server recovered by upsert
    time a default run would overwrite the very hand-priced row the guard
    exists to protect. So a failure of that lookup now means "might be
    hand-priced": the book is skipped outright, never recomputed and never
    overwritten, and reported as its OWN category — a book skipped because the
    server was unreachable is not a book skipped because it was hand-priced,
    and an operator must never mistake an outage for normal protection.

    BUI-775 extends the same posture to AMBIGUITY, the other way this check
    can fail to reach a verdict. A `(title, issue, grade)` lookup can answer
    with SEVERAL rows; when one of them is hand-priced we cannot say which row
    a recompute would land on, so the book is skipped into the same
    not-a-verdict bucket rather than recomputed. "Don't know" is not "not
    hand-priced", whether the not-knowing came from an outage or from an
    under-specified key. (When NO candidate is hand-priced the count is
    irrelevant: whichever row the write hits, it is not one this guard
    protects, so the book recomputes normally.)

    BUI-777 removes the LARGEST source of that ambiguity rather than merely
    handling it. `variant` is the third component of `upsert_comic`'s key, and
    `GET /api/comics` now returns it, so `_db_lookup_by_identity` narrows to
    the rows the write can actually resolve onto and a base cover no longer
    shares a candidate set with its Newsstand sibling. Two consequences worth
    stating, because neither is a loosening:

    - A variant sibling that used to make a hand-priced book UNDECIDABLE now
      resolves — to `skipped_hand` when the hand-priced row is the one the
      write would hit, and to a normal recompute when it is not. The second is
      not a weakening: the write lands on a different `comic_id` entirely, so
      the hand-priced row is untouched either way.
    - It also closes a quieter BUI-139-shaped leak in the opposite direction.
      With exactly one variant-blind candidate, a Newsstand book used to be
      handed the BASE cover's hand-priced band verbatim as its own answer.
      That is a wrong number, not a missing one, and narrowing the key ends it.

    BUI-1569 — `year` narrows the key only where it narrows the WRITE. In
    `upsert_comic`, a write that carries a year lands on the row of that same
    year, on a yearless row, or on a fresh insert. It never lands on a row of
    a different known year. So a candidate whose year is known and differs from
    the book's known year is another volume: `_hand_price_candidates` drops it,
    and its curated price is neither offered for this book nor at risk from it.
    When either year is missing the write CAN reconcile onto the row, so it
    stays a candidate and the rules above apply unchanged. Do not narrow on a
    missing year: that is the BUI-775 failure mode, re-introduced from the
    other end.

    Fail-closed applies under `--force` too. `--force` is licensed to overwrite
    a hand-priced row, but BUI-533's contract is "overwrite AND echo the old
    notes first" — with the lookup dead we cannot echo, so the overwrite would
    destroy provenance unlogged. Nothing is lost by waiting: a server that
    can't serve the GET generally can't take the upsert either, so the skip
    only bites in exactly the dangerous window (GET fails, POST succeeds).

    The FIRST (freshness-gated) lookup deliberately keeps the soft-fail
    posture: when it fails we simply fall through to the age-unbounded lookup,
    which sees a superset of the same rows, so hand-priced protection is still
    decided correctly. The only cost is possibly recomputing a still-fresh
    machine-priced row — wasteful, never unsafe.

    ── A KNOWN, ACCEPTED TOCTOU WINDOW (BUI-777) ───────────────────────────
    This function reads provenance at SPLIT time; the write it authorizes lands
    after the comps fetch, minutes later. A row hand-priced inside that window
    is overwritten by a run that decided correctly when it looked. The window
    is real and is NOT closed here. Recorded rather than fixed, with the
    reasoning, so the next reader inherits the decision instead of the doubt:

    - A client-side re-check just before the upsert NARROWS the window to one
      round trip but cannot close it, doubles the lookup cost, and adds a new
      failure mode with a real price — a re-check that fails must fail closed,
      discarding comps already paid for out of the provider budget (BUI-565/570).
      Bad trade: strictly more machinery, still a TOCTOU.
    - Closing it properly means moving the decision into the same transaction
      as the write, server-side in `upsert_fmv`. BUI-769's `fmv.provenance`
      column makes that cheap, and the shape that does NOT regress anything is
      compare-and-swap, not a blocking rule: the client sends the provenance it
      OBSERVED at split time, and the server refuses the write if the stored
      value has since changed. Purely additive — a request omitting the field
      keeps today's behavior, so an older server ignoring it degrades to today
      rather than 422-ing, exactly the property BUI-769 relied on. A blocking
      rule keyed on "stored is hand, incoming is machine" must NOT be used: it
      would reject `--force`, which is licensed to overwrite and posts
      'machine', and an old `comic-fmv` against a new server would have
      `--force` break outright until both sides deploy.
    - Not done in this ticket because it is a cross-package contract with its
      own rejection path and run-summary category, and it is a strictly
      separable second change on top of the key fix above. The exposure it
      leaves is bounded by an operator hand-pricing a book while a batch run is
      mid-fetch on that same book.

    Note this fix slightly WIDENS that exposure and says so plainly: books that
    used to freeze in the undecidable bucket now proceed to a write. Each one
    was proven not-hand-priced at its exact write key, so the only thing left
    between the verdict and the write is the window above.
    """
    cached: dict[int, dict] = {}
    needs: list[dict] = []
    skipped_hand: dict[int, dict] = {}
    force_overwrite_notes: dict[int, str] = {}
    skipped_lookup_error: dict[int, str] = {}
    for i, book in enumerate(books):
        grade = book.get("grade")
        if grade is None:
            # The ONLY genuine ineligibility (BUI-775): `POST /api/comics`
            # calls `upsert_fmv` only when a grade was supplied, so a gradeless
            # book writes no `fmv` row and can overwrite nothing.
            needs.append({"_idx": i, **book})
            continue
        locg_id = book.get("locg_id")
        # BUI-930: `(comic_id, grade)` stopped being the whole key of an `fmv`
        # row — `(comic_id, grade, certifier, label)` is. Both lookups below
        # therefore have to name the certifier and label, or a cgc 9.6 target
        # would reuse (and a default run would protect, or overwrite) the RAW
        # 9.6 row sitting beside it. Passed only for a CERTIFIED book so every
        # raw call stays byte-for-byte what it was: the server's own contract
        # is that an absent certifier MEANS `none`, so adding the parameter to
        # a raw lookup would change nothing but the request bytes.
        identity = _price_identity_kwargs(book)

        if locg_id and not force:
            row = _db_lookup(server_url, locg_id=locg_id, grade=grade,
                             locg_variant_id=book.get("locg_variant_id"),
                             max_age_days=max_age_days, **identity)
            # BUI-1569: one `locg_id` stamped on two volumes must not hand
            # this book the other volume's curated price.
            if row and not (_years_conflict(book, row)
                            and _row_is_hand_priced(row)):
                cached[i] = row
                continue

        # Either --force (cache reuse always bypassed), or the fresh lookup
        # above missed / never ran. Before sending to compute, check whether an
        # EXISTING row — regardless of age — is hand-priced: the protection
        # must hold even on a stale row (that's precisely the 2026-07-24
        # incident: a batch refresh silently overwrote 10 hand-priced rows),
        # and a --force run still needs the OLD notes to echo even though it
        # proceeds to overwrite.
        try:
            candidates = _hand_price_candidates(server_url, book, grade=grade)
        except _DbLookupFailed as exc:
            # BUI-544: "don't know" is not "not hand-priced" — fail closed.
            skipped_lookup_error[i] = str(exc)
            continue

        hand_rows = [r for r in candidates if _row_is_hand_priced(r)]
        if hand_rows:
            if force:
                # BUI-533's contract is overwrite-AND-echo. With several
                # candidates we echo every hand-priced one — a superset of
                # what the recompute can overwrite is honest; a silent
                # overwrite is not.
                force_overwrite_notes[i] = " | ".join(
                    str(r.get("fmv_notes")) for r in hand_rows)
            elif len(candidates) == 1:
                skipped_hand[i] = candidates[0]
                continue
            else:
                # BUI-775: hand-priced, but we cannot say WHICH row a write
                # would land on. Skip without reusing an arbitrary candidate's
                # price — a guess here is a wrong number, not a missing one.
                # BUI-777 narrowed the key by `variant`, so reaching this now
                # means a missing year (BUI-1569: known, differing years are
                # already narrowed out), or a server too old to report
                # `variant` at all.
                skipped_lookup_error[i] = (
                    f"{len(candidates)} stored rows share this book's full "
                    f"write identity (title, issue, variant) and "
                    f"{len(hand_rows)} of them is hand-priced, so which row a "
                    "recompute would overwrite is undecidable"
                )
                continue

        needs.append({"_idx": i, **book})
    return (cached, needs, skipped_hand, force_overwrite_notes,
            skipped_lookup_error)


def _years_conflict(book: dict, row: dict) -> bool:
    """True when both years are known and differ, so `row` is another volume
    that a write for `book` cannot land on (BUI-1569)."""
    ours, theirs = _coerce_year(book.get("year")), _coerce_year(row.get("year"))
    return ours is not None and theirs is not None and ours != theirs


def _hand_price_candidates(server_url: str, book: dict, *,
                           grade: float) -> list[dict]:
    """Every stored FMV row a write for `book` at `grade` could land on, for
    the hand-priced provenance check in `_split_by_db_cache`.

    Raises `_DbLookupFailed` when the question cannot be answered — either a
    lookup FAILED (BUI-544) or the book carries no write identity to look up
    (BUI-775). Both are "don't know", and the caller fails closed on both.

    `locg_id` first, when the book has one: it is the pre-BUI-775 key, it costs
    one already-warm round trip, and it can find a row whose stored title the
    write's own key would not match. But it is only a SHORTCUT — a hit ends the
    search only when the row it found is hand-priced (nothing further can
    change the verdict). Anything else falls through to the write's real key,
    because a clean `locg_id` row is no evidence at all about the row
    `(title, issue, variant)` actually resolves onto.
    """
    price_identity = _price_identity_kwargs(book)
    if book.get("locg_id"):
        row = _db_lookup(server_url, locg_id=book["locg_id"], grade=grade,
                         locg_variant_id=book.get("locg_variant_id"),
                         max_age_days=None, strict=True, **price_identity)
        if (row is not None and _row_is_hand_priced(row)
                and not _years_conflict(book, row)):
            return [row]

    identity = _write_identity(book)
    if identity is None:
        raise _DbLookupFailed(
            "cannot derive the (title, issue, variant) this book would be "
            f"written under, so its hand-priced provenance is unverifiable: "
            f"title={book.get('title')!r} issue={book.get('issue')!r}"
        )
    title, issue, variant = identity
    # BUI-930: `certifier`/`label` are the last two components of the write's
    # key. Without them a hand-priced RAW 9.6 would make a cgc 9.6 target skip
    # (a missing price where one was computable) and — the expensive
    # direction — a hand-priced cgc row would not protect itself from a raw
    # recompute, because the two are now genuinely different rows.
    rows = _db_lookup_by_identity(server_url, title=title, issue=issue,
                                  grade=grade, variant=variant,
                                  **price_identity)
    return [r for r in rows if not _years_conflict(book, r)]


def _ceiling_cap_enabled() -> bool:
    """BUI-1028: is the ceiling-cap rule on? On by default (BUI-1567), so
    every run caps the same books. `FMV_CEILING_CAP=0` (also false/no/off) is
    the kill switch; unset, empty, or any other value means ON. Read on EVERY
    call, never cached, so flipping the env var takes effect on the next run
    with no deploy. OFF is byte-identical to the pre-BUI-1028 output."""
    return os.environ.get("FMV_CEILING_CAP", "").strip().lower() not in (
        "0", "false", "no", "off")


def _announce_ceiling_cap(*, quiet: bool) -> None:
    """BUI-1567: say on stderr whether this run caps refused books. Stderr
    because stdout is JSON-Lines under --brief. Under `quiet`, only the OFF
    state is worth a line."""
    if not _ceiling_cap_enabled():
        click.echo("ceiling cap: OFF (FMV_CEILING_CAP="
                   f"{os.environ.get('FMV_CEILING_CAP', '')!r})", err=True)
    elif not quiet:
        click.echo(f"ceiling cap: on (factor "
                   f"{fmv_math.CEILING_BID_FACTOR:.2f})", err=True)


def _demote_empty_pool_flag_on_priced_row(server_url: str, inp: dict,
                                          fmv: dict) -> None:
    """BUI-1029: undo `compute_fmv`'s empty-pool `too_sparse` flag when the
    write could land on a row that already holds a price.

    `upsert_fmv` clears a stored price whenever the incoming row is flagged,
    while a flag-less n=0 stub preserves it (BUI-599). An empty re-fetch of a
    book that priced before (comps aged out of the window, a thin provider
    response) must not wipe that price and its bid cap, so this restores the
    stub behavior there. Only a never-priced row gets the flag. Fails closed:
    a failed or undecidable lookup also keeps the stub, since "don't know"
    must not be read as "never priced". Mutates `fmv` in place.
    """
    if fmv.get("n") != 0 or fmv.get("flag_reason") != "too_sparse":
        return
    grade = inp.get("grade")
    priced = True
    if grade is not None:
        try:
            rows = _hand_price_candidates(server_url, inp, grade=grade)
            priced = any(r.get("fmv_low") is not None for r in rows)
        except _DbLookupFailed:
            priced = True
    if priced or grade is None:
        fmv["flag_reason"] = None


def _ceiling_applicable(result: dict) -> bool:
    """BUI-1028: may this FINAL fresh result take its ceiling cap? Only a raw
    row that is still a `one_sided`/`too_wide` refusal with no price after the
    rescue and cross-check tiers ran, carrying a usable positive cap."""
    if result.get("source") != "fresh":
        return False
    fmv = result.get("fmv") or {}
    c = fmv.get("ceiling") or {}
    cap = c.get("cap")
    return (c.get("reason") == "capped"
            and isinstance(cap, int) and not isinstance(cap, bool) and cap > 0
            and fmv.get("flag_reason") in ("one_sided", "too_wide")
            and fmv.get("fmv_high") is None and fmv.get("max_bid") is None
            and not fmv.get("graded") and not fmv.get("interpolated")
            and not fmv.get("cgc_proxy")
            and isinstance((result.get("input") or {}).get("grade"),
                           (int, float)))


def _apply_ceiling_cap(fresh_fmvs: dict[int, dict], *, server_url: str) -> None:
    """BUI-1028: give each still-refused raw one_sided/too_wide row its ceiling
    cap (`fmv_math.ceiling_cap`, recorded on `fmv["ceiling"]` by
    `_compute_and_upsert_one` when FMV_CEILING_CAP is on).

    Mutates ``fresh_fmvs`` in place. The row STAYS refused (`flag_reason` set,
    `fmv_low`/`fmv_high` null): the cap is stored in its own column with
    `pricing_basis='ceiling'`, and `max_bid` becomes the cap. Keeping low/high
    null is the point — every reader that treats them as a fair value
    (calibration, accuracy, unrealized gain, slab watch, the dashboard)
    ignores the row by construction. Soft: a failed write (a server that
    predates the `ceiling` basis 422s it) leaves the row refused exactly as it
    was, and says so.
    """
    for idx, result in fresh_fmvs.items():
        if not _ceiling_applicable(result):
            continue
        fmv = result["fmv"]
        c = fmv["ceiling"]
        cap = int(c["cap"])
        capped = {**fmv, "max_bid": cap, "ceiling_cap": cap,
                  "pricing_basis": _CEILING_BASIS}
        inp = result.get("input") or {}
        upserted = _upsert_fmv(server_url, inp, capped, hard_fail=False)
        if upserted is None:
            click.echo(
                f"Note: ceiling-cap upsert failed for {inp.get('title')} "
                f"#{inp.get('issue')}; left refused ({fmv['flag_reason']}).",
                err=True,
            )
            continue
        comic_id, fmv_id = _extract_ids(upserted)
        result["fmv"] = capped
        result["db_row"] = upserted
        result["comic_id"] = comic_id
        result["fmv_id"] = fmv_id


def _variant_key(value: object) -> str | None:
    """Normalize a `variant` the way `upsert_comic` does before it becomes row
    identity: `(variant or "").strip() or None`.

    BUI-777. Applied to BOTH sides of the comparison — the book we are about to
    write and the row the server returned — so the guard compares variants the
    way the write's own index will.

    Case is deliberately NOT folded, and that is the safe direction rather than
    an oversight: `comics.variant` has no `COLLATE NOCASE` and the identity
    indexes key on `COALESCE(variant,'')` with no `LOWER`, so `"Newsstand"` and
    `"newsstand"` are two different rows to the write. Folding case here would
    make the guard claim a row the write cannot land on — and, worse, could
    protect the wrong one of a pair.

    The FALSY check is `not value`, not `value is None`, because the server's
    `or ""` is falsiness-based: a batch file carrying `variant: 0` or
    `variant: false` stores NULL (the base edition), and `_upsert_fmv`'s own
    `if inp.get("variant")` does not even post it. Stringifying those to `"0"`
    would make the guard ask about a variant the write never stores, match
    nothing, and recompute — silently overwriting the base row it was supposed
    to check. Fails in the expensive direction, so it is mirrored exactly.
    """
    if not value:
        return None
    text = value if isinstance(value, str) else str(value)
    return text.strip() or None


def _write_identity(book: dict) -> tuple[str, str, str | None] | None:
    r"""The `(title, issue, variant)` the comics server will STORE for *book* —
    i.e. the identity `upsert_comic` keys the write on — or None when that
    cannot be derived, which the caller must treat as fail-closed.

    BUI-775's whole point is that the guard's key must be the SAME key the
    write uses, so this mirrors the server's `_normalize_comic_title` rather
    than trusting the raw input. Three rules run there, and only ONE of them
    is reachable for a book `comic-fmv` posts:

    - `_strip_listing_tail` (BUI-599) and `_extract_edition_designation`
      (BUI-625) both require the title to still contain its own `#<issue>`
      token. `run()` applies `_normalize_book_title` to every book BEFORE this
      module does anything else, and that strips every such token — so neither
      rule can fire on a title we post. Rather than argue that from call order,
      it is ASSERTED: a title that still carries its `#<issue>` token returns
      None (fail closed) instead of a guess, because predicting the stored
      identity would then mean re-implementing two server-side rules here.
    - `_strip_embedded_issue` is what remains, and `apps/fmv` already carries a
      verbatim twin of it (the duplication is deliberate and documented on both
      copies — apps/fmv is not a workspace member). Applying it here reproduces
      the server's transform exactly, including the `or title` fail-open a
      title that is nothing but its own issue token relies on.

    BUI-777 completes the key with `variant`, which BUI-775 had to leave out
    because `GET /api/comics` neither filtered on it nor returned it. It now
    returns it, so the guard's key can be the write's key exactly instead of a
    prefix of it, and the "several candidates, one of them hand-priced,
    undecidable" bucket stops being reachable for a genuine variant sibling.

    The variant the server stores is `(variant or "").strip() or None` — EXCEPT
    that when the caller supplies none, BUI-625's `_extract_edition_designation`
    may recover one out of the title. That rule cannot fire on a book this
    function answers for, and the reason is the `#<issue>` guard immediately
    below rather than an argument about call order: `_extract_edition_designation`
    runs only when the server's `_find_issue_token` matches, and that helper is
    the SAME regex — `rf'#\s*{re.escape(issue)}\b'`, IGNORECASE — this function
    already declines on. So every book that gets an identity here is one whose
    stored variant is exactly `_variant_key(book["variant"])`. (Asserted, not
    argued: see `test_the_issue_token_regex_matches_the_servers`.)

    `_upsert_fmv` only puts `variant` in the POST body when it is truthy, so a
    whitespace-only value is posted and then stripped to NULL server-side —
    `_variant_key` reproduces both steps, and a missing/empty variant maps to
    None, the base edition.
    """
    title = book.get("title")
    issue = book.get("issue")
    if not title or issue is None:
        return None
    issue_str = str(issue).strip()
    if not issue_str:
        return None
    if re.search(rf'#\s*{re.escape(issue_str)}\b', title, flags=re.IGNORECASE):
        return None
    return (_strip_embedded_issue(title, issue_str) or title, issue_str,
            _variant_key(book.get("variant")))


def _grade_key(value: object) -> object:
    """Compare grades by NUMBER when both sides are numeric, by value
    otherwise.

    `9.0` (what the server serves) and `"9.0"` (what a hand-written batch file
    can carry — `/comic:identify` emits year as a string too, which is what
    BUI-565 had to coerce) are the same grade, but `==` says they are not. A
    guard whose row-verification silently matches nothing is a guard that does
    not run, which is the whole BUI-775 failure class; erring toward "these
    are the same row" is the safe direction here, since the consequence is a
    skip, never a write.
    """
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return value


def _db_lookup_by_identity(server_url: str, *, title: str, issue: str,
                           grade: float, variant: str | None,
                           certifier: str = _RAW_CERTIFIER,
                           label: str = _RAW_LABEL) -> list[dict]:
    """Every stored FMV row a write at `(title, issue, variant)` + `grade`
    could land on — ALL of them, not the freshest one. Raises `_DbLookupFailed`
    if the GET fails.

    BUI-777 — `variant` narrows the result to the rows the write can ACTUALLY
    resolve onto. It is REQUIRED, with no default, on purpose: `None` here is a
    real value (the base edition), not "no filter", so a caller that forgot it
    would silently ask a narrower question than the write asks and could miss
    the hand-priced row it is meant to find. Making it explicit at every call
    site is the difference between a key that matches the write and one that
    merely resembles it. It is applied client-side, not as a query param, because an
    absent param cannot express "the base edition" (variant IS NULL) to the
    server, only "no filter" — the same reason BUI-139 does base/variant
    disambiguation caller-side for `locg_variant_id`. One code path then covers
    base covers and named variants alike.

    The narrowing is gated on the server ACTUALLY SERVING the column, and that
    gate is the whole deploy-skew safety property. A pre-BUI-777 comics server
    omits `variant` from its SELECT, so every row it returns lacks the key —
    indistinguishable, on a `.get()`, from a base-edition row whose variant is
    genuinely NULL. Reading the older server's silence as "every row is the
    base edition" would make a named-variant book match NOTHING, and a book
    whose candidate set is empty RECOMPUTES: a hand-priced Newsstand row would
    go from protected to overwritten by a version skew alone. So absence of the
    key means "this server cannot answer about variants" and the lookup stays
    variant-blind, i.e. exactly BUI-775's behavior, ambiguity and all. Adding
    the column can only narrow a candidate set the server itself described;
    it can never widen protection's blind spot.

    Always strict, and never age-filtered: the only caller is the hand-priced
    provenance check, for which a soft-failed lookup is the BUI-544 trap and a
    stale row is the BUI-533 one.

    Deliberately does NOT reuse `_db_lookup`'s `fmv_low is not None` filter.
    That filter exists to stop a BUI-44 stub row being REUSED as a price; here
    a row is being examined for provenance, and a hand-priced row must be
    protected whether or not it currently carries a number.

    Re-verifies title/issue/grade client-side for the same reason `_db_lookup`
    does: FastAPI silently ignores query params an older server build doesn't
    know, and a lookup that silently widened to "every comic at this grade"
    would answer with other books' rows. Note which way that filter can only
    err: it can DROP a row the server returned, never invent one — and since
    the server matched `title` with SQL `LOWER()`, any row it returned is
    already ASCII-case-equal here.
    """
    params: dict = {"title": title, "issue": issue, "grade": grade}
    # BUI-930: unlike `variant`, this one IS a query parameter, and it has to
    # be — the server reads an ABSENT certifier as `'none'`, so without it a
    # certified book's provenance question would be answered with the raw
    # row's provenance. `label` has no parameter and is filtered client-side
    # below, like `variant`.
    if certifier != _RAW_CERTIFIER:
        params["certifier"] = certifier
    rows = _get_json_or_warn(
        f"{server_url}/api/comics",
        params=params,
        warn=(f"hand-priced provenance lookup failed "
              f"(title={title!r} issue={issue!r})"),
        default=_LOOKUP_FAILED,
    )
    if rows is _LOOKUP_FAILED:
        raise _DbLookupFailed(
            f"comics-server FMV lookup failed for title={title!r} "
            f"issue={issue!r} grade={grade}"
        )
    if rows is None or rows == []:
        return []
    if not isinstance(rows, list):
        # A well-formed JSON body of the wrong SHAPE (an error envelope, say)
        # parses fine, so `_get_json_or_warn` hands it straight back. Reading
        # that as "no rows" is the BUI-544 collapse wearing a different hat —
        # it is another way of not knowing, so it fails closed too.
        raise _DbLookupFailed(
            f"comics-server returned a non-list body for title={title!r} "
            f"issue={issue!r} grade={grade}"
        )
    matched = [r for r in rows
               if isinstance(r, dict)
               and str(r.get("title") or "").lower() == title.lower()
               and str(r.get("issue")) == issue
               and _grade_key(r.get("grade")) == _grade_key(grade)
               and _row_price_identity_matches(r, certifier, label)]
    # BUI-777: narrow to the write's own variant, but ONLY over rows that
    # actually carry the field. `"variant" in r` — never `r.get("variant")` —
    # is the discriminator; see the docstring for why conflating "absent" with
    # "NULL" would un-protect a hand-priced variant row under deploy skew.
    if all("variant" in r for r in matched):
        return [r for r in matched
                if _variant_key(r.get("variant")) == _variant_key(variant)]
    return matched


def _echo_hand_override_notes(force_overwrite_notes: dict[int, str],
                              books: list[dict]) -> None:
    """BUI-533: `--force` is allowed to overwrite a hand-priced row, but the
    old hand notes must not be silently lost — echo them into the run log
    (stderr, like the other loud BUI-143/529 signals) before the recompute
    that follows replaces them.

    Worded "about to overwrite", not "overwriting": this fires BEFORE the
    fetch+compute step runs, so it's a statement of intent, not of fact. A
    fetch-err on this same book (BUI-536) still leaves the row untouched
    despite this message — the fetch-err guard in `_compute_and_upsert_one`
    always wins, --force notwithstanding.
    """
    for i, old_notes in force_overwrite_notes.items():
        book = books[i]
        label = f"{book.get('title', '?')} #{book.get('issue', '?')}"
        click.echo(
            f"--force: about to overwrite hand-priced row for {label} "
            f"(previous notes: {old_notes!r})",
            err=True,
        )


# BUI-544: `_get_json_or_warn` collapses "the GET failed" into its `default`,
# which for `_db_lookup` is the same None a genuine cache MISS returns. This
# private sentinel keeps the two apart inside `_db_lookup` long enough to raise
# on the failure case — it never escapes the function.
_LOOKUP_FAILED = object()


class _DbLookupFailed(Exception):
    """BUI-544: the comics-server FMV GET itself FAILED (transport error, HTTP
    error, or a non-JSON body) — as opposed to succeeding and finding no row.

    Raised only by `_db_lookup(..., strict=True)`. The default (soft-fail) path
    still collapses both outcomes into None, per the convention documented on
    `_get_json_or_warn`. A caller that must fail CLOSED — i.e. one for which
    "I don't know" is NOT safely equivalent to "there's nothing there" — opts
    in with `strict=True` and handles this exception.
    """


def _price_identity_kwargs(book: dict) -> dict:
    """`{"certifier": ..., "label": ...}` for a certified book, `{}` for a raw
    one (BUI-930).

    An empty dict, not the explicit raw sentinels, so every lookup a raw batch
    makes is byte-for-byte the pre-BUI-930 request. That is not cosmetic: the
    raw path is the one this change must not be able to move, and a call that
    sends no new bytes cannot move it.
    """
    if not _is_certified(book):
        return {}
    return {"certifier": _book_certifier(book), "label": _book_label(book)}


def _row_price_identity_matches(row: dict, certifier: str, label: str) -> bool:
    """True when a returned `/api/comics` row describes the SAME price market
    as `(certifier, label)` (BUI-930).

    Deploy-skew rule, copied deliberately from BUI-777's `variant` handling: a
    row that does not CARRY the key came from a server that cannot answer the
    question, and is matched rather than dropped. Reading an old server's
    silence as `'none'` would make a certified book match nothing — and a book
    whose candidate set is empty RECOMPUTES, i.e. a hand-priced row would go
    from protected to overwritten by a version skew alone. The certified path
    never actually relies on this (the run-level probe refuses every certified
    row on such a server before this code is reached); it exists so the RAW
    path's behaviour against an old server is provably unchanged.
    """
    if "certifier" in row and _identity_token(row.get("certifier"),
                                              _RAW_CERTIFIER) != certifier:
        return False
    if "label" in row and _identity_token(row.get("label"),
                                          _RAW_LABEL) != label:
        return False
    return True


def _db_lookup(server_url: str, *, locg_id: int, grade: float,
               locg_variant_id: int | None = None,
               max_age_days: float | None,
               certifier: str = _RAW_CERTIFIER,
               label: str = _RAW_LABEL,
               strict: bool = False) -> dict | None:
    """Return the freshest matching FMV row, or None if not cached/stale.

    Defensive verification: even if the server returns rows, re-check
    locg_id, grade, AND locg_variant_id match what we asked for. Older server
    versions silently ignore unknown query params (FastAPI behavior), so
    without this check a stale server would happily return ANY row at the
    matching grade and we'd write the wrong comic's FMV onto the input book.

    BUI-139: two variant rows of one issue share the same issue-level locg_id
    (only locg_variant_id differs), so a locg_id+grade match is variant-blind.
    A base cover (locg_variant_id=None) must reuse only a NULL-variant row, and
    a specific variant only its own — re-check it here because an absent query
    param can't express "NULL variant" to the server, only "no filter".

    BUI-533: `max_age_days=None` disables the freshness filter entirely (the
    `requests` library drops a None-valued param, so the server sees no
    `max_age_days` at all and returns the row regardless of age) — used to
    check an existing row's hand-priced marker even when it's too stale for
    the normal cache-reuse path to consider.

    BUI-544: `strict=True` raises `_DbLookupFailed` when the GET itself fails,
    instead of returning the None a genuine miss also returns. Only the
    hand-priced provenance check uses it — see `_split_by_db_cache`.

    BUI-930: `certifier`/`label` complete the `fmv` row's identity. They
    default to the RAW sentinels because that is exactly what the server
    itself does with an absent `certifier` parameter (plan KTD "Raw is an
    explicit sentinel"), so a caller that omits them asks the raw question and
    gets the raw answer — unlike `variant` in `_db_lookup_by_identity`, where
    an absent parameter means "no filter" and a default would silently widen
    the key. The parameter is sent only when non-raw so a raw lookup's request
    bytes are unchanged; the returned row is re-verified either way, by the
    same defensive reasoning as `locg_id`/`grade` above (FastAPI silently
    ignores query params an older build doesn't know).
    """
    params: dict = {"locg_id": locg_id, "grade": grade,
                    "max_age_days": max_age_days}
    if locg_variant_id is not None:
        params["locg_variant_id"] = locg_variant_id
    if certifier != _RAW_CERTIFIER:
        params["certifier"] = certifier
    rows = _get_json_or_warn(
        f"{server_url}/api/comics", params=params,
        warn=f"DB cache lookup failed (locg_id={locg_id})",
        default=_LOOKUP_FAILED,
    )
    if rows is _LOOKUP_FAILED:
        if strict:
            raise _DbLookupFailed(
                f"comics-server FMV lookup failed for locg_id={locg_id} "
                f"grade={grade}"
            )
        return None
    # A literal JSON `null` body is a successful (if odd) response, not a
    # transport failure — keep treating it as "no row" on both paths.
    if rows is None:
        return None
    # A stub fmv row (null fmv_low, written by BUI-44 when n=0 comps) links the
    # comic but has no pricing to reuse — don't count it as a cache hit, so the
    # book falls through to a fresh fetch+compute instead of reusing the stub.
    rows = [r for r in rows
            if r.get("locg_id") == locg_id and r.get("grade") == grade
            and r.get("locg_variant_id") == locg_variant_id
            and r.get("fmv_low") is not None
            and _row_price_identity_matches(r, certifier, label)]
    if not rows:
        return None
    rows.sort(key=lambda r: r.get("fmv_updated_at") or "", reverse=True)
    return rows[0]


# ─── Step 2 — Fetch comps via ebay-sold-comps ─────────────────────────────────

def _fetch_abort(hard_fail: bool) -> None:
    """Abort a ``_fetch_comps`` call after its error was already echoed.

    Hard path (``hard_fail=True``): ``sys.exit(1)`` as before. Soft path
    (the BUI-348 proxy rescue): return None so the caller degrades instead of
    killing an otherwise-complete run.
    """
    if hard_fail:
        sys.exit(1)
    return None


def _fetch_comps(books: list[dict], *, force: bool,
                 hard_fail: bool = True) -> list[dict] | None:
    """Subprocess to ebay-sold-comps. Returns the parsed result list,
    in the same order as `books`.

    ``hard_fail`` (default True) preserves the original behavior: any failure
    (binary missing, timeout, non-zero exit, unreadable/empty/unparseable
    output) aborts the run via ``sys.exit``. The BUI-348 proxy rescue passes
    ``hard_fail=False`` so a failure on that best-effort second pass returns
    None instead — the caller then leaves the candidate books as needs_manual
    rather than nuking a run whose primary (raw) results already succeeded.
    """
    if shutil.which(EBAY_SOLD_COMPS_BIN) is None:
        click.echo(
            f"Error: '{EBAY_SOLD_COMPS_BIN}' not found on PATH.\n"
            f"Install apps/ebay (e.g. `pip install -e apps/ebay`) so the "
            f"{EBAY_SOLD_COMPS_BIN} entry point is available.",
            err=True,
        )
        _fetch_abort(hard_fail)
        return None

    # Strip the orchestrator's _idx but thread a stable correlation id (_req_id,
    # = the original input index) the subprocess echoes back, so run() can map
    # results to inputs by identity instead of fragile list position (BUI-174/187).
    #
    # BUI-315: the passthrough forwards every book field except _idx — crucially
    # `publisher` — so ebay-sold-comps' build_query can activate the Marvel
    # "marvel" qualifier (BUI-1004; DC/indie handled by _publisher_qualifier). Keep
    # publisher in the payload; dropping it silently disables the qualifier.
    payload = [
        {**{k: v for k, v in b.items() if k != "_idx"}, "_req_id": b["_idx"]}
        for b in books
    ]

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as ftmp:
        json.dump(payload, ftmp)
        in_path = ftmp.name
    out_path = in_path + ".out.json"

    try:
        cmd = [EBAY_SOLD_COMPS_BIN, "--batch", in_path, "--out", out_path, "--quiet"]
        if force:
            cmd.append("--force")
        # BUI-184: bound the child so a hung ebay-sold-comps can't hang comic-fmv
        # forever. Scale with batch size (each book may run up to 3 provider
        # queries at a 15s HTTP timeout, fanned out across a thread pool).
        timeout = _SUBPROCESS_TIMEOUT_BASE + _SUBPROCESS_TIMEOUT_PER_BOOK * len(books)
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=timeout)
        except subprocess.TimeoutExpired:
            click.echo(
                f"Error: {EBAY_SOLD_COMPS_BIN} timed out after {timeout}s on "
                f"{len(books)} book(s).",
                err=True,
            )
            _fetch_abort(hard_fail)
            return None
        if result.returncode != 0:
            click.echo(
                f"Error: {EBAY_SOLD_COMPS_BIN} failed (exit {result.returncode}):\n"
                f"{result.stderr}",
                err=True,
            )
            _fetch_abort(hard_fail)
            return None
        # BUI-184: a returncode-0 child can still leave an empty/partial out file
        # (killed between create and write, disk-full). Guard the read+parse and
        # fail loud rather than crash with an opaque JSONDecodeError mid-batch.
        try:
            raw = Path(out_path).read_text()
        except OSError as e:
            click.echo(f"Error: could not read {EBAY_SOLD_COMPS_BIN} output: {e}",
                       err=True)
            _fetch_abort(hard_fail)
            return None
        if not raw.strip():
            click.echo(
                f"Error: {EBAY_SOLD_COMPS_BIN} exited 0 but wrote no output "
                "(empty results file).",
                err=True,
            )
            _fetch_abort(hard_fail)
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            click.echo(
                f"Error: {EBAY_SOLD_COMPS_BIN} produced unparseable output: {e}",
                err=True,
            )
            _fetch_abort(hard_fail)
            return None
    finally:
        for p in (in_path, out_path):
            try:
                os.unlink(p)
            except OSError:
                pass


# ─── Active-ask ceiling (BUI-954) ──────────────────────────────────────────

def _fetch_active_asks(title: str, issue: str, grade: float, *,
                       certifier: str | None,
                       label: str | None) -> dict | None:
    """Shell out to `ebay-fetch --active-asks` for the lowest active Buy-It-
    Now ask matching a refused row's identity, or None on ANY failure.

    Fails SOFT and LOUD-ONCE: a missing binary, a timeout, a non-zero exit,
    unparseable output, or an `error` key in the JSON each print one stderr
    warning and return None — never raise, never sys.exit. This is a
    display-only extra on a row that is already fully decided (see
    `_maybe_attach_active_ask_ceiling`), so a failure here must never touch
    the price or block the run, unlike `_fetch_comps`'s hard-fail-by-default
    posture on the primary pricing fetch.

    The `error` key (BUI-971) is the one failure that is NOT visible in the
    exit code: `ebay-fetch --active-asks` exits 0 when the Browse search
    itself fails, because the JSON carries the diagnosis. Before that key
    existed the subprocess reported `n: 0` on an outage — identical to a book
    with genuinely no live asks — so the refused row showed no ceiling and
    printed no warning either way. A genuine `n: 0` still returns None
    SILENTLY (nothing to show is not a failure); only the `error` key warns.

    ``certifier``/``label`` are passed only for a CERTIFIED row — `None` for
    a raw one, which tells `ebay-fetch` to exclude any slab ask (see
    `ebay_fetch._title_matches_ask_identity`).
    """
    if shutil.which(EBAY_FETCH_BIN) is None:
        click.echo(
            f"Warning: '{EBAY_FETCH_BIN}' not found on PATH; skipping the "
            f"active-ask ceiling for {title} #{issue}.",
            err=True,
        )
        return None
    keyword = f"{title} #{issue}"
    cmd = [EBAY_FETCH_BIN, "--active-asks", keyword, "--grade", str(grade)]
    if certifier:
        cmd += ["--certifier", certifier]
    if label:
        cmd += ["--label", label]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=_ACTIVE_ASK_SUBPROCESS_TIMEOUT)
    except subprocess.TimeoutExpired:
        click.echo(
            f"Warning: {EBAY_FETCH_BIN} --active-asks timed out for "
            f"{title} #{issue}; skipping the active-ask ceiling.",
            err=True,
        )
        return None
    if result.returncode != 0:
        click.echo(
            f"Warning: {EBAY_FETCH_BIN} --active-asks failed for {title} "
            f"#{issue} (exit {result.returncode}): "
            f"{(result.stderr or '').strip()}; skipping the active-ask "
            "ceiling.",
            err=True,
        )
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        data = None
    # A non-dict payload (a bare list/string/number) is as unusable as
    # unparseable text, and reaching `.get` on one would raise out of a
    # helper whose whole contract is to fail soft.
    if not isinstance(data, dict):
        click.echo(
            f"Warning: {EBAY_FETCH_BIN} --active-asks produced unparseable "
            f"output for {title} #{issue}; skipping the active-ask "
            "ceiling.",
            err=True,
        )
        return None
    search_error = data.get("error")
    if search_error:
        # eBay's error bodies are pretty-printed JSON, so the message the
        # subprocess hands back spans several lines. Collapse it: this is
        # ONE warning line per refused row, and a run with several of them
        # has to stay scannable.
        detail = " ".join(str(search_error).split())
        if len(detail) > 160:
            detail = detail[:157] + "..."
        click.echo(
            f"Warning: {EBAY_FETCH_BIN} --active-asks search failed for "
            f"{title} #{issue}: {detail}; skipping the active-ask ceiling.",
            err=True,
        )
        return None
    low, n = data.get("low"), data.get("n")
    if not isinstance(n, int) or n <= 0 or not isinstance(low, (int, float)):
        return None
    return {"low": float(low), "n": n}


def _maybe_attach_active_ask_ceiling(row: dict) -> None:
    """BUI-954: on a row that is FINAL and refused (flag_reason set, no
    band), fetch the lowest active Buy-It-Now ask for the same title/issue/
    grade[/certifier/label] identity and stash it on the row's `fmv` dict as
    `active_ask_low`/`active_ask_n`.

    Display only, exactly like the BUI-712 ungraded anchor: `_build_notes`,
    `_provenance`, and `_brief_row` are the only readers — nothing here (or
    downstream of it) enters a pool, moves a guard, or sets `fmv_low`/
    `fmv_high`/`max_bid`. The early return below on ``fmv_high is not None``
    is what keeps that true structurally rather than by convention: a row
    the CGC-proxy rescue or cross-check goes on to PRICE already carries a
    band by the time this runs (see the call site in `run()`, placed AFTER
    both), so it is never fetched for — one search per refused row, never
    one for a priced row.

    Never mutates a cached/skipped row (those never reach `fresh_fmvs`, the
    only dict this is ever called over) — a reused row's persisted
    `fmv_notes` is not rewritten by this (client-side only: no re-upsert
    follows), so it simply carries none, the same lossy-on-cache-hit
    trade-off BUI-712's own anchor already makes.
    """
    fmv = row.get("fmv")
    if not fmv or not fmv.get("flag_reason") or fmv.get("fmv_high") is not None:
        return
    inp = row.get("input") or {}
    title = inp.get("title")
    issue = inp.get("issue")
    # Batch input carries `grade` as a STRING ("5.5", "VG 4.0") on every
    # /comic:buy row; an isinstance(int|float) gate here silently skipped
    # every raw refused row in the first live probe (2026-09-22). Coerce
    # the same way the pricing path does.
    grade = _coerce_grade(inp.get("grade"))
    if not title or not issue or grade is None:
        return
    graded = bool(fmv.get("graded"))
    certifier = fmv.get("certifier") if graded else None
    label = fmv.get("label") if graded else None
    ask = _fetch_active_asks(str(title), str(issue), float(grade),
                             certifier=certifier, label=label)
    if ask is None:
        return
    fmv["active_ask_low"] = ask["low"]
    fmv["active_ask_n"] = ask["n"]


def _get_json_or_warn(url: str, *, params: dict, warn: str, default,
                      timeout: int = 15,
                      quiet_statuses: frozenset[int] = frozenset()):
    """GET `url` and return parsed JSON, or `default` on any failure.

    The shared soft-fail HTTP shape for the comics-server read helpers
    (`_db_lookup`, `_fetch_first_party_outcomes`): a transport/HTTP error or a
    non-JSON body warns to stderr (`Warning: {warn}: {err}`) and returns
    `default`, so the caller degrades gracefully (prices as if the lookup found
    nothing) rather than raising.

    `quiet_statuses` (BUI-698): HTTP status codes that still return `default`
    but WITHOUT the `Warning:` line. For most callers every HTTP error is
    equally surprising and should warn. `_fetch_ledger_comps` is the
    exception: its endpoint 400s BY DESIGN for a book the ledger has never
    seen yet (see `_resolve_comic_id`'s None-vs-[] contract), which is the
    ROUTINE case for that caller — it only runs after a live fetch has
    already failed, i.e. exactly when a book is least likely to be archived
    yet. A run with dozens of such books printed dozens of "Warning: ...
    failed: 400 Client Error" lines that read as broken infrastructure when
    the outage was actually elsewhere (BUI-698's postmortem). Every OTHER
    failure — timeout, connection error, a non-quiet HTTP status, malformed
    JSON — still warns exactly as before; this mutes only a status a caller
    has explicitly named as unsurprising.
    """
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except (ValueError, requests.exceptions.JSONDecodeError):
        # A malformed (non-JSON) body must not degrade silently into an
        # indistinguishable cache-miss / no-outcomes result. `resp.json()`
        # raises requests.exceptions.JSONDecodeError, which subclasses BOTH
        # ValueError AND requests.RequestException — so this branch must come
        # FIRST, before the generic RequestException handler below, or the
        # decode case would be swallowed there with a less specific message.
        click.echo(f"Warning: {warn}: invalid JSON response", err=True)
        return default
    except requests.exceptions.HTTPError as e:
        # More specific than the generic RequestException handler below, so
        # it must come first (HTTPError subclasses RequestException) — the
        # only way to inspect the status code and decide whether this
        # particular failure is one the caller pre-declared as quiet.
        status = e.response.status_code if e.response is not None else None
        if status in quiet_statuses:
            return default
        click.echo(f"Warning: {warn}: {e}", err=True)
        return default
    except requests.RequestException as e:
        click.echo(f"Warning: {warn}: {e}", err=True)
        return default


# ─── Step 2b — First-party outcomes (BUI-286) ─────────────────────────────────

# Recency window for pulling the user's own resolved auctions back in as
# first-party comps. 365 days (BUI-526, up from the BUI-286 starting default
# of 180): our own resolved clears are the highest-quality comps we have, and
# the BUI-287 recency weighting (75-day half-life) already discounts the older
# tail, so the wider window adds supply without letting stale prices dominate.
FIRST_PARTY_RECENCY_DAYS = 365


def _fetch_first_party_outcomes(server_url: str, *, target_grade: float,
                                locg_id: int | None = None,
                                locg_variant_id: int | None = None,
                                title: str | None = None,
                                issue: str | None = None,
                                year: int | None = None) -> list[dict]:
    """Pull the user's own resolved auctions for this (comic, grade) window.

    BUI-286 (Issue A) / KTD-1: this is the ONLY call site that reads
    bids→bid_fmvs→fmv→comics for pricing purposes. It always asks the server
    for WON-and-LOST rows together in one request (R2/KTD-3) — the server-side
    query (`get_first_party_outcomes` in gixen-overlay) has no wins-only mode,
    so there is no way for this function to accidentally request wins alone.

    The server scans a generous grade band (matching fmv_math.MAX_GRADE_WINDOW,
    passed explicitly here so the coupling is visible rather than silently
    assumed); the *effective* grade window a first-party comp survives at is
    whatever build_pool's own ±0.5→±2.0 progressive widening lands on once
    these rows are merged into the comp pool (KTD-5) — this function does not
    do its own narrower filtering.

    Returns [] (never raises) on any lookup failure — same soft-fail posture
    as `_db_lookup`: a book with no resolved auctions, or an unreachable
    outcomes endpoint, must price identically to today, not error out.
    """
    if not locg_id and not (title and issue):
        return []
    params: dict = {
        "grade": target_grade,
        "window": fmv_math.MAX_GRADE_WINDOW,
        "days": FIRST_PARTY_RECENCY_DAYS,
    }
    if locg_id is not None:
        params["locg_id"] = locg_id
        if locg_variant_id is not None:
            params["locg_variant_id"] = locg_variant_id
    else:
        params["title"] = title
        params["issue"] = str(issue)
        if year is not None:
            params["year"] = year
    rows = _get_json_or_warn(
        f"{server_url}/api/comics/outcomes", params=params,
        warn=(f"first-party outcomes lookup failed "
              f"(locg_id={locg_id}, title={title!r} issue={issue!r})"),
        default=[],
    )

    # Adversarial-review fix (post-BUI-286): R2/KTD-3 make wins-and-losses a
    # structural invariant at the QUERY level (the server has no wins-only
    # entry point), but that is not the same as a per-book GUARANTEE. A
    # (comic, grade) that has only ever WON, or whose losses aged past
    # FIRST_PARTY_RECENCY_DAYS while a win stayed in-window, still yields a
    # wins-only `rows` here even though the query itself asked for both. Merging
    # that truncated-from-above set into the pool would drag FMV down over
    # successive runs (the deflation spiral the plan's Problem Frame warns
    # about) — so re-check the actual composition of what came back, not just
    # how it was asked for, and drop the contribution entirely rather than
    # merge a wins-only pool.
    statuses = {r.get("status") for r in rows}
    if "WON" in statuses and "LOST" not in statuses:
        click.echo(
            "Note: first-party outcomes skipped (wins-only, no in-window "
            f"losses) for locg_id={locg_id}, title={title!r} issue={issue!r}",
            err=True,
        )
        return []

    return [
        {"price": r["price"], "grade": r["grade"],
         "sold_date": r.get("sold_date", ""), "source": "first_party"}
        for r in rows
        if r.get("price") is not None and r.get("grade") is not None
    ]


# ─── Step 2c — Degraded-mode advisory from the comps ledger (BUI-663) ─────────
#
# When BOTH sold-comps providers fail for a book (the BUI-536 all-tiers-errored
# signal), the pipeline's answer today is `fetch-err`: no price at all, and — by
# design — no write. At an auction deadline that is the same as blocking the
# buy. BUI-663's payoff is to degrade instead: price that book from the comps
# ledger the flywheel has been accumulating (BUI-656/658), LABELLED, with the
# bid cap WITHHELD.
#
# THE ONE INVARIANT: a ledger-derived number must never set a bid cap. It is
# enforced three ways, not one, because any single one of them could be edited
# away by a later change:
#   1. `max_bid` is nulled on the returned `fmv` dict (below), exactly the way
#      the BUI-86 needs-manual path withholds it.
#   2. The row is NEVER upserted. It keeps the fetch-err return's
#      `db_row=None, comic_id=None, fmv_id=None`, so nothing reaches the `fmv`
#      table — which is where `snipe-add --comic-id`, the overlay's policy
#      checks, `/comic:verify` and the `/comics` dashboard all read prices
#      from. A surface that reads the DB structurally cannot see this number.
#      It is also why a later run can never re-serve it as `source: "cached"`.
#   3. Both re-upserting tiers below (`_apply_cgc_proxy_rescue` via
#      `_is_unpriced_raw`, and `_apply_cgc_cross_check`) exclude the source
#      explicitly — see `_is_ledger_advisory`. The cross-check in particular
#      calls `_upsert_fmv(..., hard_fail=False)` on whatever `fmv` dict the row
#      carries, which without that guard would persist this advisory band.
#
# STALENESS: there is deliberately NO age cutoff on the ledger read. Measured
# over the whole cached corpus (BUI-663's own homework, 483 pools): both
# providers serve a ~90-day sold window, so p99 of every comp we have ever
# priced is exactly 90 days; a 365d/730d cutoff moves 0 of 483 pools and a 90d
# cutoff moves 3 — all UPWARD, raising two bid caps by 50% and 100%. The
# measured hazard of a stale ledger price is THINNESS, not drift (splitting
# each pool at its own median comp age: older half higher in 65, lower in 65,
# equal in 47; median signed difference +0.00%). So the gate here is a
# POOL-DEPTH FLOOR, routed through the existing pool-shape guards and the
# existing confidence label, which already describe that error correctly.
# BUI-287's recency weighting (referenced to the pool's newest comp, not a wall
# clock) already handles the intra-pool half and is deliberately left alone.

# The `source` value a degraded-mode row carries. Deliberately its own value
# rather than "fresh"/"cached"/"error": every surface that renders a price
# keys off `source`, and this row is none of those three — it was priced (so
# not `error`), from stored comps (so not `fresh`), that were never a persisted
# FMV row (so not `cached`).
SOURCE_LEDGER_ADVISORY = "ledger-advisory"

# Pool-depth floor for a degraded-mode advisory. 3 is the number BUI-663's lag
# backtest keys on: at 30 days of ledger lag 68.3% of pools still keep >=3
# trimmed comps and at 60 days only 40.0% do, and a thinned pool's error was
# statistically indistinguishable from a size-matched random-drop control —
# i.e. thinness, not age, is what makes a ledger price wrong. Applied to the
# TRIMMED pool `compute_fmv` actually priced, not to the rows fetched.
#
# Strictly tighter than fmv_math.MIN_PRICEABLE_POOL (2, the `too_sparse`
# floor): a live pool of 2 is at least a live measurement of today's market,
# where a ledger pool of 2 is two old observations AND a thin pool at once.
LEDGER_ADVISORY_MIN_POOL = 3

# How many ledger rows to pull. The server orders `observed_at DESC`, so this
# truncates to the most recently observed comps if a book has more. Sent
# explicitly rather than inheriting the endpoint's own default, so a change to
# that default cannot silently change a priced number.
LEDGER_ADVISORY_READ_LIMIT = 200

# Deliberately shorter than `_get_json_or_warn`'s 15s default. This read is the
# ONE server call the pre-BUI-663 fetch-err path did not make, and it happens
# once per failed book — so in a DUAL outage (providers down AND the comics
# server unreachable) the 15s default would add 15s x N of dead wait to a batch
# that is already returning nothing. Giving up early costs exactly the plain
# fetch-err, which is the outcome anyway; a local SQLite read of <=200 rows
# does not need seconds.
LEDGER_ADVISORY_TIMEOUT_SECONDS = 5


def _fetch_ledger_comps(server_url: str, *, title: str | None,
                        issue: object, year: int | None,
                        pool: str = "raw",
                        certifier: str | None = None,
                        label: str | None = None,
                        excluded_out: list[dict] | None = None
                        ) -> list[dict] | None:
    """The ONE sanctioned read of `GET /api/comics/comps` from the pricing path.

    `plugins/gixen-overlay/tests/test_fmv_history.py` enforces that by parsing
    this module's AST: a GET of that endpoint from any other function in
    `apps/fmv` fails the build. BUI-662 left that tripwire deliberately, for
    this ticket to narrow rather than remove.

    FAILURE POSTURE — soft-fail, and that is the fail-CLOSED choice here, not
    the fail-open one. `_get_json_or_warn` collapses transport errors, HTTP
    errors (including the endpoint's 400 for an unresolvable identity) and
    non-JSON bodies into `default`; the fail-CLOSED sibling
    (`_db_lookup(strict=True)` / `_DbLookupFailed`, BUI-544) exists for callers
    where "I don't know" is NOT safely equivalent to "there's nothing there".
    This caller is the opposite case by construction: the ONLY outcome of
    returning None here is that its caller emits the ordinary BUI-536
    `fetch-err` row it would have emitted if this function did not exist. A
    failed ledger read therefore degrades to the pre-BUI-663 behaviour exactly
    — it cannot produce a silent no-price that looks like something else,
    because the no-price outcome IS the fetch-err.

    BUI-698: a 400 (unresolvable identity) is passed as a `quiet_status` —
    `_get_json_or_warn` still returns `default` for it, but prints no
    `Warning:` line. This is the ROUTINE outcome for this ONE caller, not a
    surprise: it only runs after both sold-comps providers have already
    failed for a book, i.e. exactly when that book is least likely to be
    archived in the ledger yet. A 2026-08-07 run hit this ~65 times in one
    batch and every one printed "Warning: ... failed: 400 Client Error", each
    indistinguishable from a real infrastructure problem — which is what
    made the genuine outage that day look far worse than it was. Every OTHER
    failure mode (timeout, connection refused, 5xx, malformed JSON) still
    warns exactly as before — `_get_json_or_warn` still returns `default` for
    those too, so the read failure is visible, not swallowed; only the one
    status this caller can explain away goes quiet.

    Identity: `(title, issue[, year])`, the same resolution `/api/comics` uses
    (`_resolve_comic_id`). `requests` drops a None-valued param, so a book with
    no known year sends no `year` at all and the server falls back to a
    title+issue match — which, like `/api/comics`, resolves LIMIT 1 and can
    therefore land on a different volume or a variant row. That imprecision is
    survivable here and only here: the number this feeds is advisory, capped
    nowhere, and the resolved `comic_id` is echoed back onto the row (see
    `_ledger_advisory`) so a human can check which book answered.

    `pool` is never left unfiltered. The ledger stores BOTH pools (BUI-658
    posts raw and slab), and slab prices are multiples of raw ones — reading
    an unfiltered ledger would be a silent order-of-magnitude error in
    whichever direction the caller was not expecting. `"raw"` is the default
    because the BUI-663 degraded-mode read is still the majority caller; the
    BUI-930 graded mode passes `"slab"`.

    BUI-930 — `certifier`/`label` are applied CLIENT-SIDE, after the read, for
    the same reason `_db_lookup_by_identity` filters `variant` client-side: the
    endpoint has no parameter for either, and a row that does not CARRY the
    key came from a server that cannot answer about it. For a slab pool that
    is fail-closed in the expensive direction, so an unkeyed row is DROPPED
    here rather than kept: a `pool='slab'` row of unknown certifier could be a
    CBCS sale priced into a CGC ladder. (The raw caller passes neither and
    filters nothing, so its behaviour is unchanged.)

    BUI-1375 — `excluded_out`: when a list is passed, the read adds
    `include_excluded=true` and every row stamped with an `excluded_code`
    (BUI-947) is moved into that list instead of the returned pool rows. The
    pool therefore NEVER holds an excluded row; the list exists only so the
    PriceCharting append can skip a PC twin of a hand-excluded sale. An older
    server ignores the param and returns no excluded rows (the pre-fix
    behaviour); the client also strips any excluded row it is handed, so it
    cannot leak either way. Omitted (every other caller) sends nothing new.

    No `grade` filter either way: both pricing paths need the neighbouring
    grades — `build_pool` to widen its window, the slab ladder to interpolate.
    No `days` filter — see the staleness note above.
    """
    if not title or issue in (None, ""):
        return None
    rows = _get_json_or_warn(
        f"{server_url}/api/comics/comps",
        params={
            "title": title,
            "issue": str(issue),
            "year": year,
            "pool": pool,
            "limit": LEDGER_ADVISORY_READ_LIMIT,
            **({"include_excluded": "true"} if excluded_out is not None else {}),
        },
        warn=(f"comps-ledger advisory read failed for {title!r} #{issue} "
              "— falling back to a plain fetch-err for this book"),
        default=None,
        timeout=LEDGER_ADVISORY_TIMEOUT_SECONDS,
        # BUI-698: a 400 here means "the ledger has never seen this book" —
        # the expected, designed-for outcome for this caller (see docstring),
        # not evidence the read itself is broken. Every other failure still
        # warns.
        quiet_statuses=frozenset({400}),
    )
    if not isinstance(rows, list):
        return None
    out = [r for r in rows if isinstance(r, dict)]
    stamped = [r for r in out if r.get("excluded_code") is not None]
    if stamped:
        out = [r for r in out if r.get("excluded_code") is None]
        if excluded_out is not None:
            excluded_out.extend(stamped)
    if certifier is not None:
        out = [r for r in out
               if _identity_token(r.get("certifier"), "") == certifier]
    if label is not None:
        out = [r for r in out
               if _identity_token(r.get("label"), "") == label]
    return out


def _is_priceable_number(value: object) -> TypeGuard[float]:
    """True for a JSON number usable as a price/grade. `bool` is excluded
    explicitly — it is an `int` subclass, so a stray `true` would otherwise
    sail into the pool as the price 1.0.

    A `TypeGuard` rather than a plain `bool` so the `float(...)` calls that
    follow it are checkable: the guard IS the narrowing, and a caller that
    skips it should not type-check."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _comp_identity_key(comp: dict) -> tuple[float, float, str, str] | None:
    """BUI-936: an identity key for a comp that doesn't depend on the
    source's own `product_id`.

    Two providers can scrape the SAME eBay listing and disagree on
    `product_id`. apps/ebay/src/sold_comps.py's `parse_comp_sold_comps`
    docstring claims sold-comps.com's `itemId` shares SerpApi's `product_id`
    namespace (both the eBay item number) — but `parse_comp` reads SerpApi's
    OWN `product_id` field first, falling back to `item_id` only when it's
    absent, and that first field is a Google-assigned id, not always the eBay
    item number. So the same listing, observed once via each provider (or via
    the same provider on two runs where the id representation drifted),
    carries two different `product_id` values and escapes a dedupe keyed on
    it alone.

    Grade, price and sold date are the facts of the sale itself — true
    however many providers reported it — and title is the one field every
    parser copies verbatim off the same eBay page. Agreement on all four
    together is strong evidence of one sale, not a four-way coincidence.

    Returns None — excluding the comp from identity dedupe, never
    force-matching it — whenever any of the four is missing or blank: this
    key can fail to catch a duplicate it lacks the evidence for, but must
    never collapse two comps it can't actually compare (two genuinely
    different sales that happen to share a price, grade and date, but whose
    titles — or presence of a title at all — differ or are unknown, are left
    as two comps). Title is case/whitespace-normalized (both providers copy
    the same underlying title text, so this only absorbs incidental
    formatting, not a different listing); sold_date is compared as the raw
    string both providers already emit into this field.
    """
    price, grade = comp.get("price"), comp.get("grade")
    sold_date, title = comp.get("sold_date"), comp.get("title")
    if price is None or grade is None or not sold_date or not title:
        return None
    normalized_title = " ".join(str(title).split()).casefold()
    if not normalized_title:
        return None
    return (float(price), float(grade), str(sold_date), normalized_title)


def _dedupe_pool_by_identity(comps: list[dict]) -> list[dict]:
    """Collapse comps that are the SAME underlying sale into one entry.

    Shared by the raw and slab ledger-advisory pools (`_ledger_advisory`,
    `_graded_ledger_advisory`) and the slab live+ledger merge
    (`_merge_slab_pool`) — every place this module pools comps sourced from
    more than one provider or run. First occurrence in `comps` wins, so a
    caller that orders by priority (a live observation before a ledger
    snapshot, this run before an older one) keeps the copy it prefers.

    Two independent passes:

      1. `product_id`, when the comp carries one — the dedupe key this
         module used before BUI-936.
      2. BUI-936: `_comp_identity_key` — same grade, price, sold date and
         title — for a comp whose `product_id` didn't already catch it (the
         common case for a cross-provider duplicate; see that function's
         docstring). Skipped, not force-matched, whenever the key can't be
         built: this pass can only fail to catch a duplicate, never collapse
         two comps it can't actually compare.
    """
    out: list[dict] = []
    seen_ids: set[str] = set()
    seen_identity: set[tuple] = set()
    for comp in comps:
        pid = comp.get("product_id")
        key = str(pid) if pid not in (None, "") else None
        if key is not None:
            if key in seen_ids:
                continue
            seen_ids.add(key)
        identity_key = _comp_identity_key(comp)
        if identity_key is not None:
            if identity_key in seen_identity:
                continue
            seen_identity.add(identity_key)
        out.append(comp)
    return out


def _ledger_advisory(server_url: str, *, inp: dict, target_grade: float,
                     grade_window: float | None) -> dict | None:
    """A degraded-mode ADVISORY band for one book, or None to keep the
    plain fetch-err (BUI-663).

    Returns `{"fmv": <band with max_bid withheld>, "comic_id": <the comic_id
    the ledger rows carry, or None>, "ledger_rows": <rows read>}`.

    Returns None — meaning "the caller emits the ordinary fetch-err" — for
    every one of: the ledger read failed, the book resolved to nothing,
    `compute_fmv` set a pool-shape `flag_reason` (the book is needs-manual on
    the ledger pool exactly as it would be on a live one) — which also covers
    "too few usable (price, grade) pairs" via `too_sparse`, since a 0- or
    1-comp pool always trips that flag — the band came back unpriced, or the
    EFFECTIVE n (BUI-956: `fmv["effective_n"]`, the same recency-weighted sum
    `_graded_ledger_advisory` gates on via `bucket_effective_n`, not the raw
    trimmed-pool count) fell under `LEDGER_ADVISORY_MIN_POOL`. That last one
    is the ticket's "what happens when the ledger is also thin" — it is the
    same question the pipeline already answers, answered the same way, and a
    book that fails it is left in the honest fetch-err state rather than
    given a number whose observations may be too stale to count as three.

    The band itself is `fmv_math.compute_fmv` unchanged — the same math, the
    same guards, the same recency weighting — run over ledger comps instead of
    freshly-fetched ones. What differs is what comes back out: `max_bid` is
    nulled, because a ledger-derived number must never set a bid cap, and
    `ledger_advisory` is set so `_build_notes` / `_print_table` can render the
    row as unmistakably not-live.

    First-party outcomes (BUI-286) are deliberately NOT merged in. The live
    path merges them; this one does not, so an advisory band is explicitly not
    the number a live run would have produced, and nothing here should be
    compared against one as though it were.

    BUI-936: `rows` is deduped by `_dedupe_pool_by_identity` before it becomes
    `comps` — this pool has no `_merge_slab_pool`-style live+ledger merge to
    do the dedupe for it (it is ledger-only, since a live fetch already
    failed by the time this runs), so without this pass a cross-provider
    duplicate of the same sale — different `product_id`, same grade/price/
    sold-date/title — would double-count. `rows` itself, used below for
    `ledger_rows` and `comic_ids`, stays the raw fetched count/set — the same
    convention `_graded_ledger_advisory` follows.
    """
    rows = _fetch_ledger_comps(
        server_url, title=inp.get("title"), issue=inp.get("issue"),
        year=inp.get("year"),
    )
    if not rows:
        return None
    deduped_rows = _dedupe_pool_by_identity(rows)
    comps = [
        {"price": float(r["price"]), "grade": float(r["grade"]),
         "sold_date": r.get("sold_date") or "", "title": r.get("title") or ""}
        for r in deduped_rows
        if _is_priceable_number(r.get("price"))
        and _is_priceable_number(r.get("grade"))
    ]

    fmv = fmv_math.compute_fmv(
        comps, target_grade=target_grade,
        grade_confidence=inp.get("grade_confidence"),
        max_window=grade_window,
    )
    if fmv.get("flag_reason") is not None or fmv.get("fmv_high") is None:
        return None
    # BUI-956: gate on EFFECTIVE n, not raw row count — the same fix BUI-936
    # already made for `_graded_ledger_advisory`. `compute_fmv` already sums
    # the pool's recency weights into `effective_n` (fmv_math.py's own
    # BUI-287 U2 field); reusing it here, rather than re-deriving a weighted
    # count some other way, is what guarantees this gate can never disagree
    # with the math that priced the band right above it.
    effective_n = fmv.get("effective_n")
    if (not isinstance(effective_n, (int, float))
            or effective_n < LEDGER_ADVISORY_MIN_POOL):
        return None

    # THE withholding. Nulled after compute_fmv rather than by asking it not to
    # compute one, so this stays a one-line, greppable, testable assertion
    # about the emitted row instead of a new branch inside the shared math.
    fmv["max_bid"] = None
    fmv["bid_basis"] = None  # BUI-1219: no cap, so no basis either
    fmv["ledger_advisory"] = True
    # Keys `_build_notes` reads off a fresh band; absent here because no live
    # fetch happened. Set explicitly so the notes projection can't differ from
    # a live row's for reasons unrelated to this feature.
    fmv["first_party_count"] = 0
    fmv["variant_dropped"] = None
    fmv["masthead_swapped_to"] = None
    fmv["non_usd_dropped"] = 0

    comic_ids = {r.get("comic_id") for r in rows if r.get("comic_id") is not None}
    return {
        "fmv": fmv,
        # Exactly one comic_id by construction (the endpoint filters on a
        # single resolved id); anything else means the server's contract
        # changed, so report None rather than pick one arbitrarily.
        "comic_id": comic_ids.pop() if len(comic_ids) == 1 else None,
        "ledger_rows": len(rows),
    }


def _is_ledger_advisory(result: dict) -> bool:
    """True for a BUI-663 degraded-mode row. Every tier that RE-UPSERTS must
    check this: an advisory band is never persisted, and a tier that wrote one
    back would put a ledger-derived number into the `fmv` table, which is
    exactly where a bid cap comes from."""
    return result.get("source") == SOURCE_LEDGER_ADVISORY


# ─── Step 3 — Math + DB upsert ────────────────────────────────────────────────

def _compute_and_upsert_one(result: dict, original_book: dict, *,
                            server_url: str,
                            grade_window: float | None = None) -> dict:
    """Run FMV math + DB upsert for a single book. Returns the assembled result.

    BUI-639: does NOT catch `_UpsertRejected` — a 422 on the `_upsert_fmv`
    call below (a permanent, per-book write rejection) propagates straight
    out of this function on purpose. It is caught by `run()`'s per-book loop,
    which turns it into a skip for just this book rather than a crash for the
    whole batch."""
    inp = result.get("input") or {}
    # _req_id is an internal correlation key (BUI-174/187); drop it before it can
    # leak into the upsert body or the emitted result.
    inp.pop("_req_id", None)
    overrides = {k: v for k, v in original_book.items()
                 if k not in ("_idx",) and v is not None}
    # Don't let a wish-list string grade clobber a numeric grade resolved by
    # sold_comps; fmv_math.build_pool() silently returns n=0 on string grades.
    if isinstance(inp.get("grade"), (int, float)) and isinstance(overrides.get("grade"), str):
        overrides.pop("grade", None)
    inp = {**inp, **overrides}
    comps = result.get("comps", [])

    # BUI-535: whether the ebay-sold-comps circuit breaker had tripped by the
    # time this book's fetch finished — threaded through every return path
    # below so comic-fmv's own --out/stdout can surface it (see run()'s
    # summary and _print_table).
    breaker_tripped = bool(result.get("breaker_tripped"))

    # BUI-565: ebay-sold-comps tags a per-book `error` when its fetch RAISED
    # (sold_comps.py's broad BUI-537 handler) instead of completing its tiers.
    # When the raise happens before any tier records a query — a malformed
    # book, or the BUI-565 string-`year` TypeError — `queries_used` comes back
    # EMPTY, and `_is_fetch_error`'s "no queries means nothing was attempted"
    # guard reads that as a genuine no-comps book rather than a failure. So
    # the BUI-536 bail below never fired, the book fell through to the BUI-44
    # unconditional upsert, and it surfaced as a clean `n=0` carrying a real
    # `comic_id` and a null `flag_reason` — invisible to BOTH of /comic:buy
    # Step 3's guards, i.e. a silent wrong answer on a money path. Bail here
    # the same way BUI-536 does: no upsert, `source: "error"`, null comic_id.
    #
    # Deliberately bails even when `comps` is non-empty: a raise mid-tier
    # leaves a TRUNCATED pool of unknown size, and pricing off a pool that
    # lost an unknown fraction of its comps is the same wrong answer, just
    # quieter.
    #
    # `is not None`, not a truthiness test: sold_comps tags the key with
    # `str(e)`, and an exception raised with no message stringifies to "" —
    # which would fall straight back through to the very upsert this guard
    # exists to prevent.
    fetch_error = result.get("error")
    if fetch_error is not None:
        return {
            "input": inp, "fmv": None, "comp_count_total": len(comps),
            "queries_used": result.get("queries_used", []),
            "db_row": None, "comic_id": None, "fmv_id": None,
            "source": "error", "breaker_tripped": breaker_tripped,
            # Explicit signal for `_is_fetch_error` — an empty `queries_used`
            # cannot carry one, and sniffing the message text would be brittle
            # (the other `source: "error"` returns below are NOT fetch errors).
            "fetch_error": True,
            "error": f"fetch-err: ebay-sold-comps failed for this book: "
                     f"{fetch_error or '<no message>'}",
        }

    target_grade = inp.get("grade")
    if target_grade is None:
        return {
            "input": inp, "fmv": None, "comp_count_total": len(comps),
            "queries_used": result.get("queries_used", []),
            "db_row": None, "comic_id": None, "fmv_id": None,
            "source": "error", "breaker_tripped": breaker_tripped,
            "error": "no target grade in input",
        }
    if isinstance(target_grade, str):
        coerced = _coerce_grade(target_grade)
        if coerced is None:
            click.echo(
                f"Warning: could not coerce grade {target_grade!r} to numeric "
                f"for {inp.get('title')} #{inp.get('issue')}; skipping.",
                err=True,
            )
            return {
                "input": inp, "fmv": None, "comp_count_total": len(comps),
                "queries_used": result.get("queries_used", []),
                "db_row": None, "comic_id": None, "fmv_id": None,
                "source": "error", "breaker_tripped": breaker_tripped,
                "error": f"unrecognized grade string: {target_grade!r}",
            }
        target_grade = coerced
        inp["grade"] = coerced

    # BUI-536: a fetch-err (every tier ERRORED, not merely zero comps found)
    # must NEVER touch the fmv DB row — no upsert, no partial field writes.
    # Confirmed 2026-07-24: X-Men #39/FF #46/X-Men #104 kept their prior
    # low/high/updated_at but had `comps` zeroed and `notes` overwritten with a
    # stub (`window=±2.0 | cv=n/a | label=LOW`) by the unconditional BUI-44
    # upsert below, destroying real provenance (including a hand-price marker).
    # Reuses the exact BUI-143 signal (`_is_fetch_error`): comp_count_total==0
    # AND every entry in queries_used carries an 'error' key. A GENUINE n=0
    # (queries succeeded, zero comps found) has an empty/error-free
    # queries_used and must still upsert unconditionally per BUI-44 — this
    # check does not touch that path (see _is_fetch_error's own guards).
    if _is_fetch_error({"comp_count_total": len(comps),
                       "queries_used": result.get("queries_used", [])}):
        fetch_err_row = {
            "input": inp, "fmv": None, "comp_count_total": len(comps),
            "queries_used": result.get("queries_used", []),
            "db_row": None, "comic_id": None, "fmv_id": None,
            "source": "error", "breaker_tripped": breaker_tripped,
            "error": "fetch-err: all tiers failed; fmv DB row left "
                     "untouched (BUI-536)",
        }
        # BUI-663: THE degraded-mode hook. Both providers just failed for this
        # book, so instead of handing the operator nothing at an auction
        # deadline, try to price it from the comps ledger — ADVISORY only, no
        # bid cap, no write. `_ledger_advisory` returns None for every failure
        # and every too-thin pool, in which case the row below is byte-for-byte
        # the pre-BUI-663 fetch-err.
        #
        # Hooked HERE and only here, of the four `source: "error"` returns in
        # this function. The two grade-failure returns above cannot be helped by
        # any comp pool — with no numeric target grade there is nothing to price
        # AT. The BUI-565 per-book-raise return above is deliberately excluded
        # too: its grade has not been coerced yet at that point, and a raise
        # mid-fetch is as often a malformed book as a provider outage, where
        # `_is_fetch_error` here means specifically "every query tier ERRORED"
        # — the provider-outage signal this ticket is about.
        #
        # `_is_fetch_error` still returns True for the row we emit below
        # (`comp_count_total` is 0 and every query carries an error), so the
        # book stays inside the loud BUI-143 fetch-err warning and count. The
        # advisory is an ADDITION to that report, never a replacement for it:
        # the fetch really did fail, and the run must keep saying so.
        advisory = _ledger_advisory(
            server_url, inp=inp, target_grade=target_grade,
            grade_window=grade_window,
        )
        if advisory is None:
            return fetch_err_row
        click.echo(
            f"Note: {inp.get('title')} #{inp.get('issue')} — comp fetch FAILED; "
            f"emitting a BUI-663 ADVISORY band from {advisory['ledger_rows']} "
            f"stored comp(s) (ledger comic_id={advisory['comic_id']}). "
            "Not live, not written to the DB, NO bid cap — do not bid this "
            "number without hand-checking it.",
            err=True,
        )
        return {
            **fetch_err_row,
            "fmv": advisory["fmv"],
            "source": SOURCE_LEDGER_ADVISORY,
            # The comic_id the LEDGER resolved to — named distinctly from the
            # top-level `comic_id`, which stays None because nothing was
            # written. A consumer keying on `comic_id` to decide "is this book
            # linked?" must keep seeing None here; this field exists so a human
            # can verify WHICH book answered the read.
            "ledger_comic_id": advisory["comic_id"],
            "ledger_rows": advisory["ledger_rows"],
            "error": "fetch-err: all tiers failed; fmv DB row left "
                     "untouched (BUI-536). ADVISORY band priced from the "
                     "comps ledger instead (BUI-663): NOT a live price, NOT "
                     "persisted, and it carries NO max_bid.",
        }

    # BUI-286: merge the user's own resolved auctions in as first-party comps
    # (KTD-1 — the merge happens at the pool stage, right before compute_fmv,
    # never inside fmv_math's pure math). `comps` itself is left untouched so
    # `comp_count_total` below still reflects the ebay-sold-comps pool
    # only (BUI-143's fetch-error signal keys off that count); first-party rows
    # are added only to the pool actually priced.
    first_party = _fetch_first_party_outcomes(
        server_url, target_grade=target_grade,
        locg_id=inp.get("locg_id"), locg_variant_id=inp.get("locg_variant_id"),
        title=inp.get("title"), issue=inp.get("issue"), year=inp.get("year"),
    )
    # BUI-956: dedupe the LIVE pool the same way `_merge_slab_pool` (graded)
    # and `_ledger_advisory` (raw, degraded-mode) already do — a book fetched
    # via both sold-comps.com and SerpApi (BUI-545) can return the SAME sale
    # twice under two different `product_id`s, and this merge point had no
    # dedupe pass of any kind before this ticket. A book with no resolved
    # auctions AND no cross-provider duplicate in `comps` still gets
    # `pool_comps == comps` (first_party carries no `title`, so it can never
    # match anything in `_dedupe_pool_by_identity`'s identity pass, and it
    # carries no `product_id` either), so pricing is unchanged for the common
    # case — this only ever removes a comp when there is real duplicate
    # evidence.
    pool_comps = _dedupe_pool_by_identity(comps + first_party)

    # BUI-51: grade_confidence (photo-coverage confidence from /comic:grade)
    # rides the batch envelope and haircuts the bid cap when low. Absent → no
    # haircut (back-compat for manual / already-graded books).
    # grade_window is None when --grade-window is omitted; compute_fmv treats
    # None as "use the default ceiling", so it threads straight through.
    # BUI-588: ebay-sold-comps reports when it could only find comps by DROPPING
    # this book's variant term — a collector/catalog descriptor ("White Logo 1st
    # Print") that appears in no listing title zeroes every query tier, and the
    # resulting `comps=0` / `flag_reason=NULL` row is invisible to both of
    # /comic:buy Step 3's guards, reading as "illiquid" rather than "our query
    # was impossible". Comps found after the drop price the BASE cover, which is
    # a defensible floor for most variants and a wrong anchor for a scarce few —
    # a judgment this pipeline must not make silently. Route it into the same
    # needs-manual channel the pool-shape guards use, so the row lands in front
    # of a human with a bid cap withheld instead of a variant-blind number.
    dropped_variant = result.get("variant_dropped")
    fmv = fmv_math.compute_fmv(
        pool_comps, target_grade=target_grade,
        grade_confidence=inp.get("grade_confidence"),
        max_window=grade_window,
        forced_flag_reason="variant_dropped" if dropped_variant else None,
    )
    # Informational, for `_build_notes` only — never touches the priced number.
    # `variant_dropped` is recorded even when a pool-shape guard already claimed
    # `flag_reason`, so the notes still say WHICH pool was measured (BUI-588),
    # and `masthead_swapped_to` records that BUI-581's alt-masthead probe priced
    # this book under the other name its series carried.
    fmv["variant_dropped"] = dropped_variant
    fmv["masthead_swapped_to"] = result.get("masthead_swapped_to")
    _demote_empty_pool_flag_on_priced_row(server_url, inp, fmv)
    # BUI-1028: with the cap on, record the ceiling candidate for a raw
    # one_sided/too_wide refusal. Only RECORDED here: the cap is applied by
    # `_apply_ceiling_cap` AFTER the CGC-proxy rescue and cross-check have had
    # their say, so a book either of them prices is never capped instead. Never
    # for a `variant_dropped` book: its pool priced the BASE cover, and a cap
    # built off it is exactly the variant-blind number that flag withholds.
    # With the cap off no key is added, so the result dict is unchanged.
    if _ceiling_cap_enabled() and not dropped_variant:
        fmv["ceiling"] = fmv_math.ceiling_cap(
            pool_comps, target_grade, fmv.get("flag_reason"), grade_window)
    # BUI-678: comps ebay-sold-comps' BUI-675 currency gate rejected for this
    # book (0 for the common case — `.get(...)` with a default, never `[...]`,
    # since a deployed ebay-sold-comps that predates BUI-678 won't emit this
    # key at all). A book whose pool went to zero ENTIRELY because of this is
    # a successful fetch the parser discarded, not a fetch-err (queries_used
    # has no 'error') and not necessarily a genuine no-comps book — see
    # `_print_table` and `_build_notes` for where this renders, and the
    # fmv.md "third category" note for the operator-facing rule.
    non_usd_dropped = result.get("non_usd_dropped") or 0
    fmv["non_usd_dropped"] = non_usd_dropped
    if non_usd_dropped:
        click.echo(
            f"Note: {inp.get('title')} #{inp.get('issue')} — the BUI-675 "
            f"currency gate dropped {non_usd_dropped} non-USD comp(s) from "
            "this book's fetch. Not a fetch error, and — if this book's pool "
            "is otherwise empty — not necessarily a genuine no-comps book; "
            "see fmv_notes (non_usd_dropped=N) before treating it as "
            "illiquid.",
            err=True,
        )
    # BUI-286: surface the first-party contribution on the returned dict so
    # `_build_notes` can mention it — informational only, fmv_math's output
    # shape is otherwise untouched.
    fmv["first_party_count"] = len(first_party)
    # BUI-44: upsert unconditionally — even with n=0 comps (fmv_low/high None),
    # so the comics row + a stub fmv row are written and comic_id is returned.
    # This lets snipe-add thread --comic-id and verify report no_fmv_at_grade
    # (linked comic, missing pricing) instead of the more severe no_comic.
    upserted = _upsert_fmv(server_url, inp, fmv)
    comic_id, fmv_id = _extract_ids(upserted)

    slab_comps = result.get("slab_comps") or []
    # BUI-658/KTD5: post THESE comps to the comps ledger exactly ONCE, here,
    # immediately after the primary upsert that first yields `comic_id` —
    # never again from the re-upserts in `_apply_cgc_proxy_rescue` /
    # `_apply_cgc_cross_check` below. `upsert_comps` is idempotent on
    # re-observation (bumps `seen_count`, never rewrites price), so a second
    # post wouldn't corrupt anything — but it WOULD misleadingly inflate
    # `seen_count` for comps that were only ever observed once, so posting
    # once per OBSERVATION (not once per upsert) is the deliberate choice.
    #
    # BUI-674/BUI-676 sharpened that rule rather than breaking it: the
    # rescue's graded-only pass AND the cross-check's own graded-only
    # fallback fetch are each a SECOND FETCH, so their slab comps are a
    # genuinely new observation and each posts them itself. What stays
    # banned is re-posting comps already sent from here — which is why both
    # calls pass `comps=[]` and only their own slab subset. The
    # cross-check's OTHER path (reusing BUI-524's already-fetched
    # `slab_comps`, i.e. no second fetch at all) posts nothing further — it
    # IS the comps already sent from here. See `_post_comps`'s docstring for
    # the failure-path decision (soft-fail, counted, never fatal).
    comps_posted = _post_comps(server_url, comic_id, comps, slab_comps)

    return {
        "input": inp, "fmv": fmv, "comp_count_total": len(comps),
        "queries_used": result.get("queries_used", []),
        "db_row": upserted, "comic_id": comic_id, "fmv_id": fmv_id,
        "source": "fresh", "breaker_tripped": breaker_tripped,
        # BUI-529: thread through any slab comps ebay-sold-comps' BUI-524
        # inclusive tier already fetched (empty when that tier never fired),
        # so the cross-check below can reuse them instead of a dedicated
        # second graded-only fetch in the common case.
        "slab_comps": slab_comps,
        # BUI-658: True/False/None — see _post_comps docstring. run()'s
        # summary counts False across fresh_fmvs to decide whether to print
        # the comps-write failure line.
        "comps_posted": comps_posted,
    }


# ─── Step 3a — the GRADED branch (BUI-930) ────────────────────────────────────

# Comp fields the slab pool needs beyond `price`/`grade`. `first_seen_at` is
# ledger-only (a live comp always has `sold_date`); `page_quality` rides both.
# `best_offer` (BUI-1234) is what `fmv_math.graded_pool` scales to the
# accepted basis; dropping it here would price every best-offer comp at list.
_SLAB_POOL_FIELDS = ("product_id", "title", "price", "grade", "sold_date",
                     "first_seen_at", "page_quality", "certifier", "label",
                     "link", "buying_format", "best_offer")

# eBay's own listing-type token, as `ebay_fetch.parse_item` emits it on the
# `listing_type` key (the other values are "Auction" and, rarely, a
# comma-joined list of buying options). A Buy It Now listing has no auction to
# snipe, so R34 renders its band and confidence with NO bid cap — the price is
# still computed, written, and its comps archived.
_BIN_LISTING_TYPE = "BIN"


def _slab_pool_comp(comp: dict) -> dict | None:
    """Project one live-or-ledger comp onto the slab pool's shape, or None.

    Explicit field selection rather than passing the dict through: the pool is
    handed to `fmv_math.graded_fmv`, and a ledger row carries ledger-only
    bookkeeping (`seen_count`, `conflict_count`, `provenance`) that has no
    business inside a pricing pool. Returns None when price or grade is
    missing or unusable — `_is_priceable_number` excludes `bool`, which is an
    `int` subclass and would otherwise enter the pool as $1.00.
    """
    price, grade = comp.get("price"), comp.get("grade")
    if not _is_priceable_number(price) or not _is_priceable_number(grade):
        return None
    out = {k: comp.get(k) for k in _SLAB_POOL_FIELDS}
    out["price"] = float(price)
    out["grade"] = float(grade)
    return out


def _merge_slab_pool(live: list[dict], ledger: list[dict], *,
                     dropped_ids: set[str] | None = None) -> list[dict]:
    """Live slab comps plus ledger slab comps, deduped by identity (BUI-936:
    `product_id` first, then `_dedupe_pool_by_identity`'s grade+price+
    sold-date+title fallback for a cross-provider duplicate that carries two
    different `product_id`s — see that function's docstring).

    LIVE WINS on a collision, and the direction matters: the live row is
    today's observation of that listing, while the ledger row is a snapshot of
    an earlier one (`upsert_comps` never rewrites a stored price, KTD4), so
    preferring the ledger copy would age the pool for no gain. A comp neither
    dedupe pass can match to anything is kept as its own entry — dropping it
    would silently thin a pool that is already one sale per rung, and the only
    cost of keeping it is a double-count of a comp no source identified.

    `dropped_ids` (BUI-946): product_ids `ebay-sold-comps`' graded-only
    guards (the ampersand-lot/cross_title/store_variant/printing checks,
    BUI-922/938/929) excluded from THIS run's live fetch. A ledger row
    sharing one of those ids is a stored copy of a listing the live fetch
    just re-examined and rejected — one of BUI-946's motivating incidents was
    exactly this: the guard drops the listing from `live`, but its ledger
    copy from an earlier, pre-guard fetch re-enters the pool unless it is
    skipped here too. Compared as strings (same normalization the product_id
    dedup key uses) so an int-vs-str product_id from either source can't
    silently fail to match. Only ever applied to `ledger` — a `live` comp
    sharing a dropped id was never appended to `live` in the first place (the
    guard drops it before `fetch_book_comps` returns), so this can only ever
    remove a comp from the ledger side. None/omitted (every caller but
    `_compute_graded_one`) reproduces the old unfiltered merge exactly — see
    the module-level note on `_graded_ledger_advisory`/`_ledger_advisory` for
    why those two stay unfiltered on purpose.
    """
    dropped = dropped_ids or set()
    projected: list[dict] = []
    for source, comps in (("live", live), ("ledger", ledger)):
        for comp in comps:
            if source == "ledger":
                raw_pid = comp.get("product_id")
                if raw_pid not in (None, "") and str(raw_pid) in dropped:
                    continue
            proj = _slab_pool_comp(comp)
            if proj is None:
                continue
            projected.append(proj)
    return _dedupe_pool_by_identity(projected)


def _graded_identity(inp: dict) -> tuple[str, str, str | None]:
    return _book_certifier(inp), _book_label(inp), _book_page_quality(inp)


def _graded_error_row(inp: dict, comps_n: int, result: dict, *,
                      error: str, fetch_error: bool = False) -> dict:
    """The graded twin of `_compute_and_upsert_one`'s `source: "error"` rows:
    nothing priced, nothing written, `comic_id` null."""
    row = {
        "input": inp, "fmv": None, "comp_count_total": comps_n,
        "queries_used": result.get("queries_used", []),
        "db_row": None, "comic_id": None, "fmv_id": None,
        "source": "error", "breaker_tripped": bool(result.get("breaker_tripped")),
        "error": error,
    }
    if fetch_error:
        row["fetch_error"] = True
    return row


def _graded_as_of() -> date:
    """Today, as the reference date every slab comp is aged against (BUI-948).

    The ONE clock site on the graded path. `fmv_math` takes `as_of` as a
    required parameter and never reads a clock itself, so this function is
    where "the calendar" enters the pipeline — and the single seam a test
    patches to make the whole graded path deterministic.

    Cache semantics follow from that: `as_of` applies when a row is COMPUTED,
    so a cached row served inside the reuse window keeps the weights its
    compute date gave it, and re-ages only when it is recomputed. That is the
    same tolerance the 30-day staleness advisory already grants every cached
    FMV row; a stale price is what the advisory is for, and re-pricing every
    cache hit to re-age its comps would defeat the cache entirely.
    """
    return date.today()


def _apply_pricecharting(base: dict, pool: list[dict], inp: dict,
                         target_grade: float, *, certifier: str, label: str,
                         page_quality: str | None,
                         as_of: date,
                         dropped_ids: set[str] | None = None,
                         dropped_rows: list[dict] | None = None,
                         ) -> tuple[dict, dict]:
    """BUI-1282: re-price with PriceCharting CGC universal sales appended to
    the slab pool, behind the BUI-1226 refusal guard.

    Returns `(fmv, info)`. `fmv` is the appended result when
    `pricecharting.keep_appended` accepts it, else `base` unchanged; either
    way it carries `pc_slab_count` (PC comps in the pool that priced it, 0
    when the ledger-only result stands). `info` is `{"status", "warning",
    "appended", "guard_kept_base"}` for the run summary. A scrape, classify,
    or parse failure prices ledger-only and is echoed here AND counted by
    `run()`, never silent (BUI-921).

    PC rows exist only inside this function's pool: they are not returned in
    `slab_comps`, not posted to the comps ledger, and not sent to the server
    (PC's terms are personal use; BUI-1218).
    """
    info = {"status": pricecharting.DISABLED, "warning": None, "appended": 0,
            "guard_kept_base": False}
    base["pc_slab_count"] = 0
    if certifier != "cgc" or label != "universal":
        info["status"] = "not_cgc_universal"
        return base, info
    try:
        got = pricecharting.fetch_book_sales(inp.get("title"), inp.get("issue"),
                                             inp.get("year"))
    except (OSError, ValueError, TypeError, RuntimeError,
            subprocess.SubprocessError) as e:
        # Belt and braces: the module already turns every expected failure
        # into a status. Anything else must still not cost the book its
        # ledger-only price, and must still be reported.
        got = {"status": "error", "sales": [], "warning":
               f"PriceCharting {inp.get('title')} #{inp.get('issue')}: "
               f"error ({type(e).__name__}: {e})"}
    info["status"], info["warning"] = got["status"], got["warning"]
    if got["warning"]:
        tail = ("PriceCharting sales still used."
                if got["status"] == pricecharting.OK
                else "priced from live + ledger slab comps only.")
        click.echo(f"⚠️  {got['warning']} — {tail}", err=True)
    extra = pricecharting.append_rows(got["sales"], pool, certifier=certifier,
                                      label=label, dropped_ids=dropped_ids,
                                      dropped_rows=dropped_rows)
    info["appended"] = len(extra)
    if not extra:
        return base, info
    appended = fmv_math.graded_fmv(pool + extra, target_grade,
                                   certifier=certifier, label=label,
                                   page_quality=page_quality, as_of=as_of)
    if not pricecharting.keep_appended(base, appended):
        info["guard_kept_base"] = True
        return base, info
    appended["pc_slab_count"] = len(extra)
    # PC sale prices never reach the server, and `fmv_notes` is posted: take
    # them out of the per-sale price lists the notes print (multiset removal,
    # so a ledger sale at the same price stays listed).
    pc_prices = [float(r["price"]) for r in extra]
    for key, price_of in (("exact_sales", float),
                          ("exact_sales_detail", lambda d: float(d["price"]))):
        left = list(pc_prices)
        kept = []
        for item in appended.get(key) or []:
            price = price_of(item)
            if price in left:
                left.remove(price)
            else:
                kept.append(item)
        appended[key] = kept
    return appended, info


def _compute_graded_one(result: dict | None, original_book: dict, *,
                        server_url: str,
                        punt_reason: str | None = None) -> dict:
    """Price ONE certified slab and persist it (BUI-930, plan U7).

    The graded counterpart of `_compute_and_upsert_one`, and deliberately a
    separate function rather than a branch inside it. What it must NEVER do is
    most of what that one does: no `build_pool` grade-window widening, no
    first-party merge, no ungraded anchor, no CGC-proxy rescue, no cross
    check. Each of those reads the RAW market, and the subject here is the
    slab — the rescue in particular would price a slab at ~0.5x itself.

    `result` is `ebay-sold-comps`' per-book result (BUI-929 graded mode), or
    None for a book refused before any fetch, in which case `punt_reason`
    names the refusal. Both paths end in the same upsert, so a Signature
    Series slab still gets a `comic_id` and `/comic:verify` reports
    `needs_manual` rather than `no_comic`.
    """
    inp = dict(original_book)
    inp.pop("_idx", None)
    if result is not None:
        fetched = result.get("input") or {}
        fetched.pop("_req_id", None)
        overrides = {k: v for k, v in original_book.items()
                     if k not in ("_idx",) and v is not None}
        if (isinstance(fetched.get("grade"), (int, float))
                and isinstance(overrides.get("grade"), str)):
            overrides.pop("grade", None)
        inp = {**fetched, **overrides}
    certifier, label, page_quality = _graded_identity(inp)
    # Coerced HERE, above the punt branch, not just on the pricing path: a
    # wish-list batch can carry a letter grade (`"VF+"`), and the punt path
    # upserts too. `POST /api/comics` types `grade` as a float, so posting the
    # string would 422 the whole write and lose the punt's own record of WHY
    # the book is unpriceable.
    target_grade = _coerce_grade(inp.get("grade"))
    if target_grade is not None:
        inp["grade"] = target_grade

    if punt_reason is not None:
        fmv = fmv_math.graded_punt(punt_reason, certifier=certifier,
                                   label=label, page_quality=page_quality)
        return _graded_upsert_row(server_url, inp, fmv, result={},
                                  live_slab=[], comps_n=0)

    assert result is not None  # a book with no punt reason was fetched
    comps = result.get("comps", [])
    slab_comps = result.get("slab_comps") or []
    breaker_tripped = bool(result.get("breaker_tripped"))

    # BUI-565's per-book raise, verbatim in intent: a fetch that RAISED leaves
    # a truncated pool of unknown size, and pricing off it is the same wrong
    # answer, just quieter. `is not None`, not truthiness — an exception with
    # no message stringifies to "".
    if result.get("error") is not None:
        return _graded_error_row(
            inp, len(comps), result, fetch_error=True,
            error=("fetch-err: ebay-sold-comps failed for this book: "
                   f"{result.get('error') or '<no message>'}"))

    if target_grade is None:
        return _graded_error_row(
            inp, len(comps), result,
            error=f"no usable target grade in input: {inp.get('grade')!r}")

    if _is_fetch_error({"comp_count_total": len(comps) + len(slab_comps),
                        "queries_used": result.get("queries_used", [])}):
        fetch_err_row = _graded_error_row(
            inp, len(comps), result,
            error=("fetch-err: all tiers failed; fmv DB row left untouched "
                   "(BUI-536)"))
        advisory = _graded_ledger_advisory(
            server_url, inp=inp, target_grade=target_grade,
            certifier=certifier, label=label, page_quality=page_quality)
        if advisory is None:
            return fetch_err_row
        click.echo(
            f"Note: {inp.get('title')} #{inp.get('issue')} — slab comp fetch "
            f"FAILED; emitting a BUI-663-style ADVISORY band from "
            f"{advisory['ledger_rows']} stored {certifier.upper()} slab "
            f"comp(s). Not live, not written to the DB, NO bid cap — do not "
            "bid this number without hand-checking it.",
            err=True,
        )
        return {
            **fetch_err_row,
            "fmv": advisory["fmv"],
            "source": SOURCE_LEDGER_ADVISORY,
            "ledger_comic_id": advisory["comic_id"],
            "ledger_rows": advisory["ledger_rows"],
            "error": ("fetch-err: all tiers failed; fmv DB row left untouched "
                      "(BUI-536). ADVISORY band priced from the SLAB comps "
                      "ledger instead (BUI-663/930): NOT a live price, NOT "
                      "persisted, and it carries NO max_bid."),
        }

    live_slab = [c for c in slab_comps
                 if _identity_token(c.get("certifier"), "") == certifier
                 and _identity_token(c.get("label"), "") == label]
    # BUI-1375: excluded ledger rows (BUI-947) never enter `ledger_slab`; their
    # product_ids feed only the PC append's skip set below.
    excluded_ledger: list[dict] = []
    ledger_slab = _fetch_ledger_comps(
        server_url, title=inp.get("title"), issue=inp.get("issue"),
        year=inp.get("year"), pool="slab", certifier=certifier, label=label,
        excluded_out=excluded_ledger,
    ) or []
    # BUI-946: product_ids this run's live fetch guards (multibook_lot,
    # cross_title, store_variant, printing) excluded — see _merge_slab_pool's
    # docstring. `graded_identity_dropped_ids` is absent on a result from an
    # older `ebay-sold-comps` binary that predates BUI-946 (result.get(...)
    # returns None, not KeyError), which this tolerates the same way it
    # already tolerates a missing `printing_dropped`/`printing_unverified`
    # above — an old binary's ledger rows just aren't filtered, exactly the
    # pre-BUI-946 behaviour.
    dropped_ids = {
        str(d["product_id"]) for d in (result.get("graded_identity_dropped_ids") or [])
        if isinstance(d, dict) and d.get("product_id") not in (None, "")
    }
    dropped_rows = [
        c for c in ledger_slab
        if c.get("product_id") not in (None, "") and str(c["product_id"]) in dropped_ids
    ]
    ledger_dropped = len(dropped_rows)
    # BUI-947: make the BUI-946 drop DURABLE. The filter above fixes this run;
    # the stamp stops the same stored row re-entering the next one, which is
    # the only fix available once the listing has aged out of the provider's
    # sold window and no fetch can report it again. Fail-soft in every
    # direction — see `_post_comps_exclusions`; it returns 0 and warns rather
    # than letting a stamping failure touch the price.
    comps_excluded_posted = _post_comps_exclusions(
        server_url, dropped_rows,
        result.get("graded_identity_dropped_ids") or [])
    pool = _merge_slab_pool(live_slab, ledger_slab, dropped_ids=dropped_ids)
    # BUI-1375: PC re-lists a hand-excluded sale under the same item id. Kept
    # apart from `dropped_ids` so the pool merge and the exclusion stamping
    # above stay exactly as they were.
    pc_skip_ids = dropped_ids | {
        str(r["product_id"]) for r in excluded_ledger
        if r.get("product_id") not in (None, "")}
    pc_skip_rows = dropped_rows + excluded_ledger

    as_of = _graded_as_of()
    fmv = fmv_math.graded_fmv(pool, target_grade, certifier=certifier,
                              label=label, page_quality=page_quality,
                              as_of=as_of)
    fmv, pc_info = _apply_pricecharting(fmv, pool, inp, target_grade,
                                        certifier=certifier, label=label,
                                        page_quality=page_quality, as_of=as_of,
                                        dropped_ids=pc_skip_ids,
                                        dropped_rows=pc_skip_rows)
    fmv["live_slab_count"] = len(live_slab)
    fmv["ledger_slab_count"] = len(ledger_slab)
    # BUI-929's printing guard already DROPPED the confirmed later printings
    # from `slab_comps`; these two counts are how many, and how many it could
    # not verify. Carried onto the notes so a thinner-than-expected pool is
    # explained rather than merely observed.
    fmv["printing_dropped"] = result.get("printing_dropped") or 0
    fmv["printing_unverified"] = result.get("printing_unverified") or 0
    # BUI-946: how many of `ledger_slab`'s rows were the stored copy of a
    # listing THIS run's live guards just re-excluded — see
    # _merge_slab_pool's dropped_ids param. 0 whenever the ledger holds no
    # such row (the common case) or the fetch used an older binary.
    fmv["ledger_dropped"] = ledger_dropped
    row = _graded_upsert_row(server_url, inp, fmv, result=result,
                             live_slab=live_slab, comps_n=len(comps))
    row["breaker_tripped"] = breaker_tripped
    # BUI-947: how many of those `ledger_dropped` rows the server confirmed it
    # STAMPED. On the row, not on `fmv`: it is a fact about the ledger write,
    # not about the price, and `fmv_notes` already carries `ledger_dropped=`
    # for the pool side. Reported in `run()`'s summary when it diverges from
    # `ledger_dropped`, so "the merge dropped 4 and the ledger stamped 0" is
    # visible rather than a silence.
    row["comps_excluded_posted"] = comps_excluded_posted
    row["ledger_dropped"] = ledger_dropped
    # BUI-1282: the PriceCharting outcome for `run()`'s summary. Client-side
    # only: `_upsert_fmv` builds its body field by field, and `_post_comps`
    # above archived `live_slab`, which never holds a PC row.
    row["pc_status"] = pc_info["status"]
    row["pc_warning"] = pc_info["warning"]
    row["pc_guard_kept_base"] = pc_info["guard_kept_base"]
    return row


def _apply_bin_rule(book: dict, fmv: dict | None) -> dict | None:
    """R34: a Buy It Now listing has no auction to snipe, so there is no bid
    cap to propose. The BAND is still computed, still written, and its comps
    still archived — only `max_bid` is withheld, and the notes say why, so a
    blank cap can never read as "we could not price this".

    Applied on EVERY path that hands a graded row back, the freshly-priced one
    and the cache hit alike. A cache hit recomputes `max_bid` from the stored
    `fmv_high`, so without this the second run of the same BIN listing would
    quietly grow the cap the first run withheld.

    Scoped to graded rows, which is where R34 lives; a raw BIN row is left
    exactly as it was so this ticket cannot move the raw path.
    """
    if not fmv or not fmv.get("graded") or fmv.get("max_bid") is None:
        return fmv
    if _identity_token(book.get("listing_type"), "") != _BIN_LISTING_TYPE.lower():
        return fmv
    fmv["max_bid"] = None
    fmv["bin_listing"] = True
    return fmv


def _graded_upsert_row(server_url: str, inp: dict, fmv: dict, *,
                       result: dict, live_slab: list[dict],
                       comps_n: int) -> dict:
    """Apply R34's BIN rule, upsert, archive the slab comps, and assemble the
    result row — the one place a graded row is written, so the punt path and
    the priced path cannot diverge."""
    _apply_bin_rule(inp, fmv)
    upserted = _upsert_fmv(server_url, inp, fmv)
    comic_id, fmv_id = _extract_ids(upserted)
    # Only the SLAB comps are archived. The `comps` list a graded fetch also
    # returns holds the non-slab listings the certifier-positive query happened
    # to surface; they are not the raw market's own query result, and posting
    # them as `pool='raw'` would seed the raw ledger from a slab query.
    comps_posted = _post_comps(server_url, comic_id, [], live_slab)
    return {
        "input": inp, "fmv": fmv, "comp_count_total": comps_n,
        "queries_used": result.get("queries_used", []),
        "db_row": upserted, "comic_id": comic_id, "fmv_id": fmv_id,
        "source": "fresh", "breaker_tripped": bool(result.get("breaker_tripped")),
        "slab_comps": live_slab,
        "comps_posted": comps_posted,
    }


def _graded_ledger_advisory(server_url: str, *, inp: dict,
                            target_grade: float, certifier: str, label: str,
                            page_quality: str | None) -> dict | None:
    """A degraded-mode ADVISORY band for a SLAB target, or None to keep the
    plain fetch-err (BUI-663's posture, BUI-930's pool).

    Same contract as `_ledger_advisory`: `max_bid` nulled, nothing written,
    and None for every failure — so a book that fails here is left in the
    honest fetch-err state rather than given a number nobody can stand behind.
    What differs is the pool (`pool='slab'`, filtered to this certifier and
    label) and the math (`graded_fmv`, so the exact/ladder decision and every
    refusal are identical to a live run's).

    BUI-946: this path runs ONLY after every live-fetch tier has already
    failed (see the fetch-err branch in `_compute_graded_one` that calls it)
    — there is no `result` with a `graded_identity_dropped_ids` list,
    because no guard ever ran this run. So `_merge_slab_pool` below is called
    with no `dropped_ids` (same as `_ledger_advisory`, the raw path's
    equivalent, which has no such concept at all): a ledger row a PAST run's
    guards would have excluded still enters this advisory band unfiltered.
    That is an accepted gap, not an oversight — an advisory band already
    carries no `max_bid` and a loud "hand-check this" warning (see the caller
    in `_compute_graded_one`), and BUI-947 is where the ledger itself gets
    stamped so a row like this stops re-entering ANY pool, advisory or
    otherwise, regardless of which path reads it.

    BUI-936: the depth floor below gates on EFFECTIVE n, not raw row count.
    `len(pool) < LEDGER_ADVISORY_MIN_POOL` let three 200-day-old comps
    (`fmv_math.GRADED_STALE_WEIGHT == 0.5` each, so effective n 1.5) clear a
    floor meant for three live-weight sales — the same age-weighting
    `graded_fmv`'s exact tier prices off (`fmv_math.graded_pool` assigns the
    `weight` key, `fmv_math.bucket_effective_n` sums it), reused rather than
    re-implemented here so this gate can never disagree with the math that
    runs right after it.
    """
    rows = _fetch_ledger_comps(
        server_url, title=inp.get("title"), issue=inp.get("issue"),
        year=inp.get("year"), pool="slab", certifier=certifier, label=label,
    )
    if not rows:
        return None
    pool = _merge_slab_pool([], rows)
    # One `as_of` for the depth floor and the math that follows it, so the
    # gate can never be measured against a different day than the price.
    as_of = _graded_as_of()
    weighted_pool, _, _ = fmv_math.graded_pool(pool, as_of=as_of)
    effective_n = sum(fmv_math.bucket_effective_n(weighted_pool).values())
    if effective_n < LEDGER_ADVISORY_MIN_POOL:
        return None
    fmv = fmv_math.graded_fmv(pool, target_grade, certifier=certifier,
                             label=label, page_quality=page_quality,
                             as_of=as_of)
    if fmv.get("flag_reason") is not None or fmv.get("fmv_high") is None:
        return None
    fmv["max_bid"] = None
    fmv["ledger_advisory"] = True
    fmv["live_slab_count"] = 0
    fmv["ledger_slab_count"] = len(rows)
    fmv["first_party_count"] = 0
    fmv["variant_dropped"] = None
    fmv["masthead_swapped_to"] = None
    fmv["non_usd_dropped"] = 0
    comic_ids = {r.get("comic_id") for r in rows if r.get("comic_id") is not None}
    return {
        "fmv": fmv,
        "comic_id": comic_ids.pop() if len(comic_ids) == 1 else None,
        "ledger_rows": len(rows),
    }


# ─── Step 3b — CGC-proxy rescue (BUI-348) ─────────────────────────────────────

# BUI-990: the notes key for a band widened by fmv_math.apply_width_floor.
_WIDTH_FLOOR_NOTE_KEY = "width_floor"


# The literal notes marker for a CGC-proxy band. Shared by `_build_notes`
# (writer) and `_cgc_proxy_from_notes` (cache-reuse reader) so the round-trip
# can't drift on a reword — a mismatch would silently drop the proxy bid-cap
# haircut on a cache hit.
_CGC_PROXY_NOTE_TOKEN = "CGC proxy"

# The 0.50–0.55 proxy factor is calibrated on VINTAGE keys (ASM #50, 1967),
# where a slab carries a large certification premium over raw. Gate the tier to
# pre-cutoff books (mirrors sold_comps' _VINTAGE_YEAR_CUTOFF); a book with no
# year, or a modern one, stays needs_manual rather than getting a band priced
# off a factor that was never measured for it.
#
# BUI-714 tried to lift this gate with a separately-measured modern factor, and
# stopped on the measurement. Two corrections came out of it, both worth having
# here so the next attempt starts from data instead of from this comment:
#
#   * The old rationale — "for modern books the raw/slab ratio is FAR LOWER
#     (everyone slabs, raw grade-risk is severe)" — is not what the data says.
#     The three measurable modern raw:slab cells came in at 0.77, 1.27 and 1.62,
#     i.e. at or ABOVE the vintage factor, not below it. The ticket's own
#     motivating datum (~0.67) was not reproduced either. The gate is right; the
#     reason written on it was a guess.
#   * The real blocker is not the factor at all. A modern key's certified
#     population sits at 9.2+ (3 of 57 measured modern slab comps were at or
#     below grade 8.5), while the five modern keys the ticket was filed for are
#     graded 7.5–8.5. So `cgc_ladder_price`'s no-extrapolation refusal — a money
#     guard that must not be relaxed — rejects the book before any factor is
#     applied. Admitting moderns here without also gutting that guard is inert:
#     it fired ZERO times across the 8 modern books measured, including the very
#     book the ticket was filed for.
#
# See docs/solutions/best-practices/modern-cgc-proxy-factor-is-unmeasurable.md
# and TestModernCgcProxyStaysRefused in tests/test_fmv_runner.py.
_CGC_PROXY_VINTAGE_YEAR_CUTOFF = 2000

# A genuine slab listing names its certifier (CGC/CBCS) in the title. The
# graded pass drops the `-cgc -cbcs -graded -slab` exclusion, so its pool is a
# MIX of slab AND raw listings that merely carry a grade token ("… FN 6.0 …").
# Only certified-slab comps may seed the ladder: a raw copy blended in would
# drag the per-grade slab median DOWN, under-pricing the proxy (a too-low bid
# cap, or a false below-floor rejection). CGC/CBCS are unambiguous certifier
# names; "graded"/"slab" are deliberately NOT matched (raw listings say
# "ungraded"/"not graded", which would false-positive on a bare substring).
_SLAB_TITLE_RE = re.compile(r"\b(?:cgc|cbcs)\b", re.IGNORECASE)

# ─── BUI-921/961: the ampersand-joined multi-book graded lot ───────────────
#
# `Batman #227 CGC 4.0 OW Pages (1970) & Batman #232 CGC 6.0 White Pages
# (1971)` — two books, one price, one parsed grade. Every gate in front of it
# here is satisfied: ebay-sold-comps' `parse_grade` takes the FIRST grade
# (4.0), `_SLAB_TITLE_RE` above sees a certifier, and its `_LOT_RE` needs the
# two numeric members ADJACENT across the "&", where these are separated by
# each book's own grade, page quality and year. So a $1,399.99 two-book lot
# lands on the ladder's 4.0 rung, ABOVE the genuine 4.5 ($700), 5.5 ($899)
# and 6.0 ($900) rungs — and `fmv_math.monotonicity_violations` then refuses
# the WHOLE ladder as inverted. That is what made both graded tiers below go
# silent on Batman #227 (1970) across three runs on 2026-09-19: the
# graded-only second fetch fired and returned 12 slab comps, and every
# verdict was thrown away by one contaminated rung.
#
# BUI-921 re-stated the check here rather than importing it, because
# ebay-sold-comps at the time ran it only when `graded_target` was set (a
# certified TARGET), and the CGC-proxy/cross-check second pass is an
# `include_graded` pass on a RAW target, which never reached it. BUI-961
# closed that gap at the SOURCE — `sold_comps._run`'s `admits_graded` now
# covers an `include_graded` pass regardless of `graded_target`, and the
# BUI-524 inclusive tier's `route_slabs` pass too — so every comp this
# module ever sees under `"comps"`/`"slab_comps"` already had the lot (and
# the cross-title/store-variant guards) applied before it left
# ebay-sold-comps. The runner-side duplicate detector is removed; only the
# reporting fold (`_record_graded_pass`, below) remains — a graded pass that
# ran and found nothing usable must still say so in `queries_used`.


def _slab_comps_only(comps: list[dict]) -> list[dict]:
    """Keep only genuine CGC/CBCS slab comps of THIS book (grade + price +
    certifier in title). ebay-sold-comps' own `admits_graded`-gated guards
    (BUI-922/938/961) already dropped the ampersand multi-book lot and any
    cross-title/store-variant contamination before returning these comps —
    see the block comment above.

    BUI-993/BUI-998: `comps` here is the RAW pool of an `include_graded`-only
    fetch (the CGC-proxy rescue / cross-check tiers below). Before BUI-998,
    ebay-sold-comps only called `parse_slab_fields` (which sets
    `certifier`/`label`/`page_quality`) for a comp that its OWN `route_slabs`
    branch routes into `slab_comps` — a branch this include_graded-only call
    never reaches — so every comp this function selected arrived with none
    of those three fields, and `_comp_to_ledger_item` posted the RAW-market
    sentinels (`certifier='none'`/`label='universal'`/`page_quality='unknown'`)
    for comps that plainly named a certifier, and sometimes a label/page
    quality, in their own titles (comp 16410, BUI-993: `certifier='none'`
    stored for a genuine "CGC 6.5" sale).

    BUI-998 fixed this at the SOURCE instead of porting a second copy here:
    `sold_comps._run` (apps/ebay) now calls `parse_slab_fields` on every
    slab-titled comp regardless of `route_slabs`, so by the time a comp
    reaches this function it already carries all three fields. `label`/
    `page_quality` are corpus-tuned regex tables (`grade_tokens.py`, ~250
    lines) apps/fmv cannot import (it shells out to ebay-sold-comps, never
    imports it — CLAUDE.md's "FMV pipeline shells out across package
    boundaries") and must not duplicate, so there is no local fallback parse
    for those two. `certifier` keeps its own local regex stamp as a
    defensive floor only — via `setdefault`, so it never overrides a value
    ebay-sold-comps already set, and only fires if this ran against a stale
    ebay-sold-comps install that predates BUI-998 (apps/ebay and apps/fmv
    are deployed together, so this should be unreachable in practice; see
    BUI-27 on a stale wrapper shadowing the installed console script).
    """
    result = []
    for c in comps:
        if c.get("grade") is None or c.get("price") is None:
            continue
        m = _SLAB_TITLE_RE.search(c.get("title") or "")
        if not m:
            continue
        comp = dict(c)
        comp.setdefault("certifier", m.group(0).lower())
        result.append(comp)
    return result


def _record_graded_pass(row: dict, result: dict, ladder: list[dict]) -> None:
    """BUI-921: fold a graded-only SECOND fetch into the emitted row's own
    trail — its `queries_used` entries appended, its ladder merged into
    `slab_comps`.

    Both tiers below fetch a second time and then reported NOTHING about it:
    the pass's queries never reached `queries_used` and its slab comps never
    reached `slab_comps`, so an emitted row that HAD run a graded query was
    byte-indistinguishable from one that never did. That is what made BUI-921
    read as "the graded fetch never fires" when it fired every time and the
    ladder was being thrown away downstream — a diagnosis cost, paid on a
    money path, for a field that is pure reporting.

    `comp_count_total` is deliberately NOT bumped: BUI-143/`_is_fetch_error`
    reads it as the RAW pool's size, and this fold must not restate a graded
    pass's outcome as the raw pass's. Appending error-free graded queries to a
    non-empty trail can only make that predicate's `all(q.get("error"))` arm
    MORE false, so no such row changes its fetch-err classification. The one
    shape that COULD flip is an empty raw trail plus an all-error graded one,
    which would report a book whose raw fetch was fine as a provider outage —
    so that append is dropped rather than allowed to misclassify. It is
    unreachable today (ebay-sold-comps records a base-tier query whether it
    succeeds, errors, or is refused by the breaker, and a pass that recorded
    none carries `error`, which both tiers already exclude); the guard makes
    that structural instead of inherited.

    Merged, never replaced: a candidate may already carry a thin BUI-524
    ladder that was too small to reuse but was still genuinely observed (and
    already posted to the ledger by the primary pass). Deduped on
    `product_id` so a listing both passes saw is listed once.
    """
    prior_queries = row.get("queries_used") or []
    graded_queries = list(result.get("queries_used") or [])
    if (not prior_queries and graded_queries
            and all(q.get("error") for q in graded_queries)):
        graded_queries = []
    row["queries_used"] = list(prior_queries) + graded_queries
    fetched_ids = {c.get("product_id") for c in ladder if c.get("product_id")}
    prior = [c for c in (row.get("slab_comps") or [])
             if not c.get("product_id") or c["product_id"] not in fetched_ids]
    row["slab_comps"] = list(ladder) + prior


def _combine_comps_posted(current: bool | None, latest: bool | None) -> bool | None:
    """Fold one more `_post_comps` outcome into a book's running
    `comps_posted` state. Shared by `_apply_cgc_proxy_rescue` (BUI-674) and
    `_apply_cgc_cross_check` (BUI-676) — both can post a SECOND time for a
    book the primary pass in `_compute_and_upsert_one` already posted (or
    had nothing to post) once this run, so the field has to combine two
    outcomes, not just record the latest one.

    `False` always sticks: once ANY of a book's posts this run fails,
    `run()`'s summary (which counts `comps_posted is False` across
    `fresh_fmvs`) must keep seeing that — a later success must never paper
    over it. `True` upgrades only an untouched `None` (the primary pass had
    nothing to post, e.g. a genuine n=0 raw book) to record that SOMETHING
    was posted; it never clears a pre-existing `False`. `latest is None`
    (this call's `_post_comps` had nothing to post — `comps` and
    `slab_comps` both empty) leaves the running state untouched, since "no
    comps this observation" is not itself a failure."""
    if latest is False:
        return False
    if latest is True and current is not False:
        return True
    return current


def _is_unpriced_raw(result: dict) -> bool:
    """True if a fresh raw result produced no bid-able number and a numeric grade
    is known — the precondition for the CGC-proxy tier.

    Deliberately narrow: it fires ONLY on a book the raw pipeline could not price
    (n=0, too_sparse/one_sided/too_wide with no §7 interpolation). A book that
    got ANY number — a real range, or a §7 interpolated point — is excluded, so
    the proxy tier can never change a book the raw math already priced.

    BUI-536: also excludes ``source == "error"`` (a fetch-err row never even
    ran ``compute_fmv`` — its ``fmv`` is ``None``, which would otherwise satisfy
    ``fmv_high is None`` here just like a genuine thin-pool needs_manual book).
    Without this, a vintage fetch-err book would still be handed to the rescue
    tier's own second (graded-only) fetch — and, if THAT one happened to
    succeed, upserted via it, defeating BUI-536's "no upsert at all" guarantee
    through a side door the main fetch-err guard in
    ``_compute_and_upsert_one`` doesn't cover.

    BUI-663: excludes a ``ledger-advisory`` row for the same reason and one
    more. Such a row DID produce an ``fmv_high`` (so it would not reach the
    ``fmv_high is None`` test below anyway), but the exclusion is stated
    explicitly rather than relied on implicitly: the rescue's own second fetch
    ends in ``_upsert_fmv``, and a degraded row must never be written by any
    path (see ``_is_ledger_advisory``).
    """
    if result.get("source") == "error" or _is_ledger_advisory(result):
        return False
    fmv = result.get("fmv") or {}
    # BUI-930: and never a GRADED row. The rescue prices a RAW copy at ~0.5x
    # the slab ladder; handed a slab target it would price the slab at half of
    # itself. Stated here rather than relied on at the call site so every
    # future caller of this predicate inherits the exclusion.
    if fmv.get("graded"):
        return False
    grade = (result.get("input") or {}).get("grade")
    return (fmv.get("fmv_high") is None
            and not fmv.get("interpolated")
            and isinstance(grade, (int, float)))


def _is_vintage(result: dict) -> bool:
    """True if the book's cover year is known and pre-cutoff — the CGC-proxy
    factor is vintage-calibrated, so a modern (or year-unknown) book must not be
    priced off it. Conservative: a missing year means no proxy, not a proxy."""
    year = (result.get("input") or {}).get("year")
    return isinstance(year, (int, float)) and year < _CGC_PROXY_VINTAGE_YEAR_CUTOFF


def _apply_cgc_proxy_rescue(fresh_fmvs: dict[int, dict], books: list[dict], *,
                            server_url: str, force: bool) -> None:
    """BUI-348: re-price sparse-raw needs_manual books off the CGC slab ladder.

    Mutates ``fresh_fmvs`` in place. For each candidate (see ``_is_unpriced_raw``)
    it fetches a GRADED-only comp pool in one second batch pass, builds the slab
    ladder, and — when the ladder is trustworthy and clears the value floor
    (``fmv_math.cgc_proxy_fmv``) — replaces the result's ``fmv`` with a CGC-proxy
    band (MEDIUM-LOW, capped bid) and re-upserts it. A book whose ladder is too
    thin / cheap / out-of-range keeps its raw needs_manual result untouched.

    The graded fetch soft-fails (a provider outage on this second pass leaves the
    candidates as needs_manual rather than aborting an otherwise-complete run —
    the proxy tier is a best-effort rescue, never a hard dependency).

    BUI-674: the graded-only fetch above returns genuinely NEW comps the
    primary raw pass in ``_compute_and_upsert_one`` never saw (unlike the
    BUI-529 cross-check, which mostly re-upserts). Their SLAB-filtered subset
    (``_slab_comps_only``) is posted to the comps ledger as ``pool='slab'``
    for every candidate with a graded result — regardless of whether the
    ladder below is trustworthy enough to actually price the book — since a
    too-thin/non-monotonic ladder still means real comps were observed. The
    pass's non-slab comps are deliberately NEVER posted as ``pool='raw'``:
    they overlap ``product_id``s the primary pass already posted this run
    (BUI-658's once-per-book rule), and re-posting would inflate
    ``seen_count`` for a comp only actually observed once.
    """
    candidates = [idx for idx in fresh_fmvs
                  if _is_unpriced_raw(fresh_fmvs[idx])
                  and _is_vintage(fresh_fmvs[idx])]
    if not candidates:
        return

    # Second, graded-only pass. Thread _idx so _fetch_comps can round-trip a
    # _req_id and we map results back by identity, never position (BUI-174/187).
    # `books` is the raw batch (never carries _idx — _split_by_db_cache builds
    # separate _idx-tagged dicts), so we add _idx here rather than strip it.
    graded_books = [
        {**books[idx], "_idx": idx, "include_graded": True}
        for idx in candidates
    ]
    graded_results = _fetch_comps(graded_books, force=force, hard_fail=False)
    if graded_results is None:  # soft fetch failure — leave candidates as-is
        click.echo(
            "Note: CGC-proxy graded fetch failed; "
            f"{len(candidates)} book(s) left needs_manual.",
            err=True,
        )
        return

    by_id: dict[int, dict] = {}
    for r in graded_results:
        rid = (r.get("input") or {}).get("_req_id")
        if isinstance(rid, int):
            by_id[rid] = r

    for idx in candidates:
        result = by_id.get(idx)
        if result is None:
            continue  # no graded result for this book — leave needs_manual
        # BUI-535: this graded-only pass is its own separate ebay-sold-comps
        # subprocess invocation with its own fresh circuit breaker — it can
        # trip independently of the primary raw-pass breaker. OR it into the
        # book's flag (never clear an already-True flag from the primary
        # pass) so a trip on EITHER pass surfaces in the final result.
        if result.get("breaker_tripped"):
            fresh_fmvs[idx]["breaker_tripped"] = True
        graded_comps = _slab_comps_only(result.get("comps") or [])
        # BUI-921: report the pass on the row before anything below can
        # `continue` past it — a fetch that happened must say so even when
        # its ladder ends up unusable.
        _record_graded_pass(fresh_fmvs[idx], result, graded_comps)
        # BUI-674: post the slab comps this second fetch just observed, to
        # the SAME comic identity the primary raw pass already resolved
        # (`comic_id` is already on `fresh_fmvs[idx]` from that pass's
        # unconditional upsert, BUI-44 — real even for an n=0 raw book, and
        # unaffected by whether the ladder below prices this book). Posted
        # unconditionally on the proxy outcome: a too-thin/non-monotonic
        # ladder (`proxy is None` below) still means these comps were
        # genuinely observed and are worth recording. `comps=[]` — never the
        # pass's non-slab comps as `pool='raw'`; see this function's
        # docstring for why.
        rescue_posted = _post_comps(
            server_url, fresh_fmvs[idx].get("comic_id"), [], graded_comps,
        )
        # BUI-676: combine logic extracted to `_combine_comps_posted` once the
        # cross-check tier below needed the exact same fold — see its
        # docstring for the False-sticks / None-only-upgrades invariant.
        fresh_fmvs[idx]["comps_posted"] = _combine_comps_posted(
            fresh_fmvs[idx].get("comps_posted"), rescue_posted,
        )
        inp = fresh_fmvs[idx].get("input") or {}
        # BUI-980: the raw pass (_compute_and_upsert_one, before this rescue
        # tier ever ran) already computed the book's ungraded-market anchor
        # off the grade-less comps ITS fetch saw (fmv_math.ungraded_market_
        # anchor) — carried on fresh_fmvs[idx]["fmv"]["ungraded_anchor"] even
        # though that raw result ended up needs_manual (the anchor is
        # computed unconditionally, before any pricing/flag branch). Pass it
        # through rather than re-deriving it from this pass's GRADED-only
        # comps, which hold no grade-less prices to anchor from at all.
        raw_anchor = (fresh_fmvs[idx].get("fmv") or {}).get("ungraded_anchor")
        proxy = fmv_math.cgc_proxy_fmv(
            graded_comps, target_grade=inp["grade"],
            grade_confidence=inp.get("grade_confidence"),
            ungraded_anchor=raw_anchor,
        )
        if proxy is None:
            continue  # ladder too thin / cheap / non-monotonic / out of range
        # Match compute_fmv's post-processing: _build_notes reads first_party_count.
        proxy["first_party_count"] = 0
        # Re-upsert (soft): overwrite the n=0 stub row with the proxy band so the
        # persisted comic carries a real (proxy) price + "CGC proxy" notes. This
        # is the best-effort rescue tier, so a server blip on THIS write must not
        # abort a run whose raw results already succeeded (hard_fail=False). Only
        # promote the in-memory result to the proxy band AFTER a successful
        # write, so the emitted result never shows a price the DB doesn't hold.
        upserted = _upsert_fmv(server_url, inp, proxy, hard_fail=False)
        if upserted is None:
            click.echo(
                f"Note: CGC-proxy upsert failed for {inp.get('title')} "
                f"#{inp.get('issue')}; left needs_manual.",
                err=True,
            )
            continue
        comic_id, fmv_id = _extract_ids(upserted)
        fresh_fmvs[idx]["fmv"] = proxy
        fresh_fmvs[idx]["source"] = "cgc-proxy"
        # Refresh the persisted-row fields so the emitted result is consistent
        # with the proxy write (not the stale pre-proxy n=0 stub upsert).
        fresh_fmvs[idx]["db_row"] = upserted
        fresh_fmvs[idx]["comic_id"] = comic_id
        fresh_fmvs[idx]["fmv_id"] = fmv_id


# ─── Step 3c — Always-on vintage cross-check (BUI-529) ────────────────────────

def _is_thin_or_low_confidence_priced(result: dict) -> bool:
    """True for a book the raw math DID price, but thinly (BUI-529): the
    cross-check's ADDITIONAL candidate population beyond the rescue's
    unpriced-raw candidates (``_is_unpriced_raw``) — the worst real misses in
    the 2026-07-24 FMV review were exactly this shape: a confident-LOOKING
    priced number the raw pool was actually too thin to earn (Ghost Rider #3
    cleared 7.8x fmv_high, Moon Knight #12 5.3x, Thor #149 3.1x).

    Deliberately excludes:
      * an unpriced book (``fmv_high`` is None) — that's the rescue's job, so
        the two candidate sets never overlap.
      * an interpolated result — BUI-306 §7 is its own already-reduced-
        confidence tier with its own guards, out of scope here.
    """
    fmv = result.get("fmv") or {}
    if fmv.get("fmv_high") is None:
        return False
    if fmv.get("interpolated"):
        return False
    # BUI-930: a GRADED row IS the slab-derived price, so comparing it against
    # the slab ladder is comparing a number with itself. Same exclusion, same
    # reasoning as `cgc_proxy_fmv`'s own `cgc_cross_check: None`.
    if fmv.get("graded"):
        return False
    n = fmv.get("n")
    confidence = fmv.get("confidence")
    return (isinstance(n, (int, float)) and n < 5) or confidence == "LOW"


def _apply_cgc_cross_check(fresh_fmvs: dict[int, dict], books: list[dict], *,
                           server_url: str, force: bool) -> None:
    """BUI-529: flag a large raw-vs-slab divergence on a vintage book that DID
    price, but thinly (see ``_is_thin_or_low_confidence_priced``) — the
    always-on promotion of the BUI-348 rescue tier from unpriced-only to a
    validation cross-check.

    Mutates ``fresh_fmvs`` in place, setting ``fmv["cgc_cross_check"]`` — never
    ``fmv_low``/``fmv_high``/``max_bid``/``confidence``/``flag_reason``. This is
    a FLAG, never a re-price (see ``fmv_math.cgc_cross_check``'s docstring for
    why blending is out of scope): a cross-check that silently altered a
    number the raw math already priced would itself become a new mis-pricing
    vector, on a money path, with none of the rescue tier's own guards
    re-derived for a blend. Re-upserts (best-effort) so the divergence token
    reaches persisted ``fmv_notes`` for a downstream audit
    (``/comic:calibration-report`` and a human reviewer).

    Reuses the slab comps ebay-sold-comps' BUI-524 inclusive tier may already
    have fetched (``fresh_fmvs[idx]["slab_comps"]``) — zero extra provider spend
    in the common case where that tier already fired. Falls back to a
    dedicated graded-only fetch (mirroring ``_apply_cgc_proxy_rescue``'s own
    second pass) only for a candidate BUI-524 didn't already supply a
    sufficiently-sized ladder for (it didn't fire — raw pool wasn't thin at
    fetch time even though the final priced pool ended up thin/LOW-confidence
    — or it fired but found too few slab comps).

    A book already rescued by ``_apply_cgc_proxy_rescue`` (``source ==
    "cgc-proxy"``) is skipped — its price IS the slab ladder, so comparing it
    against itself is meaningless. This function must therefore run AFTER the
    rescue so it can see the promoted ``source``.

    BUI-663: a ``ledger-advisory`` row is skipped too, and that exclusion is
    load-bearing rather than cosmetic. A degraded row is priced (so
    ``_is_thin_or_low_confidence_priced`` would happily claim it — a ledger
    band is often exactly the thin/LOW shape this tier looks for) and it
    carries ``comic_id: None``, so the best-effort ``_upsert_fmv`` below would
    MINT a comics row and write the advisory band into the ``fmv`` table. That
    is precisely the leak BUI-663 must not have: the ``fmv`` table is where
    ``snipe-add``, the overlay's policy checks and the dashboard read prices,
    so a written advisory becomes a real bid cap on the next run.

    BUI-676: the dedicated graded-only fetch (the ``need_fetch`` branch below)
    is, exactly like ``_apply_cgc_proxy_rescue``'s own second pass, a fetch
    nothing has recorded yet — its slab-filtered subset is posted to the
    comps ledger as ``pool='slab'``, using the ``comic_id`` the primary pass
    already resolved (this tier's candidates all DID price — see
    ``_is_thin_or_low_confidence_priced`` — so that primary upsert always ran
    and returned one). The candidates that instead reuse BUI-524's
    already-fetched ``slab_comps`` (``have_ladder[idx] = slabs`` below) are
    NOT posted again here: those comps came off the SAME primary pass's
    ``result["slab_comps"]``, which ``_compute_and_upsert_one`` already
    posted — re-posting them would inflate ``seen_count`` for a comp only
    actually observed once. That is the whole split this tier turns on: the
    reused-ladder half is a re-observation, the fetched half is new.
    """
    candidates = [idx for idx in fresh_fmvs
                  if fresh_fmvs[idx].get("source") != "cgc-proxy"
                  and not _is_ledger_advisory(fresh_fmvs[idx])
                  and _is_vintage(fresh_fmvs[idx])
                  and _is_thin_or_low_confidence_priced(fresh_fmvs[idx])]
    if not candidates:
        return

    # Split by whether BUI-524's inclusive tier already supplied a usable
    # ladder — those candidates need no further fetch at all.
    have_ladder: dict[int, list[dict]] = {}
    need_fetch: list[int] = []
    for idx in candidates:
        # BUI-921/961: no runner-side lot-drop needed here — `slab_comps`
        # came off the primary pass's BUI-524 inclusive tier, whose
        # `route_slabs=True` fetch is now `admits_graded`-gated in
        # ebay-sold-comps itself (BUI-961), so a lot (or a cross-title/
        # store-variant comp) was already excluded before it was ever
        # stored on `fresh_fmvs[idx]["slab_comps"]`. A candidate whose
        # BUI-524 slabs fall below the trust floor still correctly falls
        # through to the dedicated fetch below, exactly as it would have
        # had that tier found too few slab comps to begin with.
        slabs = fresh_fmvs[idx].get("slab_comps") or []
        if len(slabs) >= fmv_math.CGC_PROXY_MIN_LADDER_COMPS:
            have_ladder[idx] = slabs
        else:
            need_fetch.append(idx)

    if need_fetch:
        graded_books = [
            {**books[idx], "_idx": idx, "include_graded": True}
            for idx in need_fetch
        ]
        graded_results = _fetch_comps(graded_books, force=force, hard_fail=False)
        if graded_results is None:  # soft fetch failure — leave un-cross-checked
            click.echo(
                "Note: CGC cross-check graded fetch failed; "
                f"{len(need_fetch)} book(s) left un-cross-checked.",
                err=True,
            )
            graded_results = []
        by_id: dict[int, dict] = {}
        for r in graded_results:
            rid = (r.get("input") or {}).get("_req_id")
            if isinstance(rid, int):
                by_id[rid] = r
        for idx in need_fetch:
            result = by_id.get(idx)
            if result is not None:
                have_ladder[idx] = _slab_comps_only(result.get("comps") or [])
                # BUI-921: same reporting fold as the rescue tier above — the
                # pass's queries and ladder land on the emitted row whether or
                # not `check` below produces a verdict.
                _record_graded_pass(fresh_fmvs[idx], result, have_ladder[idx])
                # BUI-676: this second, graded-only fetch just observed comps
                # nothing has posted before — post the slab-filtered subset
                # to the SAME comic identity the primary raw pass already
                # resolved (`comic_id` is already on `fresh_fmvs[idx]` from
                # that pass's BUI-44 unconditional upsert; unlike the rescue's
                # unpriced-raw candidates, this tier's candidates all DID
                # price, so that upsert is guaranteed to have run and
                # returned one — see this function's docstring). `comps=[]`
                # — never this pass's non-slab comps as `pool='raw'`; they
                # overlap `product_id`s the primary pass already posted this
                # run (BUI-658's once-per-book rule). Posted unconditionally
                # on whether `check` below ends up non-None: a ladder too
                # untrustworthy to FLAG a divergence still means these comps
                # were genuinely observed.
                cross_check_posted = _post_comps(
                    server_url, fresh_fmvs[idx].get("comic_id"), [],
                    have_ladder[idx],
                )
                fresh_fmvs[idx]["comps_posted"] = _combine_comps_posted(
                    fresh_fmvs[idx].get("comps_posted"), cross_check_posted,
                )
                # BUI-535: same rationale as _apply_cgc_proxy_rescue — this is
                # its own separate ebay-sold-comps subprocess/breaker, OR it
                # into the book's flag rather than overwrite.
                if result.get("breaker_tripped"):
                    fresh_fmvs[idx]["breaker_tripped"] = True

    for idx, graded_comps in have_ladder.items():
        inp = fresh_fmvs[idx].get("input") or {}
        fmv = fresh_fmvs[idx]["fmv"]
        check = fmv_math.cgc_cross_check(
            graded_comps, target_grade=inp["grade"],
            raw_median=fmv.get("median"),
        )
        if check is None:
            continue  # ladder untrustworthy for a comparison — nothing to flag
        fmv["cgc_cross_check"] = check
        # Best-effort re-upsert: the divergence token is informational only
        # (never changes fmv_low/high/max_bid/confidence), so a write failure
        # here must not abort a run whose price already succeeded.
        upserted = _upsert_fmv(server_url, inp, fmv, hard_fail=False)
        if upserted is None:
            click.echo(
                f"Note: CGC cross-check notes update failed for "
                f"{inp.get('title')} #{inp.get('issue')}; divergence flag "
                "kept in-memory only.",
                err=True,
            )
            continue
        fresh_fmvs[idx]["db_row"] = upserted


def _extract_ids(row: dict | None) -> tuple[int | None, int | None]:
    """Pull comic_id and fmv_id from a /api/comics response.

    Old server versions return only the comics row (no fmv_id) — surface None
    rather than fail, so the orchestrator can still proceed without IDs.
    """
    if not row:
        return None, None
    return row.get("comic_id"), row.get("fmv_id")


class _UpsertRejected(Exception):
    """BUI-639: the comics-server write returned 422 — a PERMANENT, per-item
    rejection (e.g. BUI-625's write boundary refusing to mint a multi-issue
    lot listing as its first issue), not a transient/infrastructure failure.
    Retrying it or aborting the WHOLE run buys nothing, so `_post_json` raises
    this instead of the usual `sys.exit(1)` when `hard_fail=True`. The one
    call site that cares — `_compute_and_upsert_one`'s primary write, called
    with the `hard_fail=True` default — catches it and skips just this book,
    so the rest of the batch keeps pricing normally.

    Deliberately only raised when `hard_fail=True`. A `hard_fail=False` caller
    (the BUI-348 proxy re-upsert, the BUI-529 cross-check note update) already
    treats ANY write failure — 422 included — as a soft `None` return it
    handles correctly on its own, so that path is left untouched here.
    """


# BUI-1085: the no-write ("probe") mode, set per process by `run(probe=True)`.
# A probe fetches comps and prices exactly like a normal run but writes
# NOTHING to the comics server, so an orchestrator can price a book at grades
# nobody confirmed (the /comic:buy decision-sensitivity gate probes both ends
# of a grader's range) without storing those prices. Enforced centrally:
# `_post_json` (every upsert and ledger post goes through it) returns a
# synthetic echo instead of POSTing, and the three direct `requests.post`
# sites (heartbeat, exclusion stamps, slab-watch heartbeat) check the flag
# themselves. Reads are untouched, so the DB-cache split and the hand-priced
# guard behave as on a normal run; the cache is NOT bypassed, because its
# lookup already matches the exact grade (a row for another grade can never
# satisfy a probe) and `--force` still skips it.
_PROBE_MODE = False


def _post_json(url: str, body: dict, *, what: str,
               hard_fail: bool = True) -> dict | None:
    """POST JSON and return the parsed response, failing LOUD (BUI-186 / R11).

    A timeout, connection error, or non-2xx aborts the run with a clear message
    rather than returning None and letting the pipeline proceed on missing data:
    an un-persisted FMV silently breaks the downstream snipe-add FMV link (the
    book is priced but never linked, and verify reports it missing).

    BUI-639: a 422 is carved out of that default. It is the write boundary's
    PERMANENT, per-item rejection of THIS book (e.g. BUI-625 refusing to mint
    a multi-issue lot listing as its first issue) — never transient, so
    aborting the whole batch over one already-fully-explained book buys
    nothing. Under `hard_fail=True` this raises `_UpsertRejected` instead of
    exiting; every OTHER failure (5xx, connection errors, timeouts, and any
    non-422 4xx) still keeps the BUI-186 fail-loud `sys.exit(1)` — the
    reasoning there is unchanged, only 422 is different in kind.

    ``hard_fail=False`` (the BUI-348 proxy re-upsert / BUI-529 cross-check):
    return None on ANY failure — 422 included — instead of aborting or
    raising, so a server blip (or rejection) on a best-effort write leaves the
    book at its already-persisted result rather than nuking a run whose
    primary writes all succeeded. The caller must then NOT promote the
    in-memory result to a price the DB doesn't hold.

    BUI-1085: under `_PROBE_MODE` nothing is POSTed. The synthetic return
    echoes the body (so `_upsert_fmv`'s certifier-echo check still passes)
    and carries NO `comic_id`/`fmv_id`, which is the truth: nothing was
    stored, so nothing exists to link a snipe to.
    """
    if _PROBE_MODE:
        return dict(body)
    try:
        resp = requests.post(url, json=body, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        click.echo(f"Error: {what} failed (POST {url}): {e}", err=True)
        if status == 422 and hard_fail:
            detail = None
            if e.response is not None:
                try:
                    body_json = e.response.json()
                    if isinstance(body_json, dict):
                        detail = body_json.get("detail")
                except ValueError:
                    pass
                if detail is None:
                    detail = e.response.text
            raise _UpsertRejected(detail or str(e)) from e
        if hard_fail:
            sys.exit(1)
        return None
    except requests.RequestException as e:
        click.echo(f"Error: {what} failed (POST {url}): {e}", err=True)
        if hard_fail:
            sys.exit(1)
        return None


def _median_bid_eligible(fmv: dict) -> bool:
    """True for a priced RAW DIRECT fmv dict (BUI-1219): the only rows whose
    median and bid tier are persisted for the median-anchored cap. Excludes
    graded, CGC-proxy, interpolated, ceiling, ledger-advisory, and flagged
    rows, whose caps all ride their own rule."""
    return (not fmv.get("graded") and not fmv.get("cgc_proxy")
            and not fmv.get("interpolated")
            and not fmv.get("ledger_advisory")
            and fmv.get("pricing_basis") in (None, "direct")
            and fmv.get("flag_reason") is None
            and fmv.get("fmv_low") is not None
            and fmv.get("median") is not None
            and fmv.get("bid_tier") in fmv_math.BID_TIERS)


def _upsert_fmv(server_url: str, inp: dict, fmv: dict,
                hard_fail: bool = True) -> dict | None:
    """POST /api/comics with the computed FMV. Returns the row JSON, or aborts
    the run on a failed call (BUI-186) rather than silently returning None.

    ``hard_fail=False`` propagates to ``_post_json`` for the best-effort proxy
    re-upsert (returns None on failure instead of ``sys.exit``).

    BUI-639: under the default ``hard_fail=True``, a 422 (permanent per-item
    rejection) propagates as ``_UpsertRejected`` instead of exiting — see
    ``_post_json``. The caller (``_compute_and_upsert_one``) does not catch
    it either; it is meant to bubble all the way to `run()`'s per-book loop,
    which turns it into a skip rather than a crash."""
    # BUI-712: post the BUI-522 ungraded anchor as structured fields ALONGSIDE
    # the existing `ungraded_anchor=$X (nN raw)` fmv_notes token (_build_notes
    # above still writes it — nothing here replaces that, it's a separate,
    # human-readable trace). None when this fetch produced no grade-less comps
    # (or on a cache-reused row, where the raw comps aren't persisted so the
    # anchor can't be reconstructed — see _fmv_from_db_row) → server stores
    # NULL, and the dashboard degrades to `—`, same as today.
    anchor = fmv.get("ungraded_anchor")
    body = {
        "title": inp["title"],
        "issue": str(inp["issue"]),
        "year": inp.get("year"),
        "grade": inp.get("grade"),
        "fmv_low": fmv["fmv_low"],
        "fmv_high": fmv["fmv_high"],
        "fmv_comps": fmv["n"],
        "fmv_confidence": _confidence_to_db_label(fmv["confidence"]),
        "fmv_notes": _build_notes(fmv),
        # BUI-132: post the needs_manual reason as a structured column (not just
        # the `manual_review=<reason>` notes token) so /comic:verify can verdict
        # `needs_manual` and the upsert clears any stale price on a flagged book.
        # None for an auto-priced book → server stores NULL (not flagged) and, on
        # a re-price, clears any prior flag.
        "fmv_flag_reason": fmv.get("flag_reason"),
        "fmv_ungraded_anchor": anchor["median"] if anchor else None,
        "fmv_ungraded_anchor_n": anchor["n"] if anchor else None,
        # BUI-769: every number this function posts was computed by the pool,
        # so claim it as such. Posted unconditionally, and that is safe in both
        # directions:
        #   - A default run can only reach this line for a book the hand-priced
        #     guard did NOT protect, i.e. a machine row — the claim is true.
        #   - A --force run reaching it has already found, and echoed, the hand
        #     notes it is licensed to overwrite (BUI-533). Demoting the claim
        #     alongside the number it describes is what keeps --force
        #     idempotent; leaving 'hand' behind on a machine-computed band
        #     would make every later default run skip a row nobody hand-priced.
        # An older comics-server build ignores this field (pydantic drops
        # unknown keys), so a deploy-order skew degrades to today's behavior
        # rather than 422-ing the whole upsert.
        "fmv_provenance": _PROVENANCE_MACHINE,
    }
    # BUI-930: the rest of the row IDENTITY, plus the basis the number was
    # arrived at on. Sent only for a GRADED row, for two reasons. (1) A raw
    # row's values are exactly the server-side defaults, so posting them would
    # change request bytes without changing a stored value. (2) `pricing_basis`
    # is DERIVED server-side from the notes tokens when the field is omitted
    # (plan KTD "Pricing basis is a column"), which is what keeps a raw row
    # written by an older client during the deploy window from losing its
    # haircut — sending our own guess would override that derivation with a
    # duplicate of it.
    if fmv.get("graded"):
        body["certifier"] = fmv.get("certifier") or _RAW_CERTIFIER
        body["label"] = fmv.get("label") or _RAW_LABEL
        body["pricing_basis"] = fmv.get("pricing_basis")
        # BUI-1242: the pre-widening band top `max_bid` rides. `fmv_high` is
        # the PUBLISHED (widened) band, so without this a cache hit would bid
        # off the widened high. None on a refused row.
        body["fmv_bid_high"] = fmv.get("bid_high")
    elif fmv.get("pricing_basis") == _CEILING_BASIS:
        # BUI-1028: a refused raw row's bid cap. Stays FLAGGED with
        # fmv_low/fmv_high null (a cap in `fmv_high` would be read as a fair
        # value by every calibration/accuracy/dashboard reader); the server
        # stores it in its own `ceiling_cap` column. An older server 422s the
        # unknown basis, which `_apply_ceiling_cap` treats as "left refused".
        body["pricing_basis"] = _CEILING_BASIS
        body["fmv_ceiling_cap"] = fmv["ceiling_cap"]
    elif _median_bid_eligible(fmv):
        # BUI-1219: the median and five-tier bid tier a cache hit and the
        # overlay's recomputed_cap check re-derive the median-anchored cap
        # from. Raw direct rows only; every other row posts neither, and the
        # server stores NULL, which keeps today's factor x fmv_high rule.
        # An older server ignores both fields (pydantic drops unknown keys),
        # so its rows also stay on today's rule: deploy the server first.
        body["fmv_median"] = fmv.get("median")
        body["fmv_bid_tier"] = fmv.get("bid_tier")
    if inp.get("locg_id"):
        body["locg_id"] = inp["locg_id"]
    if inp.get("locg_variant_id"):
        body["locg_variant_id"] = inp["locg_variant_id"]
    if inp.get("variant"):
        # BUI-28: variant is part of the comic identity, so base vs Newsstand
        # (etc.) get distinct comic_ids instead of being conflated.
        body["variant"] = inp["variant"]

    row = _post_json(
        f"{server_url}/api/comics",
        body,
        what=f"FMV upsert for {inp.get('title')} #{inp.get('issue')}",
        hard_fail=hard_fail,
    )
    # BUI-930: the response echo, as the SECOND check and never the gate. The
    # gate is `_probe_certifier_support`, which runs before any lookup — by the
    # time a response could tell us the server dropped `certifier`, the slab's
    # price would already have been written onto the RAW row. So reaching this
    # branch means the probe passed and the server then failed to echo, which
    # is not a state this code can reason about; it refuses to hand back a
    # comic_id/fmv_id a slab bid could be linked to.
    if fmv.get("graded") and row is not None:
        echoed = (_identity_token(row.get("certifier"), "")
                  if "certifier" in row else None)
        if echoed != body["certifier"]:
            raise _UpsertRejected(
                "the comics server did not echo the certifier this price was "
                f"written at (sent {body['certifier']!r}, got {echoed!r}) "
                "even though the run-level certifier probe passed. This price "
                "may have landed on the RAW row for this book and grade. Not "
                "linking it: re-check the server build "
                "(./scripts/deploy.sh) and the row at this grade by hand."
            )
    return row


# ─── Step 3d — comps ledger POST (BUI-658) ────────────────────────────────────

# The `CompItem` fields (`gixen_overlay.models`) a parsed comp already carries
# verbatim: `product_id`/`title`/`price`/`sold_date`/`grade`/`buying_format`/
# `link` from `parse_comp`/`parse_comp_sold_comps`, plus `provider`/`tier`/
# `query`/`from_cache`/`observed_at` stamped on at parse time by BUI-657/KTD6.
# `pool`/`provenance` are NOT in here — this function adds those itself, since
# they depend on which list (`comps` vs `slab_comps`) a given comp came from,
# not on anything the comp carries.
# BUI-930 adds the slab comp's own identity (`certifier`/`label`/
# `page_quality`), parsed by `sold_comps.parse_slab_fields` at fetch time.
# A RAW comp carries none of them, so `.get()` yields None and `CompItem`'s
# `mode="before"` validators normalize that to the raw sentinels
# ('none'/'universal'/'unknown') — which is why they can be listed
# unconditionally instead of per-pool.
# BUI-1234 adds `best_offer`, so a ledger re-read prices a best-offer comp at
# the accepted basis too. An older server ignores the unknown key (pydantic's
# default `extra='ignore'`), so this client is safe to run ahead of it.
_COMP_LEDGER_FIELDS = (
    "product_id", "title", "price", "sold_date", "grade", "buying_format",
    "link", "query", "tier", "from_cache", "observed_at", "provider",
    "certifier", "label", "page_quality", "best_offer", "seller", "shipping",
)


def _observed_at_iso(value: object) -> str | None:
    """Render BUI-657's `observed_at` stamp as an ISO-8601 UTC string (BUI-673).

    BUI-657 stamps `observed_at` as a raw epoch **float** — `time.time()` on a
    live fetch, `st_mtime` on a cache hit — which is the natural in-process
    representation but NOT the wire type. `CompItem.observed_at` is
    `str | None`, and pydantic v2 does not coerce float to str, so posting the
    float verbatim 422s and the server discards the WHOLE batch. BUI-658
    shipped exactly that: every comps post failed, on every book.

    ISO-8601 UTC rather than `str(float)`, which would also validate: the
    column sits beside `first_seen_at`/`last_seen_at` (both ISO) and under
    `idx_comps_observed`, where lexical order must match chronological order.
    BUI-661's backfill already emits ISO, so `str(float)` here would leave one
    column holding two incompatible encodings that neither sorts nor parses
    as a unit.

    Anything that is neither numeric nor a string becomes None rather than
    raising — `observed_at` is optional provenance metadata, and losing it on
    one comp must never cost the batch the comp itself. A string is passed
    through untouched on the assumption it is already ISO; nothing in the live
    path produces one today, so this is defensive rather than load-bearing.
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def _comp_to_ledger_item(comp: dict, *, pool: str) -> dict:
    """Project one parsed comp onto the `POST /api/comics/comps` `CompItem`
    shape (BUI-658).

    Explicit field selection, not `**comp` — a future field added to the
    parsed-comp shape upstream (`apps/ebay`) must not silently ride along into
    this cross-package HTTP contract unreviewed. `models.py:8-25` documents
    exactly this risk: apps/fmv is not a workspace member, so a producer-side
    mistake here cannot fail to compile, only 422 at runtime (BUI-588's
    failure mode). `provenance="live"` unconditionally: comic-fmv always runs
    live against fresh (or cached-this-run) provider responses — the
    `backfill-cache`/`backfill-capture` provenances belong to the separate
    backfill script (BUI-661), which is not this code path.
    """
    item = {field: comp.get(field) for field in _COMP_LEDGER_FIELDS}
    item["observed_at"] = _observed_at_iso(item["observed_at"])
    item["pool"] = pool
    item["provenance"] = "live"
    return item


def _post_comps(server_url: str, comic_id: int | None,
                comps: list[dict], slab_comps: list[dict]) -> bool | None:
    """POST one book's raw + slab comps to the comps ledger (BUI-658, tier 1
    of the comps-data-flywheel plan, `POST /api/comics/comps`).

    FAILURE-PATH DECISION (KTD5): this degrades LOUDLY rather than failing
    the run. It never raises and never changes the book's priced number,
    `comic_id`/`fmv_id`, or comic-fmv's exit code — a market-data ledger write
    is strictly secondary to pricing the book in front of the operator right
    now. Concretely this means calling `_post_json(..., hard_fail=False)`,
    which already implements exactly this soft-fail shape (log to stderr,
    return None, never sys.exit/raise) for every other best-effort write in
    this module (the BUI-348 proxy re-upsert, the BUI-529 cross-check
    re-upsert) — reused rather than re-implemented so this ledger post can't
    drift from that established contract.
    "Non-fatal" does not mean "invisible", though (KTD5's other half): the
    caller (`_compute_and_upsert_one`) threads this function's return value
    onto the book's result as `comps_posted`, and `run()`'s summary counts
    every `False` and prints a line whenever that count is non-zero — so a
    run cannot end looking clean while its comps went nowhere. An unrecognized
    `pool`/`provenance` value 422s the WHOLE batch before anything is written
    (`CompItem`'s closed-vocabulary validators) and lands in
    `rejected_writes` for free via `LedgerRoute` — this function does not need
    to duplicate that visibility, only surface that ITS post failed.

    Returns:
      - `True`  — the POST landed (2xx).
      - `False` — the POST was attempted and failed (transport error, 4xx,
        5xx, or an unparseable response) — `_post_json` already logged it.
      - `None`  — there was nothing to post (`comps` and `slab_comps` both
        empty). Distinct from `False` on purpose: the endpoint 422s an empty
        `comps` list, and a book with zero comps this observation is a real,
        non-error state (e.g. a genuine n=0 book, BUI-44), not a ledger
        failure — counting it as one would make the failure count noisy and
        untrustworthy.

    The whole body is wrapped in a broad except: `_post_json` already turns
    every REQUEST-level failure into `False`, but building `items` itself
    (`_comp_to_ledger_item` calling `.get()` on each entry) would raise on a
    malformed comp — e.g. a `None` entry, or one that isn't a dict — reaching
    this function. That is exactly the per-book-crash-reads-as-clean-n=0
    failure class this codebase has already been burned by (BUI-565/570), and
    the caller (`_compute_and_upsert_one` → `run()`'s per-book loop) does NOT
    catch a bare exception here the way it catches `_UpsertRejected` — an
    uncaught crash in this best-effort write would take down the ENTIRE
    batch, not just this book's ledger post. Same broad-except convention as
    `sentinel_probe._safe_check` / `sold_comps.py`'s per-book boundaries.
    """
    try:
        items = (
            [_comp_to_ledger_item(c, pool="raw") for c in comps] +
            [_comp_to_ledger_item(c, pool="slab") for c in slab_comps]
        )
        if not items:
            return None
        result = _post_json(
            f"{server_url}/api/comics/comps",
            {"comic_id": comic_id, "comps": items},
            what=f"comps ledger POST ({len(items)} comp(s), comic_id={comic_id})",
            hard_fail=False,
        )
        return result is not None
    except Exception as e:  # noqa: BLE001 — see docstring: must not crash the run
        click.echo(
            f"Warning: comps ledger POST failed unexpectedly for "
            f"comic_id={comic_id} (malformed comp data, not a network "
            f"failure): {e!r}",
            err=True,
        )
        return False


# BUI-947: set once, for the whole process, the first time
# `POST /api/comics/comps/exclude` 404s. The endpoint either exists on the
# server or it does not; re-asking once per book for a 50-book batch would
# print 50 identical "Error: ... 404" lines about one fact already known
# after the first. Deliberately NOT set for any other failure — a timeout or
# a 5xx is transient, and silencing the rest of the run over one blip is how
# a real outage goes unnoticed.
_COMPS_EXCLUDE_UNSUPPORTED = False


def _post_comps_exclusions(server_url: str, dropped_rows: list[dict],
                           dropped_ids: list[dict]) -> int:
    """Stamp the ledger rows this run's graded guards dropped (BUI-947).

    BUI-946 filters a guard-dropped ledger row out of THIS run's pool, in
    memory. That fixes the run and nothing else: the same row is still on
    file, still un-stamped, and re-enters the next run's pool — including one
    where the listing has aged past the provider's ~90-day sold window, so no
    fetch will ever report it again and BUI-946's filter can never fire for it
    twice. This makes the drop durable by posting it to the server.

    `dropped_rows` — the LEDGER rows (from `_fetch_ledger_comps`) that BUI-946
    just excluded. Posting these rather than the raw guard output is what
    keeps the stamp honest: a guard-dropped live comp with no stored copy has
    nothing to stamp, and posting its id anyway would only fill `not_found`.
    `dropped_ids` — the fetch's own `[{product_id, code}]` list, read ONLY to
    recover which code goes with which id.

    `comic_id` comes from the rows themselves, not from the pricing path's own
    upsert. It has to: the upsert has not run yet at this point, and the rows
    were served BY comic_id, so their value is the server's own answer for
    this book. A set with anything other than exactly one non-null id means
    the read straddled books (or returned identity-free rows) and nothing is
    posted — stamping the wrong book's pool is worse than not stamping.

    One call per CODE, because the endpoint stamps one reason at a time.

    FAIL-SOFT, and strictly so: pricing must never fail because stamping
    failed. A 404 (a server older than this ticket) disables further attempts
    for the process after one explanatory line; any other error is reported
    for that book and the run continues. Returns the number of rows the server
    says it stamped, 0 for every failure and for nothing-to-do.
    """
    global _COMPS_EXCLUDE_UNSUPPORTED
    if not dropped_rows or _COMPS_EXCLUDE_UNSUPPORTED:
        return 0
    try:
        code_by_id = {
            str(d["product_id"]): d["code"]
            for d in dropped_ids
            if isinstance(d, dict) and d.get("product_id") not in (None, "")
            and d.get("code")
        }
        comic_ids = {r.get("comic_id") for r in dropped_rows}
        comic_ids.discard(None)
        if len(comic_ids) != 1:
            click.echo(
                "Warning: skipping the BUI-947 exclusion stamp — the "
                f"{len(dropped_rows)} dropped ledger row(s) carry "
                f"{len(comic_ids)} distinct comic_id(s), so there is no one "
                "book to stamp. The rows stay in the ledger unstamped.",
                err=True,
            )
            return 0
        comic_id = comic_ids.pop()

        ids_by_code: dict[str, list[str]] = {}
        for row in dropped_rows:
            pid = str(row["product_id"])
            code = code_by_id.get(pid)
            if code is None:
                continue
            ids_by_code.setdefault(code, []).append(pid)

        if _PROBE_MODE:
            # BUI-1085: no-write mode. Report what WOULD be stamped so the
            # run-level "dropped N, stamped M" warning does not fire falsely.
            return sum(len(p) for p in ids_by_code.values())

        stamped = 0
        for code, pids in sorted(ids_by_code.items()):
            try:
                resp = requests.post(
                    f"{server_url}/api/comics/comps/exclude",
                    json={"comic_id": comic_id, "product_ids": pids,
                          "code": code},
                    timeout=15,
                )
            except requests.RequestException as e:
                click.echo(
                    f"Warning: comps exclusion stamp failed for comic_id="
                    f"{comic_id} code={code}: {e!r}. The row(s) stay in the "
                    "ledger unstamped; pricing is unaffected.",
                    err=True,
                )
                return stamped
            if resp.status_code == 404:
                _COMPS_EXCLUDE_UNSUPPORTED = True
                click.echo(
                    "Note: this comics server has no "
                    "POST /api/comics/comps/exclude (BUI-947) — guard-dropped "
                    "ledger rows will NOT be stamped for the rest of this "
                    "run. Pricing is unaffected (BUI-946 still filters them "
                    "in memory); deploy the server to make the drops "
                    "durable.",
                    err=True,
                )
                return stamped
            if not resp.ok:
                click.echo(
                    f"Warning: comps exclusion stamp failed for comic_id="
                    f"{comic_id} code={code}: HTTP {resp.status_code}. The "
                    "row(s) stay in the ledger unstamped; pricing is "
                    "unaffected.",
                    err=True,
                )
                return stamped
            try:
                stamped += int((resp.json() or {}).get("stamped") or 0)
            except ValueError:
                # 2xx with an unparseable body: the stamp probably landed,
                # but this count must never overstate what the server
                # confirmed, so it is not credited.
                pass
        return stamped
    except Exception as e:  # noqa: BLE001 — must not crash the run; see docstring
        click.echo(
            f"Warning: comps exclusion stamp failed unexpectedly: {e!r}. "
            "Pricing is unaffected.",
            err=True,
        )
        return 0


def _confidence_to_db_label(label: str) -> str:
    """The DB schema constrains fmv_confidence to {'high','medium','low'}.
    Collapse the finer-grained label set onto that."""
    if label == "HIGH":
        return "high"
    if label in {"MEDIUM-HIGH", "MEDIUM"}:
        return "medium"
    return "low"  # MEDIUM-LOW and LOW


def _graded_punt_evidence_tokens(fmv: dict) -> list[str]:
    """`key=value` evidence tokens for a REFUSED graded row (BUI-940).

    Shared by `_graded_note_parts` (joined into `fmv_notes` with the rest of
    the ` | `-separated tokens) and `_print_table` (joined into the FMV
    cell), so the two surfaces can never disagree about what evidence a
    punted row carries. `flag_reason` is only ever set on a refusal — a
    priced row (`_graded_direct`/the priced branch of `_graded_ladder`)
    never passes it — so this only fires there; it never duplicates the
    `exact_grade_sales=`/`slab_ladder=` tokens a priced ladder row already
    gets. Either piece of evidence may be absent: `graded_punt`'s pre-fetch
    refusals (`label_*`, `certifier_other`) never fetched comps, so there is
    no exact sale and no rung to report — this returns `[]` for those.
    """
    if not fmv.get("flag_reason"):
        return []
    tokens: list[str] = []
    exact_detail = fmv.get("exact_sales_detail") or []
    if exact_detail:
        tokens.append(
            "exact=" + ",".join(
                f"${s['price']:g}@{s['sold_date']}" for s in exact_detail))
    nearest = fmv.get("nearest_rungs") or {}
    for side in ("below", "above"):
        rung = nearest.get(side)
        if rung:
            tokens.append(
                f"{side}={rung['grade']:g}:${rung['median']:g} "
                f"n{rung['n']:g}")
    return tokens


def _graded_note_parts(fmv: dict) -> list[str]:
    """The `fmv_notes` tokens unique to a graded (slab) row (BUI-930).

    Everything a human needs to audit a four-figure slab cap without the
    pool: which market it was priced in, how (`basis=`), what the ladder
    looked like, and — the one that matters most — what became of a lone sale
    at the exact grade. On a `ladder` row that sale was SEEN and deliberately
    not used as the price; on a `lone_sale` row (BUI-952) it IS the price, and
    the token names the bracket that admitted it. The two read differently on
    purpose: the distinction is the haircut, 0.60 against 0.70.
    """
    parts = [f"certifier={fmv.get('certifier')}",
             f"label={fmv.get('label')}"]
    basis = fmv.get("pricing_basis")
    if basis:
        parts.append(f"basis={basis}")
    pq = fmv.get("page_quality")
    if pq:
        # BUI-939: two distinct fallback reasons share the one boolean —
        # name which one fired so an auditor can tell "there weren't enough
        # same-quality comps" apart from "there were, and the exact bucket
        # was scoped to them, but the price is a ladder point off every
        # quality's rungs."
        #
        # BUI-957 reworded the second: it used to read "same-quality pool too
        # thin for the ladder; widened to all qualities", which described
        # BUI-939's conditional widen. BUI-937 made the ladder read every
        # quality unconditionally, so nothing was ever too thin and nothing
        # was widened — the row simply did not price from its scoped bucket.
        pq_note = ""
        if fmv.get("page_quality_fallback"):
            _pq_reason = fmv.get("page_quality_fallback_reason")
            pq_note = (" (exact bucket scoped to same-quality but unpriced; "
                       "ladder rungs read every quality)"
                       if _pq_reason == "ladder_reads_all_qualities"
                       # BUI-1204: also fires on a ONE-sale scoped bucket,
                       # so "fewer than two", not "no".
                       else " (fewer than two same-quality sales at the "
                            "target grade; exact bucket read every page "
                            "quality)"
                       if _pq_reason == "exact_any_page_quality"
                       else " (no 2+ same-quality comps; pooled all qualities)")
        parts.append(f"page_quality={pq}{pq_note}")
    # All three count the same population from different points on the way in:
    # `live=`/`ledger=` are the two SOURCES as fetched, `slab_pool=` what
    # survived the merge, the dedupe and the age filter — and the
    # `undated_dropped=`/`stale_dropped=` tokens right below account for the
    # difference. BUI-957 is why that reconciles at all: `pool_n` on a
    # page-quality-scoped `direct` row used to report the SCOPED subset, a
    # different kind of number entirely, printing e.g. `slab_pool=2 (live=5
    # ledger=0)` — a pool smaller than one of its own sources, with no drop
    # token to explain it. `fmv_math` owns that fix (see `_graded_result`'s
    # note on the key); nothing is corrected here, and nothing may be — a
    # reader reconstructing the pool at this layer would be guessing.
    pool_n = fmv.get("pool_n")
    if pool_n is not None:
        parts.append(
            f"slab_pool={pool_n} (live={fmv.get('live_slab_count', 0)} "
            f"ledger={fmv.get('ledger_slab_count', 0)}"
            # BUI-1282: a count only, so the sources still add up to the
            # pool; no PC sale row or price is ever written to the server.
            + (f" pc={fmv['pc_slab_count']}" if fmv.get("pc_slab_count") else "")
            + ")")
    for key, token in (("pool_undated_dropped", "undated_dropped"),
                       ("pool_stale_dropped", "stale_dropped"),
                       ("printing_dropped", "printing_dropped"),
                       ("printing_unverified", "printing_unverified"),
                       # BUI-946: ledger slab rows skipped because this run's
                       # live guards just excluded the same listing — see
                       # _merge_slab_pool's dropped_ids param. Falsy-gated
                       # like every entry in this tuple, so it renders only
                       # when n > 0.
                       ("ledger_dropped", "ledger_dropped")):
        if fmv.get(key):
            parts.append(f"{token}={fmv[key]}")
    ladder = fmv.get("graded_ladder") or {}
    if basis == "ladder" and ladder:
        parts.append(
            f"slab_ladder=grade {ladder['grade_below']:g}"
            f"→{ladder['grade_above']:g} "
            f"(median ${ladder['median_below']:g}→${ladder['median_above']:g}); "
            f"target rung {ladder['target_grade']:g} REMOVED before "
            "interpolating; confidence LOW")
        # THE money sentence. `_cgc_ladder_price_and_clamp` would have handed
        # back this exact sale (merely bounded from above) had the rung been
        # left in place, so saying it out loud is how an auditor can tell the
        # guard ran rather than assume it.
        exact = fmv.get("exact_sales") or []
        if exact:
            parts.append(
                "exact_grade_sales="
                + ",".join(f"${p:g}" for p in exact)
                + " (effective n "
                + f"{fmv.get('exact_effective_n', 0):g}"
                + " — recorded, NOT used as the price)")
        parts.append(
            f"n={fmv.get('n')} is slab-ladder comps, not depth at the target "
            "grade")
    bracket = fmv.get("lone_sale_bracket")
    if basis == "lone_sale" and bracket:
        # THE money sentence for this tier, and the counterpart of the ladder's
        # above: the price is ONE observed sale, and what let it stand as the
        # price is that the neighbouring rungs bracket it. Both halves are
        # named so an auditor can re-check the admission rule from the note
        # alone, without the pool.
        parts.append(
            f"lone_sale=${_lone_sale_price(fmv) or 0:g} bracket "
            f"${bracket['lo']:g}-${bracket['hi']:g} "
            f"(rungs {bracket['lo_grade']:g}→{bracket['hi_grade']:g}, within "
            f"{fmv_math.SMALL_POOL_MAX_RATIO:g}x); the single fresh sale at the "
            "exact grade IS the price, not an interpolation across it; "
            "confidence LOW")
    if basis == "direct" and fmv.get("envelope_clamped"):
        parts.append(
            "envelope_clamped=exact-grade band bounded from above by the "
            f"neighbouring rungs (BUI-349/355) at ${ladder.get('envelope_price', 0):g}; "
            "do not raise it to match the raw sales")
    # BUI-940: a REFUSED graded row still carries whatever the pricing math
    # looked at before punting — the evidence a human needs to hand-price it
    # without reopening the results file. See `_graded_punt_evidence_tokens`
    # (shared with `_print_table`'s FMV cell, so the two can't disagree).
    parts.extend(_graded_punt_evidence_tokens(fmv))
    if fmv.get("bin_listing"):
        # R34: rendered and written, but with no cap. Named so a blank max_bid
        # can never read as "we could not price this".
        parts.append("BIN: Buy It Now listing — band and confidence stand, "
                     "no max_bid (there is no auction to snipe)")
    return parts


def _build_notes(fmv: dict) -> str:
    # A CGC-proxy band has no grade window (it's priced off the slab ladder, not
    # a raw ±window pool), so render "window=n/a" rather than "window=±None".
    win = fmv.get("window")
    win_str = f"±{win}" if win is not None else "n/a"
    parts = [f"window={win_str}", f"cv={fmv['cv_pct']}",
             f"label={fmv['confidence']}"]
    # BUI-663: FIRST token, before anything else, on a degraded-mode row. This
    # string is the row's `fmv_notes` on the `--brief` line, and a reader
    # skimming notes must hit the disclaimer before the numbers, not after a
    # window/cv/label preamble that reads exactly like a live row's. (It never
    # reaches the DB — an advisory row is never upserted — so unlike every
    # other token here this one is a display marker only.)
    if fmv.get("ledger_advisory"):
        parts.insert(0, "LEDGER-ADVISORY (stale comps, no bid cap)")
    # BUI-86: surface grade-span and the manual-pricing flag so a needs_manual
    # stub is legible (distinct from a never-filled n=0 stub) on inspection.
    span = fmv.get("grade_span")
    if span is not None:
        parts.append(f"span={span:g}")
    # BUI-286: surface how many of the priced comps came from the user's own
    # resolved auctions, so a visible FMV shift is traceable to first-party
    # data rather than looking like an unexplained market swing.
    fp_count = fmv.get("first_party_count") or 0
    if fp_count:
        parts.append(f"first_party={fp_count}")
    # BUI-522: surface the ungraded-market anchor — the median price of the
    # grade-less comps build_pool drops, plus how many raw copies traded — as a
    # cheap sanity check + liquidity signal beside the graded FMV. Informational
    # only: it never entered the priced pool. `.get` tolerates its absence on a
    # cached row (the raw comps aren't persisted, so it can't be reconstructed).
    anchor = fmv.get("ungraded_anchor")
    if anchor:
        parts.append(
            f"ungraded_anchor=${anchor['median']:g} (n={anchor['n']} raw)")
    # BUI-534: flag (never re-price) when fmv_low/fmv_high sit far outside the
    # anchor above (fmv_math.anchor_diverges). Same philosophy as the
    # cgc_cross_check token below — a human (or /comic:calibration-report)
    # reads this as "look at this one", not as an instruction already acted on.
    if fmv.get("anchor_diverges"):
        parts.append("anchor_diverges=1")
    # BUI-980: flag (never re-price) when a CGC-proxy band's top sits below
    # the ungraded anchor above (fmv_math.proxy_below_anchor). Same
    # philosophy as anchor_diverges just above — the proxy factor is kept as
    # calibrated, and this says "look at this one" rather than acting on it.
    if fmv.get("proxy_below_anchor"):
        parts.append("proxy_below_anchor=1")
    # BUI-529: surface the always-on vintage cross-check's divergence signal.
    # Informational only — this NEVER changes fmv_low/fmv_high/max_bid for a
    # book the raw math already priced (see _apply_cgc_cross_check); a human
    # (or /comic:calibration-report) reads DIVERGES as "look at this one",
    # not as an instruction the pipeline itself already acted on.
    cross_check = fmv.get("cgc_cross_check")
    if cross_check:
        verdict = "DIVERGES" if cross_check["diverges"] else "ok"
        parts.append(
            f"cgc_cross_check={verdict} slab_implied="
            f"${cross_check['implied_raw']:g} vs raw_median="
            f"${cross_check['raw_median']:g} "
            f"({cross_check['divergence_pct'] * 100:.0f}%)"
        )
    # BUI-588: name the variant term that had to be dropped before any comp was
    # found. The `manual_review=variant_dropped` token below says the row needs a
    # human; this says WHAT was traded away to get a pool at all, which is the
    # part a human needs to judge whether the base-cover price is a fair floor
    # for this particular variant. Written even when a pool-shape guard won the
    # flag, so the substitution is never lost.
    dropped_variant = fmv.get("variant_dropped")
    if dropped_variant:
        parts.append(f"variant_dropped={dropped_variant}")
    # BUI-678: name how many comps the BUI-675 currency gate rejected for this
    # book — written whenever non-zero, even on a row that still priced (some
    # tiers can lose comps to the gate while others still find USD ones), so
    # the drop is never invisible even when it didn't end up mattering.
    non_usd_dropped = fmv.get("non_usd_dropped")
    if non_usd_dropped:
        parts.append(f"non_usd_dropped={non_usd_dropped}")
    # BUI-581: name the masthead these comps actually came from when it isn't the
    # title we were asked about — a renamed series (X-Men → Uncanny X-Men) lists
    # its vintage issues under the ORIGINAL name, so a pool found under the other
    # masthead is the same book, and saying so keeps the number auditable.
    swapped = fmv.get("masthead_swapped_to")
    if swapped:
        parts.append(f"masthead={swapped}")
    # BUI-930: the graded (slab) block. Stated before the flag/haircut tokens
    # so a reader hits WHICH MARKET this number describes before the number's
    # caveats — a $1,200 band means two completely different things for a raw
    # copy and a CGC 9.8 slab, and `fmv_notes` is the only place a human (or
    # `/comic:calibration-report`) sees the difference on a cached row.
    if fmv.get("graded"):
        parts.extend(_graded_note_parts(fmv))
    flag = fmv.get("flag_reason")
    if flag:
        parts.append(f"manual_review={flag}")
    # BUI-1028: the row is STILL refused; this says what bid cap it carries and
    # how it was built, in words that cannot be read as a fair value.
    if flag and fmv.get("pricing_basis") == _CEILING_BASIS and fmv.get("ceiling"):
        c = fmv["ceiling"]
        parts.append(
            f"ceiling_cap=${c['cap']:g} ({c['factor']:.2f} x ceiling "
            f"${c['ceiling']:g}, lowest at-or-above rung {c['rung_grade']:g} "
            f"n={c['rung_n']}, {c['n_above']} comps at or above target); "
            "a cap, not an FMV")
    # BUI-954: the active-ask ceiling — display only, set by
    # `_maybe_attach_active_ask_ceiling` and read nowhere else. Placed
    # immediately after `manual_review=` so a reader hits WHY the row is
    # refused before WHAT the market currently asks for it. The token name
    # is deliberately "ask_ceiling", not "ask_price"/"market_price": a
    # Buy-It-Now ask is what a seller WANTS, not what a buyer paid, and the
    # ticket's own motivating case (seven of eight spike slabs were unsold
    # BIN asks sitting above sold prices) is exactly the reading this must
    # not invite — a floor to bid up toward. Only ever set alongside `flag`
    # (see the early return in `_maybe_attach_active_ask_ceiling`), so
    # `flag` here is redundant with `ask_n` but kept for defense in depth.
    ask_n = fmv.get("active_ask_n")
    if flag and ask_n:
        parts.append(f"ask_ceiling=${fmv['active_ask_low']:g} (n{ask_n})")
    # BUI-348: state EXPLICITLY that the price is a CGC-proxy band (raw priced
    # off the slab ladder, not off raw comps), naming the slab anchor and the
    # discount so a downstream reader can see how the number was derived. The
    # literal "CGC proxy" token is the documented marker (fmv.md §7a / Notes).
    #
    # BUI-350 (issue 2): also name `n` explicitly as the graded-ladder comp
    # count, not raw-market depth. `fmv_comps`/`n` is written to the DB
    # unconditionally (same field a raw-priced book uses for its sold-comps/
    # first-party comp count — see fmv.md's `fmv_comps` doc), so a machine
    # consumer reading it in isolation (e.g. the calibration report) would
    # otherwise misread a proxy row's `n` as raw liquidity. A human already
    # gets the "CGC proxy" token; this makes the `n` caveat legible to a
    # parser too, without adding a new DB column for a distinction only this
    # one tier needs (`fmv_notes` is already the documented lossy-projection
    # channel for tier-specific detail — see `first_party=`/`interpolated=`
    # above).
    ladder = fmv.get("cgc_ladder")
    if fmv.get("cgc_proxy") and ladder:
        parts.append(
            f"{_CGC_PROXY_NOTE_TOKEN}: slab {ladder['target_grade']:g}="
            f"${ladder['slab_price']:g} "
            f"× {ladder['factor_low']:g}-{ladder['factor_high']:g} raw; "
            "confidence capped MEDIUM-LOW; "
            f"n={fmv.get('n')} is graded-ladder comps, not raw-market depth"
        )
    # BUI-369: when the BUI-349/BUI-355 envelope-sanity clamp lowered the
    # exact-bucket slab price, `slab_price` above will disagree with
    # `ladder['ladder'][target_grade]` (the raw, un-clamped exact value) —
    # with no marker, that reads as a bug, and an auditor could "correct"
    # the cap upward, defeating the guard. State it explicitly so the
    # contradiction is legible as an intentional, money-safe clamp rather
    # than silent drift.
    if fmv.get("cgc_proxy") and ladder and ladder.get("envelope_clamped"):
        raw_exact = ladder["ladder"].get(ladder["target_grade"])
        parts.append(
            "envelope_clamped=slab price bounded by envelope-sanity guard "
            f"(BUI-349/355): raw exact ${raw_exact:g} → clamped "
            f"${ladder['slab_price']:g}; do not raise to match ladder[target]"
        )
    # BUI-306 §7: state EXPLICITLY that the price was interpolated (not a direct
    # comp) and that confidence is reduced, naming the bracketing buckets used.
    interp = fmv.get("interpolation")
    if fmv.get("interpolated") and interp:
        parts.append(
            f"interpolated=grade {interp['grade_below']:g}→{interp['grade_above']:g} "
            f"(median ${interp['median_below']:g}→${interp['median_above']:g}); "
            "confidence reduced"
        )
    # BUI-990: mark a band the minimum-width floor widened, naming the floor
    # applied, so a later band_compare can tell floored bands from organic ones
    # (and the cached path can recover the flag — see _width_floored_from_notes).
    if fmv.get("width_floored"):
        parts.append(f"{_WIDTH_FLOOR_NOTE_KEY}={fmv_math.MIN_BAND_WIDTH:.2f}")
    # BUI-306 §5: surface any grade-curve monotonicity violation so a suspect
    # bucket is flagged for review rather than silently blended into the pool.
    suspect = fmv.get("suspect_buckets")
    if suspect:
        pairs = ", ".join(f"{lo:g}>{hi:g}" for lo, hi in suspect)
        parts.append(f"suspect_grade_curve={pairs}")
    # BUI-51: surface the bid haircut so the lowered max bid is explained. Skip
    # it for a flagged book — it has no max bid, so a haircut token would be
    # misleading (its LOW label is forced by the flag, not a real haircut).
    factor = fmv.get("bid_factor")
    if not flag and factor is not None and factor < fmv_math.BASE_BID_FACTOR:
        # BUI-318/348: attribute the haircut to its cause. An interpolated or
        # CGC-proxy book's cap comes from its own tier-specific haircut (not
        # grade_conf, which is typically absent here), so naming grade_conf=None
        # would misread.
        if fmv.get("cgc_proxy"):
            cause = "cgc_proxy"
        elif fmv.get("interpolated"):
            cause = "interpolated"
        elif fmv.get("graded"):
            # BUI-930: a slab ladder price is a single point off a bracket, so
            # its cap comes from its own tier (0.60), never from a photo
            # grade_confidence — which is pinned None for a certified row.
            cause = f"graded_{fmv.get('pricing_basis')}"
        else:
            cause = f"grade_conf={fmv.get('grade_confidence')}"
        parts.append(f"bid_haircut={factor:.2f} ({cause})")
    return " | ".join(parts)


# ─── Step 4 — Stitch + present ────────────────────────────────────────────────

def _apply_wish_tier_floor(row: dict) -> None:
    """Raise a wanted raw book's max bid to its tier floor (BUI-1497).

    Runs on the stitched rows, after every write, so the stored FMV stays
    tier-blind and a cached row bids what a fresh one does. `default_max_bid`
    keeps the un-floored bid and is set only when the floor raised it. Refused,
    advisory, certified, and CGC-proxy rows are left alone: they have no raw
    band of their own for a floor to stand on.
    """
    fmv = row.get("fmv") or {}
    max_bid = fmv.get("max_bid")
    if (max_bid is None or fmv.get("flag_reason") or fmv.get("graded")
            or fmv.get("cgc_proxy") or fmv.get("ledger_advisory")):
        return
    floor = fmv_math.wish_tier_floor(
        row["input"].get("wish_tier"), fmv.get("fmv_high"),
        fmv.get("grade_confidence"))
    if floor is not None and floor > max_bid:
        fmv["default_max_bid"] = max_bid
        fmv["max_bid"] = floor
        fmv["bid_basis"] = "high"  # the floor is 0.80 x fmv_high


def _stitch(books: list[dict], cached: dict[int, dict],
            fresh: dict[int, dict],
            skipped_hand: dict[int, dict] | None = None,
            skipped_lookup_error: dict[int, str] | None = None,
            skipped_rejected: dict[int, str] | None = None,
            schema_mismatch: dict[int, dict] | None = None,
            listing_title: dict[int, str] | None = None) -> list[dict]:
    """Combine cached, fresh, and all four kinds of skipped result back into
    the input order. `skipped_hand` (BUI-533) reuses the existing DB row
    exactly like `cached` does (never recomputed), tagged with a distinct
    `source` so the table/summary/--brief can tell a protected hand-priced
    row apart from an ordinary cache hit.

    `skipped_lookup_error` (BUI-544/BUI-775) is the opposite case: the
    hand-priced question could not be ANSWERED — the lookup FAILED (BUI-544),
    or it answered ambiguously with several candidate rows one of which is
    hand-priced (BUI-775) — so there is no row that can honestly be reused and
    no price at all this run. It gets its own `source` too — never
    `skipped_hand_priced` (that would let a non-verdict be read as protection)
    and never the bare `error` source (that reads as a compute failure, when in
    fact nothing was even attempted).

    `skipped_rejected` (BUI-639) is a third distinct case: the book WAS
    computed (fmv_math ran) but the comics-server write that would have
    persisted it was PERMANENTLY rejected (422). Like `skipped_lookup_error`
    it carries no price in the stitched row — `fmv: None` — deliberately:
    `_print_table` checks `fmv.get("fmv_low")` before it ever looks at
    `source`, so a non-null fmv here would render as an ordinary priced row
    and defeat the whole point of a loud, unmistakable skip.

    `schema_mismatch` (BUI-930, plan R29) is a fourth, and the only one that
    never reached `run`'s DB-cache split, fetch, or upsert at all: the
    run-level certifier probe found a comics server that cannot describe a
    price's certifier, so every certified book was refused before anything
    could be read or written for it. Like `skipped_lookup_error` it carries
    `fmv: None` — deliberately, because `_print_table` reads `fmv` before it
    ever looks at `source`, so a non-null fmv here would render as an ordinary
    row and bury the one fact that matters. This is a DEPLOY-ORDER state, not
    a pricing verdict: nothing is known about this book's price, and nothing
    should be inferred from the blank."""
    skipped_hand = skipped_hand or {}
    skipped_lookup_error = skipped_lookup_error or {}
    skipped_rejected = skipped_rejected or {}
    schema_mismatch = schema_mismatch or {}
    listing_title = listing_title or {}
    out: list[dict] = []
    for i, book in enumerate(books):
        if i in listing_title:
            out.append({
                "input": _input_summary(book),
                "fmv": None,
                "comp_count_total": 0,
                "queries_used": [],
                "db_row": None,
                "source": SOURCE_LISTING_TITLE,
                "breaker_tripped": False,
                "error": (
                    "BUI-1225: skipped, `title` looks like an eBay listing "
                    f"title ({listing_title[i]}), not a series name. Nothing "
                    "was fetched, computed, or written. Re-run with the "
                    "identified series name."
                ),
            })
        elif i in schema_mismatch:
            out.append({
                "input": _input_summary(book),
                "fmv": None,
                "comp_count_total": 0,
                "queries_used": [],
                "db_row": None,
                "source": SOURCE_SCHEMA_MISMATCH,
                "breaker_tripped": False,
                "error": (
                    "BUI-930: skipped, this comics server does not report a "
                    "price's `certifier` (it predates BUI-924/925) or its "
                    "`fmv_bid_high` (BUI-1242), so a slab price written to it "
                    "could land on the RAW row or bid off a widened band. Nothing "
                    "was fetched, computed, or written. Deploy the server and "
                    "re-run."
                ),
            })
        elif i in cached:
            row = cached[i]
            out.append({
                "input": _input_summary(book),
                "fmv": _apply_bin_rule(
                    book, _fmv_from_db_row(row, book.get("grade_confidence"))),
                "comp_count_total": row.get("fmv_comps") or 0,
                "queries_used": [],
                "db_row": row,
                "source": "cached",
                "breaker_tripped": False,
            })
        elif i in skipped_hand:
            row = skipped_hand[i]
            fmv = _fmv_from_db_row(row, book.get("grade_confidence"))
            _apply_bin_rule(book, fmv)
            out.append({
                "input": _input_summary(book),
                "fmv": _withhold_unconfirmed_cap(book, row, fmv),
                "comp_count_total": row.get("fmv_comps") or 0,
                "queries_used": [],
                "db_row": row,
                "source": SOURCE_HAND_PRICED,
                "breaker_tripped": False,
            })
        elif i in skipped_lookup_error:
            out.append({
                "input": _input_summary(book),
                "fmv": None,
                "comp_count_total": 0,
                "queries_used": [],
                "db_row": None,
                "source": "skipped_lookup_error",
                "breaker_tripped": False,
                "error": (
                    "BUI-544/BUI-775: skipped, hand-priced provenance "
                    f"unverifiable — {skipped_lookup_error[i]}. Row left "
                    "untouched; this is an unanswerable provenance check, not "
                    "a hand-priced skip and not zero comps."
                ),
            })
        elif i in skipped_rejected:
            out.append({
                "input": _input_summary(book),
                "fmv": None,
                "comp_count_total": 0,
                "queries_used": [],
                "db_row": None,
                "source": "skipped_rejected",
                "breaker_tripped": False,
                "error": (
                    "BUI-639: skipped, comics-server REJECTED the write "
                    f"(422, permanent) — {skipped_rejected[i]}. Priced "
                    "in-memory but not persisted; no comic_id/fmv_id link."
                ),
            })
        elif i in fresh:
            out.append(fresh[i])
        else:
            out.append({
                "input": _input_summary(book),
                "fmv": None,
                "comp_count_total": 0,
                "queries_used": [],
                "db_row": None,
                "source": "error",
                "breaker_tripped": False,
                "error": "no comps fetched and no cache",
            })
    return out


def _input_summary(book: dict) -> dict:
    # BUI-930 adds the slab identity fields. They are projected the same
    # way every other key here is — only when present — so a raw book's
    # summary is byte-for-byte unchanged.
    return {k: book.get(k) for k in
            ("item_id", "title", "issue", "year", "publisher", "variant",
             "grade", "grade_confidence", "locg_id", "locg_variant_id", "notes",
             "certifier", "label", "page_quality", "listing_type", "wish_tier",
             "seller", "end_date")
            if book.get(k) is not None}


_WINDOW_RE = re.compile(r"window=±\s*([0-9.]+)")


def _interpolated_from_notes(notes: str | None) -> bool:
    """Recover whether a cached FMV was priced by §7 interpolation (BUI-306).

    `_build_notes` writes an `interpolated=grade …` token for an interpolated
    book, so the cached path can re-mark it without a structured column. Used to
    keep a cache-reuse row's `interpolated` flag honest for the table + JSON.
    """
    return notes is not None and "interpolated=" in notes


def _cgc_proxy_from_notes(notes: str | None) -> bool:
    """Recover whether a cached FMV was priced by the BUI-348 CGC-proxy tier.

    `_build_notes` writes a `CGC proxy: …` token for a proxy book, so the cached
    path can re-mark it (and re-apply the proxy bid-factor cap) without a
    dedicated DB column — same lossy-projection recovery as `interpolated`.
    """
    return notes is not None and _CGC_PROXY_NOTE_TOKEN in notes


def _width_floored_from_notes(notes: str | None) -> bool:
    """Recover the BUI-990 width-floor flag from a cached row's fmv_notes.

    Same lossy recovery as ``_anchor_diverges_from_notes``: there is no column,
    but `_build_notes` writes a `width_floor=<floor>` token on a floored band.
    """
    return notes is not None and f"{_WIDTH_FLOOR_NOTE_KEY}=" in notes


def _anchor_diverges_from_notes(notes: str | None) -> bool:
    """Recover the BUI-534 anchor-divergence flag from persisted fmv_notes.

    The anchor itself (median/n) isn't reconstructible on a cache hit — same
    lossy projection as `ungraded_anchor` (the raw grade-less comps aren't
    persisted) — but `_build_notes` writes a plain `anchor_diverges=1` token
    when the flag fired, so a re-served cached row can still surface it.
    """
    return notes is not None and "anchor_diverges=1" in notes


def _proxy_below_anchor_from_notes(notes: str | None) -> bool:
    """Recover the BUI-980 proxy-vs-anchor flag from persisted fmv_notes.

    Same lossy recovery as ``_anchor_diverges_from_notes`` — the anchor's
    median/n aren't reconstructible on a cache hit (the raw comps aren't
    persisted), but `_build_notes` writes a plain `proxy_below_anchor=1` token
    when the flag fired, so a re-served cached row can still surface it.
    """
    return notes is not None and "proxy_below_anchor=1" in notes


def _window_from_notes(notes: str | None) -> float | None:
    """Recover the grade window the FMV was built at from persisted fmv_notes.

    `_build_notes` writes `window=±{w}` into fmv_notes, so the cached path can
    re-apply the wide-window confidence cap (BUI-182) without trusting the stored
    label alone. Returns None when notes are absent or unparseable.
    """
    if not notes:
        return None
    m = _WINDOW_RE.search(notes)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


# BUI-930: the `fmv.pricing_basis` vocabulary, as the server stores it. The
# two that carry a bid haircut are listed with the factor they restore; the
# other two restore nothing (a `direct` band is a plain priced row, and
# `proxy` is the BUI-348 tier, whose own notes token already caps it — both
# are listed so a reader can see the vocabulary is closed).
_PRICING_BASIS_BID_FACTORS: dict[str, float] = {
    "ladder": fmv_math.GRADED_LADDER_BID_FACTOR,          # 0.60 (BUI-930)
    "lone_sale": fmv_math.GRADED_LONE_SALE_BID_FACTOR,    # 0.70 (BUI-952)
    "interpolated": fmv_math.INTERPOLATED_BID_FACTOR,     # 0.60 (BUI-318 §7)
    "proxy": fmv_math.CGC_PROXY_BID_FACTOR,               # 0.70 (BUI-348)
}
# The two bases whose confidence is forced to LOW by the tier itself, not
# earned by the pool. Re-asserted on a cache hit because `fmv_confidence` is
# STORED collapsed — `_confidence_to_db_label` writes LOW and MEDIUM-LOW alike
# as 'low' — so the stored label cannot be trusted to carry the distinction
# back, which is exactly the trap this column was added to replace.
_PRICING_BASIS_FORCES_LOW = ("ladder", "interpolated", "lone_sale")
# BUI-1028: a refused raw row carrying a bid cap. Not in either table above: it
# has no fmv_low/fmv_high for a factor to multiply (the cap IS the final bid
# and lives in its own column), and a flagged row is never a cache hit, so
# `_fmv_from_db_row` never sees one.
_CEILING_BASIS = "ceiling"

# BUI-1219: the stored `fmv_confidence` each median tier sits under.
# `_confidence_to_db_label` collapses HIGH → 'high' and {MEDIUM-HIGH, MEDIUM}
# → 'medium', so a median tier stored beside a 'low' (or missing) confidence
# is a contradiction no writer produces. Read it as no tier, which keeps
# today's cap.
_MEDIAN_TIER_DB_CONFIDENCE = {
    fmv_math.TIER_VERY_HIGH: "HIGH",
    fmv_math.TIER_HIGH: "HIGH",
    fmv_math.TIER_MEDIUM: "MEDIUM",
}


def _cached_bid_tier(stored: object, fmv_conf: str,
                     window: float | None) -> str | None:
    """The stored five-tier bid tier (BUI-1219), checked against its row.

    None for a missing or unknown value. A median tier survives only when the
    stored confidence, after the caller's BUI-182 wide-window cap, is the one
    its writer would have stored beside it, so a HIGH/VERY HIGH tier past
    WIDE_GRADE_WINDOW (confidence capped to MEDIUM) reads as no tier. Past
    the VERY HIGH window a VERY HIGH tier reads HIGH, which relabels inside
    the median tiers and moves no cap.
    """
    if not isinstance(stored, str):
        return None
    tier = stored.strip().upper()
    if tier not in fmv_math.BID_TIERS:
        return None
    if tier in fmv_math.MEDIAN_BID_TIERS:
        if _MEDIAN_TIER_DB_CONFIDENCE[tier] != fmv_conf:
            return None
        if (tier == fmv_math.TIER_VERY_HIGH and window is not None
                and window > fmv_math.VERY_HIGH_MAX_WINDOW):
            return fmv_math.TIER_HIGH
    return tier


def _lone_sale_price(fmv: dict) -> float | None:
    """The one sale a `lone_sale` row is priced at: `bid_high` (BUI-1242
    widened the published `fmv_high` to sale +15%), or `fmv_high` on an fmv
    dict built before BUI-1242, when the two were the same number."""
    sale = fmv.get("bid_high")
    return fmv.get("fmv_high") if sale is None else sale


def _whole(value: Any) -> Any:
    """A stored REAL `60.0` as the int `60` the fresh path emits."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _fmv_from_db_row(row: dict, grade_confidence: str | None = None) -> dict:
    """Project a gixen-overlay `comics` row back into the fmv dict shape.

    BUI-51: grade_confidence is not *persisted* (KTD6 — no DB column), but a
    cache hit on a freshly photo-graded comic still gets the haircut: we combine
    the request's grade_confidence with the row's stored fmv_confidence at read
    time. Without this, reusing a recent FMV would silently bid a low-confidence
    grade at full 80% — the exact case the haircut exists to prevent.
    """
    fmv_high = row.get("fmv_high")
    certifier = _identity_token(row.get("certifier"), _RAW_CERTIFIER)
    label = _identity_token(row.get("label"), _RAW_LABEL)
    # BUI-1261: a certified grade is not a photo judgement, so `graded_fmv`
    # pins grade_confidence None and a fresh slab never takes the BUI-51
    # haircut. Pin it here too. Otherwise a cached direct slab stored 'low'
    # (MEDIUM-LOW and LOW collapse, and a slab has no `bid_tier` to recover
    # the split) re-bid at 0.60 whenever the request carried any
    # grade_confidence, where the fresh run bid 0.80.
    if certifier != _RAW_CERTIFIER:
        grade_confidence = None
    fmv_conf = (row.get("fmv_confidence") or "low").upper()
    # BUI-182: re-apply the wide-grade-window confidence cap on reuse. A pool
    # built past WIDE_GRADE_WINDOW can't claim HIGH/MEDIUM-HIGH (fmv_math R7).
    # The fresh path caps the label before it's stored, but a row written by
    # older code (or an external writer) may carry an un-capped confidence; the
    # cached path used to trust the stored label alone, so reuse could bid above
    # what a fresh recompute would allow. Recover the persisted window from
    # fmv_notes and cap to MEDIUM before deriving the bid factor.
    window = _window_from_notes(row.get("fmv_notes"))
    if (window is not None and window > fmv_math.WIDE_GRADE_WINDOW
            and fmv_math._rank(fmv_conf) > fmv_math._CONF_RANK["MEDIUM"]):
        fmv_conf = "MEDIUM"
    # BUI-1228: the stored label collapses MEDIUM-LOW and LOW onto 'low', and
    # bid_factor reads the collapsed label as LOW (0.60), so a cache hit with a
    # photo grade_confidence bid 0.60 where the fresh run bid 0.70. The stored
    # `bid_tier` keeps the split ('LOW' = MEDIUM-LOW, 'VERY LOW' = LOW), so
    # recover the finer label from it for the factor only. A missing or
    # unrecognised tier keeps the conservative 'LOW' read (0.60).
    factor_conf = fmv_conf
    if (row.get("fmv_confidence") or "low").lower() == "low":
        stored_tier = row.get("fmv_bid_tier")
        if (isinstance(stored_tier, str)
                and stored_tier.strip().upper() == fmv_math.TIER_LOW):
            factor_conf = "MEDIUM-LOW"
    factor = fmv_math.bid_factor(factor_conf, grade_confidence)
    # BUI-318: an interpolated book is cache-reusable, but its persisted
    # fmv_confidence is a plain "low" — bid_factor("LOW", None) would return the
    # full 0.80×, silently undoing the interpolated-LOW haircut on reuse. Recover
    # the interpolated marker from notes and re-apply the cap so a cached
    # interpolated row bids at the same haircut a fresh recompute would.
    interpolated = _interpolated_from_notes(row.get("fmv_notes"))
    if interpolated:
        factor = min(factor, fmv_math.INTERPOLATED_BID_FACTOR)
    # BUI-348: a cached CGC-proxy row persists a plain "low" fmv_confidence, so
    # bid_factor would return the full 0.80× and silently undo the proxy cap on
    # reuse. Recover the proxy marker from notes and re-apply the MEDIUM-LOW-rung
    # cap so a cached proxy row bids at the same haircut a fresh recompute would.
    cgc_proxy = _cgc_proxy_from_notes(row.get("fmv_notes"))
    if cgc_proxy:
        factor = min(factor, fmv_math.CGC_PROXY_BID_FACTOR)
    # BUI-930: the COLUMN is read first and the notes token only as a
    # fallback. `pricing_basis` exists precisely because neither of the two
    # recoveries above can be trusted on its own: the stored confidence
    # collapses LOW and MEDIUM-LOW onto 'low', and a notes prefix fails OPEN
    # on a reword (BUI-769) — a rewritten note silently restores the full
    # 0.80x cap on a book the tier said must bid 0.60x. A row written by an
    # older client has no column at all, so the notes path above stays and
    # this only ever tightens: `min()` in both directions.
    basis = row.get("pricing_basis")
    if basis in _PRICING_BASIS_FORCES_LOW:
        fmv_conf = "LOW"
        factor = min(fmv_math.bid_factor(fmv_conf, grade_confidence),
                     _PRICING_BASIS_BID_FACTORS[basis])
    elif basis in _PRICING_BASIS_BID_FACTORS:
        factor = min(factor, _PRICING_BASIS_BID_FACTORS[basis])
    if basis == "interpolated":
        interpolated = True
    # BUI-1219: the median-anchored cap, re-derived from the STORED median and
    # tier through the same `fmv_math.median_bid_cap` compute_fmv uses, so a
    # cache hit bids what a fresh run would. `fmv_confidence` is stored
    # collapsed (MEDIUM-HIGH and MEDIUM both read 'medium') and cannot carry
    # the five-tier split, which is why the tier has its own column. A row
    # with no stored median or tier (every row written before BUI-1219, or
    # through an older server that dropped the fields) keeps factor x
    # fmv_high. Path gate: raw direct only — the same rows compute_fmv's
    # direct branch writes.
    median = row.get("fmv_median")
    tier = _cached_bid_tier(row.get("fmv_bid_tier"), fmv_conf, window)
    max_bid: float | None = None
    bid_basis: str | None = None
    # BUI-1242: a slab row's published `fmv_high` is widened; its bid rides
    # the stored pre-widening `bid_high`. A row priced before BUI-1242 has
    # none and its `fmv_high` IS the unwidened top, so it keeps that. Never
    # above `fmv_high`: a stale or bad value can only lower the bid.
    bid_high: float | None = None
    if certifier != _RAW_CERTIFIER and fmv_high is not None:
        stored_bid_high = row.get("fmv_bid_high")
        bid_high = (fmv_high if stored_bid_high is None
                    else min(stored_bid_high, fmv_high))
    if fmv_high is not None:
        median_cap = None
        if (certifier == _RAW_CERTIFIER and basis in (None, "direct")
                and not interpolated and not cgc_proxy):
            median_cap = fmv_math.median_bid_cap(median, fmv_high, tier, factor)
        if median_cap is not None:
            max_bid, bid_basis = median_cap, "median"
        else:
            # BUI-182: `is not None`, not a falsy check — a legitimate
            # fmv_high of 0 must round to a 0 max_bid, not be nulled out.
            base = fmv_high if bid_high is None else bid_high
            max_bid, bid_basis = fmv_math.clean_round(base * factor), "high"
    # BUI-1569: the one stored row reused WITHOUT a price is a curated row the
    # hand-priced guard protected on a refused book. It keeps its refusal, so
    # no unattended reader (autosnipe, slab_alerts) can bid it, and carries its
    # approved cap as `max_bid`, so the approval is not lost on a re-run.
    flag_reason = None
    ceiling_cap: float | None = None
    if row.get("fmv_low") is None and fmv_high is None:
        flag_reason = row.get("fmv_flag_reason") or None
        if flag_reason:
            tier = None
            if basis == _CEILING_BASIS:
                ceiling_cap = _whole(row.get("fmv_ceiling_cap"))
                max_bid = ceiling_cap
    return {
        "n": row.get("fmv_comps") or 0,
        # Shape parity with compute_fmv (effective_n exists there for the
        # recency-weighted confidence). A cached row has no per-comp weights, so
        # it degenerates to the raw count — enough to keep the dict shape uniform
        # for downstream readers that iterate it.
        "effective_n": float(row.get("fmv_comps") or 0),
        "window": window,
        # BUI-86: a cache hit is always a priced book (_db_lookup filters null
        # fmv_low), so this is None there. Only a protected curated row on a
        # refused book carries a reason (BUI-1569, above).
        "flag_reason": flag_reason,
        "ceiling_cap": ceiling_cap,
        "grade_span": None,
        "fmv_low": row.get("fmv_low"),
        "fmv_high": fmv_high,
        "median": median,  # BUI-1219: stored; None on a pre-BUI-1219 row
        "max_bid": max_bid,
        "bid_high": bid_high,  # BUI-1242: slab rows only
        "cv": None,
        "cv_pct": "n/a",
        "confidence": fmv_conf,
        "grade_confidence": grade_confidence,
        "bid_factor": factor,
        "bid_tier": tier,
        "bid_basis": bid_basis,
        "trimmed_pool": [],
        # BUI-306: shape parity with compute_fmv. An interpolated book persists
        # a real number (flag cleared) so it IS cache-reusable — recover the
        # interpolated marker from fmv_notes so a re-displayed / re-served row
        # still tells a downstream consumer it's interpolated, not a direct comp
        # (§7 "state explicitly"). The full interpolation detail dict isn't
        # reconstructed (same lossy projection as median/cv/trimmed_pool).
        "interpolated": interpolated,
        "interpolation": None,
        "suspect_buckets": [],
        # BUI-990: recovered from the `width_floor=` notes token.
        "width_floored": _width_floored_from_notes(row.get("fmv_notes")),
        # BUI-348: shape parity + recovered proxy marker so a re-displayed /
        # re-served cached row still reads as a proxy band, not a raw range. The
        # full ladder detail isn't reconstructed (same lossy projection as
        # median/cv/trimmed_pool); the marker is enough for the table + bid cap.
        "cgc_proxy": cgc_proxy,
        "cgc_ladder": None,
        # BUI-534: recover the flag (not the anchor itself, which isn't
        # reconstructible — same lossy projection as ungraded_anchor) from the
        # persisted `anchor_diverges=1` notes token, so a re-displayed /
        # re-served cached row still surfaces the divergence signal.
        "anchor_diverges": _anchor_diverges_from_notes(row.get("fmv_notes")),
        # BUI-980: recover the flag (not the anchor itself — same lossy
        # projection as anchor_diverges above) from the persisted
        # `proxy_below_anchor=1` notes token, so a re-displayed / re-served
        # cached CGC-proxy row still surfaces the divergence signal.
        "proxy_below_anchor": _proxy_below_anchor_from_notes(row.get("fmv_notes")),
        # BUI-529: shape parity with compute_fmv. The cross-check result itself
        # isn't persisted (no DB column — same lossy projection as median/cv),
        # so a cache-reused row always reads as "not cross-checked" here; the
        # key must still exist for downstream readers that iterate uniformly.
        "cgc_cross_check": None,
        # BUI-930: the price identity and the basis, recovered from the
        # columns the server now serves on every row. `graded` is derived
        # rather than stored — a certified row IS a graded row — so a cached
        # slab renders and reports as one without a second column.
        "graded": certifier != _RAW_CERTIFIER,
        "certifier": certifier,
        "label": label,
        "pricing_basis": basis,
        "graded_ladder": None,
        "page_quality": None,
        "page_quality_fallback": False,
        "page_quality_fallback_reason": None,
        "exact_effective_n": 0.0,
        "exact_sales": [],
        # BUI-940: shape parity only, same as `exact_sales`/`graded_ladder`
        # above — a cached row is never a punt (see the `flag_reason: None`
        # comment above), so there is no evidence to recover from a column.
        "exact_sales_detail": [],
        "nearest_rungs": None,
        "pool_n": None,
        "envelope_clamped": False,
        # BUI-946: shape parity only, same pattern as
        # `page_quality_fallback_reason`/`nearest_rungs` above (BUI-939/940)
        # — a cached row was never live-merged THIS run, so there is nothing
        # it could have dropped from the ledger; 0, not None, matching the
        # int the fresh path always sets.
        "ledger_dropped": 0,
    }


# ─── I/O helpers ──────────────────────────────────────────────────────────────

def _read_batch(path: str) -> list[dict]:
    raw = sys.stdin.read() if path == "-" else Path(path).read_text()
    data = json.loads(raw)
    if not isinstance(data, list):
        raise click.UsageError("Batch file must contain a JSON array.")
    return data


def _write_json(path: str, data) -> None:
    if path == "-":
        json.dump(data, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        Path(path).write_text(json.dumps(data, indent=2))


# ─── Provenance cell (BUI-949) ─────────────────────────────────────────────────
#
# A short "what the price rests on" cell, shared verbatim by `_brief_row` (the
# `provenance` JSON key) and `_print_table` (the table column) so the two
# surfaces can never disagree — same pattern as `_graded_punt_evidence_tokens`
# above. Built ONLY from the structured fmv dict + `pricing_basis`, never by
# parsing `fmv_notes` (BUI-769: a note reword must not silently blank a
# downstream reader). Tokens are chosen for exactly two reads — the Buy It Now
# stop, where the user decides by hand, and the auction approval gate, where
# the user overrides the bid — not for completeness.
#
# `lone_sale`, `two_rung`, and `ask-ceiling` are reserved future tokens (not
# implemented by this ticket): a later cell just appends another element to
# `tokens` in `_certified_provenance` below, never a rewrite of the join.

def _ladder_rung_count(fmv: dict) -> int | None:
    """Anchor-eligible rung count behind a priced `ladder` row, or None when
    unrecoverable.

    Mirrors `fmv_math._graded_ladder`'s own `eligible` filter exactly
    (`effective_n >= GRADED_LADDER_MIN_BUCKET_N`) so this count agrees with
    the same refusal threshold (`ladder_too_thin` fires below
    `GRADED_LADDER_MIN_RUNGS`) — never the whole same-label pool depth
    `fmv['n']` carries, which `_graded_ladder`'s own return dict documents as
    NOT rung depth. Only available on a FRESH row: a cache hit's
    `graded_ladder` is shape-parity-only (`_fmv_from_db_row` sets it to
    None — BUI-930 never persists the per-rung breakdown), so this returns
    None there and `_certified_provenance` renders the bare tier with no
    count rather than a fabricated one.
    """
    ladder = fmv.get("graded_ladder") or {}
    eff = ladder.get("effective_n")
    if not eff:
        return None
    return sum(1 for v in eff.values() if v >= fmv_math.GRADED_LADDER_MIN_BUCKET_N)


def _certified_provenance(fmv: dict) -> str:
    """The provenance cell for a priced (non-refused) certified/slab row."""
    basis = fmv.get("pricing_basis")
    tokens: list[str] = []
    if basis == "direct":
        # BUI-949: the exact bucket's raw comp count (`fmv['n']`), not
        # `exact_effective_n` — the latter is 0.0 on a cache hit
        # (`_fmv_from_db_row` shape-parity default), which would render a
        # priced row as "exact n0". `n` is set on both the fresh and cached
        # paths, so the cell degrades gracefully instead of lying.
        tokens.append(f"exact n{fmv.get('n') or 0}")
    elif basis == "ladder":
        rungs = _ladder_rung_count(fmv)
        tokens.append(f"ladder {rungs} rungs" if rungs is not None else "ladder")
    elif basis == "lone_sale":
        # BUI-952: the number IS the one exact-grade sale, so name it — that
        # single price is the whole evidence, and an operator reading
        # "lone sale $900" knows at a glance not to expect a band behind it.
        # Read off `bid_high` (the sale itself; BUI-1242 widened the
        # published `fmv_high` to sale +15%) rather than
        # `lone_sale_bracket`, which a cache hit does not carry.
        sale = _lone_sale_price(fmv)
        tokens.append(f"lone sale ${sale:g}" if sale is not None else "lone sale")
    else:
        # Closed vocabulary (BUI-930/952): a priced graded row's basis is
        # always 'direct', 'lone_sale' or 'ladder'. Fall back to naming
        # whatever's there rather than crashing if that vocabulary widens again.
        tokens.append(basis or "?")
    if fmv.get("page_quality_fallback"):
        tokens.append("pq widened")
    if fmv.get("ledger_dropped"):
        tokens.append(f"ledger-drop {fmv['ledger_dropped']}")
    if fmv.get("pc_slab_count"):
        tokens.append(f"pc {fmv['pc_slab_count']}")
    return " ".join(tokens)


def _raw_basis(fmv: dict) -> str:
    """The raw-path pricing tier ('direct' | 'interpolated' | 'proxy'),
    read from the fmv dict — never inferred from `fmv_notes`.

    A cache hit carries `pricing_basis` exactly as the server derived it
    (BUI-930: raw rows omit the column on write, and the server derives it
    from the persisted notes tokens on read). A fresh row carries no such key
    at all — `compute_fmv`/`cgc_proxy_fmv` are graded-mode-only for that
    field — so fall back to the same `cgc_proxy`/`interpolated` booleans
    `_print_table` already branches on, in the same precedence order.
    """
    basis = fmv.get("pricing_basis")
    if basis in ("direct", "interpolated", "proxy"):
        return basis
    if fmv.get("cgc_proxy"):
        return "proxy"
    if fmv.get("interpolated"):
        return "interpolated"
    return "direct"


def _haircut_source(fmv: dict) -> str | None:
    """Which confidence input a below-0.80 RAW bid factor traces to, or None
    at 0.80 (no haircut).

    Reads the two ranked inputs `fmv_math.bid_factor` already combined —
    `confidence` (the fmv-pool label; forced LOW/MEDIUM-LOW by the
    interpolated/proxy tiers themselves, BUI-318/348) and `grade_confidence`
    (the /comic:grade photo label) — both echoed on every fmv dict, fresh or
    cached, rather than recomputing a factor or a price. `bid_factor`'s own
    logic is `combined = min(rank(confidence), rank(grade))`; the lower rank
    is the binding constraint, which is exactly what's compared below.

    `grade_confidence` absent is a special case, not a neutral tie:
    `bid_factor` early-returns BASE_BID_FACTOR whenever it's None regardless
    of `confidence` (BUI-51 — the haircut is opt-in on a real photo grade), so
    a below-0.80 factor with no grade_confidence can only be the
    interpolated/proxy tier's own cap — a statement about the fmv-pool side,
    named `fmv` here for the same reason.
    """
    factor = fmv.get("bid_factor")
    if factor is None or factor >= fmv_math.BASE_BID_FACTOR:
        return None
    grade_conf = fmv.get("grade_confidence")
    if not grade_conf:
        return "fmv"
    fmv_rank = fmv_math._rank(fmv.get("confidence"))
    gc = grade_conf.strip().lower() if isinstance(grade_conf, str) else ""
    grade_rank = fmv_math._CONF_RANK[fmv_math._GRADE_CONF_NORMALIZE.get(gc, "LOW")]
    if fmv_rank < grade_rank:
        return "fmv"
    if grade_rank < fmv_rank:
        return "grade"
    return "both"


def _raw_provenance(fmv: dict) -> str:
    """The provenance cell for a priced raw (non-certified) row."""
    basis = _raw_basis(fmv)
    tokens = [f"{basis} n{fmv.get('n') or 0}"]
    haircut = _haircut_source(fmv)
    if haircut and fmv.get("default_max_bid") is None:  # BUI-1497: a tier minimum undid it
        tokens.append(f"haircut {haircut}")
    return " ".join(tokens)


def _provenance(r: dict) -> str:
    """The one provenance cell, dispatched by row shape — the EXACT precedence
    `_print_table` already uses for its FMV column (flag_reason, then
    ledger-advisory, then graded, then plain raw, then fetch-err, then n/a),
    so the two columns can never tell a different story about the same row.
    The order matters, not just the branches: `_is_fetch_error(r)` returns
    True for a `ledger-advisory` row BY DESIGN (`run()`'s BUI-663 hook keeps
    it inside the fetch-err warning/count on purpose — see its own comment),
    so checking it before the real-`fmv`-data branches below would relabel a
    priced advisory band as a bare fetch failure, silently dropping the one
    piece of information (a ledger band DOES exist) the row exists to carry.

    Takes the full stitched row, not just its `fmv` dict: the skip states
    BUI-143/BUI-549/BUI-639/BUI-930 track (a failed hand-price lookup, a
    failed comp fetch, a permanently-rejected write, a certifier-schema
    deploy gap) all leave `fmv` empty exactly like a genuine no-comps book,
    and this project already fixed the trap of rendering all four alike as a
    bland 'n/a' once (BUI-143/549) — reusing those same distinct tokens here
    is what keeps this cell from reopening it.
    """
    source = r.get("source")
    if source == "skipped_lookup_error":
        return "skip:unverified"
    if source == SOURCE_SCHEMA_MISMATCH:
        return "skip:schema"
    if source == SOURCE_LISTING_TITLE:
        return "skip:title"
    if source == "skipped_rejected":
        return "skip:422"
    fmv = r.get("fmv") or {}
    if fmv.get("flag_reason"):
        reason = fmv["flag_reason"]
        cell = f"refused {reason}" if fmv.get("graded") else reason
        # BUI-954: append the active-ask ceiling when this refused row has
        # one — worded as a ceiling ("asks from", not "asking") so it can't
        # be misread as a value to bid up toward (see `_build_notes`'s
        # `ask_ceiling=` token for the same wording rule, and the ticket's
        # own motivating case: unsold BIN asks routinely sit above sold
        # prices).
        ask_n = fmv.get("active_ask_n")
        if ask_n:
            cell += f" — asks from ${fmv['active_ask_low']:g} (n{ask_n})"
        if fmv.get("pricing_basis") == _CEILING_BASIS:
            # BUI-1028: still refused, but it carries a bid cap. Named as a
            # cap so the cell can't be read as a price.
            # A BIN row's `max_bid` is withheld (R34), so read the cap itself.
            curated = "curated " if r.get("source") == SOURCE_HAND_PRICED else ""
            cell += (f", {curated}ceiling cap "
                     f"{_money_cell(fmv.get('ceiling_cap'))}")
        return cell
    if fmv.get("ledger_advisory"):
        return "ledger-advisory"
    if fmv.get("graded") and fmv.get("fmv_low") is not None:
        return _certified_provenance(fmv)
    if fmv.get("fmv_low") is not None:
        return _raw_provenance(fmv)
    if _is_fetch_error(r):
        return "fetch-err"
    return "n/a"


PATH_CEILING_CAP = "ceiling_cap"
PATH_SKIP = "skip"

# Why a refused book has no price, in words for the approval table (BUI-1569).
_REFUSAL_WORDS = {
    "one_sided": "every sale is on one side of the target grade",
    "too_wide": "the sales span too many grades",
    "too_sparse": "fewer than two usable sales",
    "variant_dropped": "the only sales found are for the base cover, "
                       "not this variant",
    "label_signature_series": "Signature Series slabs are not auto-priced",
    "label_qualified": "Qualified slabs are not auto-priced",
    "label_restored": "Restored slabs are not auto-priced",
    "label_conserved": "Conserved slabs are not auto-priced",
    "certifier_other": "only CGC and CBCS slabs are auto-priced",
    "no_certifier_pool": "no matching slab sales found",
    "ladder_too_thin": "too few slab grades have sales",
    "ladder_non_monotone": "the slab sales around this grade are out of order",
    "outside_ladder": "the grade is outside the range of slab sales",
}

# Why `fmv_math.ceiling_cap` built no cap for a one_sided/too_wide refusal.
_NO_CAP_WORDS = {
    "one_sided_below": "every sale is below the target grade, so none caps "
                       "the price",
    "one_comp_above": "only one sale at or above the target grade",
    "none_above": "no sale at or above the target grade",
}


# A curated cap older than this is marked old in its proposal. It is still
# offered and never overwritten: only `--force` prices the book again.
OLD_CAP_DAYS = 30


def _withhold_unconfirmed_cap(book: dict, row: dict, fmv: dict) -> dict:
    """BUI-1569: offer a curated cap only for the volume it was saved for.

    The proof is `fmv_curated_year`, the auction's year at save time. The
    row's own `year` is no proof: the server stamps it on a yearless row when
    any volume is priced at any grade. A missing year on either side, or a
    server or row with none on record, withholds `max_bid`, so approving the
    table cannot bid the cap; the user can still type a number. Curated PRICES
    (low/high, the rows that predate `fmv_curations`) are untouched.
    """
    if fmv.get("pricing_basis") != _CEILING_BASIS or not fmv.get("flag_reason"):
        return fmv
    year = _coerce_year(book.get("year"))
    if year is None or year != _coerce_year(row.get("fmv_curated_year")):
        fmv["max_bid"] = None
        fmv["cap_unconfirmed"] = True
    return fmv


def _curated_evidence(r: dict) -> tuple[str, bool]:
    """`(words, old)` for a curated row: what was saved, how long ago, and why
    a cap is withheld (`_withhold_unconfirmed_cap`)."""
    fmv, db_row = r["fmv"], r.get("db_row") or {}
    if fmv.get("pricing_basis") == _CEILING_BASIS:
        words = f"curated cap of {_money_cell(fmv.get('ceiling_cap'))}"
    else:
        words = "curated row with no cap,"
    try:
        saved = datetime.fromisoformat(str(db_row.get("fmv_updated_at")))
        if saved.tzinfo is None:
            saved = saved.replace(tzinfo=timezone.utc)
        days = max((datetime.now(timezone.utc) - saved).days, 0)
        old = days > OLD_CAP_DAYS
        ago = {0: "today", 1: "1 day ago"}.get(days, f"{days} days ago")
        words += f" saved {ago} ({saved.date()})"
    except ValueError:
        old = True
        words += " saved on an unknown date"
    if old:
        words += f"; OLD, over {OLD_CAP_DAYS} days: re-price it with --force"
        if not fmv.get("cap_unconfirmed"):
            words += ", or approve it as is"
    if fmv.get("cap_unconfirmed"):
        saved_for = _coerce_year(db_row.get("fmv_curated_year"))
        words += ("; NOT OFFERED, its volume was never confirmed for this "
                  "auction (saved " + (f"for the {saved_for} book"
                                       if saved_for else "with no year"))
        if _coerce_year((r.get("input") or {}).get("year")) is None:
            words += ", and this auction has no year"
        words += "): type a number to bid it"
    return words, old


def _build_proposal(r: dict) -> dict | None:
    """BUI-1569: what to do with a REFUSED book, for the /comic:buy table.

    Returns `{path, max_bid, evidence, curated, old_cap}`, or None when the row is not
    a refusal: a priced row, a `ledger-advisory` band (never given a number),
    or a system failure (`skipped_lookup_error` and friends, `fmv: None`).

    No pricing math happens here. The proposal is the ceiling cap the row
    already carries as `max_bid`, or Skip with the reason there is none.
    `max_bid` is a PROPOSAL: `flag_reason` stays set, and `gixen build-batch`
    still refuses the row until an override approves a number.
    """
    fmv = r.get("fmv") or {}
    flag = fmv.get("flag_reason")
    if not flag or fmv.get("ledger_advisory"):
        return None
    curated = r.get("source") == SOURCE_HAND_PRICED
    c = fmv.get("ceiling") or {}
    capped = fmv.get("pricing_basis") == _CEILING_BASIS
    cap = fmv.get("max_bid") if capped else None

    old_cap = False
    if curated:
        why, old_cap = _curated_evidence(r)
        if fmv.get("bin_listing"):
            why += "; Buy It Now listing, nothing to snipe"
    elif capped:
        sales = "sale" if c["rung_n"] == 1 else "sales"
        why = (f"{c['factor']:.2f} x {_money_cell(c['ceiling'])}, the median "
               f"of {c['rung_n']} {sales} at {c['rung_grade']:g}, the lowest "
               f"grade at or above this one; {c['n_above']} sales at or above")
    elif fmv.get("variant_dropped"):
        why = _REFUSAL_WORDS["variant_dropped"]
    elif flag in ("one_sided", "too_wide"):
        reason = c.get("reason")
        if reason == "zero_cap":
            why = (f"the cap rounds down to $0 ({c['factor']:.2f} x "
                   f"{_money_cell(c['ceiling'])})")
        elif reason == "capped":
            why = "the cap could not be saved to the comics server; re-run"
        elif reason in _NO_CAP_WORDS:
            why = _NO_CAP_WORDS[reason]
        else:
            why = f"{_REFUSAL_WORDS[flag]}; the ceiling cap is turned off"
    else:
        why = _REFUSAL_WORDS.get(flag, flag)

    evidence = [why, *_graded_punt_evidence_tokens(fmv)]
    if fmv.get("active_ask_n"):
        evidence.append(f"asks from {_money_cell(fmv.get('active_ask_low'))} "
                        f"(n{fmv['active_ask_n']}), not a sold price")
    return {
        "path": PATH_SKIP if cap is None else PATH_CEILING_CAP,
        "max_bid": cap,
        "evidence": "; ".join(evidence),
        "curated": curated,
        "old_cap": old_cap,
    }


def _brief_row(r: dict) -> dict:
    """BUI-362: project one result row down to the linkage + pricing fields an
    orchestrator (/comic:buy Step 3→5) actually threads forward. The full
    `--out` row is dominated by `queries_used` and `trimmed_pool`; this is the
    ~10-field subset that used to be extracted from it after the fact.

    Field sources:
      - item_id            → the row's input echo.
      - comic_id / fmv_id  → top-level keys on fresh rows (the POST /api/comics
        response ids); a cached row has no top-level keys — its ids live on the
        GET /api/comics `db_row` as `id` / `fmv_id`, so fall back there. A row
        that never upserted (source == "error") projects null for both.
      - max_bid / flag_reason / confidence / fmv_low / fmv_high → the row's
        `fmv` dict (null when `fmv` itself is null, e.g. an error row).
      - fmv_notes (BUI-505) → the haircut/range explanation string. A fresh (or
        cgc-proxy) row's `db_row` is the bare `comics` table row (the POST
        /api/comics response) — it has no `fmv_notes` column, since that lives
        on the separate `fmv` table, which only the GET endpoint joins. So for
        those rows, rebuild the identical string `_upsert_fmv` already sent the
        server, straight from this same in-memory `fmv` dict: `_build_notes` is
        a pure function of it, so there's no drift from what was persisted. A
        cached row's `db_row` (the GET /api/comics join) already carries the
        real persisted `fmv_notes` verbatim, so read it directly instead.
        `_build_notes` reads a few `fmv` keys (`cv_pct`/`confidence`) directly
        rather than via `.get`; a real fmv dict (from `compute_fmv`/
        `cgc_proxy_fmv`) always has them, but a caller passing a partial dict
        (e.g. a test double) shouldn't crash the whole projection over one
        cosmetic field, so a KeyError there degrades to a null note instead.
        A `ledger-advisory` row (BUI-663) takes this same fresh-row branch —
        it has a top-level `comic_id` key, pinned to None because nothing was
        written — so its notes are rebuilt from the in-memory band and lead
        with the `LEDGER-ADVISORY` token. Its `max_bid` projects as null by
        construction, exactly like a needs-manual row's, while `flag_reason`
        stays null: gate on `source`, never on `flag_reason`, to catch it.
      - source (BUI-549) → the row's own `source` verbatim (`"fresh"`,
        `"cached"`, `"cgc-proxy"`, `"skipped_hand_priced"`,
        `"skipped_lookup_error"`, `"skipped_rejected"` (BUI-639),
        `"skipped_schema_mismatch"` (BUI-930), `"ledger-advisory"`
        (BUI-663), or `"error"`). Without this, a
        `skipped_lookup_error` row (hand-priced provenance unverifiable —
        the lookup FAILED or answered ambiguously, row left
        completely untouched) projects identically to an ordinary
        unpriced/no-comps row: both have every pricing field null. A
        `--brief`-only consumer (no table, no summary) otherwise has no way
        to tell "priced honestly, no comps" apart from "the lookup failed" —
        see BUI-549. `skipped_rejected` needs the same distinction for the
        same reason: it too has every pricing field null despite having
        actually been priced in-memory.
      - provenance (BUI-949) → `_provenance(r)`: the short "what the price
        rests on" cell, additive alongside every field above (never replaces
        `fmv_notes`, which stays the full audit trail). Takes the whole row,
        not just `fmv`, so it can name the skip states (BUI-143/549/639/930)
        that otherwise leave `fmv` empty exactly like a genuine no-comps book
        — the same distinction `source` above exists to carry.
      - active_ask_low / active_ask_n (BUI-954) → the lowest active
        Buy-It-Now ask (and how many) matching a REFUSED row's identity —
        `fmv.get("active_ask_low"/"active_ask_n")`, null on every other row.
        Display only, like `fmv_ungraded_anchor`: never a pool input, never
        a cap.
      - proposal (BUI-1569) → `_build_proposal(r)`, attached by `run()`:
        `{path, max_bid, evidence, curated, old_cap}` on a refused row, else null.
    """
    fmv = r.get("fmv") or {}
    db_row = r.get("db_row") or {}
    if "comic_id" in r:
        comic_id = r.get("comic_id")
        fmv_id = r.get("fmv_id")
        try:
            fmv_notes = _build_notes(fmv) if fmv else None
        except KeyError:
            fmv_notes = None
    else:
        comic_id = db_row.get("id")
        fmv_id = db_row.get("fmv_id")
        fmv_notes = db_row.get("fmv_notes")
    return {
        "item_id": (r.get("input") or {}).get("item_id"),
        "comic_id": comic_id,
        "fmv_id": fmv_id,
        "max_bid": fmv.get("max_bid"),
        # BUI-1497: the wish-list tier passed in, and the bid before the tier
        # floor raised it (null when the floor changed nothing).
        "wish_tier": (r.get("input") or {}).get("wish_tier"),
        "default_max_bid": fmv.get("default_max_bid"),
        "flag_reason": fmv.get("flag_reason"),
        "confidence": fmv.get("confidence"),
        "fmv_low": fmv.get("fmv_low"),
        "fmv_high": fmv.get("fmv_high"),
        "fmv_notes": fmv_notes,
        # BUI-930: the price identity and basis an orchestrator threads into
        # `gixen build-batch` / `POST /api/bids` and, later, `/comic:verify`.
        # Null on a raw row rather than the `none`/`universal` sentinels: a
        # raw row's `--brief` line is unchanged for every consumer that
        # predates this, and the sentinels are the server's contract for what
        # an ABSENT value means, so null says exactly the same thing.
        "certifier": fmv.get("certifier"),
        "label": fmv.get("label"),
        "pricing_basis": fmv.get("pricing_basis"),
        # BUI-1219: additive. `bid_tier` is the five-tier label
        # (VERY HIGH..VERY LOW, null on a flagged or slab row); `bid_basis`
        # says what `max_bid` was built from: "median" (1.00 x median, at most
        # fmv_high) or "high" (bid_factor x fmv_high).
        "median": fmv.get("median"),
        "bid_tier": fmv.get("bid_tier"),
        "bid_basis": fmv.get("bid_basis"),
        # BUI-1242: on a slab row, the pre-widening band top `max_bid` was
        # built from (the published `fmv_high` is widened). Null on raw rows.
        "bid_high": fmv.get("bid_high"),
        "source": r.get("source"),
        # BUI-949: additive — every key above is unchanged, so an existing
        # `--brief` consumer that ignores unknown keys sees no drift.
        "provenance": _provenance(r),
        # BUI-954: the active-ask ceiling — null on every row without one
        # (priced, cached, or a fetch that errored/found nothing; see
        # `_maybe_attach_active_ask_ceiling`). Display only: never read back
        # as a price, only shown alongside one.
        "active_ask_low": fmv.get("active_ask_low"),
        "active_ask_n": fmv.get("active_ask_n"),
        # BUI-1569: what to do with a refused book, null on every other row.
        "proposal": r.get("proposal"),
    }


def _print_brief(rows: list[dict]) -> None:
    """BUI-362: one compact JSON object per row (JSON Lines) on stdout."""
    for r in rows:
        click.echo(json.dumps(_brief_row(r)))


def _is_fetch_error(r: dict) -> bool:
    """BUI-143: distinguish a provider fetch FAILURE (quota exhausted / outage)
    from a book that genuinely has zero comps. Both yield n=0 and otherwise look
    identical, so without this an operator can mistake an API outage for "these
    books are illiquid" and bid blind. A fetch error leaves comps empty while
    every query in queries_used carries an 'error'; a real no-comps book ran its
    queries cleanly (no 'error' key).

    BUI-565: a book whose fetch RAISED before any tier ran has an EMPTY
    queries_used, which the `if not queries` guard below reads as "nothing was
    attempted" — a genuine no-comps book. `_compute_and_upsert_one` sets an
    explicit `fetch_error` flag on those rows precisely because the
    queries_used trail cannot carry the signal; honour it first so they render
    as 'fetch-err' and land in the run's fetch-err warning count rather than
    as a bland 'n/a'."""
    if r.get("fetch_error"):
        return True
    if r.get("comp_count_total"):
        return False
    queries = r.get("queries_used") or []
    if not queries:
        return False
    return all(q.get("error") for q in queries)


def _cell(value) -> str:
    """Render a table cell None-safe. A row that never reached pricing — the
    BUI-928 certified punt carries `confidence: None` — must not crash the
    renderer's `:<12` format spec (`None.__format__` rejects any spec)."""
    return "?" if value is None else str(value)


def _money_cell(value) -> str:
    """`$90` for a fresh int or a stored REAL `90.0` alike (BUI-1219: a
    cache hit now carries the stored median); `$?` when absent."""
    if value is None:
        return "$?"
    return f"${value:g}" if isinstance(value, float) else f"${value}"


def _print_table(rows: list[dict]) -> None:
    click.echo(f"{'#':>3}  {'Comic':<30} {'Grade':>5}  "
               f"{'FMV':<14} {'Med':>5}  {'n':>3}  {'CV':>5}  "
               f"{'Conf':<12} {'Provenance':<24} {'Max bid':>7}  Source")
    click.echo("-" * 130)
    for i, r in enumerate(rows, 1):
        inp = r["input"]
        label = f"{inp.get('title','?')} #{inp.get('issue','?')}"
        grade = inp.get("grade")
        fmv = r.get("fmv") or {}
        if fmv.get("flag_reason"):
            # BUI-86: needs manual pricing — distinct from a genuine no-comps row.
            fmv_str = f"manual:{fmv['flag_reason']}"
            # BUI-940: a refused GRADED row (punt) still carries the
            # exact-grade sale(s) and nearest rungs the math looked at
            # before punting — show them here instead of leaving the cell
            # blank beyond the reason. A raw (non-graded) needs_manual row,
            # or a graded pre-fetch punt with nothing fetched, has no
            # evidence to add and this is a no-op for it.
            evidence = _graded_punt_evidence_tokens(fmv)
            if evidence:
                fmv_str += " " + " ".join(evidence)
            med_str = "—"
            if fmv.get("pricing_basis") == _CEILING_BASIS:
                # BUI-1028: refused, but carrying a ceiling cap — the one
                # number on a refused row a snipe may use. Worded "cap" so it
                # is never read as an FMV.
                mb_str = ("BIN" if fmv.get("bin_listing")
                          else "confirm" if fmv.get("cap_unconfirmed")
                          else f"{_money_cell(fmv.get('max_bid'))} cap")
            else:
                mb_str = "manual"
        elif fmv.get("ledger_advisory"):
            # BUI-663: a degraded-mode band priced from STORED comps after both
            # providers failed. Checked here — above every branch that renders
            # a normal price — because this row has a real `fmv_low`/`fmv_high`
            # and no `flag_reason`, so the generic priced branch below would
            # otherwise render it as an ordinary live range whose max bid just
            # happens to print as "$?". The Max-bid column says "advisory", not
            # a number and not "manual": there is no cap to propose and the
            # operator must not read one into the blank.
            fmv_str = f"${fmv['fmv_low']}–${fmv['fmv_high']} LEDGER"
            med_str = f"${fmv.get('median') or '?'}"
            mb_str = "advisory"
        elif fmv.get("graded") and fmv.get("fmv_low") is not None:
            # BUI-930: the slab itself was priced. Checked ABOVE every other
            # priced branch because a graded band must never render in the
            # same shape as a raw one — the two are different markets at
            # different orders of magnitude, and the certifier token is the
            # only thing on this line that says which.
            basis = fmv.get("pricing_basis")
            certifier = fmv.get("certifier") or "?"
            if basis == "ladder":
                # BUI-1242: the published ladder band is the point +/-15%.
                fmv_str = (f"${fmv['fmv_low']}–${fmv['fmv_high']} "
                           f"{certifier}-ldr")
            else:
                fmv_str = f"${fmv['fmv_low']}–${fmv['fmv_high']} {certifier}"
            med_str = f"${fmv.get('median') or '?'}"
            # R34: a BIN listing has no auction, so there is no cap to show.
            # A distinct token, never a number and never "manual": the band
            # beside it is real and the operator must not read a cap into the
            # blank.
            mb_str = "BIN" if fmv.get("bin_listing") else f"${fmv.get('max_bid') or '?'}"
        elif fmv.get("cgc_proxy"):
            # BUI-348: CGC-proxy band (raw priced off the slab ladder) — mark it
            # so it's never conflated with a real raw-comp range.
            fmv_str = f"${fmv['fmv_low']}–${fmv['fmv_high']} cgc"
            med_str = f"${fmv.get('median') or '?'}"
            mb_str = f"${fmv.get('max_bid') or '?'}"
        elif fmv.get("interpolated"):
            # BUI-306 §7: interpolated point estimate (fmv_low == fmv_high) — mark
            # it so it's never conflated with a real direct-comp range.
            fmv_str = f"${fmv['fmv_high']} interp"
            med_str = f"${fmv.get('median') or '?'}"
            mb_str = f"${fmv.get('max_bid') or '?'}"
        elif fmv.get("fmv_low") is not None:
            fmv_str = f"${fmv['fmv_low']}–${fmv['fmv_high']}"
            med_str = _money_cell(fmv.get("median"))
            mb_str = f"${fmv.get('max_bid') or '?'}"
            if fmv.get("bid_basis") == "median":
                # BUI-1219: built from the median (1.00 x median, at most
                # fmv_high), not bid_factor x fmv_high.
                mb_str += " med"
        elif r.get("source") == "skipped_lookup_error":
            # BUI-544/BUI-775: never priced this run — the hand-price guard
            # could not reach a verdict (lookup failed, or answered
            # ambiguously), so the book was skipped. It has no comps and no
            # queries, so without this branch it would render as a bland 'n/a'
            # and read as "illiquid" (the BUI-143 trap) or be mistaken for the
            # hand-priced skip. Distinct token, distinct source column; the
            # per-book reason is in the summary and the row's `error`.
            fmv_str = "skip:unverified"
            med_str = "—"
            mb_str = "—"
        elif r.get("source") == SOURCE_LISTING_TITLE:
            # BUI-1225: listing-style title refused before any fetch/write.
            fmv_str = "skip:title"
            med_str = "—"
            mb_str = "—"
        elif r.get("source") == SOURCE_SCHEMA_MISMATCH:
            # BUI-930: never priced this run — the comics server cannot
            # describe a price's certifier, so every certified row was
            # refused before any read or write. Distinct token so it can't be
            # read as a thin pool, a fetch-err, or either of the two skips
            # below: nothing was attempted for this book at all.
            fmv_str = "skip:schema"
            med_str = "—"
            mb_str = "—"
        elif r.get("source") == "skipped_rejected":
            # BUI-639: priced in-memory, but the write was PERMANENTLY
            # rejected (422) — never persisted, no comic_id/fmv_id. Distinct
            # token so it can't be mistaken for a genuine no-comps 'n/a', a
            # fetch-err, or the skipped_lookup_error skip above.
            fmv_str = "skip:422"
            med_str = "—"
            mb_str = "—"
        elif _is_fetch_error(r):
            # BUI-143: the sold-comps fetch FAILED for this book — not zero comps.
            # Render distinctly so it isn't mistaken for a legitimately empty pool.
            fmv_str = "fetch-err"
            med_str = "—"
            mb_str = "—"
        elif fmv.get("non_usd_dropped"):
            # BUI-678: a THIRD category, distinct from both `fetch-err` above
            # and the genuine-no-comps `n/a` below — the fetch SUCCEEDED
            # (queries_used carries no 'error') but the BUI-675 currency gate
            # rejected every comp it returned. Reachable only once fmv_low is
            # confirmed None above, so this is always a fully-emptied pool,
            # never a partial one. Naming the count keeps an operator from
            # reading this row as "illiquid" the way a bare 'n/a' would.
            fmv_str = f"0 comps ({fmv['non_usd_dropped']} non-USD dropped)"
            med_str = "n/a"
            mb_str = "n/a"
        else:
            fmv_str = "n/a"
            med_str = "n/a"
            mb_str = "n/a"
        if fmv.get("default_max_bid") is not None:
            # BUI-1497: a wish-list tier raised this bid. Show both numbers.
            tier = str(inp.get("wish_tier")).replace("_", "-")
            mb_str = f"${fmv['max_bid']} {tier} (${fmv['default_max_bid']})"
        # BUI-949: same dispatch `_brief_row` uses for its `provenance` key —
        # reads the raw row/`fmv` dict directly, never the `fmv_str`/`mb_str`
        # display strings just built above, so this cell can't drift from
        # what `--brief` consumers see for the identical row.
        prov_str = _provenance(r)
        click.echo(
            f"{i:>3}  {label[:30]:<30} {str(grade):>5}  "
            f"{fmv_str:<14} {med_str:>5}  {_cell(fmv.get('n')):>3}  "
            f"{_cell(fmv.get('cv_pct')):>5}  "
            f"{_cell(fmv.get('bid_tier') or fmv.get('confidence')):<12} "
            f"{prov_str:<24} "
            f"{mb_str:>7}  {r['source']}"
        )

    # BUI-143: a whole batch run during a provider outage/quota-exhaustion would
    # otherwise print every row as a bland 'n/a'. Surface the failure loudly so
    # the operator checks the key/quota and re-runs instead of bidding blind.
    n_fetch_err = sum(1 for r in rows if _is_fetch_error(r))
    if n_fetch_err:
        click.echo(
            f"\n⚠️  {n_fetch_err} book(s) marked 'fetch-err': the comp fetch "
            f"FAILED (sold-comps.com quota exhausted, outage, or — BUI-565 — "
            f"a per-book error in ebay-sold-comps), NOT zero comps. Check each "
            f"row's `error` plus SOLD_COMPS_KEY and its quota, then re-run — "
            f"do not treat these as illiquid.",
            err=True,
        )

    # BUI-535: surface a tripped ebay-sold-comps circuit breaker on STDOUT
    # (distinct from that subprocess's own one-time stderr warning) so an
    # operator reading only the human table/summary still learns the batch
    # was affected — "outage", not "priced".
    n_breaker_tripped = sum(1 for r in rows if r.get("breaker_tripped"))
    if n_breaker_tripped:
        click.echo(
            f"\nsold-comps.com circuit breaker tripped during this run — "
            f"{n_breaker_tripped} book(s) affected (served cache-only or "
            "fetch-err). Re-run later once sold-comps.com recovers."
        )


# ─── Cross-grade inversion sweep (BUI-583) ────────────────────────────────────
#
# A consistency check over EXISTING `fmv` rows: same comic, higher grade priced
# below a lower one. Costs zero provider requests — no sold-comps call, no
# quota, no rate-limit exposure — so unlike a re-price it is safe to run
# over the whole table on demand.
#
# Rows are grouped by the comic_id the server returns (`id`), NOT by
# title/issue/year. That is load-bearing, not incidental: a base cover and its
# Newsstand variant are DISTINCT comics rows sharing all three of those fields,
# and they legitimately price differently. Grouping on title/issue/year would
# compare across them and manufacture inversions (in the live table 8
# title/issue/year groups span two comic_ids, and 7 of the 8 are distinguished
# only by `comics.variant`). comic_id is the true identity, so grouping on it
# sidesteps the ambiguity entirely rather than trying to reconstruct it —
# still the right call now that BUI-777 makes `variant` readable here, since
# reconstructing an identity the server already hands us is strictly worse.

def fetch_inversions(server_url: str) -> list[dict] | None:
    """Every cross-grade inversion currently persisted, or None if the read failed.

    Returns one dict per offending pair: comic_id / title / issue / year, the
    two grades, and each side's band. None (not []) on a failed server read, so
    a caller never reports "no inversions" from a call that never landed.
    """
    rows = _get_json_or_warn(
        f"{server_url}/api/comics", params={},
        warn="cross-grade inversion sweep: /api/comics read failed",
        default=_LOOKUP_FAILED,
    )
    if rows is _LOOKUP_FAILED or not isinstance(rows, list):
        return None

    by_comic: dict[int, list[dict]] = {}
    for r in rows:
        comic_id = r.get("id")
        if comic_id is None or r.get("grade") is None:
            continue
        by_comic.setdefault(comic_id, []).append(r)

    findings: list[dict] = []
    for comic_id, group in sorted(by_comic.items()):
        bands = {float(r["grade"]): r for r in group}
        pairs = fmv_math.cross_grade_inversions(
            (float(r["grade"]), r.get("fmv_low"), r.get("fmv_high")) for r in group
        )
        for g_lo, g_hi in pairs:
            lo_row, hi_row = bands[g_lo], bands[g_hi]
            findings.append({
                "comic_id": comic_id,
                "title": lo_row.get("title"),
                "issue": lo_row.get("issue"),
                "year": lo_row.get("year"),
                "lower_grade": g_lo,
                "lower_low": lo_row.get("fmv_low"),
                "lower_high": lo_row.get("fmv_high"),
                "higher_grade": g_hi,
                "higher_low": hi_row.get("fmv_low"),
                "higher_high": hi_row.get("fmv_high"),
            })
    return findings


def run_inversion_sweep(*, server_url: str | None) -> None:
    """Driver for `comic-fmv --inversion-sweep`. Prints and returns.

    Exits 1 on a configuration or server failure — never a clean "0 inversions"
    from a read that never landed. Reporting only: nothing is written back and
    no price is altered.
    """
    if not server_url:
        click.echo("Error: COMICS_SERVER_URL must be set. The inversion sweep "
                   "reads existing FMV rows from the server.", err=True)
        sys.exit(1)

    findings = fetch_inversions(server_url)
    if findings is None:
        click.echo("Error: cross-grade inversion sweep failed to read the "
                   "comics server; no verdict rendered.", err=True)
        sys.exit(1)

    if not findings:
        click.echo("No cross-grade FMV inversions found.")
        return

    click.echo(f"{len(findings)} cross-grade FMV inversion(s) — a higher grade "
               f"priced below a lower grade of the same book:\n")
    for f in findings:
        label = f"{f['title']} #{f['issue']}"
        if f.get("year"):
            label += f" ({f['year']})"
        lo = f"{f['lower_grade']:g} ${f['lower_low']:g}-{f['lower_high']:g}"
        hi = f"{f['higher_grade']:g} ${f['higher_low']:g}-{f['higher_high']:g}"
        click.echo(f"{f['comic_id']:>6}  {label[:34]:<34} {lo:>18}  >  {hi}")
    click.echo("\nAdvisory only: no price was changed. At least one pool in "
               "each pair is suspect — decide by hand which, then re-run "
               "`comic-fmv --force` on that book or hand-price the bad row. "
               "Note the two grades may have been priced weeks apart, so check "
               "the notes' dates before reading an inversion as a bad pool.")


# ─── BUI-950 — the slab watch set (read-only, prints and exits) ──────────────


def run_list_slab_watch(*, server_url: str | None) -> None:
    """Driver for `comic-fmv --list-slab-watch`. Prints and returns.

    Mirrors `run_inversion_sweep`/`run_sentinel_probe`'s report-mode shape
    (fixed server dependency, exit 1 on a config/read failure, never a
    misleadingly-clean empty result from a call that never landed) — this is
    the third such mode, appended rather than folded into any of the
    existing pricing functions above, so the collection job in BUI-950's
    next wave and a human running `comic-fmv --list-slab-watch` by hand see
    exactly the same set `GET /api/comics/slab-watch` serves (the hand
    override toggle lives at `POST /api/comics/{id}/slab-watch`, and the
    `SLAB_WATCH_MIN_FMV` threshold is documented on that endpoint — this
    function only reads and prints, it changes nothing).

    Reporting only: no comps are fetched, nothing is written. Exits 1 on a
    missing `--server-url`/`COMICS_SERVER_URL` or a failed/malformed server
    read — never a clean "0 books" printed from a read that never landed.
    """
    if not server_url:
        click.echo("Error: COMICS_SERVER_URL must be set. --list-slab-watch "
                   "reads the slab watch set from the comics server.",
                   err=True)
        sys.exit(1)

    result = _get_json_or_warn(
        f"{server_url}/api/comics/slab-watch", params={},
        warn="slab watch set: /api/comics/slab-watch read failed",
        default=_LOOKUP_FAILED,
    )
    if result is _LOOKUP_FAILED or not isinstance(result, dict):
        click.echo("Error: failed to read the slab watch set from the comics "
                   "server; no list rendered.", err=True)
        sys.exit(1)

    items = result.get("items") or []
    threshold = result.get("threshold")
    click.echo(
        f"Slab watch set: {result.get('count', len(items))} book(s) "
        f"(threshold ${threshold:g})" if isinstance(threshold, (int, float))
        else f"Slab watch set: {result.get('count', len(items))} book(s)"
    )
    if not items:
        return

    for it in items:
        label = f"{it.get('title')} #{it.get('issue')}"
        if it.get("year"):
            label += f" ({it['year']})"
        raw_high = it.get("raw_high")
        raw_high_str = f"${raw_high:g}" if isinstance(raw_high, (int, float)) else "—"
        click.echo(
            f"{it.get('comic_id'):>6}  {label[:40]:<40} "
            f"{it.get('reason', '?'):<9} {it.get('certifier', '?'):<4} "
            f"raw_high={raw_high_str}"
        )


# ─── BUI-951 — scheduled slab-comp collection for the watch set ──────────────
#
# `comic-fmv --slab-watch-collect`: a launchd job (com.comics.slab-watch-collect,
# scripts/launchd/), never an interactive mode. It reads `GET
# /api/comics/slab-watch` (BUI-950's watch set) and, for each book the ledger
# hasn't observed in the last `_SLAB_WATCH_COLLECT_FRESHNESS_DAYS`, fetches ONE
# certifier-targeted query (`build_query`'s `graded_target` knob,
# apps/ebay/src/sold_comps.py:964 — a certified fetch collapses to exactly one
# query, so "books fetched" and "provider requests" are the same number here)
# and posts the surviving slab comps through the SAME guard-and-post steps
# `_compute_graded_one` runs for a live pricing fetch: the certifier/label
# identity filter, the BUI-946/947 dropped-id exclusion stamp, then
# `_post_comps` (`pool='slab'`, `provenance='live'`, both set inside
# `_comp_to_ledger_item`).
#
# Deliberately NOT a call into `_compute_graded_one`/`run()`: this mode prices
# nothing (no `fmv_math.graded_fmv`, no `/api/comics` upsert) — it only grows
# the comps ledger, using the `comic_id` the watch-set endpoint already
# resolved. Reusing the pricing path's own guard/merge/post code directly
# (rather than reimplementing it) would have meant refactoring `run()`'s
# certified branch to separate "guard and post" from "price and upsert" — the
# License to Stop case in the ticket. It didn't come to that: `_post_comps`,
# `_post_comps_exclusions` and `_fetch_ledger_comps` are already the right
# shape as standalone functions, and only the certifier/label identity filter
# (`_compute_graded_one`'s `live_slab = [...]` line) needed duplicating, which
# is four lines, not a refactor.

# BUI-951's freshness gate: skip a book whose ledger already holds a
# `pool='slab'` observation for this certifier within this many days. Sized
# to the ticket's own math — both sold-comps providers serve a ~90-day sold
# window (see `_fetch_ledger_comps`'s docstring), so a 4-weekly cadence sees
# every sale at least twice, and the ledger read costs nothing (no provider
# request) so checking it before every fetch is free.
_SLAB_WATCH_COLLECT_FRESHNESS_DAYS = 21.0

# Hard per-run cap on provider requests. `SLAB_WATCH_MAX_REQUESTS` (env,
# read fresh per run — no launchd restart needed to change it) overrides
# this; `run_slab_watch_collect`'s own `max_requests` kwarg overrides both
# (used by tests and any future caller that isn't the CLI).
_SLAB_WATCH_COLLECT_DEFAULT_MAX_REQUESTS = 80

# No per-book label override exists on the watch-set endpoint today (same gap
# `_book_label` documents for a hand-priced batch row) — every collected slab
# targets the universal-label pool, same default `_book_label` falls back to.
_SLAB_WATCH_COLLECT_LABEL = _RAW_LABEL


def _slab_watch_max_requests(override: int | None) -> int:
    """Resolve the per-run provider-request cap (BUI-951).

    `override` (an explicit kwarg — tests, or a future CLI flag) wins over
    `SLAB_WATCH_MAX_REQUESTS`, which wins over the default. An unparseable env
    value warns and falls back rather than crashing an unattended scheduled
    job over a typo'd `.env` file.
    """
    if override is not None:
        return override
    raw = os.environ.get("SLAB_WATCH_MAX_REQUESTS")
    if not raw:
        return _SLAB_WATCH_COLLECT_DEFAULT_MAX_REQUESTS
    try:
        return int(raw)
    except ValueError:
        click.echo(
            f"Warning: SLAB_WATCH_MAX_REQUESTS={raw!r} does not parse as an "
            "int; using the default "
            f"({_SLAB_WATCH_COLLECT_DEFAULT_MAX_REQUESTS}).",
            err=True,
        )
        return _SLAB_WATCH_COLLECT_DEFAULT_MAX_REQUESTS


def _parse_ledger_timestamp(value: object) -> datetime | None:
    """Best-effort parse of a `comps` row's `observed_at`/`last_seen_at` into
    a UTC-aware datetime, or None for anything unreadable.

    Two producers, two shapes, both handled by one `datetime.fromisoformat`
    call: `observed_at` is written by `_observed_at_iso` as a UTC
    `.isoformat()` string (`T` separator), while `last_seen_at` is SQLite's
    own `datetime('now')` — a naive "YYYY-MM-DD HH:MM:SS" string that
    `fromisoformat` also accepts (it round-trips `str(datetime)`'s space
    separator). A naive result is assumed UTC, matching SQLite's own clock,
    never local time. Returns None rather than raising on anything else — a
    malformed timestamp must read as "not fresh" (fetch it), never crash the
    freshness check.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _slab_ledger_freshest(rows: list[dict]) -> datetime | None:
    """The most recent observation timestamp across every row's
    `observed_at`/`last_seen_at`, or None when every row/field is missing or
    unparseable — which the caller treats as "not fresh" (the safe direction:
    it costs one extra provider request rather than silently skipping a book
    whose ledger data can't be read)."""
    stamps = [
        dt
        for row in rows if isinstance(row, dict)
        for dt in (_parse_ledger_timestamp(row.get("observed_at")),
                   _parse_ledger_timestamp(row.get("last_seen_at")))
        if dt is not None
    ]
    return max(stamps) if stamps else None


def _ping_slab_watch_collect_heartbeat(server_url: str, *, detail: str) -> None:
    """Record the `slab-watch-collect` heartbeat (BUI-951, contract: BUI-602).

    Best-effort, mirroring `_ping_fmv_heartbeat`/`sentinel_probe._ping_heartbeat`
    exactly: a failed ping is reported on stderr and never changes this
    command's exit code. Called ONLY from `run_slab_watch_collect`'s success
    branch — see that function's docstring for what "success" means here
    (BUI-593: a fetch that ran clean but whose ledger write silently failed
    must not ping).
    """
    if _PROBE_MODE:  # BUI-1085: no-write mode never pings
        return
    try:
        resp = requests.post(
            f"{server_url}/api/heartbeat/slab-watch-collect",
            params={"detail": detail},
            timeout=10,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        click.echo(
            f"slab-watch-collect heartbeat ping failed (non-fatal): {e}",
            err=True,
        )


def run_slab_watch_collect(*, server_url: str | None,
                           max_requests: int | None = None) -> int:
    """Driver for `comic-fmv --slab-watch-collect` (BUI-951).

    Returns the process exit code rather than calling `sys.exit` itself, so
    tests (and any future caller) can run it in-process:

    \b
      0 — success. Includes a run where every watch-set book was skipped by
          the freshness gate — "zero results is a success" (the heartbeat
          contract's own rule, docs/reference/job-heartbeat-contract.md) —
          and a run that hit the request cap with everything it DID attempt
          succeeding (the leftover books are simply next run's job, not a
          failure of this one).
      1 — at least one book's comp fetch or ledger write failed. The run
          still processes every OTHER book rather than aborting (a scheduled
          job with no operator watching it must not let one bad book cost
          the whole batch), but does not ping — a heartbeat pinging over a
          run with a real failure in it would certify the failure as health.
      2 — the run could not start at all (no server URL, or the watch-set
          read itself failed) — never pings, and never touches the ledger.

    Deliberately never calls `sys.exit`: every failure path below is
    reported on stderr and folded into the return code instead, so a bug in
    ONE book's processing can't take the interpreter down mid-batch the way
    an uncaught exception would (see `_post_comps`'s docstring for the
    precedent — this mirrors its per-book exception posture, not `run()`'s
    batch-wide `_fail_mapping`).
    """
    if not server_url:
        click.echo(
            "Error: COMICS_SERVER_URL must be set. --slab-watch-collect reads "
            "the watch set and writes the comps ledger.", err=True,
        )
        return 2

    watch = _get_json_or_warn(
        f"{server_url}/api/comics/slab-watch", params={},
        warn="slab-watch-collect: /api/comics/slab-watch read failed",
        default=_LOOKUP_FAILED,
    )
    if watch is _LOOKUP_FAILED or not isinstance(watch, dict):
        click.echo(
            "Error: failed to read the slab watch set from the comics "
            "server; the run did not start.", err=True,
        )
        return 2

    items = [it for it in (watch.get("items") or []) if isinstance(it, dict)]
    max_req = _slab_watch_max_requests(max_requests)
    started_at = datetime.now(timezone.utc)

    # Phase 1 — classify every book: skip (fresh) or queue for fetch. The
    # ledger read here is a comics-server GET, never a provider request, so
    # every book gets checked regardless of the cap below.
    to_fetch: list[dict] = []
    ledger_by_idx: dict[int, list[dict]] = {}
    meta_by_idx: dict[int, dict] = {}
    n_skipped_fresh = 0
    n_skipped_malformed = 0

    for it in items:
        comic_id = it.get("comic_id")
        title = it.get("title")
        issue = it.get("issue")
        if comic_id is None or not title or issue in (None, ""):
            n_skipped_malformed += 1
            click.echo(
                "Warning: slab-watch-collect: skipping a malformed watch-set "
                f"item (comic_id={comic_id!r}, title={title!r}, "
                f"issue={issue!r})", err=True,
            )
            continue
        # BUI-950: the endpoint hard-codes "cgc" today (no per-book grader
        # override yet), but a future one might — pass through whatever the
        # item says and fall back to "cgc" only when it's absent, so a later
        # `"cbcs"` value is honoured rather than silently overwritten.
        certifier = _identity_token(it.get("certifier"), "cgc")
        year = it.get("year")
        ledger_rows = _fetch_ledger_comps(
            server_url, title=title, issue=issue, year=year,
            pool="slab", certifier=certifier,
        ) or []
        freshest = _slab_ledger_freshest(ledger_rows)
        if freshest is not None:
            age_days = (started_at - freshest).total_seconds() / 86400.0
            if age_days <= _SLAB_WATCH_COLLECT_FRESHNESS_DAYS:
                n_skipped_fresh += 1
                continue
        fetch_idx = len(to_fetch)
        to_fetch.append({
            "_idx": fetch_idx, "title": title, "issue": str(issue),
            "year": year, "certifier": certifier,
        })
        ledger_by_idx[fetch_idx] = ledger_rows
        meta_by_idx[fetch_idx] = {
            "comic_id": comic_id, "certifier": certifier,
            "label": _SLAB_WATCH_COLLECT_LABEL, "title": title, "issue": issue,
        }

    # Phase 2 — the hard cap. Applied to the QUEUE, not inside the fetch
    # loop, so "left for next run" is exact rather than an approximation of
    # wherever a retry happened to land.
    leftover = to_fetch[max_req:]
    to_fetch = to_fetch[:max_req]

    n_rows_posted = 0
    n_guard_dropped = 0
    n_ledger_stamped = 0
    any_fetch_failed = False
    any_write_failed = False
    n_books_attempted = len(to_fetch)

    # Phase 3 — one batch subprocess call for every book still queued (never
    # one call per book — see `_fetch_comps`'s own batching contract).
    # `hard_fail=False`: a total fetch failure (binary missing, timeout,
    # unparseable output) must report and return 1, never `sys.exit` an
    # unattended job out from under launchd.
    if to_fetch:
        results = _fetch_comps(to_fetch, force=False, hard_fail=False)
        if results is None:
            any_fetch_failed = True
            click.echo(
                "Error: slab-watch-collect: the batch comp fetch failed; no "
                "slab comps were collected this run.", err=True,
            )
        else:
            results_by_id: dict[object, dict] = {}
            for result in results:
                rid = (result.get("input") or {}).get("_req_id")
                results_by_id[rid] = result

            for fetch_idx in range(len(to_fetch)):
                meta = meta_by_idx[fetch_idx]
                # Named distinctly from the `result` above (not reused): mypy
                # infers a loop variable's type from its first binding, and
                # `results_by_id.get(...)` is `dict | None` where the earlier
                # `for result in results` bound a plain `dict`.
                book_result = results_by_id.get(fetch_idx)
                if book_result is None:
                    # BUI-174/187-shaped guard, softened for this job: `run()`
                    # hard-fails the whole batch on an id/result mismatch;
                    # here one book's missing result must not cost every
                    # other book's already-collected comps, so it is counted
                    # as a per-book fetch failure instead.
                    any_fetch_failed = True
                    click.echo(
                        "Warning: slab-watch-collect: no result for "
                        f"{meta['title']} #{meta['issue']} (comic_id="
                        f"{meta['comic_id']}) — id/result mismatch from "
                        "ebay-sold-comps.", err=True,
                    )
                    continue

                comps = book_result.get("comps", [])
                slab_comps = book_result.get("slab_comps") or []

                # BUI-565's per-book raise, and the BUI-565/570 "fetch error
                # reads as a clean n=0" class it named: both must be caught
                # HERE, before an empty `live_slab` is read as "genuinely no
                # comps, nothing to post" rather than "the fetch failed."
                if book_result.get("error") is not None:
                    any_fetch_failed = True
                    click.echo(
                        "Warning: slab-watch-collect: fetch-err for "
                        f"{meta['title']} #{meta['issue']} (comic_id="
                        f"{meta['comic_id']}): "
                        f"{book_result.get('error') or '<no message>'}", err=True,
                    )
                    continue
                if _is_fetch_error({
                    "comp_count_total": len(comps) + len(slab_comps),
                    "queries_used": book_result.get("queries_used", []),
                }):
                    any_fetch_failed = True
                    click.echo(
                        "Warning: slab-watch-collect: all queries errored "
                        f"for {meta['title']} #{meta['issue']} (comic_id="
                        f"{meta['comic_id']}) — treated as a fetch failure, "
                        "not a genuine zero (BUI-565/570).", err=True,
                    )
                    continue

                # The same identity filter `_compute_graded_one` applies to
                # `live_slab` before posting — a certifier-targeted query can
                # still surface another certifier's slab as incidental noise
                # (BUI-929), and this endpoint has no per-book label override
                # (see `_SLAB_WATCH_COLLECT_LABEL` above).
                certifier, label = meta["certifier"], meta["label"]
                live_slab = [
                    c for c in slab_comps
                    if _identity_token(c.get("certifier"), "") == certifier
                    and _identity_token(c.get("label"), "") == label
                ]
                n_guard_dropped += len(slab_comps) - len(live_slab)

                # BUI-946/947: make this run's guard drops durable against the
                # STORED copy of the same listing, exactly as
                # `_compute_graded_one` does at merge time — unconditional,
                # relying on `_post_comps_exclusions`' own no-op guard for the
                # (overwhelmingly common) case where nothing was dropped.
                ledger_rows = ledger_by_idx[fetch_idx]
                dropped_ids = {
                    str(d["product_id"])
                    for d in (book_result.get("graded_identity_dropped_ids") or [])
                    if isinstance(d, dict) and d.get("product_id") not in (None, "")
                }
                dropped_rows = [
                    c for c in ledger_rows
                    if c.get("product_id") not in (None, "")
                    and str(c["product_id"]) in dropped_ids
                ]
                n_ledger_stamped += _post_comps_exclusions(
                    server_url, dropped_rows,
                    book_result.get("graded_identity_dropped_ids") or [],
                )

                posted = _post_comps(server_url, meta["comic_id"], [], live_slab)
                if posted is False:
                    any_write_failed = True
                    click.echo(
                        "Warning: slab-watch-collect: ledger write failed "
                        f"for {meta['title']} #{meta['issue']} (comic_id="
                        f"{meta['comic_id']}); {len(live_slab)} slab row(s) "
                        "fetched but NOT stored.", err=True,
                    )
                elif posted is True:
                    n_rows_posted += len(live_slab)
                # posted is None: nothing to post (live_slab empty) — a
                # genuine zero for this book this round, not a failure.

    elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
    click.echo(
        f"slab-watch-collect: {len(items)} book(s) in the watch set, "
        f"{n_skipped_fresh} skipped (fresh <= "
        f"{_SLAB_WATCH_COLLECT_FRESHNESS_DAYS:g}d), {n_books_attempted} "
        f"fetched, {n_rows_posted} slab row(s) posted, {n_guard_dropped} "
        f"row(s) dropped by identity guards, {n_books_attempted} provider "
        f"request(s), {elapsed:.1f}s elapsed."
    )
    if n_ledger_stamped:
        click.echo(
            f"slab-watch-collect: {n_ledger_stamped} stored ledger row(s) "
            "stamped excluded (BUI-947) alongside this run's live guard "
            "drops.", err=True,
        )
    if leftover:
        left_names = ", ".join(
            f"{meta_by_idx[b['_idx']]['title']} #{meta_by_idx[b['_idx']]['issue']}"
            for b in leftover
        )
        click.echo(
            f"slab-watch-collect: request cap ({max_req}) reached; "
            f"{len(leftover)} book(s) left for the next run: {left_names}",
            err=True,
        )
    if n_skipped_malformed:
        click.echo(
            f"slab-watch-collect: {n_skipped_malformed} malformed watch-set "
            "item(s) skipped.", err=True,
        )

    if any_fetch_failed or any_write_failed:
        return 1

    _ping_slab_watch_collect_heartbeat(
        server_url,
        detail=(f"{n_books_attempted} fetched, {n_rows_posted} row(s) "
               f"posted, {n_skipped_fresh} skipped fresh"),
    )
    return 0


# ─── BUI-1080 — monthly re-run over unpriced rows ────────────────────────────
#
# `comic-fmv --unpriced-rerun`: a launchd job (com.comics.unpriced-rerun,
# scripts/launchd/), never an interactive mode. A refused `fmv` row keeps its
# `flag_reason` until something re-runs it while the comps pool behind it keeps
# growing; two plain re-runs in one week priced far more than any model change.
# This mode is that plain re-run, scheduled.
#
# It reuses `run()` wholesale (an in-memory batch, `books=`): the hand-priced
# guard (`_split_by_db_cache` -> `skipped_hand`), the fetch, the pricing, the
# ceiling cap, the upsert and the ledger post are all the default path. It never
# passes `--force`, so a hand-priced row is skipped exactly as on any default
# run.
#
# Cache decision: `max_age_days=0.0` is passed deliberately. The DB cache would
# not short-circuit a refused row anyway (`_db_lookup` only counts a row with a
# non-null `fmv_low` as a hit, and every row selected here has a null
# `fmv_high`), but 0 states the intent: this mode exists to re-fetch stale
# refusals, so nothing may be answered from the DB cache. The provider response
# cache (ebay-sold-comps, `force=False`) still applies: a fresh cached response
# is the same data a re-fetch would return.
#
# The cap counts BOOKS submitted per run, not provider requests: a raw book
# costs 1-3 provider queries (tiered fetch), a certified one exactly 1. The
# oldest-`updated_at`-first ordering rotates a capped run through the set.

_UNPRICED_RERUN_DEFAULT_MAX_REQUESTS = 150
_UNPRICED_RERUN_CERTIFIERS = ("none", "cgc", "cbcs", "other")
_UNPRICED_RERUN_JOB = "unpriced-rerun"


def _unpriced_rerun_max_requests(override: int | None) -> int:
    """Resolve the per-run cap (BUI-1080): kwarg, then `UNPRICED_RERUN_MAX_REQUESTS`
    (read fresh per run), then the default. Same shape as
    `_slab_watch_max_requests`: an unparseable value warns and falls back."""
    if override is not None:
        return override
    raw = os.environ.get("UNPRICED_RERUN_MAX_REQUESTS")
    if not raw:
        return _UNPRICED_RERUN_DEFAULT_MAX_REQUESTS
    try:
        return int(raw)
    except ValueError:
        click.echo(
            f"Warning: UNPRICED_RERUN_MAX_REQUESTS={raw!r} does not parse as "
            f"an int; using the default ({_UNPRICED_RERUN_DEFAULT_MAX_REQUESTS}).",
            err=True,
        )
        return _UNPRICED_RERUN_DEFAULT_MAX_REQUESTS


def _ping_unpriced_rerun_heartbeat(server_url: str, *, detail: str) -> None:
    """Record the `unpriced-rerun` heartbeat (BUI-1080). Best-effort, called
    ONLY from `run_unpriced_rerun`'s full-success branch."""
    if _PROBE_MODE:
        return
    try:
        resp = requests.post(
            f"{server_url}/api/heartbeat/{_UNPRICED_RERUN_JOB}",
            params={"detail": detail[:300]}, timeout=10,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        click.echo(f"unpriced-rerun heartbeat ping failed (non-fatal): {e}",
                   err=True)


def _ping_unpriced_rerun_failure(server_url: str | None, detail: str) -> None:
    """Best-effort POST /api/heartbeat/unpriced-rerun/failure (BUI-1082), so a
    failed run shows red that day rather than at the staleness backstop."""
    if not server_url or _PROBE_MODE:
        return
    try:
        resp = requests.post(
            f"{server_url}/api/heartbeat/{_UNPRICED_RERUN_JOB}/failure",
            params={"detail": detail[:300]}, timeout=10,
        )
        if resp.status_code == 404:
            click.echo("unpriced-rerun: failure ping 404 — the deployed overlay "
                       "predates BUI-1082; re-deploy the comics server.",
                       err=True)
            return
        resp.raise_for_status()
    except requests.RequestException as e:
        click.echo(f"unpriced-rerun failure ping failed (non-fatal): {e}",
                   err=True)


def _unpriced_state(fmv: dict | None, *, from_db: bool) -> str:
    """Bucket label for the before/after counts: `priced`, `capped`, or
    `flagged:<reason>` (`flagged:unflagged` for a refusal with no reason)."""
    fmv = fmv or {}
    if from_db:
        high, cap, reason = (fmv.get("fmv_high"), fmv.get("fmv_ceiling_cap"),
                             fmv.get("fmv_flag_reason"))
    else:
        high = fmv.get("fmv_high")
        cap = (fmv.get("ceiling_cap")
               if fmv.get("pricing_basis") == _CEILING_BASIS else None)
        reason = fmv.get("flag_reason")
    if high is not None:
        return "priced"
    if cap is not None:
        return "capped"
    return f"flagged:{reason or 'unflagged'}"


def _select_unpriced_rows(server_url: str) -> tuple[list[dict], int, int] | None:
    """Every row with a grade and a null `fmv_high`, across all four certifier
    markets, minus retired `superseded` stubs. Returns
    `(rows, n_no_row, n_superseded)` or None when a read failed (the run
    cannot start). `GET /api/comics` LEFT JOINs, so a comic with no fmv row in
    a market comes back with a null `fmv_id`: that is no row at all, not an
    unpriced one, and is dropped (counted, not re-priced)."""
    rows: list[dict] = []
    n_no_row = 0
    n_superseded = 0
    for certifier in _UNPRICED_RERUN_CERTIFIERS:
        params = {} if certifier == _RAW_CERTIFIER else {"certifier": certifier}
        got = _get_json_or_warn(
            f"{server_url}/api/comics", params=params,
            warn=f"unpriced-rerun: /api/comics read failed ({certifier})",
            default=_LOOKUP_FAILED,
        )
        if got is _LOOKUP_FAILED or not isinstance(got, list):
            return None
        for r in got:
            if not isinstance(r, dict):
                continue
            if r.get("fmv_id") is None or r.get("grade") is None:
                n_no_row += 1
                continue
            # Deploy-order guard (BUI-930): an old server drops `certifier`
            # and would answer a slab query with raw rows, which would then
            # be re-priced as certified books. Refuse to start.
            if certifier != _RAW_CERTIFIER and r.get("certifier") != certifier:
                click.echo(
                    "Error: unpriced-rerun: the comics server does not honour "
                    "the `certifier` filter (predates BUI-924/925); deploy it "
                    "first.", err=True)
                return None
            if r.get("fmv_high") is not None:
                continue
            if r.get("fmv_flag_reason") == "superseded":
                # A retired duplicate stub (BUI-1030) never changes, so it
                # would sort oldest-first and take a cap slot every run while
                # its re-price lands on the canonical row. That row is
                # selected on its own if it is unpriced.
                n_superseded += 1
                continue
            if (r.get("fmv_provenance") == _PROVENANCE_HAND
                    and r.get("fmv_ceiling_cap") is not None):
                # BUI-1569: an approved curated cap. The run would only skip
                # it, and its `updated_at` never moves, so it would hold an
                # oldest-first slot on every run (same trap as above).
                continue
            r = dict(r)
            r["_certifier"] = certifier
            rows.append(r)
    return rows, n_no_row, n_superseded


def _unpriced_book(row: dict) -> dict | None:
    """The in-memory batch entry for one selected row, or None when the row has
    no title/issue to re-price from."""
    title, issue = row.get("title"), row.get("issue")
    if not title or issue in (None, ""):
        return None
    book: dict = {"title": title, "issue": str(issue), "grade": row["grade"]}
    for key in ("year", "locg_id", "locg_variant_id", "variant"):
        if row.get(key) is not None:
            book[key] = row[key]
    if row["_certifier"] != _RAW_CERTIFIER:
        book["certifier"] = row["_certifier"]
        book["label"] = row.get("label") or _RAW_LABEL
    return book


def _fmt_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"


def run_unpriced_rerun(*, server_url: str | None,
                       max_requests: int | None = None,
                       quiet: bool = False) -> int:
    """Driver for `comic-fmv --unpriced-rerun` (BUI-1080). Returns the exit code.

    \b
      0 — success: every fetch and every write it attempted succeeded
          (heartbeat pinged). Includes an empty set and a run that hit the cap.
      1 — a fetch, upsert, ledger write, or provenance lookup failed, or the
          pricing run aborted (failure ping, no success ping).
      2 — could not start (no server URL, a selection read failed).

    A hand-priced row is bucketed `skipped_hand` by the normal path and counts
    as neither success nor failure; a row the server 422-rejects, or whose
    hand-priced provenance could not be verified, counts as a failure.
    """
    if not server_url:
        click.echo("Error: COMICS_SERVER_URL must be set. --unpriced-rerun "
                   "reads and writes the comics server.", err=True)
        return 2

    # BUI-1567: printed here, not by run() (which gets quiet=True below), so
    # the job's log states the cap once even with nothing to re-price.
    _announce_ceiling_cap(quiet=quiet)

    selected = _select_unpriced_rows(server_url)
    if selected is None:
        click.echo("Error: failed to read the unpriced set from the comics "
                   "server; the run did not start.", err=True)
        _ping_unpriced_rerun_failure(server_url, "could not read unpriced set")
        return 2
    rows, n_no_row, n_superseded = selected

    candidates: list[tuple[dict, dict]] = []
    n_malformed = 0
    for row in rows:
        book = _unpriced_book(row)
        if book is None:
            n_malformed += 1
            click.echo("Warning: unpriced-rerun: skipping a row with no "
                       f"title/issue (comic id={row.get('id')!r}).", err=True)
            continue
        candidates.append((row, book))

    # Oldest `updated_at` first (never-stamped first), comic id as the stable
    # tiebreak, so a capped run rotates through the set across months.
    candidates.sort(key=lambda rb: (rb[0].get("fmv_updated_at") or "",
                                    rb[0].get("id") or 0))
    max_req = _unpriced_rerun_max_requests(max_requests)
    batch_rows = candidates[:max(max_req, 0)]
    n_left = len(candidates) - len(batch_rows)

    before: dict[str, int] = {}
    for row, _ in candidates:
        key = _unpriced_state(row, from_db=True)
        before[key] = before.get(key, 0) + 1
    click.echo(f"unpriced-rerun: BEFORE {len(candidates)} unpriced row(s): "
               f"{_fmt_counts(before)}; {n_no_row} market row(s) with no fmv "
               f"row skipped, {n_superseded} superseded stub(s) skipped, "
               f"{n_malformed} malformed skipped.")

    if not batch_rows:
        click.echo("unpriced-rerun: nothing to re-price.")
        _ping_unpriced_rerun_heartbeat(server_url,
                                       detail="0 re-priced, nothing unpriced")
        return 0

    started_at = datetime.now(timezone.utc)
    failures: list[str] = []
    final: list[dict] = []
    try:
        final = run(batch_path=None, out_path=None, max_age_days=0.0,
                    force=False, quiet=True, server_url=server_url,
                    books=[b for _, b in batch_rows], announce_cap=False)
    except SystemExit as exc:
        failures.append(f"pricing run aborted (exit {exc.code})")
    except Exception as exc:  # noqa: BLE001 — unattended job: report, never crash
        failures.append(f"pricing run raised {exc!r}")

    if final and len(final) != len(batch_rows):
        failures.append(f"result count mismatch ({len(final)} for "
                        f"{len(batch_rows)} books)")
        final = []

    after = dict(before)
    n_skipped_hand = 0
    n_queries = 0
    n_priced_now = 0
    for (row, _), res in zip(batch_rows, final):
        src = res.get("source")
        who = (row.get("title"), row.get("issue"))
        if src == "skipped_hand_priced":
            n_skipped_hand += 1
            continue
        if src in ("skipped_lookup_error", "skipped_rejected",
                   SOURCE_SCHEMA_MISMATCH, SOURCE_LISTING_TITLE):
            failures.append(f"{src}: {who}")
            continue
        if src != "fresh":  # "error", ledger advisory, ...: nothing was written
            failures.append(f"{src}: {who}")
            continue
        n_queries += len(res.get("queries_used") or [])
        if (_is_fetch_error(res) or res.get("breaker_tripped")
                or res.get("fmv_id") is None
                or res.get("comps_posted") is False):
            failures.append(f"fetch/write failed: {who}")
        new = _unpriced_state(res.get("fmv"), from_db=False)
        old = _unpriced_state(row, from_db=True)
        if new != old:
            after[old] -= 1
            after[new] = after.get(new, 0) + 1
            if new == "priced":
                n_priced_now += 1
    after = {k: v for k, v in after.items() if v > 0 and k != "priced"}

    elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
    click.echo(f"unpriced-rerun: AFTER {len(candidates) - n_priced_now} "
               f"unpriced row(s): {_fmt_counts(after)}; {len(batch_rows)} "
               f"re-run ({n_priced_now} newly priced, {n_skipped_hand} "
               f"hand-priced skipped), {n_queries} provider quer"
               f"{'y' if n_queries == 1 else 'ies'}, {elapsed:.1f}s elapsed.")
    if n_left:
        click.echo(f"unpriced-rerun: cap ({max_req}) reached; {n_left} row(s) "
                   "left for the next run (oldest first).", err=True)
    if failures:
        for f in failures[:20]:
            click.echo(f"unpriced-rerun: FAILED {f}", err=True)
        _ping_unpriced_rerun_failure(
            server_url, f"{len(failures)} failure(s): {failures[0]}")
        return 1

    _ping_unpriced_rerun_heartbeat(
        server_url,
        detail=(f"{len(batch_rows)} re-run, {n_priced_now} newly priced, "
                f"{n_left} left over"))
    return 0
