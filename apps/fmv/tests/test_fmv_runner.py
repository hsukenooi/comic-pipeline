"""Tests for fmv_runner.py — the orchestrator.

We mock requests (DB cache + upsert) and subprocess (ebay-sold-comps),
so these tests don't hit the network or shell out.
"""

import itertools
import json
from datetime import date

from unittest.mock import MagicMock, patch
import pytest
import requests

import fmv_math
import fmv_runner


# ─── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def server_url():
    return "http://test-server:8080"


@pytest.fixture(autouse=True)
def _no_first_party_outcomes_by_default(monkeypatch):
    """BUI-286: `_compute_and_upsert_one` now also calls out to
    `_fetch_first_party_outcomes` (a real HTTP GET). None of the tests in this
    file are about that feature — it's covered end-to-end in
    test_first_party_comps.py — so default it to a no-op here rather than
    editing every existing `_compute_and_upsert_one`/`run` call site to mock
    yet another network call it was never testing."""
    monkeypatch.setattr(fmv_runner, "_fetch_first_party_outcomes",
                        lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _no_comps_post_by_default(monkeypatch):
    """BUI-658: `_compute_and_upsert_one` now also calls out to `_post_comps`
    (a real HTTP POST to /api/comics/comps) immediately after the primary
    upsert. None of the tests in this file are about that feature — it's
    covered end-to-end in test_post_comps.py — so default it to a no-op
    (`None` — "nothing to post", not a failure, matching `_post_comps`'s own
    empty-input return) here rather than editing every existing
    `_compute_and_upsert_one`/`run` call site to mock yet another network
    call it was never testing. Mirrors `_no_first_party_outcomes_by_default`
    directly above, which solved the identical problem for BUI-286."""
    monkeypatch.setattr(fmv_runner, "_post_comps", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_ledger_advisory_by_default(monkeypatch):
    """BUI-663: a fetch-err book now also calls out to `_ledger_advisory` (a
    real HTTP GET of /api/comics/comps) before returning. None of the tests in
    this file are about that feature — it's covered end-to-end in
    test_ledger_advisory.py — and every fetch-err assertion here is about the
    NO-advisory outcome, which is what `None` produces. Same pattern as the
    two fixtures above (BUI-286, BUI-658)."""
    monkeypatch.setattr(fmv_runner, "_ledger_advisory", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_identity_rows_by_default(monkeypatch):
    """BUI-775: the hand-priced provenance check now looks a book up by the
    identity the WRITE itself keys on — `(title, issue, grade)` — which is a
    real HTTP GET, and is now made for EVERY graded book rather than only for
    the ones carrying a `locg_id`. Default it to "the server holds no such
    row" (`[]`), which is exactly the verdict every pre-existing test in this
    file already asserts by stubbing `_db_lookup` to None, so tests about
    other features keep testing those. Tests that ARE about this path override
    it locally (an inner `patch` wins over a monkeypatch). Same pattern as the
    three fixtures above (BUI-286, BUI-658, BUI-663)."""
    monkeypatch.setattr(fmv_runner, "_db_lookup_by_identity",
                        lambda *a, **k: [])


_GRADED_AS_OF = date(2026, 9, 21)
# Captured before any fixture can patch it, the same way
# `_REAL_DB_LOOKUP_BY_IDENTITY` below is.
_REAL_GRADED_AS_OF = fmv_runner._graded_as_of


@pytest.fixture(autouse=True)
def _stub_active_ask_fetch(request, monkeypatch):
    """BUI-954: `_maybe_attach_active_ask_ceiling` runs a real `ebay-fetch`
    subprocess for every refused row a test drives through `run()`. Stub it
    to "no asks" suite-wide so no test reaches eBay; a test that wants a
    ceiling patches `fmv_runner._fetch_active_asks` explicitly (the inner
    patch wins). Found the day the string-grade gate was fixed: the old gate
    had been silently skipping every refused harness row, so the suite had
    never actually exercised this call. `TestActiveAskCeiling` unit-tests
    the helper itself (binary missing, timeout, bad JSON) and needs the real
    function, so it is the one class left unstubbed."""
    if request.cls is not None and request.cls.__name__ == "TestActiveAskCeiling":
        return
    monkeypatch.setattr(fmv_runner, "_fetch_active_asks",
                        lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _pin_graded_as_of(monkeypatch):
    """BUI-948: freeze the graded path's calendar reference.

    Slab comps are now aged against `fmv_runner._graded_as_of()` — real
    `date.today()` in production — instead of the pool's own newest sale. That
    made every graded fixture in this file clock-dependent overnight: the
    `sold_date="2026-09-01"` comps below are full weight today and half weight
    after 2026-11-30, which would have flipped `TestGradedRunEndToEnd` from a
    priced ladder to `ladder_too_thin` on a date nobody chose. Pinning the one
    clock site to the day these fixtures' dates were written for keeps them
    testing the math instead of the calendar.

    It does not hide the clock itself: `TestGradedAsOf` below calls the real
    function and asserts it returns today. Same autouse pattern as the four
    fixtures above."""
    monkeypatch.setattr(fmv_runner, "_graded_as_of", lambda: _GRADED_AS_OF)


_REAL_DB_LOOKUP_BY_IDENTITY = fmv_runner._db_lookup_by_identity


@pytest.fixture
def real_identity_lookup(monkeypatch, _no_identity_rows_by_default):
    """Opt out of `_no_identity_rows_by_default` above, for the tests that are
    ABOUT the BUI-775 lookup and must exercise the real one with only the HTTP
    layer faked. Depends on the autouse fixture explicitly so it is guaranteed
    to run after it rather than relying on pytest's ordering."""
    monkeypatch.setattr(fmv_runner, "_db_lookup_by_identity",
                        _REAL_DB_LOOKUP_BY_IDENTITY)


def _make_book(item_id, title, issue, year, grade, locg_id=None):
    book = {"item_id": item_id, "title": title, "issue": issue,
            "year": year, "grade": grade}
    if locg_id is not None:
        book["locg_id"] = locg_id
    return book


# BUI-956: a per-call counter, not a shared literal ("x") — `comps + first_
# party` is now run through `_dedupe_pool_by_identity` in
# `_compute_and_upsert_one`, which treats two comps sharing a `product_id` as
# the SAME sale regardless of any other field. Every pre-BUI-956 fixture that
# built an N-comp pool via `[_make_comp(p, g) for p in prices]` shared one
# literal "x" across every comp in the pool — harmless before the dedupe
# existed, but it would now silently collapse every such pool down to a
# single comp. `None` still means "give me a fresh id"; pass `product_id=`
# explicitly for a test that is itself about the dedupe.
_next_comp_id = itertools.count()


def _make_comp(price, grade, product_id=None):
    if product_id is None:
        product_id = f"comp{next(_next_comp_id)}"
    return {"product_id": product_id, "title": f"comic {price}",
            "price": price, "grade": grade, "sold_date": "", "buying_format": ""}


def _make_slab_comp(price, grade, product_id="s", *, sold_date="2026-09-01",
                    certifier="cgc", label="universal", page_quality="unknown"):
    """BUI-930: one entry as `ebay-sold-comps`' graded mode returns it — the
    parsed comp plus the three `parse_slab_fields` keys."""
    return {"product_id": product_id, "title": f"CGC {grade} comic {price}",
            "price": price, "grade": grade, "sold_date": sold_date,
            "buying_format": "", "certifier": certifier, "label": label,
            "page_quality": page_quality}


def _stale_hand_lookup(row):
    """A `_db_lookup` side_effect: the normal freshness-gated lookup
    (max_age_days=7 etc.) misses (simulating a stale/absent row), but the
    BUI-533 any-age lookup (max_age_days=None) finds `row`."""
    def _lookup(server, *, locg_id, grade, locg_variant_id=None, max_age_days,
                strict=False):
        return row if max_age_days is None else None
    return _lookup


def _failing_provenance_lookup(fresh_row=None):
    """A `_db_lookup` side_effect for BUI-544: the age-unbounded provenance
    lookup (the `strict=True` one) FAILS, while the normal freshness-gated
    lookup behaves as usual (returns `fresh_row`, a miss by default)."""
    def _lookup(server, *, locg_id, grade, locg_variant_id=None, max_age_days,
                strict=False):
        if strict:
            raise fmv_runner._DbLookupFailed(
                f"comics-server FMV lookup failed for locg_id={locg_id} "
                f"grade={grade}")
        return fresh_row
    return _lookup


# ─── _is_fetch_error / fetch-error vs no-comps (BUI-143) ──────────────────────

class TestFetchErrorSignal:
    def test_all_queries_errored_is_fetch_error(self):
        """A SerpApi quota/outage leaves comps empty with every query carrying an
        'error' — distinct from a genuinely illiquid book."""
        r = {"comp_count_total": 0,
             "queries_used": [{"tier": "base", "error": "RateLimiter 10001"}]}
        assert fmv_runner._is_fetch_error(r) is True

    def test_clean_empty_pool_is_not_fetch_error(self):
        """A book that genuinely has zero comps ran its queries cleanly (no
        'error') — must NOT be flagged as a fetch error."""
        r = {"comp_count_total": 0,
             "queries_used": [{"tier": "base", "nkw": 0}]}
        assert fmv_runner._is_fetch_error(r) is False

    def test_book_with_comps_is_not_fetch_error(self):
        r = {"comp_count_total": 5,
             "queries_used": [{"tier": "base", "error": "x"}]}
        assert fmv_runner._is_fetch_error(r) is False

    def test_bui537_shaped_all_error_entries_still_fetch_error(self):
        """BUI-537 adversarial check: ebay-sold-comps now emits a fuller
        attempt trail (page/outcome on every entry, including multiple
        error entries per tier from retried attempts) — the extra fields and
        extra rows must not change the fetch-err verdict for a book where
        every attempt genuinely errored."""
        r = {"comp_count_total": 0,
             "queries_used": [
                 {"tier": "base", "nkw": "x", "page": 1,
                  "outcome": "error:ConnectionError", "error": "refused"},
                 {"tier": "base", "nkw": "x", "page": 1,
                  "outcome": "error:HTTPError", "error": "503"},
             ]}
        assert fmv_runner._is_fetch_error(r) is True

    def test_bui537_shaped_success_entry_never_misclassified_as_fetch_error(self):
        """BUI-537 adversarial check: the new 'page'/'outcome' fields added to
        EVERY entry (including successes) must never cause a successful book
        to be misread as fetch-err — a live/hit success entry has no 'error'
        key regardless of the new fields, so `all(q.get('error') ...)` must
        still be False the moment even one entry is a clean success, even
        when earlier attempts for the SAME tier errored (retry-then-succeed)."""
        r = {"comp_count_total": 3,
             "queries_used": [
                 {"tier": "base", "nkw": "x", "page": 1,
                  "outcome": "error:HTTPError", "error": "503"},
                 {"tier": "base", "nkw": "x", "raw_results": 3, "new_comps": 3,
                  "cached": False, "ebay_url": "ok", "page": 1,
                  "outcome": "live"},
             ]}
        assert fmv_runner._is_fetch_error(r) is False

    def test_table_renders_fetch_err_distinct_from_na(self, capsys):
        """The printed table must mark a fetch-failed book 'fetch-err', not the
        same 'n/a' a legitimately empty book gets, and warn loudly."""
        rows = [
            {"input": {"title": "Outage Book", "issue": "1", "grade": 9.4},
             "fmv": {"fmv_low": None}, "comp_count_total": 0,
             "queries_used": [{"tier": "base", "error": "quota"}],
             "source": "fresh"},
            {"input": {"title": "Illiquid Book", "issue": "2", "grade": 9.4},
             "fmv": {"fmv_low": None}, "comp_count_total": 0,
             "queries_used": [{"tier": "base", "nkw": 0}],
             "source": "fresh"},
        ]
        fmv_runner._print_table(rows)
        out = capsys.readouterr()
        combined = out.out + out.err
        assert "fetch-err" in combined
        assert "do not treat these as illiquid" in combined
        # The genuinely-empty row still reads n/a (only one fetch-err row).
        assert combined.count("fetch-err") >= 1


# ─── _split_by_db_cache ───────────────────────────────────────────────────────

class TestSplitByDbCache:
    def test_force_skips_normal_cache_but_still_checks_hand_priced(self, server_url):
        """BUI-533: --force always bypasses normal DB-cache reuse, but a single
        age-unbounded lookup per eligible book is still required to detect (and
        later echo) any hand-priced override it's about to overwrite — so
        _db_lookup is no longer literally uncalled under --force."""
        books = [_make_book("1", "X", "1", 1990, 9.0, locg_id=100)]
        with patch("fmv_runner._db_lookup", return_value=None) as lookup:
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=True)
            lookup.assert_called_once_with(
                server_url, locg_id=100, grade=9.0, locg_variant_id=None,
                max_age_days=None, strict=True)
        assert cached == {}
        assert len(needs) == 1
        assert needs[0]["_idx"] == 0
        assert skipped_hand == {}
        assert force_notes == {}

    def test_book_without_locg_id_is_not_cache_reused(self, server_url):
        # BUI-153: DB-FMV cache REUSE still requires a locg_id, so a
        # title-derived book (grade set, no locg_id) never lands in `cached` —
        # which is why --max-age-days is inert in the orchestrated /comic:buy
        # flow. BUI-775 narrowed this to reuse only: the hand-priced
        # provenance check is no longer gated on locg_id (see
        # TestSplitByDbCacheHandPricedWithoutLocgId), so `_db_lookup` — the
        # locg-keyed lookup — is still never called, but the book is now
        # checked by the identity the WRITE uses before it reaches compute.
        books = [_make_book("1", "X", "1", 1990, 9.0)]
        with patch("fmv_runner._db_lookup") as lookup, \
             patch("fmv_runner._db_lookup_by_identity",
                   return_value=[]) as identity:
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
            lookup.assert_not_called()
            # BUI-777: `variant` completes the write's key, and a book with no
            # variant asks about the BASE edition (None) — not "any variant".
            identity.assert_called_once_with(
                server_url, title="X", issue="1", grade=9.0, variant=None)
        assert cached == {}
        assert len(needs) == 1
        assert skipped_hand == {}
        assert force_notes == {}

    def test_cache_hit_returns_row(self, server_url):
        books = [_make_book("1", "X", "1", 1990, 9.0, locg_id=100)]
        row = {"id": 1, "fmv_low": 50, "fmv_high": 75, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_updated_at": "2026-05-09T...",
               "title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        with patch("fmv_runner._db_lookup", return_value=row) as lookup:
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert cached == {0: row}
        assert needs == []
        assert skipped_hand == {}
        # A fresh cache hit short-circuits before the hand-priced check runs —
        # a fresh row is never recomputed regardless, so the extra lookup
        # would be pure waste.
        lookup.assert_called_once_with(
            server_url, locg_id=100, grade=9.0, locg_variant_id=None,
            max_age_days=7)

    def test_cache_miss_falls_through(self, server_url):
        books = [_make_book("1", "X", "1", 1990, 9.0, locg_id=100)]
        with patch("fmv_runner._db_lookup", return_value=None):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert cached == {}
        assert len(needs) == 1
        assert needs[0]["_idx"] == 0
        assert skipped_hand == {}
        assert force_notes == {}


# ─── Hand-priced row protection (BUI-533) ─────────────────────────────────────

class TestIsHandPriced:
    def test_hand_section_marker(self):
        assert fmv_runner._is_hand_priced("hand § anchored on the 4.0 sale") is True

    def test_hand_override_marker(self):
        assert fmv_runner._is_hand_priced("hand OVERRIDE: rejecting CLI pool") is True

    def test_plain_notes_not_hand_priced(self):
        assert fmv_runner._is_hand_priced("window=±0.5 | cv=20% | label=HIGH") is False

    def test_none_notes_not_hand_priced(self):
        assert fmv_runner._is_hand_priced(None) is False

    def test_marker_must_be_a_prefix_not_substring(self):
        """A note that merely MENTIONS a hand override mid-string (e.g. an
        automated note referencing why a book was NOT hand-priced) must not
        false-positive — the marker is a provenance prefix, not a keyword."""
        assert fmv_runner._is_hand_priced(
            "window=±0.5 | cv=20% | see hand OVERRIDE policy doc") is False


# BUI-759: the notes prefix of every operator-priced row that existed on the
# live comics server when this gap was measured (2026-08-12) — the seven
# `manual:` ones verbatim from the ticket's table, the five `hand §` ones with
# representative tails (the table recorded only their shared prefix, which is
# the load-bearing part). Seven of them — every `manual:`/`Manual:` one — was False
# under BUI-533's case-sensitive `("hand §", "hand OVERRIDE")` startswith,
# including fmv 767: the ASM #50 (1st Kraven) row hand-priced at $600-680.
#
# This is a CENSUS, not a sample. Its job is to make the next unprotected
# prefix variant fail loudly here instead of silently losing a priced row on
# the Mini: when a new operator convention appears, add its prefix to this list
# — if the matcher does not cover it, this test says so before a batch run
# discovers it the expensive way.
_LIVE_OPERATOR_NOTES_PREFIXES = [
    # fmv 767 — ASM #50, $600-680. The capital M is why matching must be
    # case-insensitive and not merely a longer marker tuple.
    "Manual: CGC-proxy + genuine raw comps (ASM #50",
    "manual: narrowed to +/-1.0 grade window",      # fmv 732
    "manual: narrowed to +/-1.0 grade window",      # fmv 739
    "manual: cross-variant proxy from Newsstand",   # fmv 745
    "manual: one-sided extrapolation below VG-",    # fmv 757
    "manual: exact grade match at VG/FN 5.0",       # fmv 759
    "manual: excluded $59.99 suspect outlier",      # fmv 763
    # The five already protected by BUI-533 — they must STAY protected.
    "hand § anchored on the lone 4.0 sale",         # fmv 733
    "hand § direct comps at this grade",            # fmv 810
    "hand § operator band, CLI pool rejected",      # fmv 862
    "hand § cross-checked against slab ladder",     # fmv 913
    "hand § re-priced after the 2026-08 sale",      # fmv 917
]


class TestIsHandPricedCoversLiveOperatorRows:
    """BUI-759 regression: the guard must cover the prefixes operators
    ACTUALLY write, not the half of the convention BUI-533 sampled."""

    @pytest.mark.parametrize("notes", _LIVE_OPERATOR_NOTES_PREFIXES)
    def test_every_live_operator_row_is_detected(self, notes):
        assert fmv_runner._is_hand_priced(notes) is True

    def test_all_twelve_live_rows_detected(self):
        """The census as a whole — 12/12. A partial regression must name the
        unprotected prefixes, because '7 of 12 protected' is precisely the
        finding this ticket exists for and 'assert False' would not say it."""
        missed = [n for n in _LIVE_OPERATOR_NOTES_PREFIXES
                  if not fmv_runner._is_hand_priced(n)]
        detected = len(_LIVE_OPERATOR_NOTES_PREFIXES) - len(missed)
        assert not missed, (
            f"{detected} of {len(_LIVE_OPERATOR_NOTES_PREFIXES)} live "
            f"operator-priced rows protected; UNPROTECTED: {missed}")

    def test_census_is_never_shrunk(self):
        """Growing this list is fine (a new convention appears); shrinking it
        is how the guard would silently narrow again, so pin the floor at the
        12 rows measured on 2026-08-12."""
        assert len(_LIVE_OPERATOR_NOTES_PREFIXES) >= 12

    def test_markers_are_bare_words(self):
        """`_HAND_PRICE_PREFIX_RE` terminates each marker with `\\b`, which only
        behaves as 'end of the marker word' for a marker made of word chars. A
        punctuated marker ("manual:") would invert the match instead of
        widening it — fail here rather than in a batch run."""
        for marker in fmv_runner._HAND_PRICE_MARKERS:
            assert marker.isalpha(), (
                f"marker {marker!r} is not a bare word — see the contract "
                f"comment above _HAND_PRICE_PREFIX_RE")

    @pytest.mark.parametrize("notes", [
        "manual: narrowed to +/-1.0 grade window",
        "Manual: CGC-proxy + genuine raw comps",
        "MANUAL: shouting operator",
        "manual (BUI-720): repaired from the ledger",   # the BUI-720 row
        "manually re-priced off the lone VF sale",
        "hand § anchored on the 4.0 sale",
        "hand §direct (BUI-720): re-posted to be covered",
        "hand OVERRIDE: rejecting CLI pool",
        "Hand § capitalized by a different operator",
        "  manual: leading whitespace from a paste",
        "hand-priced: hyphenated variant",
    ])
    def test_case_and_punctuation_variants_detected(self, notes):
        assert fmv_runner._is_hand_priced(notes) is True

    @pytest.mark.parametrize("notes", [
        "",
        "window=±0.5 | cv=20% | label=HIGH",
        "window=n/a | cv=12% | label=MEDIUM | manual_review=one_sided",
        # `_build_notes` writes a literal `manual_review=<flag>` token. It is
        # never first today, but if it ever became first it must still read as
        # machine output — `_` is a word char, so the marker's word boundary
        # rejects it. Pinned here so a widening can't quietly claim it.
        "manual_review=one_sided | window=±0.5 | cv=31%",
        "LEDGER-ADVISORY (stale comps, no bid cap) | window=±0.5",
        # An English word that merely BEGINS with a marker is not a provenance
        # claim — this is what a bare `startswith("hand")` would get wrong.
        "handled by the CGC ladder, no raw comps",
        "handoff from the calibration report",
    ])
    def test_machine_and_lookalike_notes_not_hand_priced(self, notes):
        assert fmv_runner._is_hand_priced(notes) is False

    def test_real_machine_written_notes_are_not_hand_priced(self):
        """Tie the false-positive direction to the ACTUAL machine writer rather
        than to a hand-copied fixture: whatever `_build_notes` emits must never
        read as operator provenance, or a default run would refuse to refresh
        its own rows. If someone ever makes `_build_notes` open with a word the
        matcher claims, this fails here."""
        machine = fmv_runner._build_notes(
            {"window": 0.5, "cv_pct": 20, "confidence": "HIGH"})
        assert fmv_runner._is_hand_priced(machine) is False
        advisory = fmv_runner._build_notes(
            {"window": None, "cv_pct": 31, "confidence": "LOW",
             "ledger_advisory": True, "flag_reason": "one_sided"})
        assert fmv_runner._is_hand_priced(advisory) is False


class TestSplitByDbCacheHandPriced:
    def test_stale_hand_priced_row_is_skipped_not_recomputed(self, server_url):
        """The exact 2026-07-24 incident this ticket exists for: a hand-priced
        row old enough that normal cache logic would recompute it must still
        be protected — the staleness must not defeat the protection."""
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                   "fmv_confidence": "low",
                   "fmv_notes": "hand § anchored on the lone 4.0 sale",
                   "fmv_updated_at": "2020-01-01T00:00:00"}  # very stale

        def _lookup(server, *, locg_id, grade, locg_variant_id, max_age_days,
                    strict=False):
            # The normal (max_age_days=7) lookup misses (too stale); the
            # any-age lookup (max_age_days=None) finds it.
            if max_age_days is None:
                return hand_row
            return None

        with patch("fmv_runner._db_lookup", side_effect=_lookup):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert cached == {}
        assert needs == []
        assert skipped_hand == {0: hand_row}
        assert force_notes == {}

    def test_stale_manual_prefixed_row_is_skipped_not_recomputed(self, server_url):
        """BUI-759 at the CONSUMER, not just at the predicate: the real ASM #50
        row (fmv 767, $600-680, `Manual:` with a capital M) went through this
        exact path unprotected. A default run must now leave it untouched."""
        books = [_make_book("1", "The Amazing Spider-Man", "50", 1967, 6.5,
                            locg_id=100)]
        manual_row = {"id": 767, "fmv_low": 600, "fmv_high": 680,
                      "fmv_comps": 4, "fmv_confidence": "medium",
                      "fmv_notes": "Manual: CGC-proxy + genuine raw comps "
                                   "(ASM #50, 1st Kraven)",
                      "fmv_updated_at": "2020-01-01T00:00:00"}  # very stale

        def _lookup(server, *, locg_id, grade, locg_variant_id, max_age_days,
                    strict=False):
            return manual_row if max_age_days is None else None

        with patch("fmv_runner._db_lookup", side_effect=_lookup):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert needs == []                       # never sent to recompute
        assert skipped_hand == {0: manual_row}   # reported as a hand-priced skip
        assert cached == {}
        assert force_notes == {}

    def test_fresh_hand_priced_row_reused_via_normal_cache_path(self, server_url):
        """A hand-priced row that's still FRESH is simply a normal cache hit —
        it's never recomputed either way, so it's returned via `cached`, not
        `skipped_hand` (no need for the extra any-age lookup at all)."""
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                   "fmv_confidence": "low",
                   "fmv_notes": "hand § anchored on the lone 4.0 sale",
                   "fmv_updated_at": "2026-07-24T00:00:00"}
        with patch("fmv_runner._db_lookup", return_value=hand_row) as lookup:
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert cached == {0: hand_row}
        assert skipped_hand == {}
        lookup.assert_called_once()  # only the normal fresh lookup, no extra call

    def test_non_hand_priced_stale_row_still_recomputes(self, server_url):
        """Sanity: the new any-age lookup must not accidentally protect every
        stale row — only ones actually carrying the hand marker."""
        books = [_make_book("1", "X", "1", 1990, 9.0, locg_id=100)]
        normal_row = {"id": 1, "fmv_low": 50, "fmv_high": 75, "fmv_comps": 8,
                     "fmv_confidence": "high",
                     "fmv_notes": "window=±0.5 | cv=20% | label=HIGH",
                     "fmv_updated_at": "2020-01-01T00:00:00"}

        def _lookup(server, *, locg_id, grade, locg_variant_id, max_age_days,
                    strict=False):
            if max_age_days is None:
                return normal_row
            return None

        with patch("fmv_runner._db_lookup", side_effect=_lookup):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert cached == {}
        assert skipped_hand == {}
        assert len(needs) == 1
        assert needs[0]["_idx"] == 0

    def test_no_existing_row_at_all_recomputes_normally(self, server_url):
        books = [_make_book("1", "X", "1", 1990, 9.0, locg_id=100)]
        with patch("fmv_runner._db_lookup", return_value=None):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert skipped_hand == {}
        assert len(needs) == 1

    def test_force_overwrites_hand_priced_row_and_records_old_notes(self, server_url):
        """BUI-533 acceptance: --force proceeds to recompute (book lands in
        `needs`, not skipped), but the OLD hand notes are captured so the
        caller can echo them before they're overwritten."""
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300,
                   "fmv_notes": "hand § anchored on the lone 4.0 sale"}
        with patch("fmv_runner._db_lookup", return_value=hand_row):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=True)
        assert skipped_hand == {}
        assert len(needs) == 1  # proceeds to recompute, not skipped
        assert force_notes == {0: "hand § anchored on the lone 4.0 sale"}

    def test_force_on_non_hand_priced_row_records_nothing(self, server_url):
        books = [_make_book("1", "X", "1", 1990, 9.0, locg_id=100)]
        normal_row = {"id": 1, "fmv_low": 50, "fmv_high": 75,
                     "fmv_notes": "window=±0.5 | cv=20% | label=HIGH"}
        with patch("fmv_runner._db_lookup", return_value=normal_row):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=True)
        assert force_notes == {}
        assert len(needs) == 1


class TestSplitByDbCacheLookupFailsClosed:
    """BUI-544: the hand-priced provenance check fails CLOSED.

    `_db_lookup`'s soft-fail posture made a FAILED lookup indistinguishable
    from "no row exists", so a transient comics-server error let a default run
    fall through and recompute — overwriting the hand-priced row the guard
    exists to protect, if the server recovered by upsert time.
    """

    def test_lookup_failure_skips_instead_of_recomputing(self, server_url):
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]
        with patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert needs == []          # never recomputed → never overwritten
        assert cached == {}
        assert list(lookup_err) == [0]
        assert "lookup failed" in lookup_err[0]

    def test_lookup_failure_is_not_counted_as_a_hand_priced_skip(self, server_url):
        """The binding rider: an outage skip must be its OWN category. Folding
        it into `skipped_hand` would let a transient failure under-compute a
        batch while reporting it as normal hand-price protection."""
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]
        with patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert skipped_hand == {}
        assert force_notes == {}
        assert len(lookup_err) == 1

    def test_force_does_not_bypass_the_fail_closed_skip(self, server_url):
        """`--force` may overwrite a hand-priced row, but BUI-533's contract is
        'overwrite AND echo the old notes first'. With the lookup dead we
        cannot echo, so the overwrite would destroy provenance unlogged."""
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]
        with patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=True)
        assert needs == []
        assert force_notes == {}
        assert list(lookup_err) == [0]

    def test_only_the_failing_book_is_skipped(self, server_url):
        """A per-book failure must not take the rest of the batch down with
        it — the other books still price normally."""
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100),
                 _make_book("2", "X-Men", "39", 1967, 9.0, locg_id=200)]

        def _lookup(server, *, locg_id, grade, locg_variant_id=None,
                    max_age_days, strict=False):
            if strict and locg_id == 100:
                raise fmv_runner._DbLookupFailed("comics-server lookup failed")
            return None

        with patch("fmv_runner._db_lookup", side_effect=_lookup):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert list(lookup_err) == [0]
        assert [b["_idx"] for b in needs] == [1]

    def test_fresh_lookup_failure_alone_still_protects_via_the_any_age_lookup(
            self, server_url):
        """The FIRST (freshness-gated) lookup keeps the soft-fail posture: when
        only it fails, the age-unbounded lookup — a superset of the same rows —
        still answers the hand-priced question correctly, so the row is
        protected and nothing lands in the lookup-error bucket."""
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300,
                    "fmv_notes": "hand § anchored on the lone 4.0 sale"}
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]

        def _lookup(server, *, locg_id, grade, locg_variant_id=None,
                    max_age_days, strict=False):
            # strict (any-age) succeeds; the fresh one "fails" soft → None.
            return hand_row if strict else None

        with patch("fmv_runner._db_lookup", side_effect=_lookup):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert skipped_hand == {0: hand_row}
        assert lookup_err == {}

    def test_real_transport_failure_flows_all_the_way_to_a_skip(self, server_url):
        """Seam-free: patch only the HTTP layer, so the real `_db_lookup` AND
        the real call site both participate. The other tests in this class stub
        `_db_lookup` itself, so they'd still pass if `strict=True` were dropped
        from the provenance call on the default (non---force) path — this one
        wouldn't."""
        import requests
        books = [_make_book("1", "Batman", "251", 1972, 5.5, locg_id=100)]
        with patch("fmv_runner.requests.get",
                   side_effect=requests.ConnectionError("server down")):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        assert needs == []
        assert skipped_hand == {}
        assert list(lookup_err) == [0]

    def test_gradeless_book_never_reaches_the_lookup(self, server_url):
        """`grade is None` is the ONE genuine ineligibility (BUI-775):
        `POST /api/comics` upserts an `fmv` row only when a grade was
        supplied, so a gradeless book overwrites nothing and must keep going
        to compute rather than get caught by the fail-closed skip.

        This test USED to assert the same thing about a book with no
        `locg_id`, on the reasoning that such a book "can't be looked up by
        key at all, so it can't target an existing row either". The second
        half of that was false — `upsert_comic` keys on
        `(title, issue, variant)` and never on `locg_id` — and it is what
        left 11 of the 12 live hand-priced rows unprotected (BUI-775)."""
        books = [_make_book("1", "X", "1", 1990, None)]
        with patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()) as lookup, \
             patch("fmv_runner._db_lookup_by_identity",
                   side_effect=AssertionError("must not be looked up")
                   ) as identity:
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=7, force=False)
        lookup.assert_not_called()
        identity.assert_not_called()
        assert lookup_err == {}
        assert len(needs) == 1


def _fake_get(rows, capture=None):
    """A `requests.get` side_effect returning `rows` as JSON, recording the
    params it was called with into `capture` when given. Seam-free: the real
    `_db_lookup_by_identity`, the real `_get_json_or_warn` and the real call
    site all participate."""
    def _get(url, params=None, timeout=None):
        if capture is not None:
            capture.append((url, params))
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = rows
        return resp
    return _get


# The real ASM #50 row (fmv 767) as `GET /api/comics` serves it, `locg_id`
# genuinely null — the shape BUI-775 measured on the live Mini.
_ASM50_ROW = {
    "id": 685, "fmv_id": 767, "title": "Amazing Spider-Man", "issue": "50",
    "year": 1967, "grade": 6.5, "fmv_low": 600.0, "fmv_high": 680.0,
    "fmv_comps": 4, "fmv_confidence": "medium", "locg_id": None,
    "locg_variant_id": None,
    "fmv_notes": "Manual: CGC-proxy + genuine raw comps (ASM #50, 1st Kraven)",
    "fmv_updated_at": "2026-07-24T00:00:00",
}


class TestSplitByDbCacheHandPricedWithoutLocgId:
    """BUI-775: the hand-priced guard must fire for a book with NO `locg_id`.

    The predicate (`_is_hand_priced`) was already correct after BUI-759 — it
    was simply never consulted, because `_split_by_db_cache` gated its whole
    lookup behind `bool(book["locg_id"])`. That left 11 of the 12 live
    hand-priced rows, ASM #50 at $600-680 among them, one default
    `comic-fmv` run from being overwritten. These tests pin the ELIGIBILITY
    GATE by asserting the bucketing, not the predicate: a fixture-only
    predicate test is exactly what let this hide behind BUI-759's green
    suite.
    """

    def _asm50(self):
        # No locg_id key at all — as `/comic:identify` emits it, and as the
        # live `comics` row stores it.
        return _make_book("1", "Amazing Spider-Man", "50", 1967, 6.5)

    def test_hand_priced_row_is_skipped_although_the_book_has_no_locg_id(
            self, server_url):
        books = [self._asm50()]
        with patch("fmv_runner._db_lookup_by_identity",
                   return_value=[_ASM50_ROW]):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=0, force=False)
        assert needs == []                      # never sent to recompute
        assert skipped_hand == {0: _ASM50_ROW}  # counted as a hand-priced skip
        assert cached == {}
        assert lookup_err == {}

    def test_seam_free_the_whole_chain_protects_the_row(self, server_url,
                                                       real_identity_lookup):
        """Patches only the HTTP layer, so `_write_identity`,
        `_db_lookup_by_identity`, `_get_json_or_warn` and the call site all
        run for real. The stubbed-helper test above would still pass if the
        fallback were wired to a key the server cannot answer; this one
        would not — and it also pins the QUERY, which must be the write's own
        key."""
        seen: list = []
        books = [self._asm50()]
        with patch("fmv_runner.requests.get",
                   side_effect=_fake_get([_ASM50_ROW], seen)):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=0, force=False)
        assert skipped_hand == {0: _ASM50_ROW}
        assert needs == []
        assert [p for _, p in seen] == [
            {"title": "Amazing Spider-Man", "issue": "50", "grade": 6.5}]

    def test_a_machine_priced_row_without_locg_id_still_recomputes(
            self, server_url):
        """The gate is removed, not inverted: an ordinary pipeline-written row
        must still refresh, or the fix would freeze the whole table."""
        row = dict(_ASM50_ROW,
                   fmv_notes="window=±0.5 | cv=20% | label=HIGH")
        with patch("fmv_runner._db_lookup_by_identity", return_value=[row]):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [self._asm50()], server_url=server_url, max_age_days=0,
                force=False)
        assert skipped_hand == {}
        assert lookup_err == {}
        assert [b["_idx"] for b in needs] == [0]

    def test_no_stored_row_recomputes(self, server_url):
        with patch("fmv_runner._db_lookup_by_identity", return_value=[]):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [self._asm50()], server_url=server_url, max_age_days=0,
                force=False)
        assert [b["_idx"] for b in needs] == [0]
        assert skipped_hand == {} and lookup_err == {}

    def test_force_still_echoes_the_old_notes_on_the_fallback_path(
            self, server_url, capsys):
        """BUI-533's overwrite-AND-echo contract must hold on the new key too,
        or `--force` would destroy provenance unlogged for exactly the rows
        BUI-775 just made reachable."""
        books = [self._asm50()]
        with patch("fmv_runner._db_lookup_by_identity",
                   return_value=[_ASM50_ROW]):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=0, force=True)
        assert skipped_hand == {}
        assert [b["_idx"] for b in needs] == [0]   # proceeds to recompute
        assert force_notes == {0: _ASM50_ROW["fmv_notes"]}
        fmv_runner._echo_hand_override_notes(force_notes, books)
        assert "1st Kraven" in capsys.readouterr().err

    def test_lookup_failure_on_the_fallback_path_fails_closed(
            self, server_url, real_identity_lookup):
        """BUI-544's posture must extend to the new lookup: a dead server on
        the fallback is "don't know", never "not hand-priced"."""
        import requests
        with patch("fmv_runner.requests.get",
                   side_effect=requests.ConnectionError("server down")):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [self._asm50()], server_url=server_url, max_age_days=0,
                force=False)
        assert needs == []
        assert skipped_hand == {}
        assert list(lookup_err) == [0]

    def test_locg_id_present_but_unmatched_still_falls_back_to_the_write_key(
            self, server_url):
        """A `locg_id` on the BOOK does not mean the stored comic row carries
        one, and the write never keys on it either. So a locg lookup that
        finds nothing must not end the search — the same overwrite is still
        one recompute away."""
        book = _make_book("1", "Amazing Spider-Man", "50", 1967, 6.5,
                          locg_id=999)
        with patch("fmv_runner._db_lookup", return_value=None), \
             patch("fmv_runner._db_lookup_by_identity",
                   return_value=[_ASM50_ROW]):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert needs == []
        assert skipped_hand == {0: _ASM50_ROW}

    def test_locg_hit_that_is_not_hand_priced_does_not_end_the_search(
            self, server_url):
        """A clean row at the `locg_id` key is no evidence about the row
        `(title, issue, variant)` actually resolves onto — the write goes to
        the latter."""
        clean = dict(_ASM50_ROW, fmv_notes="window=±0.5 | cv=20%")
        book = _make_book("1", "Amazing Spider-Man", "50", 1967, 6.5,
                          locg_id=999)
        with patch("fmv_runner._db_lookup",
                   side_effect=_stale_hand_lookup(clean)), \
             patch("fmv_runner._db_lookup_by_identity",
                   return_value=[_ASM50_ROW]):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert needs == []
        assert skipped_hand == {0: _ASM50_ROW}


# BUI-769: what the 12 live operator rows look like once an operator rewords
# their own note — the reword the notes-prefix matcher fails OPEN to, and the
# entire reason `fmv.provenance` exists. Derived from the same census the
# predicate tests use, so the two can't drift: same rows, notes replaced by a
# provenance claim the matcher cannot see.
_REWORDED_NOTES = [
    "OVERRIDE: operator band, CLI pool rejected",
    "priced by hand off the lone 4.0 sale",
    "set manually after reviewing the slab ladder",
    "Preisfestsetzung von Hand (non-English operator)",
    "$600-680 — my number, not the pool's",
]


class TestRowIsHandPricedReadsTheProvenanceColumn:
    """BUI-769 at the PREDICATE. These are necessary, not sufficient — the
    binding evidence is the bucketing class below, because a correct predicate
    that is never consulted is exactly what BUI-775 found (twice)."""

    def test_provenance_hand_protects_a_reworded_note(self):
        row = {"fmv_provenance": "hand",
               "fmv_notes": "OVERRIDE: operator band, CLI pool rejected"}
        assert fmv_runner._row_is_hand_priced(row) is True

    def test_null_provenance_falls_back_to_the_notes_matcher(self):
        """A row that predates the column must stay protected — protection
        must not depend on the backfill having run."""
        assert fmv_runner._row_is_hand_priced(
            {"fmv_provenance": None,
             "fmv_notes": "Manual: CGC-proxy + genuine raw comps"}) is True

    def test_absent_provenance_key_falls_back_to_the_notes_matcher(self):
        """An older comics-server build does not SELECT the column at all, so
        the key is missing rather than null. Same verdict, or a deploy-order
        skew would un-protect every row at once."""
        assert fmv_runner._row_is_hand_priced(
            {"fmv_notes": "hand § anchored on the lone 4.0 sale"}) is True

    def test_machine_provenance_with_machine_notes_is_not_protected(self):
        """The gate must not be inverted: an ordinary pipeline row still
        refreshes, or the whole table would freeze."""
        assert fmv_runner._row_is_hand_priced(
            {"fmv_provenance": "machine",
             "fmv_notes": "window=±0.5 | cv=20% | label=HIGH"}) is False

    def test_machine_provenance_does_not_veto_the_notes_fallback(self):
        """The fallback is an OR, never a veto. During the grace period the
        column can only WIDEN protection — a row still carrying the marker in
        its notes stays protected even if something claimed it as machine."""
        assert fmv_runner._row_is_hand_priced(
            {"fmv_provenance": "machine",
             "fmv_notes": "hand § anchored on the lone 4.0 sale"}) is True

    @pytest.mark.parametrize("claim", [
        "operator",        # a plausible-but-wrong vocabulary word
        "Hand-priced",     # the old prefix, mistaken for a column value
        "",                # written empty by something that meant "unknown"
        123,               # not a string at all
        {"by": "hand"},    # a JSON shape this build cannot read
    ])
    def test_unreadable_provenance_fails_closed(self, claim):
        """BUI-544/775's posture, applied to the new field: a claim this build
        cannot read is "don't know", and "don't know" is "might be
        hand-priced". Note the notes here are plainly machine-written, so
        ONLY the unreadable claim can produce the protection."""
        row = {"fmv_provenance": claim,
               "fmv_notes": "window=±0.5 | cv=20% | label=HIGH"}
        assert fmv_runner._row_is_hand_priced(row) is True

    def test_a_non_dict_row_fails_closed(self):
        assert fmv_runner._row_is_hand_priced("not a row") is True
        assert fmv_runner._row_is_hand_priced(None) is True

    def test_case_and_whitespace_variants_of_the_claim_are_read(self):
        for claim in ("HAND", " hand ", "Hand"):
            assert fmv_runner._row_is_hand_priced(
                {"fmv_provenance": claim,
                 "fmv_notes": "window=±0.5"}) is True


class TestSplitByDbCacheReadsTheProvenanceColumn:
    """BUI-769 at the DECISION function — the only evidence that counts.

    Every test here neutralizes the upstream short-circuits the way BUI-775's
    post-mortem requires: `max_age_days=0` so no fresh cache hit can make the
    run look protected without the guard ever being exercised, and books with
    no `locg_id` (the shape 11 of the 12 live rows actually have).
    """

    def _book(self):
        return _make_book("1", "Amazing Spider-Man", "50", 1967, 6.5)

    def _bucket(self, server_url, rows, force=False):
        with patch("fmv_runner._db_lookup_by_identity", return_value=rows):
            return fmv_runner._split_by_db_cache(
                [self._book()], server_url=server_url, max_age_days=0,
                force=force)

    @pytest.mark.parametrize("notes", _REWORDED_NOTES)
    def test_reworded_notes_still_bucket_into_skipped_hand(self, server_url,
                                                           notes):
        """THE regression the column exists to prevent. Before BUI-769 every
        one of these rows lands in `needs` — one default run from having a
        human's $600-680 band replaced by the pooled answer."""
        row = dict(_ASM50_ROW, fmv_provenance="hand", fmv_notes=notes)
        cached, needs, skipped_hand, force_notes, lookup_err = self._bucket(
            server_url, [row])
        assert needs == [], f"reworded note {notes!r} reached recompute"
        assert skipped_hand == {0: row}
        assert cached == {} and force_notes == {} and lookup_err == {}

    def test_the_full_live_census_survives_a_reword(self, server_url):
        """The census as a whole, at the DECISION level: 12 rows, each with a
        provenance claim and a note the matcher cannot read. A partial
        regression must NAME the unprotected rows — "11 of 12 protected" is
        precisely the finding BUI-775 exists for, and `assert False` would not
        say it."""
        unprotected = []
        for i, original in enumerate(_LIVE_OPERATOR_NOTES_PREFIXES):
            reworded = _REWORDED_NOTES[i % len(_REWORDED_NOTES)]
            row = dict(_ASM50_ROW, fmv_id=1000 + i, fmv_provenance="hand",
                       fmv_notes=reworded)
            _, needs, skipped_hand, _, _ = self._bucket(server_url, [row])
            if skipped_hand != {0: row} or needs:
                unprotected.append((original, reworded))
        protected = len(_LIVE_OPERATOR_NOTES_PREFIXES) - len(unprotected)
        assert not unprotected, (
            f"{protected} of {len(_LIVE_OPERATOR_NOTES_PREFIXES)} live "
            f"operator rows bucket into skipped_hand after a reword; "
            f"UNPROTECTED: {unprotected}")

    def test_a_pre_column_row_still_buckets_into_skipped_hand(self, server_url):
        """The one-release fallback, at the decision level: NULL provenance
        (the row predates the column, or the backfill has not run yet) plus
        the old notes prefix must still be protected."""
        row = dict(_ASM50_ROW, fmv_provenance=None)
        _, needs, skipped_hand, _, lookup_err = self._bucket(server_url, [row])
        assert needs == []
        assert skipped_hand == {0: row}
        assert lookup_err == {}

    def test_an_older_server_without_the_column_still_protects(self, server_url):
        """Deploy-order skew: `comic-fmv` updated before the comics server, so
        `GET /api/comics` returns rows with no `fmv_provenance` key at all."""
        row = {k: v for k, v in _ASM50_ROW.items() if k != "fmv_provenance"}
        assert "fmv_provenance" not in row  # the premise, not an assumption
        _, needs, skipped_hand, _, _ = self._bucket(server_url, [row])
        assert needs == []
        assert skipped_hand == {0: row}

    def test_a_machine_row_still_buckets_into_needs(self, server_url):
        """The gate is replaced, not inverted — a normal row must still
        refresh, or the fix freezes the whole table."""
        row = dict(_ASM50_ROW, fmv_provenance="machine",
                   fmv_notes="window=±0.5 | cv=20% | label=HIGH")
        cached, needs, skipped_hand, _, lookup_err = self._bucket(
            server_url, [row])
        assert [b["_idx"] for b in needs] == [0]
        assert skipped_hand == {} and cached == {} and lookup_err == {}

    def test_an_unreadable_claim_buckets_out_of_needs(self, server_url):
        """Fail-closed at the decision, not just at the predicate: a claim
        this build cannot read must never reach recompute."""
        row = dict(_ASM50_ROW, fmv_provenance="operator",
                   fmv_notes="window=±0.5 | cv=20% | label=HIGH")
        _, needs, skipped_hand, _, _ = self._bucket(server_url, [row])
        assert needs == []
        assert skipped_hand == {0: row}

    def test_force_still_echoes_and_overwrites_a_column_claimed_row(
            self, server_url, capsys):
        """BUI-533's overwrite-AND-echo contract on the column path. The echo
        carries the row's notes — reworded or not, they are the reasoning, and
        that is the part a recompute cannot reconstruct."""
        row = dict(_ASM50_ROW, fmv_provenance="hand",
                   fmv_notes="OVERRIDE: operator band, CLI pool rejected")
        _, needs, skipped_hand, force_notes, _ = self._bucket(
            server_url, [row], force=True)
        assert skipped_hand == {}
        assert [b["_idx"] for b in needs] == [0]
        assert force_notes == {0: "OVERRIDE: operator band, CLI pool rejected"}
        fmv_runner._echo_hand_override_notes(force_notes, [self._book()])
        assert "OVERRIDE: operator band" in capsys.readouterr().err

    def test_ambiguity_still_fails_closed_on_the_column_path(self, server_url):
        """BUI-775's undecidable case must not be quietly resolved by the new
        column: two candidate rows, one claimed 'hand', still means we cannot
        say which row a write lands on (GET /api/comics does not expose
        `variant`, which IS part of the write key)."""
        hand = dict(_ASM50_ROW, fmv_provenance="hand",
                    fmv_notes="OVERRIDE: operator band")
        other = dict(_ASM50_ROW, fmv_id=999, fmv_provenance="machine",
                     fmv_notes="window=±0.5")
        _, needs, skipped_hand, _, lookup_err = self._bucket(
            server_url, [hand, other])
        assert needs == []
        assert skipped_hand == {}
        assert list(lookup_err) == [0]
        assert "undecidable" in lookup_err[0]

    def test_seam_free_over_http_the_column_reaches_the_decision(
            self, server_url, real_identity_lookup):
        """Patches only the HTTP layer, so `_db_lookup_by_identity`,
        `_get_json_or_warn`, `_row_is_hand_priced` and the call site all run
        for real. The stubbed-helper tests above would still pass if the
        column were read under a field name `GET /api/comics` does not serve;
        this one would not."""
        row = dict(_ASM50_ROW, fmv_provenance="hand",
                   fmv_notes="OVERRIDE: operator band, CLI pool rejected")
        with patch("fmv_runner.requests.get", side_effect=_fake_get([row])):
            _, needs, skipped_hand, _, _ = fmv_runner._split_by_db_cache(
                [self._book()], server_url=server_url, max_age_days=0,
                force=False)
        assert needs == []
        assert skipped_hand == {0: row}

    def test_locg_keyed_shortcut_also_reads_the_column(self, server_url):
        """The `locg_id` shortcut in `_hand_price_candidates` ends the search
        only when the row it found is hand-priced — that test must read the
        column too, or a claimed row found by the shortcut would fall through
        to the identity lookup and (finding nothing) recompute."""
        book = _make_book("1", "Amazing Spider-Man", "50", 1967, 6.5,
                          locg_id=999)
        row = dict(_ASM50_ROW, fmv_provenance="hand",
                   fmv_notes="OVERRIDE: operator band")
        with patch("fmv_runner._db_lookup",
                   side_effect=_stale_hand_lookup(row)), \
             patch("fmv_runner._db_lookup_by_identity", return_value=[]):
            _, needs, skipped_hand, _, _ = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert needs == []
        assert skipped_hand == {0: row}


class TestRunLeavesAColumnClaimedRowUntouched:
    """BUI-769 acceptance criterion 4, end to end (mocked network): a default
    `comic-fmv` run over a row whose notes were reworded but whose provenance
    column says 'hand' must fetch nothing, write nothing, and REPORT the skip
    (a silent skip is indistinguishable from a silent overwrite in a log)."""

    def test_no_fetch_no_upsert_and_the_skip_is_reported(self, server_url,
                                                         capsys):
        batch = [{"item_id": "1", "title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        row = dict(_ASM50_ROW, fmv_provenance="hand",
                   fmv_notes="OVERRIDE: operator band, CLI pool rejected")
        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup_by_identity", return_value=[row]), \
             patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()
        assert "skipped 1 hand-priced row(s)" in capsys.readouterr().err


class TestSplitByDbCacheAmbiguousIdentityFailsClosed:
    """BUI-775: `variant` is part of the write's key, but `GET /api/comics`
    neither filters on it nor returns it — so the fallback lookup can answer
    with several rows. When one of them is hand-priced, WHICH row a recompute
    would overwrite is undecidable, and "don't know" is not "not
    hand-priced"."""

    def _book(self):
        return _make_book("1", "X-Men", "96", 1975, 4.0)

    def _two_candidates(self, second_notes):
        return [dict(_ASM50_ROW, id=661, fmv_id=733, title="X-Men",
                     issue="96", year=1975, grade=4.0,
                     fmv_notes="hand §direct: VG 4.0 $35"),
                dict(_ASM50_ROW, id=662, fmv_id=901, title="X-Men",
                     issue="96", year=1975, grade=4.0,
                     fmv_notes=second_notes)]

    def test_ambiguous_with_a_hand_priced_candidate_is_skipped(self,
                                                               server_url):
        with patch("fmv_runner._db_lookup_by_identity",
                   return_value=self._two_candidates("window=±0.5 | cv=20%")):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [self._book()], server_url=server_url, max_age_days=0,
                force=False)
        assert needs == []                 # never recomputed → never overwritten
        assert list(lookup_err) == [0]
        assert "undecidable" in lookup_err[0]

    def test_the_ambiguous_skip_is_not_counted_as_a_hand_priced_skip(
            self, server_url):
        """Same binding rider BUI-544 established: a non-verdict must be its
        OWN category, and must NOT reuse an arbitrary candidate's price — a
        guess here is a wrong number, not a missing one."""
        with patch("fmv_runner._db_lookup_by_identity",
                   return_value=self._two_candidates("window=±0.5")):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [self._book()], server_url=server_url, max_age_days=0,
                force=False)
        assert skipped_hand == {}
        assert cached == {}
        assert force_notes == {}

    def test_ambiguous_with_no_hand_priced_candidate_recomputes(self,
                                                                server_url):
        """Ambiguity alone is not a reason to refuse: if NO candidate is
        hand-priced then whichever row the write lands on is not one this
        guard protects. Failing closed here would freeze every duplicated
        identity in the table (17 such groups live, none hand-priced)."""
        rows = [dict(r, fmv_notes="window=±0.5 | cv=20%")
                for r in self._two_candidates("window=±1.0")]
        with patch("fmv_runner._db_lookup_by_identity", return_value=rows):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [self._book()], server_url=server_url, max_age_days=0,
                force=False)
        assert [b["_idx"] for b in needs] == [0]
        assert lookup_err == {} and skipped_hand == {}

    def test_force_echoes_every_hand_priced_candidate(self, server_url):
        """`--force` is licensed to overwrite, and its contract is
        echo-first. With several candidates we echo all the hand-priced ones —
        a superset of what can be overwritten is honest; a silent overwrite
        is not."""
        with patch("fmv_runner._db_lookup_by_identity",
                   return_value=self._two_candidates("hand §interp: $30-40")):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [self._book()], server_url=server_url, max_age_days=0,
                force=True)
        assert [b["_idx"] for b in needs] == [0]
        assert force_notes[0] == "hand §direct: VG 4.0 $35 | hand §interp: $30-40"


class TestSplitByDbCacheVariantNarrowsTheKey:
    """BUI-777 at the DECISION function — the only evidence that counts.

    BUI-759 proved a widened marker set against all 999 live `fmv` rows, green,
    zero false positives, and the guard still protected 1 of 12 because an
    upstream gate meant it never ran. So every test here calls
    `_split_by_db_cache` with `max_age_days=0` (the fresh-cache short-circuit
    neutralized — a cache hit would make the run look protected for the wrong
    reason) and asserts on the BUCKET, never on a predicate.

    The rows carry a `variant` KEY, which is what a BUI-777 server serves. Rows
    without it (every other test in this file, and `_ASM50_ROW`) exercise the
    deploy-skew fallback below.
    """

    BASE = dict(_ASM50_ROW, id=661, fmv_id=733, title="X-Men", issue="96",
                year=1975, grade=4.0, variant=None,
                fmv_notes="hand §direct: VG 4.0 $35")
    NEWSSTAND = dict(_ASM50_ROW, id=662, fmv_id=901, title="X-Men", issue="96",
                     year=1975, grade=4.0, variant="Newsstand",
                     fmv_notes="window=±0.5 | cv=20%")

    @pytest.fixture(autouse=True)
    def _use_the_real_lookup(self, real_identity_lookup):
        """Opt every test in this class out of the file's
        `_no_identity_rows_by_default` stub — see `_split`."""

    def _split(self, books, rows, force=False):
        """Fakes the HTTP layer ONLY — the real `_db_lookup_by_identity` does
        the narrowing, so the mechanism under test actually runs. Stubbing that
        function and re-implementing the filter in the stub would assert the
        test's own arithmetic and pass against unfixed code; the first draft of
        this helper did exactly that, and only one of these seven tests failed
        the counterfactual until it was fixed."""
        with patch("fmv_runner.requests.get", side_effect=_fake_get(rows)):
            return fmv_runner._split_by_db_cache(
                books, server_url="http://test-server:8080", max_age_days=0,
                force=force)

    def _book(self, variant=None):
        book = _make_book("1", "X-Men", "96", 1975, 4.0)
        if variant is not None:
            book["variant"] = variant
        return book

    def test_a_hand_priced_base_with_a_variant_sibling_is_now_decidable(self):
        """THE regression this ticket exists to fix. Before BUI-777 these two
        rows shared the guard's whole key, so a hand-priced one made the book
        UNDECIDABLE — protected, but left unpriced and unpriceable without
        `--force`. Narrowed by `variant`, the base cover resolves to the one
        row the write would land on and is skipped as hand-priced."""
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book()], [self.BASE, self.NEWSSTAND])
        assert list(skipped_hand) == [0]
        assert skipped_hand[0]["fmv_id"] == 733
        assert lookup_err == {} and needs == []

    def test_the_variant_sibling_of_a_hand_priced_base_recomputes(self):
        """Not a weakening of protection: the write for the Newsstand book
        keys on `(X-Men, 96, 'Newsstand')` and lands on comic_id 662, so the
        hand-priced base row at 661 is untouched whichever way this goes.
        Freezing it would be protecting a row that was never at risk."""
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book("Newsstand")], [self.BASE, self.NEWSSTAND])
        assert [b["_idx"] for b in needs] == [0]
        assert skipped_hand == {} and lookup_err == {}

    def test_a_variant_book_is_not_handed_the_base_covers_hand_priced_band(
            self):
        """The quieter BUI-139-shaped leak in the opposite direction. With one
        variant-blind candidate the old key had exactly one answer and reused
        it: a Newsstand book took the BASE cover's hand-priced $600-680 band
        verbatim as its own FMV. That is a wrong number, not a missing one."""
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book("Newsstand")], [self.BASE])
        assert skipped_hand == {}, "must not reuse the base cover's band"
        assert [b["_idx"] for b in needs] == [0]

    def test_variant_is_matched_case_sensitively_like_the_write(self):
        """`comics.variant` has no COLLATE NOCASE and the identity indexes key
        on COALESCE(variant,'') with no LOWER, so `newsstand` and `Newsstand`
        are two rows to the write. Folding case here would claim a row the
        write cannot land on."""
        hand_newsstand = dict(self.NEWSSTAND, fmv_notes="hand §: $80-95")
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book("newsstand")], [self.BASE, hand_newsstand])
        assert [b["_idx"] for b in needs] == [0]
        assert skipped_hand == {} and lookup_err == {}

    def test_a_blank_variant_asks_about_the_base_edition(self):
        """`_upsert_fmv` posts a whitespace-only variant and the server strips
        it to NULL, so the write lands on the base row — the guard must ask
        the same question."""
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book("   ")], [self.BASE, self.NEWSSTAND])
        assert list(skipped_hand) == [0]
        assert skipped_hand[0]["fmv_id"] == 733

    @pytest.mark.parametrize("year", [None, "unknown"])
    def test_duplicate_year_siblings_fail_closed_without_a_year(self, year):
        """BUI-1569: a write with no usable year can reconcile onto either
        sibling, so nothing may narrow the key."""
        twin = dict(self.BASE, id=999, fmv_id=998, year=1976,
                    fmv_notes="window=±0.5 | cv=20%")
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [{**self._book(), "year": year}], [self.BASE, twin])
        assert needs == [] and skipped_hand == {}
        assert list(lookup_err) == [0]
        assert "undecidable" in lookup_err[0]

    def test_a_yearless_sibling_still_fails_closed(self):
        """A yeared write absorbs or promotes a yearless row, so a yearless
        curated row is at risk whatever the book's year is."""
        twin = dict(self.BASE, id=999, fmv_id=998, year=None)
        machine = dict(self.BASE, fmv_notes="window=±0.5 | cv=20%")
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book()], [machine, twin])
        assert needs == [] and list(lookup_err) == [0]

    def test_known_years_tell_duplicate_year_siblings_apart(self):
        """BUI-1569: a write that carries a year never lands on a row of
        another known year (`upsert_comic`)."""
        twin = dict(self.BASE, id=999, fmv_id=998, year=1976,
                    fmv_notes="window=±0.5 | cv=20%")
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book(), {**self._book(), "year": 1976}], [self.BASE, twin])
        assert skipped_hand == {0: self.BASE}
        assert [b["_idx"] for b in needs] == [1] and lookup_err == {}

    def test_force_still_echoes_the_hand_notes_it_will_overwrite(self):
        """BUI-533's overwrite-AND-echo contract must survive the narrower
        key — and now echoes only the row `--force` can actually overwrite,
        rather than every same-title candidate."""
        (cached, needs, skipped_hand, force_notes, lookup_err) = self._split(
            [self._book()], [self.BASE, self.NEWSSTAND], force=True)
        assert [b["_idx"] for b in needs] == [0]
        assert force_notes[0] == "hand §direct: VG 4.0 $35"


class TestDbLookupByIdentityVariantDeploySkew:
    """BUI-777's deploy-skew safety property, at the decision function.

    A pre-BUI-777 comics server omits `variant` from its SELECT, so its rows
    lack the KEY — indistinguishable on a `.get()` from a base-edition row
    whose variant is genuinely NULL. Reading that silence as "everything is the
    base edition" would make a named-variant book match nothing, and an empty
    candidate set RECOMPUTES: a hand-priced Newsstand row would go from
    protected to overwritten by a version skew alone.
    """

    OLD_HAND_ROW = dict(_ASM50_ROW, id=662, fmv_id=901, title="X-Men",
                        issue="96", year=1975, grade=4.0,
                        fmv_notes="hand §direct: VG 4.0 $35")

    def test_a_variant_book_stays_protected_against_an_old_server(self,
                                                                  server_url,
                                                                  real_identity_lookup):
        """The skew regression, asserted through the REAL lookup with only the
        HTTP layer faked — the narrowing lives there, so stubbing it out would
        test nothing. One hand-priced row with no `variant` key: the book must
        still be skipped as hand-priced, not recomputed."""
        book = _make_book("1", "X-Men", "96", 1975, 4.0)
        book["variant"] = "Newsstand"
        assert "variant" not in self.OLD_HAND_ROW  # the old server's shape
        with patch("fmv_runner.requests.get",
                   side_effect=_fake_get([self.OLD_HAND_ROW])):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert needs == [], "a version skew must never un-protect a hand row"
        assert list(skipped_hand) == [0]

    def test_an_old_server_keeps_the_bui_775_ambiguity_bucket(
            self, server_url, real_identity_lookup):
        """Against an old server the guard degrades to exactly BUI-775 —
        variant-blind, failing closed on several candidates — rather than
        pretending it can tell the rows apart."""
        sibling = dict(self.OLD_HAND_ROW, id=663, fmv_id=902,
                       fmv_notes="window=±0.5 | cv=20%")
        book = _make_book("1", "X-Men", "96", 1975, 4.0)
        with patch("fmv_runner.requests.get",
                   side_effect=_fake_get([self.OLD_HAND_ROW, sibling])):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert needs == [] and skipped_hand == {}
        assert list(lookup_err) == [0]
        assert "undecidable" in lookup_err[0]

    def test_a_new_server_row_with_a_null_variant_is_the_base_edition(
            self, server_url, real_identity_lookup):
        """The other side of the discriminator: the key PRESENT and None is a
        real answer — the base edition — and must narrow, not fall back."""
        base = dict(self.OLD_HAND_ROW, variant=None)
        book = _make_book("1", "X-Men", "96", 1975, 4.0)
        book["variant"] = "Newsstand"
        with patch("fmv_runner.requests.get", side_effect=_fake_get([base])):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert [b["_idx"] for b in needs] == [0]
        assert skipped_hand == {} and lookup_err == {}


class TestVariantKey:
    """BUI-777: mirrors `upsert_comic`'s `(variant or "").strip() or None`."""

    def test_blank_and_missing_normalize_to_the_base_edition(self):
        for value in (None, "", "   ", "\t"):
            assert fmv_runner._variant_key(value) is None

    def test_falsy_non_strings_normalize_like_the_servers_or_empty(self):
        """The server's normalization is `(variant or "").strip() or None` —
        FALSINESS-based, so a batch carrying `variant: 0` or `variant: false`
        stores NULL, and `_upsert_fmv`'s `if inp.get("variant")` does not even
        post it. Stringifying those to `"0"` would make the guard ask about a
        variant the write never stores, match nothing, and recompute — quietly
        overwriting the base row it was supposed to check."""
        for value in (0, False, [], {}):
            assert fmv_runner._variant_key(value) is None, repr(value)

    def test_a_falsy_variant_still_finds_a_hand_priced_base_row(
            self, server_url, real_identity_lookup):
        """The bucket-level version of the above: `variant: 0` must resolve to
        the base edition and stay protected, not recompute over it."""
        base = dict(_ASM50_ROW, variant=None)
        book = _make_book("1", "Amazing Spider-Man", "50", 1967, 6.5)
        book["variant"] = 0
        with patch("fmv_runner.requests.get", side_effect=_fake_get([base])):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert list(skipped_hand) == [0]
        assert needs == []

    def test_surrounding_whitespace_is_stripped_like_the_server(self):
        assert fmv_runner._variant_key("  Newsstand ") == "Newsstand"

    def test_case_is_not_folded(self):
        assert fmv_runner._variant_key("newsstand") != \
            fmv_runner._variant_key("Newsstand")

    def test_write_identity_carries_the_normalized_variant(self):
        assert fmv_runner._write_identity(
            {"title": "X-Men", "issue": "96", "variant": " Newsstand "}
        ) == ("X-Men", "96", "Newsstand")


# BUI-777: the (title, issue) pairs that pin the `#<issue>` token rule shared
# by this package's `_write_identity` and the comics server's `_find_issue_token`.
# A CROSS-PACKAGE CONTRACT with `gixen_overlay.db`, pinned by a twin table in
# `plugins/gixen-overlay/tests/test_list_comics_variant.py` — apps/fmv is not a
# workspace member, so there is no import edge to enforce it.
#
# Why it must hold: `_write_identity` predicts the variant the server will
# store as `_variant_key(book["variant"])`, which is only true while BUI-625's
# `_extract_edition_designation` cannot fire. That rule runs iff
# `_find_issue_token` matches — so if these two regexes ever diverge, the
# client would predict a variant the server does not store, and the guard would
# look up the wrong row. That is the BUI-775 failure class exactly.
_ISSUE_TOKEN_PRESENT = [
    ("Iron Man #126 (Marvel Comics 1979) VF", "126"),
    ("Absolute Flash #10 Nick Robles Cover", "10"),
    ("X-Men # 96", "96"),          # space after the hash
    ("x-men #96 newsstand", "96"),  # case-insensitive
]
_ISSUE_TOKEN_ABSENT = [
    ("Amazing Spider-Man", "50"),
    ("Amazing Spider-Man 300", "300"),   # bare trailing number, no hash
    ("X-Men #960", "96"),                # \b: #960 is not #96
    ("Batman", "245"),
]


class TestWriteIdentity:
    """BUI-775: the guard's key must be the key the WRITE uses. The comics
    server re-normalizes `title` inside `upsert_comic` before it becomes row
    identity, so the client cannot just query with what it holds."""

    def test_the_issue_token_regex_matches_the_servers(self):
        """BUI-777: `_write_identity`'s variant prediction is only sound while
        the server's edition-designation rule cannot fire, and that rule is
        gated on the SAME `#<issue>` token this function declines on. Pin both
        directions here; the overlay pins the other half of the table."""
        for title, issue in _ISSUE_TOKEN_PRESENT:
            assert fmv_runner._write_identity(
                {"title": title, "issue": issue}) is None, title
        for title, issue in _ISSUE_TOKEN_ABSENT:
            assert fmv_runner._write_identity(
                {"title": title, "issue": issue}) is not None, title

    def test_returns_the_title_and_issue_the_server_will_store(self):
        assert fmv_runner._write_identity(
            {"title": "Amazing Spider-Man", "issue": "50"}
        ) == ("Amazing Spider-Man", "50", None)

    def test_issue_is_stringified_like_the_upsert_body(self):
        """`_upsert_fmv` posts `str(inp["issue"])`, and `list_comics` matches
        `c.issue = ?` exactly — an int here would query a value the write
        never stores."""
        assert fmv_runner._write_identity(
            {"title": "Batman", "issue": 245}) == ("Batman", "245", None)

    def test_a_trailing_bare_issue_token_is_stripped_as_the_server_does(self):
        """Mirrors the server's `_strip_embedded_issue`, the one branch of its
        `_normalize_comic_title` that a comic-fmv post can still reach."""
        assert fmv_runner._write_identity(
            {"title": "Amazing Spider-Man 300", "issue": "300"}
        ) == ("Amazing Spider-Man", "300", None)

    def test_declines_when_the_title_still_carries_its_issue_token(self):
        """With `#<issue>` present the server's OTHER two rules (BUI-599's
        listing-tail truncation, BUI-625's edition-designation extraction)
        become reachable, and predicting the stored identity would mean
        re-implementing them here. `run()` strips the token before this module
        sees a book, so this is unreachable in production — asserting it beats
        arguing it, and a wrong guess is the exact BUI-775 failure class."""
        assert fmv_runner._write_identity(
            {"title": "Iron Man #126 (Marvel Comics 1979) VF", "issue": "126"}
        ) is None

    def test_declines_on_a_missing_title_or_issue(self):
        assert fmv_runner._write_identity({"issue": "1"}) is None
        assert fmv_runner._write_identity({"title": "X"}) is None
        assert fmv_runner._write_identity({"title": "X", "issue": "  "}) is None

    def test_a_book_with_no_derivable_identity_fails_closed(self, server_url):
        """A book whose write identity cannot be derived is unverifiable, so
        it must be skipped — not recomputed on the assumption that no row
        exists."""
        books = [{"item_id": "1",
                  "title": "Iron Man #126 (Marvel Comics 1979) VF",
                  "issue": "126", "grade": 9.0}]
        with patch("fmv_runner._db_lookup_by_identity",
                   side_effect=AssertionError("must not be looked up")):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                books, server_url=server_url, max_age_days=0, force=False)
        assert needs == []
        assert list(lookup_err) == [0]
        assert "unverifiable" in lookup_err[0]


class TestDbLookupByIdentity:
    def test_rows_for_another_book_are_discarded(self, server_url,
                                                 real_identity_lookup):
        """Defense in depth, same as `_db_lookup`'s: FastAPI silently ignores
        query params an older server build doesn't know, so a lookup that
        widened to "every comic at this grade" must not answer with another
        book's hand-priced row (which would falsely FREEZE this book) — nor
        with another book's clean row (which would falsely CLEAR it)."""
        other = dict(_ASM50_ROW, id=1, fmv_id=2, title="Batman", issue="251")
        with patch("fmv_runner.requests.get",
                   side_effect=_fake_get([other, _ASM50_ROW])):
            rows = fmv_runner._db_lookup_by_identity(
                server_url, title="Amazing Spider-Man", issue="50", grade=6.5,
                variant=None)
        assert rows == [_ASM50_ROW]

    def test_a_stub_row_is_still_examined_for_provenance(
            self, server_url, real_identity_lookup):
        """`_db_lookup` drops `fmv_low is null` rows because they are useless
        as a PRICE to reuse. Here a row is being examined for PROVENANCE, and
        a hand-priced row must be protected whether or not it currently
        carries a number — the upsert would overwrite its notes either way."""
        stub = dict(_ASM50_ROW, fmv_low=None, fmv_high=None)
        with patch("fmv_runner.requests.get", side_effect=_fake_get([stub])):
            rows = fmv_runner._db_lookup_by_identity(
                server_url, title="Amazing Spider-Man", issue="50", grade=6.5,
                variant=None)
        assert rows == [stub]

    def test_a_failed_get_raises_rather_than_reading_as_no_row(
            self, server_url, real_identity_lookup):
        """The BUI-544 trap, on the new lookup: `_get_json_or_warn` collapses
        a failure into its default, which must NOT be the empty list a genuine
        miss returns."""
        import requests
        with patch("fmv_runner.requests.get",
                   side_effect=requests.ConnectionError("down")):
            with pytest.raises(fmv_runner._DbLookupFailed):
                fmv_runner._db_lookup_by_identity(
                    server_url, title="X", issue="1", grade=9.0, variant=None)

    def test_an_empty_answer_is_a_genuine_miss(self, server_url,
                                               real_identity_lookup):
        with patch("fmv_runner.requests.get", side_effect=_fake_get([])):
            assert fmv_runner._db_lookup_by_identity(
                server_url, title="X", issue="1", grade=9.0, variant=None) == []

    def test_a_non_list_body_fails_closed(self, server_url,
                                          real_identity_lookup):
        """A well-formed JSON body of the wrong SHAPE (an error envelope)
        parses fine and would read as "no rows" — the BUI-544 collapse wearing
        a different hat."""
        with patch("fmv_runner.requests.get",
                   side_effect=_fake_get({"detail": "nope"})):
            with pytest.raises(fmv_runner._DbLookupFailed):
                fmv_runner._db_lookup_by_identity(
                    server_url, title="X", issue="1", grade=9.0, variant=None)

    def test_a_string_grade_still_matches_the_stored_float(
            self, server_url, real_identity_lookup):
        """A batch carrying `"6.5"` rather than `6.5` must not silently match
        nothing: the server coerces the query param, returns the row, and a
        bare `==` on the verification would then discard it — leaving the row
        unprotected while the guard reported a clean miss."""
        book = {"item_id": "1", "title": "Amazing Spider-Man", "issue": "50",
                "year": 1967, "grade": "6.5"}
        with patch("fmv_runner.requests.get",
                   side_effect=_fake_get([_ASM50_ROW])):
            (cached, needs, skipped_hand, force_notes,
             lookup_err) = fmv_runner._split_by_db_cache(
                [book], server_url=server_url, max_age_days=0, force=False)
        assert skipped_hand == {0: _ASM50_ROW}
        assert needs == []


class TestRunLeavesALocgIdLessHandPricedRowUntouched:
    """BUI-775 acceptance criterion 2, end to end (mocked network): a default
    `comic-fmv` run over a hand-priced book with no `locg_id` must fetch
    nothing and write nothing."""

    def test_no_fetch_and_no_upsert(self, server_url, capsys):
        batch = [{"item_id": "1", "title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup_by_identity",
                   return_value=[_ASM50_ROW]), \
             patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()
        err = capsys.readouterr().err
        assert "skipped 1 hand-priced row(s)" in err


class TestEchoHandOverrideNotes:
    def test_echoes_old_notes_to_stderr(self, capsys):
        books = [_make_book("1", "Batman", "251", 1972, 5.5)]
        fmv_runner._echo_hand_override_notes(
            {0: "hand § anchored on the lone 4.0 sale"}, books)
        err = capsys.readouterr().err
        assert "--force" in err
        assert "Batman #251" in err
        assert "hand § anchored on the lone 4.0 sale" in err

    def test_no_op_when_empty(self, capsys):
        fmv_runner._echo_hand_override_notes({}, [])
        assert capsys.readouterr().err == ""


class TestRunSkipsHandPricedRows:
    def test_table_shows_skipped_source_and_untouched_values(self, server_url, capsys):
        """With the human table on (not --quiet), the row must render with the
        `skipped_hand_priced` source and the row's own untouched $250-$300
        range — never a recomputed number."""
        batch = [{"item_id": "1", "title": "Batman", "issue": "251",
                 "year": 1972, "grade": 5.5, "locg_id": 100}]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                   "fmv_confidence": "low",
                   "fmv_notes": "hand § anchored on the lone 4.0 sale",
                   "fmv_updated_at": "2020-01-01T00:00:00"}
        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup", side_effect=_stale_hand_lookup(hand_row)), \
             patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                          max_age_days=7, force=False, quiet=False,
                          server_url=server_url)
        fetch_mock.assert_not_called()
        cap = capsys.readouterr()
        assert "skipped_hand_priced" in cap.out
        assert "$250" in cap.out and "$300" in cap.out
        # BUI-549: the skip-count summary is not part of the human table — it
        # goes to stderr unconditionally, never stdout.
        assert "skipped 1 hand-priced row" not in cap.out
        assert "skipped 1 hand-priced row" in cap.err


    def test_default_run_skips_and_reports_count(self, server_url, capsys):
        """End-to-end (mocked network): a hand-priced row is left completely
        untouched by a default run, and the skip is reported unconditionally
        (not gated by --quiet) so it surfaces even with --brief-only usage.
        BUI-549: the report goes to stderr, since stdout is the machine-read
        surface under --brief."""
        batch = [{"item_id": "1", "title": "Batman", "issue": "251",
                 "year": 1972, "grade": 5.5, "locg_id": 100}]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                   "fmv_confidence": "low",
                   "fmv_notes": "hand § anchored on the lone 4.0 sale",
                   "fmv_updated_at": "2020-01-01T00:00:00",
                   "title": "Batman", "issue": "251", "year": 1972,
                   "grade": 5.5}
        batch_path = "/tmp/_bui533_batch.json"
        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup", side_effect=_stale_hand_lookup(hand_row)), \
             patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner.run(batch_path=batch_path, out_path=None,
                          max_age_days=7, force=False, quiet=True,
                          server_url=server_url)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()
        cap = capsys.readouterr()
        assert cap.out == ""
        assert "skipped 1 hand-priced row" in cap.err
        assert "--force" in cap.err

    def test_quiet_still_reports_skip_summary(self, server_url, capsys):
        """The skip-count message must not be suppressed by --quiet — an
        operator using --brief --quiet must still learn rows were skipped.
        BUI-549: the message is on stderr, and stdout under --brief is pure
        JSON Lines (no human-readable preamble ahead of the row)."""
        batch = [{"item_id": "1", "title": "Batman", "issue": "251",
                 "year": 1972, "grade": 5.5, "locg_id": 100}]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300,
                   "fmv_notes": "hand § anchored on the lone 4.0 sale",
                   "fmv_updated_at": "2020-01-01T00:00:00"}
        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup", side_effect=_stale_hand_lookup(hand_row)), \
             patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                          max_age_days=7, force=False, quiet=True, brief=True,
                          server_url=server_url)
        fetch_mock.assert_not_called()
        cap = capsys.readouterr()
        assert "skipped 1 hand-priced row" not in cap.out
        assert "skipped 1 hand-priced row" in cap.err
        # --brief JSON line for the row is also present, unaffected, and
        # stdout is nothing BUT that JSON line — every non-blank line parses.
        lines = [ln for ln in cap.out.splitlines() if ln.strip()]
        assert len(lines) == 1
        assert json.loads(lines[0])["item_id"] == "1"


class TestRunFailsClosedOnLookupError:
    """BUI-544 end-to-end (mocked network): fail-closed turns a comics-server
    outage into skipped books, so the skip has to be LOUD and impossible to
    mistake for the hand-priced skip."""

    def _batch(self):
        return [{"item_id": "1", "title": "Batman", "issue": "251",
                 "year": 1972, "grade": 5.5, "locg_id": 100}]

    def test_nothing_is_fetched_or_written(self, server_url, capsys):
        with patch("fmv_runner._read_batch", return_value=self._batch()), \
             patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()), \
             patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock, \
             patch("fmv_runner.requests.post") as post_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()
        post_mock.assert_not_called()

    def test_warning_is_loud_and_not_confusable_with_a_hand_priced_skip(
            self, server_url, capsys):
        with patch("fmv_runner._read_batch", return_value=self._batch()), \
             patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()), \
             patch("fmv_runner._fetch_comps"):
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        cap = capsys.readouterr()
        combined = cap.out + cap.err
        assert "skipped 1 book(s)" in combined
        assert "hand-priced provenance could NOT be verified" in combined
        assert "NOT because they were hand-priced" in combined
        # BUI-775: the headline now names the CATEGORY (no verdict was
        # reached); the per-book line is what names THIS book's cause, and
        # an outage must still be legible as an outage.
        assert "comics-server FMV lookup failed" in combined
        # The BUI-533 hand-priced count line must NOT fire — no book here was
        # hand-priced; we simply couldn't tell. Matched on that line's exact
        # phrasing, since the BUI-544 message legitimately says "hand-priced".
        assert "hand-priced row(s) (use --force to overwrite)" not in combined

    def test_warning_survives_quiet_and_force(self, server_url, capsys):
        with patch("fmv_runner._read_batch", return_value=self._batch()), \
             patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()), \
             patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=True, quiet=True, brief=True,
                           server_url=server_url)
        fetch_mock.assert_not_called()
        cap = capsys.readouterr()
        assert "hand-priced provenance could NOT be verified" in cap.err
        # --brief still emits the row, so a machine consumer sees the book
        # rather than it vanishing from the output entirely.
        assert '"item_id": "1"' in cap.out
        # BUI-549: stdout is pure JSON Lines, and the row's `source` is how a
        # --brief-only consumer tells this apart from an ordinary unpriced
        # row (both have every pricing field null).
        lines = [ln for ln in cap.out.splitlines() if ln.strip()]
        assert len(lines) == 1
        brief = json.loads(lines[0])
        assert brief["source"] == "skipped_lookup_error"
        assert brief["max_bid"] is None

    def test_table_marks_the_row_distinctly_not_n_a(self, server_url, capsys):
        """Without its own token the row would print a bland 'n/a' and read as
        'this book is illiquid' — the BUI-143 trap, one layer down."""
        with patch("fmv_runner._read_batch", return_value=self._batch()), \
             patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()), \
             patch("fmv_runner._fetch_comps"):
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=False,
                           server_url=server_url)
        out = capsys.readouterr().out
        assert "skip:unverified" in out
        assert "skipped_lookup_error" in out
        assert "n/a" not in out

    def test_mixed_batch_reports_the_two_skips_separately(self, server_url,
                                                          capsys):
        """The rider, end to end: one genuinely hand-priced book and one
        outage-skipped book in the same run must produce two distinct counts,
        not one merged 'skipped 2'."""
        batch = [{"item_id": "1", "title": "Batman", "issue": "251",
                  "year": 1972, "grade": 5.5, "locg_id": 100},
                 {"item_id": "2", "title": "X-Men", "issue": "39",
                  "year": 1967, "grade": 9.0, "locg_id": 200}]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                    "fmv_confidence": "low",
                    "fmv_notes": "hand § anchored on the lone 4.0 sale",
                    "fmv_updated_at": "2020-01-01T00:00:00"}

        def _lookup(server, *, locg_id, grade, locg_variant_id=None,
                    max_age_days, strict=False):
            if not strict:
                return None            # both are stale/absent for the fresh pass
            if locg_id == 200:
                raise fmv_runner._DbLookupFailed("comics-server lookup failed")
            return hand_row

        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup", side_effect=_lookup), \
             patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        fetch_mock.assert_not_called()
        cap = capsys.readouterr()
        # BUI-549: both skip-count lines are stderr-only now — stdout stays
        # pure JSON Lines under --brief.
        assert cap.out == ""
        assert "skipped 1 hand-priced row(s)" in cap.err
        assert ("skipped 1 book(s) because their hand-priced provenance "
                "could NOT be verified") in cap.err
        # ...and the per-book reason line names WHICH book and why.
        assert "X-Men #39: comics-server lookup failed" in cap.err


class TestRunReportsTotalOutageStoppage:
    """BUI-778: BUI-775 routes EVERY book through the provenance lookup, so a
    full comics-server outage now lands the WHOLE BATCH in
    skipped_lookup_error rather than a subset — a run that priced literally
    nothing. The per-book reasons (BUI-544/BUI-775) already say why each row
    was skipped, but nothing at run level says "you priced zero books" in a
    way that can't be mistaken for "no comps found" across N books. This adds
    exactly that one extra headline, and only in the total-stoppage case."""

    def _batch(self, n=2):
        return [
            {"item_id": str(i), "title": f"Book {i}", "issue": "1",
             "year": 1990, "grade": 9.0, "locg_id": 100 + i}
            for i in range(n)
        ]

    def test_total_outage_emits_run_level_summary(self, server_url, capsys):
        with patch("fmv_runner._read_batch", return_value=self._batch()), \
             patch("fmv_runner._db_lookup",
                   side_effect=_failing_provenance_lookup()), \
             patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        fetch_mock.assert_not_called()
        cap = capsys.readouterr()
        assert "priced 0 of 2 book(s)" in cap.err
        assert "comics server being unreachable" in cap.err
        assert "NOT" in cap.err and "no comps found" in cap.err

    def test_healthy_run_does_not_emit_the_outage_summary(
            self, server_url, capsys):
        """Same shape of batch, but the provenance lookup succeeds (server is
        healthy, nothing is hand-priced) — the outage headline must not fire
        just because nothing needed pricing help."""
        comps = [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]]
        fresh_results = [
            {"input": {"_req_id": i, "title": f"Book {i}", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": str(i)},
             "comps": comps,
             "queries_used": [{"tier": "base", "cached": False}]}
            for i in range(2)
        ]
        with patch("fmv_runner._read_batch", return_value=self._batch()), \
             patch("fmv_runner._db_lookup", return_value=None), \
             patch("fmv_runner._fetch_comps", return_value=fresh_results), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1, "fmv_id": 1}):
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        cap = capsys.readouterr()
        assert "priced 0 of" not in cap.err
        assert "comics server being unreachable" not in cap.err

    def test_partial_outage_does_not_emit_the_total_stoppage_summary(
            self, server_url, capsys):
        """One book skipped by the outage, one genuinely hand-priced (a
        legitimate, expected skip) — this is NOT the total-stoppage case
        BUI-778 is about, so the new headline must stay silent; the existing
        per-bucket counts (already covered by BUI-533/BUI-544 tests) are
        enough."""
        batch = [{"item_id": "1", "title": "Batman", "issue": "251",
                  "year": 1972, "grade": 5.5, "locg_id": 100},
                 {"item_id": "2", "title": "X-Men", "issue": "39",
                  "year": 1967, "grade": 9.0, "locg_id": 200}]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                    "fmv_confidence": "low",
                    "fmv_notes": "hand § anchored on the lone 4.0 sale",
                    "fmv_updated_at": "2020-01-01T00:00:00"}

        def _lookup(server, *, locg_id, grade, locg_variant_id=None,
                    max_age_days, strict=False):
            if not strict:
                return None
            if locg_id == 200:
                raise fmv_runner._DbLookupFailed("comics-server lookup failed")
            return hand_row

        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup", side_effect=_lookup), \
             patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        fetch_mock.assert_not_called()
        cap = capsys.readouterr()
        assert "priced 0 of" not in cap.err
        assert "comics server being unreachable" not in cap.err


class TestRunSkipsPermanentWriteRejection:
    """BUI-639 end-to-end (mocked network): a 422 write rejection (e.g.
    BUI-625's multi-issue-lot refusal) on one book must skip only that book,
    not abort the whole run — and the skip must be LOUD in the summary, per
    the BUI-565/570/593 "must never look like a clean run" precedent the
    other two skip classes (BUI-533/BUI-544) already follow."""

    def _batch(self):
        return [
            {"item_id": "1", "title": "Lot", "issue": "1", "year": 1990,
             "grade": 9.0},
            {"item_id": "2", "title": "Solo", "issue": "1", "year": 1990,
             "grade": 9.0},
        ]

    def _fake_results(self):
        comps = [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]]
        return [
            {"input": {"_req_id": 0, "title": "Lot", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "1"},
             "comps": comps, "queries_used": [{"tier": "base", "cached": False}]},
            {"input": {"_req_id": 1, "title": "Solo", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "2"},
             "comps": comps, "queries_used": [{"tier": "base", "cached": False}]},
        ]

    @staticmethod
    def _upsert_side_effect(server_url, inp, fmv, hard_fail=True):
        # Mocks the classification _post_json already has unit coverage for
        # (TestUpsertFmv) — here we're only proving run()'s per-book handling
        # of the exception it raises, not re-deriving the HTTP mechanics.
        if inp.get("title") == "Lot":
            raise fmv_runner._UpsertRejected(
                "multi-issue lot listing cannot be its first issue")
        return {"comic_id": 99, "fmv_id": 5}

    def test_second_book_still_priced_when_first_is_rejected(
            self, tmp_path, server_url):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))
        out_path = tmp_path / "out.json"

        with patch("fmv_runner._fetch_comps", return_value=self._fake_results()), \
             patch("fmv_runner._upsert_fmv", side_effect=self._upsert_side_effect):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        out = json.loads(out_path.read_text())
        assert len(out) == 2
        assert out[0]["source"] == "skipped_rejected"
        assert out[0]["fmv"] is None
        assert out[1]["source"] == "fresh"
        assert out[1]["fmv"]["n"] == 5
        assert out[1]["comic_id"] == 99

    def test_run_completes_without_exiting(self, tmp_path, server_url):
        """The premise this ticket fixes: before BUI-639, ANY 422 aborted the
        whole run via sys.exit(1). If that regressed, this test would raise
        SystemExit and fail — there is no pytest.raises wrapping the call."""
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))

        with patch("fmv_runner._fetch_comps", return_value=self._fake_results()), \
             patch("fmv_runner._upsert_fmv", side_effect=self._upsert_side_effect):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

    def test_summary_reports_exactly_one_skipped_book_with_reason(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))
        out_path = tmp_path / "out.json"

        with patch("fmv_runner._fetch_comps", return_value=self._fake_results()), \
             patch("fmv_runner._upsert_fmv", side_effect=self._upsert_side_effect):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        cap = capsys.readouterr()
        # The aggregate stderr line is a COUNT, not a per-book reason dump —
        # same convention as the BUI-544 skipped_lookup_error line. Exactly
        # one book skipped, and it must be unmistakably a permanent rejection.
        assert "skipped 1 book(s)" in cap.err
        assert "REJECTED the write (422)" in cap.err
        assert "PERMANENT" in cap.err
        # Must not fire the OTHER two skip-count lines — nothing here was
        # hand-priced or lookup-failed, so those must stay silent.
        assert "hand-priced row(s)" not in cap.err
        assert "comics-server FMV lookup FAILED" not in cap.err
        # The per-book REASON lives on the stitched row's `error` field (the
        # --out/--brief surface), not in the aggregate stderr count line.
        out = json.loads(out_path.read_text())
        assert "multi-issue lot listing cannot be its first issue" in out[0]["error"]

    def test_table_marks_the_rejected_row_distinctly_not_n_a(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))

        with patch("fmv_runner._fetch_comps", return_value=self._fake_results()), \
             patch("fmv_runner._upsert_fmv", side_effect=self._upsert_side_effect):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=False,
                           server_url=server_url)
        out = capsys.readouterr().out
        assert "skip:422" in out
        assert "skipped_rejected" in out

    def test_brief_projects_both_rows_with_distinct_sources(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))

        with patch("fmv_runner._fetch_comps", return_value=self._fake_results()), \
             patch("fmv_runner._upsert_fmv", side_effect=self._upsert_side_effect):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True, brief=True,
                           server_url=server_url)
        cap = capsys.readouterr()
        lines = [ln for ln in cap.out.splitlines() if ln.strip()]
        assert len(lines) == 2
        rows = [json.loads(ln) for ln in lines]
        assert rows[0]["source"] == "skipped_rejected"
        assert rows[0]["max_bid"] is None
        assert rows[1]["source"] == "fresh"
        assert rows[1]["max_bid"] is not None


class TestCertifiedRowRoutesToGradedMode:
    """BUI-930 (plan U7) replacing BUI-928 (U11): a certified row now PRICES —
    or punts with a graded reason — and `graded_mode_unavailable` is gone.

    What must not change is the other half of BUI-928's guarantee: a certified
    row is never priced from the RAW market. These tests assert the routing
    (graded branch, never `_compute_and_upsert_one`) and that raw books in the
    same batch are untouched."""

    def _batch(self):
        return [
            {"item_id": "1", "title": "Slab", "issue": "1", "year": 1990,
             "grade": 9.0, "certifier": "cgc"},
            {"item_id": "2", "title": "Raw", "issue": "1", "year": 1990,
             "grade": 9.0},
        ]

    def _fake_results(self):
        comps = [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]]
        slab = [_make_slab_comp(p, g, f"s{i}") for i, (p, g) in enumerate(
            [(1000, 8.5), (1200, 9.0), (1250, 9.0), (1500, 9.2)])]
        return [
            {"input": {"_req_id": 0, "title": "Slab", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "1"},
             "comps": [], "slab_comps": slab,
             "queries_used": [{"tier": "base", "cached": False}]},
            {"input": {"_req_id": 1, "title": "Raw", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "2"},
             "comps": comps, "queries_used": [{"tier": "base", "cached": False}]},
        ]

    def _run(self, tmp_path, server_url, **kwargs):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))
        out_path = tmp_path / "out.json"
        fetch_mock = MagicMock(return_value=self._fake_results())
        upsert_mock = MagicMock(return_value={"comic_id": 99, "fmv_id": 5,
                                              "certifier": "cgc"})
        with patch("fmv_runner._fetch_comps", fetch_mock), \
             patch("fmv_runner._upsert_fmv", upsert_mock), \
             patch("fmv_runner._probe_certifier_support", return_value=True):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url, **kwargs)
        out = json.loads(out_path.read_text())
        return out, fetch_mock, upsert_mock

    def test_certified_row_prices_from_the_slab_pool(self, tmp_path, server_url):
        out, fetch_mock, upsert_mock = self._run(tmp_path, server_url)
        assert len(out) == 2

        slab_row = out[0]
        assert slab_row["source"] == "fresh"
        assert slab_row["fmv"]["graded"] is True
        assert slab_row["fmv"]["certifier"] == "cgc"
        assert slab_row["fmv"]["pricing_basis"] == "direct"
        # Priced off the two 9.0 slab sales, never off the raw comps.
        assert slab_row["fmv"]["fmv_high"] >= 1000
        assert slab_row["fmv"].get("flag_reason") is None
        # The reason BUI-928 existed is gone, in both directions.
        assert slab_row["fmv"].get("flag_reason") != "graded_mode_unavailable"

        # The raw row still prices normally, exactly as before.
        assert out[1]["source"] == "fresh"
        assert out[1]["fmv"]["n"] == 5
        assert out[1]["fmv"].get("graded") is not True

        # ONE subprocess call carried BOTH books — the graded mode rides the
        # same batch (ebay-sold-comps switches itself per book on `certifier`).
        assert fetch_mock.call_count == 1
        sent = fetch_mock.call_args.args[0]
        assert {b["title"] for b in sent} == {"Slab", "Raw"}
        assert next(b for b in sent if b["title"] == "Slab")["certifier"] == "cgc"

    def test_certified_brief_line_carries_the_price_identity(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))
        fetch_mock = MagicMock(return_value=self._fake_results())
        upsert_mock = MagicMock(return_value={"comic_id": 99, "fmv_id": 5,
                                              "certifier": "cgc"})
        with patch("fmv_runner._fetch_comps", fetch_mock), \
             patch("fmv_runner._upsert_fmv", upsert_mock), \
             patch("fmv_runner._probe_certifier_support", return_value=True):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True, brief=True,
                           server_url=server_url)
        rows = [json.loads(ln) for ln in
                capsys.readouterr().out.splitlines() if ln.strip()]
        assert len(rows) == 2
        assert rows[0]["certifier"] == "cgc"
        assert rows[0]["label"] == "universal"
        assert rows[0]["pricing_basis"] == "direct"
        assert rows[0]["comic_id"] == 99
        # A raw row's brief line still carries nulls, not sentinels.
        assert rows[1]["certifier"] is None
        assert rows[1]["pricing_basis"] is None

    def test_certifier_other_punts_with_no_fetch(self, tmp_path, server_url):
        batch = [{"item_id": "1", "title": "Slab", "issue": "1",
                  "year": 1990, "grade": 9.0, "certifier": "other"}]
        batch_path = tmp_path / "batch-other.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out-other.json"
        fetch_mock = MagicMock(return_value=[])
        upsert_mock = MagicMock(return_value={"comic_id": 7, "fmv_id": 3,
                                              "certifier": "other"})
        with patch("fmv_runner._fetch_comps", fetch_mock), \
             patch("fmv_runner._upsert_fmv", upsert_mock), \
             patch("fmv_runner._probe_certifier_support", return_value=True):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        out = json.loads(out_path.read_text())
        assert out[0]["fmv"]["flag_reason"] == "certifier_other"
        fetch_mock.assert_not_called()
        # It IS upserted — a punted slab still gets a comic_id so
        # /comic:verify reports needs_manual rather than the severer no_comic.
        assert upsert_mock.call_count == 1
        assert out[0]["comic_id"] == 7

    def test_certifier_none_or_absent_stays_on_the_raw_path(
            self, tmp_path, server_url):
        # certifier explicitly "none", empty string, and the key absent
        # entirely must all behave exactly like today (unaffected raw path).
        for certifier_value in ("none", "None", "", None):
            book = {"item_id": "1", "title": "Raw", "issue": "1",
                    "year": 1990, "grade": 9.0}
            if certifier_value is not None:
                book["certifier"] = certifier_value
            batch_path = tmp_path / f"batch-{certifier_value}.json"
            batch_path.write_text(json.dumps([book]))
            out_path = tmp_path / f"out-{certifier_value}.json"
            fetch_mock = MagicMock(return_value=[
                {"input": {"_req_id": 0, "title": "Raw", "issue": "1",
                           "year": 1990, "grade": 9.0, "item_id": "1"},
                 "comps": [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]],
                 "queries_used": [{"tier": "base", "cached": False}]},
            ])
            upsert_mock = MagicMock(return_value={"comic_id": 99, "fmv_id": 5})
            with patch("fmv_runner._fetch_comps", fetch_mock), \
                 patch("fmv_runner._upsert_fmv", upsert_mock):
                fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                               max_age_days=7, force=False, quiet=True,
                               server_url=server_url)
            out = json.loads(out_path.read_text())
            assert out[0]["source"] == "fresh"
            assert out[0]["comic_id"] == 99
            fetch_mock.assert_called_once()
            upsert_mock.assert_called_once()


class TestHandPricedAndFetchErrComposition:
    """BUI-533 x BUI-536 composition: --force on a hand-priced row whose
    fetch THEN errors out. The force-overwrite echo fires (it's a statement of
    intent, printed before the fetch even runs), but the actual row must stay
    completely untouched — the fetch-err guard always wins over --force."""

    def test_force_plus_fetch_err_leaves_row_untouched(self, server_url, capsys):
        batch = [{"item_id": "1", "title": "Batman", "issue": "251",
                 "year": 1972, "grade": 5.5, "locg_id": 100}]
        hand_row = {"id": 1, "fmv_low": 250, "fmv_high": 300,
                   "fmv_notes": "hand § anchored on the lone 4.0 sale"}
        # ebay-sold-comps result for the one needs_compute book: every tier
        # errored (comps empty, queries_used all-error) — a fetch-err.
        fetch_err_result = [{
            "input": {"title": "Batman", "issue": "251", "year": 1972,
                      "grade": 5.5, "_req_id": 0},
            "comps": [],
            "queries_used": [{"tier": "base", "error": "RateLimiter 10001"}],
        }]
        with patch("fmv_runner._read_batch", return_value=batch), \
             patch("fmv_runner._db_lookup", return_value=hand_row), \
             patch("fmv_runner._fetch_comps", return_value=fetch_err_result), \
             patch("fmv_runner._upsert_fmv") as upsert_mock, \
             patch("fmv_runner.requests.post") as post_mock:
            fmv_runner.run(batch_path="x.json", out_path=None,
                          max_age_days=7, force=True, quiet=True,
                          server_url=server_url)
        # The force-echo DID fire (it's printed before the fetch even runs)...
        err = capsys.readouterr().err
        assert "--force: about to overwrite" in err
        # ...but no write ever actually happened: the fetch-err guard in
        # _compute_and_upsert_one takes priority over --force unconditionally.
        upsert_mock.assert_not_called()
        post_mock.assert_not_called()

    def test_vintage_fetch_err_is_not_picked_up_by_proxy_rescue(self, server_url):
        """The narrower regression this composition case exposed: a vintage
        fetch-err result must not be treated as an `_is_unpriced_raw`
        candidate for the CGC-proxy rescue — that side door would let the
        rescue's own second fetch upsert a book BUI-536 said must stay
        untouched."""
        fresh_fmvs = {
            0: {"input": {"title": "X-Men", "issue": "39", "year": 1967,
                         "grade": 9.0},
               "fmv": None, "comp_count_total": 0,
               "queries_used": [{"tier": "base", "error": "outage"}],
               "db_row": None, "comic_id": None, "fmv_id": None,
               "source": "error", "error": "fetch-err: all tiers failed"},
        }
        assert fmv_runner._is_unpriced_raw(fresh_fmvs[0]) is False
        books = [{"title": "X-Men", "issue": "39", "year": 1967, "grade": 9.0}]
        with patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh_fmvs, books, server_url=server_url, force=False)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()
        assert fresh_fmvs[0]["source"] == "error"  # untouched


# ─── _db_lookup ───────────────────────────────────────────────────────────────

class TestDbLookup:
    def test_returns_freshest_row(self, server_url):
        rows = [
            {"id": 1, "fmv_updated_at": "2026-05-01T00:00:00", "title": "old",
             "locg_id": 1, "grade": 9.0, "fmv_low": 40},
            {"id": 2, "fmv_updated_at": "2026-05-09T00:00:00", "title": "new",
             "locg_id": 1, "grade": 9.0, "fmv_low": 50},
        ]
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = rows
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=7)
        assert row["title"] == "new"

    def test_skips_stub_rows(self, server_url):
        """BUI-44: a stub fmv row (null fmv_low, written when n=0 comps) links
        the comic but has no pricing to reuse — it must NOT count as a cache
        hit, so the book falls through to a fresh recompute."""
        rows = [
            {"id": 1, "title": "stub", "locg_id": 1, "grade": 9.0,
             "fmv_updated_at": "2026-05-31T00:00:00", "fmv_low": None},
        ]
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = rows
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=7)
        assert row is None  # stub is not a reusable cache hit

    def test_filters_out_mismatched_locg_id(self, server_url):
        """Defensive: even if the server returns extra rows (because it's
        running an older version that ignores the locg_id filter), the
        client re-filters and only accepts exact matches."""
        rows = [
            {"id": 1, "title": "wrong comic", "locg_id": 999, "grade": 9.0,
             "fmv_updated_at": "2026-05-09T00:00:00"},
        ]
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = rows
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=7)
        assert row is None  # locg_id mismatch → cache miss

    def test_variant_blind_lookup_returns_correct_variant(self, server_url):
        """BUI-139: a base cover and a Newsstand variant of one issue share the
        same issue-level locg_id (only locg_variant_id differs), so a
        locg_id+grade match alone is variant-blind and could reuse the wrong
        price tier. A base request (locg_variant_id=None) returns only the
        NULL-variant row; a specific-variant request returns only that variant.
        The server here returns BOTH rows (simulating an old server that ignores
        the param), so this also pins the client-side re-check."""
        rows = [
            {"id": 1, "locg_id": 1, "locg_variant_id": None, "grade": 9.4,
             "fmv_low": 40, "fmv_updated_at": "2026-05-09T00:00:00"},
            {"id": 2, "locg_id": 1, "locg_variant_id": 77, "grade": 9.4,
             "fmv_low": 120, "fmv_updated_at": "2026-05-10T00:00:00"},
        ]
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = rows
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            base = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.4,
                                         locg_variant_id=None, max_age_days=7)
            variant = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.4,
                                            locg_variant_id=77, max_age_days=7)
        assert base["id"] == 1 and base["fmv_low"] == 40       # base, not variant
        assert variant["id"] == 2 and variant["fmv_low"] == 120  # variant, not base

    def test_empty_returns_none(self, server_url):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = []
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=7)
        assert row is None

    def test_network_error_returns_none(self, server_url):
        import requests
        with patch("fmv_runner.requests.get",
                   side_effect=requests.ConnectionError("nope")):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=7)
        assert row is None  # fail-soft so we still try to compute fresh

    def test_malformed_json_warns_and_returns_none(self, server_url, capsys):
        """_get_json_or_warn's docstring promises a non-JSON body warns to
        stderr — a malformed comics-server response must be visible, not a
        silent cache-miss."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        # Real requests raises requests.exceptions.JSONDecodeError (a subclass
        # of both ValueError and RequestException), not a bare ValueError.
        mock_resp.json.side_effect = fmv_runner.requests.exceptions.JSONDecodeError(
            "Expecting value", "", 0)
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=7)
        assert row is None
        err = capsys.readouterr().err
        assert "Warning" in err and "invalid JSON" in err


class TestDbLookupStrict:
    """BUI-544: `strict=True` separates "the GET failed" from "no row found",
    which the default soft-fail path collapses into the same None."""

    def test_network_error_raises(self, server_url):
        import requests
        with patch("fmv_runner.requests.get",
                   side_effect=requests.ConnectionError("nope")), \
             pytest.raises(fmv_runner._DbLookupFailed):
            fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                  max_age_days=None, strict=True)

    def test_http_error_raises(self, server_url):
        import requests
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = requests.HTTPError("503")
        with patch("fmv_runner.requests.get", return_value=mock_resp), \
             pytest.raises(fmv_runner._DbLookupFailed):
            fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                  max_age_days=None, strict=True)

    def test_malformed_json_raises(self, server_url):
        """A non-JSON body is a failed lookup, not an empty one — it must not
        be answerable as 'no hand-priced row here'."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.side_effect = fmv_runner.requests.exceptions.JSONDecodeError(
            "Expecting value", "", 0)
        with patch("fmv_runner.requests.get", return_value=mock_resp), \
             pytest.raises(fmv_runner._DbLookupFailed):
            fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                  max_age_days=None, strict=True)

    def test_genuine_empty_result_returns_none_without_raising(self, server_url):
        """The whole point of the distinction: a SUCCESSFUL lookup that finds
        nothing must still be a plain miss, or fail-closed would skip every
        never-priced book."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = []
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=None, strict=True)
        assert row is None

    def test_row_still_returned_normally(self, server_url):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = [
            {"id": 1, "locg_id": 1, "grade": 9.0, "locg_variant_id": None,
             "fmv_low": 50, "fmv_updated_at": "2026-07-01T00:00:00"}]
        with patch("fmv_runner.requests.get", return_value=mock_resp):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=None, strict=True)
        assert row["id"] == 1

    def test_soft_path_unchanged_by_the_new_sentinel(self, server_url):
        """Regression guard on the refactor: `_get_json_or_warn`'s default is
        now a private sentinel rather than None, and it must never leak out —
        the non-strict path still returns a plain None on failure."""
        import requests
        with patch("fmv_runner.requests.get",
                   side_effect=requests.ConnectionError("nope")):
            row = fmv_runner._db_lookup(server_url, locg_id=1, grade=9.0,
                                        max_age_days=None, strict=False)
        assert row is None


# ─── _compute_and_upsert_one ──────────────────────────────────────────────────

class TestComputeOne:
    def test_skips_when_no_grade(self, server_url):
        result = {"input": {"title": "X", "issue": "1"}, "comps": []}
        out = fmv_runner._compute_and_upsert_one(
            result, {"title": "X", "issue": "1"}, server_url=server_url)
        assert out["source"] == "error"
        assert "no target grade" in out["error"]

    def test_runs_math_and_upserts(self, server_url):
        comps = [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": comps,
        }
        upsert_mock = MagicMock()
        with patch("fmv_runner._upsert_fmv", upsert_mock):
            upsert_mock.return_value = {"id": 99}
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0,
                         "locg_id": 100},
                server_url=server_url)
        assert out["source"] == "fresh"
        assert out["fmv"]["n"] == 5
        assert out["db_row"]["id"] == 99
        # Upsert should have been called with locg_id from the original book
        body = upsert_mock.call_args.args[1]
        assert body.get("locg_id") == 100

    def test_grade_window_threads_through_without_bypassing_guard(self, server_url):
        """BUI-86 AE4: --grade-window raises the ceiling but a one-sided book
        stays flagged — the flag is never manufactured into a price."""
        comps = [_make_comp(p, 9.0) for p in [40, 42, 44, 45, 41]]
        result = {
            "input": {"title": "FF", "issue": "63", "year": 1967, "grade": 9.6},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "FF", "issue": "63", "grade": 9.6},
                server_url=server_url, grade_window=2.5)
        assert out["fmv"]["flag_reason"] == "one_sided"
        assert out["fmv"]["max_bid"] is None

    def test_lower_grade_window_caps_reach(self, server_url):
        """A tightened ceiling can't widen far enough → flags too_sparse for a
        book that would otherwise have widened to gather a pool."""
        comps = [_make_comp(100, 7.0), _make_comp(110, 8.0), _make_comp(120, 8.0)]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 7.0},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 7.0},
                server_url=server_url, grade_window=0.5)
        assert out["fmv"]["window"] == 0.5
        assert out["fmv"]["flag_reason"] == "too_sparse"

    def test_grade_confidence_threads_into_haircut(self, server_url):
        """BUI-51: grade_confidence on the batch envelope must reach compute_fmv
        and haircut the bid, and the upsert notes must surface it."""
        comps = [_make_comp(p, 8.0) for p in
                 [100, 110, 120, 130, 140, 150, 160, 170, 180]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": comps,
        }
        captured = {}
        def _capture(server, inp, fmv):
            captured["fmv"] = fmv
            return {"id": 1}
        with patch("fmv_runner._upsert_fmv", side_effect=_capture):
            out = fmv_runner._compute_and_upsert_one(
                result,
                {"title": "X", "issue": "1", "grade": 8.0,
                 "grade_confidence": "low"},
                server_url=server_url)
        assert out["fmv"]["bid_factor"] == 0.60          # haircut applied
        assert out["fmv"]["grade_confidence"] == "low"
        assert out["input"]["grade_confidence"] == "low"  # echoed in input summary
        # Notes (persisted to fmv_notes) explain the lowered bid
        notes = fmv_runner._build_notes(captured["fmv"])
        assert "bid_haircut=0.60" in notes

    def test_absent_grade_confidence_no_haircut_in_runner(self, server_url):
        comps = [_make_comp(p, 8.0) for p in
                 [100, 110, 120, 130, 140, 150, 160, 170, 180]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
        assert out["fmv"]["bid_factor"] == fmv_runner.fmv_math.BASE_BID_FACTOR
        assert "bid_haircut" not in fmv_runner._build_notes(out["fmv"])

    def test_coerces_letter_grade_string(self, server_url):
        """Wish-list caches sometimes carry letter grades. The runner must
        coerce them to numeric so fmv_math doesn't silently return n=0."""
        comps = [_make_comp(p, 8.5) for p in [20, 22, 24, 26, 28]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": "VF+"},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": "VF+"},
                server_url=server_url)
        assert out["source"] == "fresh"
        assert out["fmv"]["n"] == 5  # not silently 0
        assert out["input"]["grade"] == 8.5  # coerced

    def test_string_grade_does_not_clobber_numeric(self, server_url):
        """If sold_comps resolved a numeric grade, an original-book string
        grade must not overwrite it during the merge."""
        comps = [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": "VF"},
                server_url=server_url)
        assert out["source"] == "fresh"
        assert out["input"]["grade"] == 8.0
        assert out["fmv"]["n"] == 5

    def test_returns_comic_id_and_fmv_id_when_present(self, server_url):
        """PER-146: surface comic_id and fmv_id from the upsert response so
        the /comic:buy orchestrator can thread them into snipe-add."""
        comps = [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 42, "fmv_id": 99}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
        assert out["comic_id"] == 42
        assert out["fmv_id"] == 99

    def test_ids_are_none_when_server_omits_them(self, server_url):
        """Graceful with old server versions that only return the comics row
        (no comic_id / fmv_id keys yet)."""
        comps = [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1, "title": "X"}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
        assert out["comic_id"] is None
        assert out["fmv_id"] is None

    def test_upserts_stub_comic_when_no_comps(self, server_url):
        """BUI-44: with n=0 comps, still upsert the comics row + a stub fmv
        (null low/high, comps=0, confidence low) and surface comic_id, so the
        bid links to a comic and verify shows no_fmv_at_grade, not no_comic.

        Exercises the real _upsert_fmv (mocking only requests.post) so the
        stub POST body is asserted end to end."""
        result = {
            "input": {"title": "Godzilla: The Half-Century War",
                      "issue": "1", "year": 2012, "grade": 9.8},
            "comps": [],  # no sold comps found -> n=0
        }
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"comic_id": 7, "fmv_id": 3, "id": 7}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post_mock:
            out = fmv_runner._compute_and_upsert_one(
                result,
                {"title": "Godzilla: The Half-Century War", "issue": "1",
                 "grade": 9.8},
                server_url=server_url)

        # The upsert must happen even with zero comps.
        post_mock.assert_called_once()
        body = post_mock.call_args.kwargs["json"]
        assert body["grade"] == 9.8
        assert body["fmv_low"] is None
        assert body["fmv_high"] is None
        assert body["fmv_comps"] == 0
        assert body["fmv_confidence"] == "low"
        # BUI-1029: a never-priced n=0 row now says why (too_sparse). The
        # priced-row case stays a null-flag stub; see TestEmptyPoolFlag.
        assert body["fmv_flag_reason"] == "too_sparse"

        assert out["source"] == "fresh"
        assert out["fmv"]["n"] == 0
        assert out["fmv"]["fmv_low"] is None
        assert out["comic_id"] == 7
        assert out["fmv_id"] == 3

    def test_flagged_book_upserts_stub_with_manual_token(self, server_url):
        """BUI-86: a needs_manual book (one-sided pool) writes the same stub
        shape as n=0 — null pricing, comps=pool size, confidence low — but its
        fmv_notes carry the manual_review token, and comic_id is returned so it
        stays linked."""
        comps = [_make_comp(p, 9.0) for p in [40, 42, 44, 45, 41]]
        result = {
            "input": {"title": "FF", "issue": "63", "year": 1967, "grade": 9.6},
            "comps": comps,
        }
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"comic_id": 11, "fmv_id": 5, "id": 11}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "FF", "issue": "63", "grade": 9.6, "locg_id": 200},
                server_url=server_url)

        body = post_mock.call_args.kwargs["json"]
        assert body["fmv_low"] is None and body["fmv_high"] is None
        assert body["fmv_comps"] == 5            # un-priced pool size preserved
        assert body["fmv_confidence"] == "low"   # forced LOW even though dense
        assert "manual_review=one_sided" in body["fmv_notes"]
        # BUI-132: the flag now also rides a structured column, not just the
        # fmv_notes token, so the server can verdict needs_manual + clear stale price.
        assert body["fmv_flag_reason"] == "one_sided"
        assert out["fmv"]["flag_reason"] == "one_sided"
        assert out["comic_id"] == 11

    def test_interpolated_book_upserts_priced_row_with_flag_cleared(self, server_url):
        # BUI-306: a too_wide pool that interpolates must POST a real fmv_high
        # with fmv_flag_reason=None — a non-null flag makes the server wipe the
        # price as needs_manual. The interpolation provenance rides fmv_notes.
        # Both brackets carry ≥2 comps (BUI-318): 5.0 median $50, 9.0 median
        # $310 → target 7.0 interpolates to $180.
        comps = [_make_comp(40, 5.0), _make_comp(60, 5.0),
                 _make_comp(300, 9.0), _make_comp(320, 9.0)]
        result = {
            "input": {"title": "X-Men", "issue": "96", "year": 1975, "grade": 7.0},
            "comps": comps,
        }
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"comic_id": 9, "fmv_id": 3, "id": 9}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X-Men", "issue": "96", "grade": 7.0},
                server_url=server_url)

        body = post_mock.call_args.kwargs["json"]
        assert body["fmv_flag_reason"] is None       # cleared → server keeps price
        # BUI-990: the $180 point is floored to a 40% band ($140-$225).
        assert body["fmv_high"] == 225 and body["fmv_low"] == 140
        assert body["fmv_confidence"] == "low"       # §7: confidence reduced
        assert "interpolated=grade 5→9" in body["fmv_notes"]
        assert "width_floor=0.40" in body["fmv_notes"]
        assert out["fmv"]["interpolated"] is True

    def test_unrecognized_grade_string_errors(self, server_url):
        """If the grade string can't be coerced, log and return an error
        row rather than silently passing it to fmv_math."""
        result = {
            "input": {"title": "X", "issue": "1", "grade": "ZZ?"},
            "comps": [_make_comp(10, 9.0)],
        }
        out = fmv_runner._compute_and_upsert_one(
            result, {"title": "X", "issue": "1", "grade": "ZZ?"},
            server_url=server_url)
        assert out["source"] == "error"
        assert "ZZ?" in out["error"]

    def test_upserts_stub_when_pool_empty(self, server_url):
        """BUI-44: ungraded comps yield an empty pool (n=0), but we still upsert
        the comics row + stub fmv so the bid links to a comic (no_fmv_at_grade,
        not no_comic). Previously this path skipped the upsert."""
        comps = [_make_comp(10, None)]  # ungraded → excluded → empty pool
        result = {
            "input": {"title": "X", "issue": "1", "grade": 9.0},
            "comps": comps,
        }
        with patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 5, "fmv_id": 2}) as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 9.0},
                server_url=server_url)
            upsert_mock.assert_called_once()
        assert out["fmv"]["fmv_low"] is None
        assert out["fmv"]["n"] == 0
        assert out["comic_id"] == 5


# ─── fetch-err must never touch the fmv DB row (BUI-536) ─────────────────────

class TestFetchErrDoesNotTouchDbRow:
    def test_all_tiers_failed_never_upserts(self, server_url):
        """The core regression test: every query tier ERRORED (mocked
        all-tiers-fail fetch) — _upsert_fmv must never be called, no matter
        whether a row already exists for this book."""
        result = {
            "input": {"title": "X-Men", "issue": "39", "year": 1967,
                      "grade": 9.0},
            "comps": [],
            "queries_used": [{"tier": "base", "error": "RateLimiter 10001"},
                             {"tier": "wide", "error": "RateLimiter 10001"}],
        }
        with patch("fmv_runner._upsert_fmv") as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X-Men", "issue": "39", "grade": 9.0},
                server_url=server_url)
            upsert_mock.assert_not_called()
        assert out["source"] == "error"
        assert "fetch-err" in out["error"]
        assert out["fmv"] is None
        assert out["db_row"] is None
        assert out["comic_id"] is None
        assert out["fmv_id"] is None
        assert out["comp_count_total"] == 0
        assert out["queries_used"] == result["queries_used"]

    def test_all_tiers_failed_leaves_existing_row_byte_identical(self, server_url):
        """BUI-536 acceptance: after a fetch-err on a book with an existing fmv
        row, low/high/comps/confidence/notes/flag_reason/updated_at must be
        byte-identical to pre-run. Simulated here by asserting the network POST
        (the only way the row could change) is never even attempted — no
        upsert call means the server-side row is untouched by construction."""
        result = {
            "input": {"title": "Fantastic Four", "issue": "46", "year": 1963,
                      "grade": 8.0},
            "comps": [],
            "queries_used": [{"tier": "base", "error": "quota exceeded"}],
        }
        with patch("fmv_runner.requests.post") as post_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "Fantastic Four", "issue": "46", "grade": 8.0},
                server_url=server_url)
        post_mock.assert_not_called()
        assert out["source"] == "error"

    def test_all_tiers_failed_on_new_book_creates_nothing(self, server_url):
        """BUI-536 acceptance: a fetch-err on a book with NO existing row must
        create nothing either — same no-upsert path regardless of whether a
        row already exists (the function never even looks one up here)."""
        result = {
            "input": {"title": "Brand New Comic", "issue": "1", "year": 2026,
                      "grade": 9.8},
            "comps": [],
            "queries_used": [{"tier": "base", "error": "outage"}],
        }
        with patch("fmv_runner._upsert_fmv") as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "Brand New Comic", "issue": "1", "grade": 9.8},
                server_url=server_url)
            upsert_mock.assert_not_called()
        assert out["comic_id"] is None
        assert out["fmv_id"] is None

    def test_partial_tier_failure_with_comps_still_upserts(self, server_url):
        """Adversarial case: SOME tiers errored but at least one comp came
        back — this must NOT be classified as fetch-err (comp_count_total > 0
        takes priority in _is_fetch_error), so the normal BUI-44 upsert path
        still runs."""
        comps = [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": comps,
            "queries_used": [{"tier": "base", "error": "partial outage"},
                             {"tier": "wide", "nkw": 5}],
        }
        with patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1, "fmv_id": 1}) as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
        upsert_mock.assert_called_once()
        assert out["source"] == "fresh"
        assert out["fmv"]["n"] == 5

    def test_mixed_error_and_clean_zero_result_queries_still_upserts(self, server_url):
        """Adversarial edge case: comp_count_total is 0, but only SOME queries
        carry an 'error' — one tier genuinely ran clean and found nothing. Per
        the existing BUI-143 `_is_fetch_error` contract (ALL queries must
        error), this is a genuine n=0, not a fetch-err — it must still upsert
        the stub row, not be silently dropped as an error."""
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": [],
            "queries_used": [{"tier": "base", "error": "one tier failed"},
                             {"tier": "wide", "nkw": 3}],  # ran clean, 0 comps
        }
        with patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1, "fmv_id": 1}) as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
        upsert_mock.assert_called_once()
        assert out["source"] == "fresh"
        assert out["fmv"]["n"] == 0

    def test_genuine_n0_with_error_free_queries_still_upserts(self, server_url):
        """The critical distinction this ticket must preserve (BUI-44's own
        acceptance criterion): a book that genuinely has zero comps ran its
        queries CLEANLY (no 'error' key at all) — that must still upsert the
        stub row unconditionally, never be misclassified as fetch-err."""
        result = {
            "input": {"title": "Godzilla: The Half-Century War", "issue": "1",
                      "year": 2012, "grade": 9.8},
            "comps": [],
            "queries_used": [{"tier": "base", "nkw": 0}],
        }
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"comic_id": 7, "fmv_id": 3, "id": 7}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post_mock:
            out = fmv_runner._compute_and_upsert_one(
                result,
                {"title": "Godzilla: The Half-Century War", "issue": "1",
                 "grade": 9.8},
                server_url=server_url)
        post_mock.assert_called_once()
        assert out["source"] == "fresh"
        assert out["fmv"]["n"] == 0
        assert out["fmv"]["fmv_low"] is None
        assert out["comic_id"] == 7

    def test_no_queries_used_key_at_all_is_not_fetch_error(self, server_url):
        """A result dict missing `queries_used` entirely (e.g. an older
        ebay-sold-comps version, or the BUI-44 no-comps stub fixture shape)
        must not be misread as a fetch error — _is_fetch_error's own guard
        (`if not queries: return False`) already covers this; pin it at the
        _compute_and_upsert_one boundary too."""
        result = {
            "input": {"title": "X", "issue": "1", "grade": 9.0},
            "comps": [],
        }
        with patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 5, "fmv_id": 2}) as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 9.0},
                server_url=server_url)
            upsert_mock.assert_called_once()
        assert out["source"] == "fresh"


# ─── BUI-535: breaker_tripped passthrough ─────────────────────────────────────

class TestBreakerTrippedPassthrough:
    """_compute_and_upsert_one must thread ebay-sold-comps' `breaker_tripped`
    flag onto every return path — the field comic-fmv's own --out/stdout
    surface to distinguish 'outage' from 'priced' (BUI-535)."""

    def test_defaults_false_when_absent(self, server_url):
        """Back-compat: an older ebay-sold-comps that never sends the field
        must not crash and must default to False, not None/missing."""
        result = {"input": {"title": "X", "issue": "1", "year": 1990,
                            "grade": 8.0},
                  "comps": [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]}
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
        assert out["breaker_tripped"] is False

    def test_true_on_fresh_priced_row(self, server_url):
        comps = [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]
        result = {"input": {"title": "X", "issue": "1", "year": 1990,
                            "grade": 8.0},
                  "comps": comps, "breaker_tripped": True}
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
        assert out["breaker_tripped"] is True
        assert out["source"] == "fresh"

    def test_true_on_no_grade_error_row(self, server_url):
        result = {"input": {"title": "X", "issue": "1"}, "comps": [],
                  "breaker_tripped": True}
        out = fmv_runner._compute_and_upsert_one(
            result, {"title": "X", "issue": "1"}, server_url=server_url)
        assert out["breaker_tripped"] is True
        assert out["source"] == "error"

    def test_true_on_fetch_err_row(self, server_url):
        """The fetch-err path (BUI-536) and the breaker-tripped flag (BUI-535)
        are independent signals that both need to survive on the same row —
        a breaker-skipped book IS a fetch-err (BUI-536's guard) AND carries
        breaker_tripped=True (this ticket) simultaneously."""
        result = {
            "input": {"title": "X", "issue": "1", "year": 1990, "grade": 8.0},
            "comps": [],
            "queries_used": [{"tier": "base", "page": 1,
                              "outcome": "error:BreakerTrippedError",
                              "error": "breaker tripped"}],
            "breaker_tripped": True,
        }
        with patch("fmv_runner._upsert_fmv") as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                result, {"title": "X", "issue": "1", "grade": 8.0},
                server_url=server_url)
            upsert_mock.assert_not_called()
        assert out["breaker_tripped"] is True
        assert out["source"] == "error"
        assert "fetch-err" in out["error"]

    def test_stitch_defaults_false_for_cached_and_error_rows(self):
        book = _make_book("a", "A", "1", 1990, 9.0)
        cached = {0: {"fmv_low": 5, "fmv_high": 10, "fmv_comps": 5,
                      "fmv_confidence": "low",
                      "title": "A", "issue": "1", "year": 1990, "grade": 9.0}}
        out = fmv_runner._stitch([book], cached, {})
        assert out[0]["breaker_tripped"] is False

        out_err = fmv_runner._stitch([book], {}, {})
        assert out_err[0]["breaker_tripped"] is False

    def test_print_table_surfaces_breaker_tripped_summary(self, capsys):
        rows = [
            {"input": {"title": "X", "issue": "1", "grade": 9.0},
             "fmv": {"fmv_low": None}, "comp_count_total": 0,
             "queries_used": [{"tier": "base", "error": "breaker tripped"}],
             "source": "error", "breaker_tripped": True},
        ]
        fmv_runner._print_table(rows)
        out = capsys.readouterr()
        combined = out.out + out.err
        assert "circuit breaker tripped" in combined.lower()


# ─── _upsert_fmv ──────────────────────────────────────────────────────────────

class TestUpsertFmv:
    def test_posts_payload(self, server_url):
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0,
               "locg_id": 42}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%"}

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"id": 1}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post:
            fmv_runner._upsert_fmv(server_url, inp, fmv)
            body = post.call_args.kwargs["json"]
        assert body["title"] == "X"
        assert body["fmv_low"] == 100
        assert body["fmv_high"] == 150
        assert body["fmv_confidence"] == "high"
        assert body["locg_id"] == 42

    def test_posts_machine_provenance(self, server_url):
        """BUI-769: every band this function posts came out of the pool, so it
        must claim `fmv_provenance='machine'`. That is what keeps `--force`
        idempotent — a forced overwrite of a hand-priced row leaves behind a
        machine number, and a row still claiming 'hand' would be skipped by
        every later default run forever."""
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%"}

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"id": 1}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post:
            fmv_runner._upsert_fmv(server_url, inp, fmv)
            body = post.call_args.kwargs["json"]
        assert body["fmv_provenance"] == "machine"
        # Pinned against the reader's own vocabulary, so a rename on one side
        # cannot leave the writer posting a value the guard reads as unknown
        # (which would fail CLOSED and freeze the table).
        assert body["fmv_provenance"] in fmv_runner._KNOWN_PROVENANCES

    def test_posts_structured_ungraded_anchor_fields(self, server_url):
        """BUI-712: the ungraded anchor is posted as structured fields
        ALONGSIDE the existing fmv_notes token (_build_notes still writes
        `ungraded_anchor=$X (nN raw)` — that token is untouched by this)."""
        inp = {"title": "Invincible", "issue": "2", "year": 2003, "grade": 9.8}
        fmv = {"fmv_low": None, "fmv_high": None, "n": 11, "confidence": "LOW",
               "window": 1.0, "cv_pct": "n/a", "flag_reason": "one_sided",
               "ungraded_anchor": {"median": 335.0, "n": 11}}

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"id": 1}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post:
            fmv_runner._upsert_fmv(server_url, inp, fmv)
            body = post.call_args.kwargs["json"]
        assert body["fmv_ungraded_anchor"] == 335.0
        assert body["fmv_ungraded_anchor_n"] == 11
        # The notes token is a separate, untouched trace — not replaced.
        assert "ungraded_anchor=$335 (n=11 raw)" in body["fmv_notes"]

    def test_posts_null_ungraded_anchor_fields_when_absent(self, server_url):
        """No grade-less comps (or a cache-reused row that can't reconstruct
        the anchor) -> both structured fields post as None, same as today's
        notes-token behavior (_build_notes omits the token entirely)."""
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%", "ungraded_anchor": None}

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"id": 1}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post:
            fmv_runner._upsert_fmv(server_url, inp, fmv)
            body = post.call_args.kwargs["json"]
        assert body["fmv_ungraded_anchor"] is None
        assert body["fmv_ungraded_anchor_n"] is None

    def test_posts_null_ungraded_anchor_fields_when_key_missing(self, server_url):
        """A caller whose fmv dict doesn't even carry the `ungraded_anchor` key
        (older/partial dicts, or the pre-BUI-712 test fixtures throughout this
        file) must not crash — mirrors the .get() tolerance _build_notes
        already relies on."""
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%"}

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"id": 1}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post:
            fmv_runner._upsert_fmv(server_url, inp, fmv)
            body = post.call_args.kwargs["json"]
        assert body["fmv_ungraded_anchor"] is None
        assert body["fmv_ungraded_anchor_n"] is None

    def test_upsert_fmv_fails_loud_on_post_error(self, server_url):
        """BUI-186: a failed FMV upsert aborts the run (fail loud) instead of
        returning None and proceeding with a book that was priced but never
        linked (the downstream snipe-add FMV link would silently break)."""
        import requests
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%"}
        with patch("fmv_runner.requests.post",
                   side_effect=requests.ConnectionError("server down")):
            with pytest.raises(SystemExit):
                fmv_runner._upsert_fmv(server_url, inp, fmv)

    def test_upsert_fmv_still_fails_loud_on_5xx(self, server_url):
        """BUI-639: only 422 is carved out of the BUI-186 fail-loud default —
        a 5xx (infrastructure failure) is exactly the transient case BUI-186
        exists for, and must keep aborting the run."""
        import requests
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%"}
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        http_err = requests.HTTPError("500 Server Error")
        http_err.response = mock_resp
        mock_resp.raise_for_status.side_effect = http_err
        with patch("fmv_runner.requests.post", return_value=mock_resp):
            with pytest.raises(SystemExit):
                fmv_runner._upsert_fmv(server_url, inp, fmv)

    def test_upsert_fmv_raises_permanent_rejection_on_422_instead_of_exiting(
            self, server_url):
        """BUI-639: a 422 is the comics-server write boundary's PERMANENT,
        per-item rejection (e.g. BUI-625's multi-issue-lot refusal) — never
        transient, so it must not take the whole run down via sys.exit. It
        raises `_UpsertRejected` instead, carrying the server's detail, so the
        caller can skip just this one book."""
        import requests
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%"}
        mock_resp = MagicMock()
        mock_resp.status_code = 422
        http_err = requests.HTTPError("422 Client Error")
        http_err.response = mock_resp
        mock_resp.raise_for_status.side_effect = http_err
        mock_resp.json.return_value = {
            "detail": "multi-issue lot listing cannot be its first issue"}
        with patch("fmv_runner.requests.post", return_value=mock_resp):
            with pytest.raises(fmv_runner._UpsertRejected) as exc_info:
                fmv_runner._upsert_fmv(server_url, inp, fmv)
        assert "multi-issue lot listing" in str(exc_info.value)

    def test_upsert_fmv_422_soft_fails_under_hard_fail_false(self, server_url):
        """The BUI-348/BUI-529 best-effort re-upsert sites pass hard_fail=False
        and already treat ANY failure (422 included) as a soft None return —
        that pre-existing behavior must be untouched by the BUI-639 carve-out,
        which only changes the hard_fail=True (default) path."""
        import requests
        inp = {"title": "X", "issue": "1", "year": 1990, "grade": 9.0}
        fmv = {"fmv_low": 100, "fmv_high": 150, "n": 8, "confidence": "HIGH",
               "window": 0.5, "cv_pct": "20%"}
        mock_resp = MagicMock()
        mock_resp.status_code = 422
        http_err = requests.HTTPError("422 Client Error")
        http_err.response = mock_resp
        mock_resp.raise_for_status.side_effect = http_err
        mock_resp.json.return_value = {"detail": "rejected"}
        with patch("fmv_runner.requests.post", return_value=mock_resp):
            result = fmv_runner._upsert_fmv(server_url, inp, fmv, hard_fail=False)
        assert result is None

    def test_collapses_finegrained_confidence(self, server_url):
        # MEDIUM-HIGH and MEDIUM both map to "medium"
        # MEDIUM-LOW and LOW both map to "low"
        cases = [
            ("HIGH", "high"),
            ("MEDIUM-HIGH", "medium"),
            ("MEDIUM", "medium"),
            ("MEDIUM-LOW", "low"),
            ("LOW", "low"),
        ]
        for label, expected in cases:
            assert fmv_runner._confidence_to_db_label(label) == expected


# ─── _stitch ──────────────────────────────────────────────────────────────────

class TestStitch:
    def test_preserves_input_order(self):
        books = [
            _make_book("a", "A", "1", 1990, 9.0),
            _make_book("b", "B", "2", 1991, 8.0),
            _make_book("c", "C", "3", 1992, 7.0),
        ]
        cached = {0: {"fmv_low": 5, "fmv_high": 10, "fmv_comps": 5,
                      "fmv_confidence": "low",
                      "title": "A", "issue": "1", "year": 1990, "grade": 9.0}}
        fresh = {
            1: {"input": {"title": "B"}, "fmv": {"fmv_low": 20, "fmv_high": 30,
                "n": 8, "median": 25, "max_bid": 25,
                "confidence": "HIGH", "window": 0.5, "cv_pct": "10%",
                "trimmed_pool": [], "cv": 0.1},
                "comp_count_total": 8, "queries_used": [], "db_row": None,
                "source": "fresh"},
            2: {"input": {"title": "C"}, "fmv": {"fmv_low": 40, "fmv_high": 50,
                "n": 6, "median": 45, "max_bid": 40,
                "confidence": "MEDIUM", "window": 0.5, "cv_pct": "30%",
                "trimmed_pool": [], "cv": 0.3},
                "comp_count_total": 6, "queries_used": [], "db_row": None,
                "source": "fresh"},
        }
        out = fmv_runner._stitch(books, cached, fresh)
        assert len(out) == 3
        assert out[0]["source"] == "cached"
        assert out[1]["source"] == "fresh"
        assert out[2]["source"] == "fresh"
        assert out[1]["input"]["title"] == "B"

    def test_records_error_when_neither(self):
        books = [_make_book("a", "A", "1", 1990, 9.0)]
        out = fmv_runner._stitch(books, {}, {})
        assert out[0]["source"] == "error"
        assert "no comps fetched" in out[0]["error"]

    def test_cached_path_applies_grade_haircut(self):
        """BUI-51: a cache hit on a freshly low-confidence grade must still be
        haircut — reusing a recent FMV at full 80% is the gap this closes."""
        book = _make_book("a", "A", "1", 1990, 9.0)
        book["grade_confidence"] = "low"
        cached = {0: {"fmv_low": 50, "fmv_high": 100, "fmv_comps": 8,
                      "fmv_confidence": "high",
                      "title": "A", "issue": "1", "year": 1990, "grade": 9.0}}
        out = fmv_runner._stitch([book], cached, {})
        assert out[0]["source"] == "cached"
        # high comp confidence + low grade confidence → conservative LOW → 0.60
        assert out[0]["fmv"]["bid_factor"] == 0.60
        assert out[0]["fmv"]["max_bid"] == fmv_runner.fmv_math.clean_round(100 * 0.60)

    def test_cached_path_no_grade_confidence_unchanged(self):
        book = _make_book("a", "A", "1", 1990, 9.0)  # no grade_confidence
        cached = {0: {"fmv_low": 50, "fmv_high": 100, "fmv_comps": 8,
                      "fmv_confidence": "high",
                      "title": "A", "issue": "1", "year": 1990, "grade": 9.0}}
        out = fmv_runner._stitch([book], cached, {})
        assert out[0]["fmv"]["bid_factor"] == fmv_runner.fmv_math.BASE_BID_FACTOR
        assert out[0]["fmv"]["max_bid"] == fmv_runner.fmv_math.clean_round(100 * 0.80)

    def test_skipped_hand_row_reused_verbatim_with_distinct_source(self):
        """BUI-533: a hand-priced skip is stitched exactly like a cache hit
        (the row is reused, never recomputed) but tagged with a distinct
        `source` so the table/summary can tell it apart from an ordinary
        cache hit."""
        book = _make_book("a", "A", "1", 1990, 9.0)
        row = {"fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
               "fmv_confidence": "low",
               "fmv_notes": "hand § anchored on the lone 4.0 sale",
               "title": "A", "issue": "1", "year": 1990, "grade": 9.0}
        out = fmv_runner._stitch([book], {}, {}, {0: row})
        assert out[0]["source"] == "skipped_hand_priced"
        assert out[0]["fmv"]["fmv_low"] == 250
        assert out[0]["fmv"]["fmv_high"] == 300
        assert out[0]["db_row"] == row

    def test_skipped_hand_defaults_to_empty_when_omitted(self):
        """Back-compat: existing callers that don't pass skipped_hand still work."""
        books = [_make_book("a", "A", "1", 1990, 9.0)]
        out = fmv_runner._stitch(books, {}, {})
        assert out[0]["source"] == "error"

    def test_lookup_error_skip_gets_its_own_source_and_no_price(self):
        """BUI-544: a fail-closed skip has no row to reuse, so it carries no
        price — and it must NOT borrow the hand-priced skip's source, or an
        outage would render as successful protection."""
        book = _make_book("a", "A", "1", 1990, 9.0)
        out = fmv_runner._stitch([book], {}, {}, {},
                                 {0: "comics-server FMV lookup failed"})
        assert out[0]["source"] == "skipped_lookup_error"
        assert out[0]["fmv"] is None
        assert out[0]["db_row"] is None
        assert "BUI-544" in out[0]["error"]
        assert "comics-server FMV lookup failed" in out[0]["error"]

    def test_both_skip_kinds_stay_distinct_in_one_batch(self):
        """The two skips must remain separable per-row, not just in aggregate."""
        books = [_make_book("a", "A", "1", 1990, 9.0),
                 _make_book("b", "B", "2", 1990, 9.0)]
        hand_row = {"fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                    "fmv_confidence": "low",
                    "fmv_notes": "hand § anchored on the lone 4.0 sale"}
        out = fmv_runner._stitch(books, {}, {}, {0: hand_row}, {1: "boom"})
        assert out[0]["source"] == "skipped_hand_priced"
        assert out[0]["fmv"]["fmv_low"] == 250
        assert out[1]["source"] == "skipped_lookup_error"
        assert out[1]["fmv"] is None

    def test_lookup_error_defaults_to_empty_when_omitted(self):
        """Back-compat for the 4-arg callers that predate BUI-544."""
        books = [_make_book("a", "A", "1", 1990, 9.0)]
        out = fmv_runner._stitch(books, {}, {}, {})
        assert out[0]["source"] == "error"

    def test_rejected_skip_gets_its_own_source_and_no_price(self):
        """BUI-639: a permanent (422) write rejection has no persisted row to
        reuse, so — like skipped_lookup_error — it carries no price. It must
        NOT borrow either existing skip source, or a permanent per-book
        rejection would misread as an outage or as hand-priced protection."""
        book = _make_book("a", "A", "1", 1990, 9.0)
        out = fmv_runner._stitch([book], {}, {}, {}, {},
                                 {0: "multi-issue lot listing"})
        assert out[0]["source"] == "skipped_rejected"
        assert out[0]["fmv"] is None
        assert out[0]["db_row"] is None
        assert "BUI-639" in out[0]["error"]
        assert "multi-issue lot listing" in out[0]["error"]

    def test_all_three_skip_kinds_stay_distinct_in_one_batch(self):
        """All three skip classes must remain separable per-row, not just in
        aggregate — a batch can plausibly hit all three in one run."""
        books = [_make_book("a", "A", "1", 1990, 9.0),
                 _make_book("b", "B", "2", 1990, 9.0),
                 _make_book("c", "C", "3", 1990, 9.0)]
        hand_row = {"fmv_low": 250, "fmv_high": 300, "fmv_comps": 1,
                    "fmv_confidence": "low",
                    "fmv_notes": "hand § anchored on the lone 4.0 sale"}
        out = fmv_runner._stitch(books, {}, {}, {0: hand_row}, {1: "boom"},
                                 {2: "lot listing"})
        assert out[0]["source"] == "skipped_hand_priced"
        assert out[1]["source"] == "skipped_lookup_error"
        assert out[2]["source"] == "skipped_rejected"
        assert out[2]["fmv"] is None

    def test_schema_mismatch_gets_its_own_source_and_no_fmv(self):
        """BUI-930: the fourth skip carries `fmv: None`, like the two skips
        above it and unlike BUI-928's punt, which it replaces. Nothing is
        known about this book's price — the server could not even describe
        what market a stored price belongs to — so there is no flag_reason to
        report either: a flag_reason is a PRICING verdict, and none was
        reached."""
        book = _make_book("a", "Slab", "1", 1990, 9.0)
        book["certifier"] = "cgc"
        out = fmv_runner._stitch([book], {}, {}, {}, {}, {}, {0: book})
        assert out[0]["source"] == "skipped_schema_mismatch"
        assert out[0]["fmv"] is None
        assert out[0]["db_row"] is None
        assert "certifier" in out[0]["error"]
        brief = fmv_runner._brief_row(out[0])
        assert brief["source"] == "skipped_schema_mismatch"
        assert brief["max_bid"] is None
        assert brief["flag_reason"] is None
        assert brief["comic_id"] is None
        assert brief["fmv_id"] is None

    def test_schema_mismatch_defaults_to_empty_when_omitted(self):
        """Back-compat: existing callers that don't pass schema_mismatch
        still work."""
        books = [_make_book("a", "A", "1", 1990, 9.0)]
        out = fmv_runner._stitch(books, {}, {}, {}, {}, {})
        assert out[0]["source"] == "error"

    def test_schema_mismatch_takes_precedence_when_index_collides(self):
        """A book's original index can only land in one bucket by construction
        (run() filters schema-mismatched rows out before any other bucket can
        claim that index) — this proves _stitch's own ordering doesn't
        silently prefer a different bucket if that invariant were ever
        violated. It matters in exactly the dangerous direction: the colliding
        bucket here is `cached`, i.e. a stored band that would be served to a
        slab target off a server that cannot say which market it describes."""
        book = _make_book("a", "Slab", "1", 1990, 9.0)
        cached_row = {"fmv_low": 5, "fmv_high": 10, "fmv_comps": 5,
                      "fmv_confidence": "low",
                      "title": "Slab", "issue": "1", "year": 1990, "grade": 9.0}
        out = fmv_runner._stitch([book], {0: cached_row}, {}, {}, {}, {},
                                 {0: book})
        assert out[0]["source"] == "skipped_schema_mismatch"
        assert out[0]["fmv"] is None


# ─── Flagged-state presentation (BUI-86) ─────────────────────────────────────

class TestFlaggedPresentation:
    def test_build_notes_carries_manual_token_and_span(self):
        fmv = {"window": 1.0, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": "one_sided", "grade_span": 1.5, "bid_factor": 0.80}
        notes = fmv_runner._build_notes(fmv)
        assert "manual_review=one_sided" in notes
        assert "span=1.5" in notes

    def test_build_notes_omits_manual_token_when_priced(self):
        fmv = {"window": 0.5, "cv_pct": "20%", "confidence": "HIGH",
               "flag_reason": None, "grade_span": 0.0, "bid_factor": 0.80}
        notes = fmv_runner._build_notes(fmv)
        assert "manual_review" not in notes

    def test_build_notes_carries_ungraded_anchor(self):
        # BUI-522: the ungraded-market anchor (median + raw-copy count off the
        # dropped grade-less comps) is surfaced as a fmv_notes token.
        fmv = {"window": 0.5, "cv_pct": "20%", "confidence": "HIGH",
               "flag_reason": None, "bid_factor": 0.80,
               "ungraded_anchor": {"median": 50.0, "n": 3}}
        notes = fmv_runner._build_notes(fmv)
        assert "ungraded_anchor=$50 (n=3 raw)" in notes

    def test_build_notes_omits_ungraded_anchor_when_absent(self):
        # A fetch with no grade-less comp (or a cached row that can't
        # reconstruct it) carries no anchor → no token, no crash.
        fmv = {"window": 0.5, "cv_pct": "20%", "confidence": "HIGH",
               "flag_reason": None, "bid_factor": 0.80, "ungraded_anchor": None}
        assert "ungraded_anchor" not in fmv_runner._build_notes(fmv)

    def test_build_notes_no_bid_haircut_on_flagged_book(self):
        # A flagged book's forced-LOW label yields factor 0.60, but it has no
        # max bid — the bid_haircut token would be misleading, so it's suppressed.
        fmv = {"window": 2.0, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": "too_wide", "grade_span": 4.0, "bid_factor": 0.60,
               "grade_confidence": None}
        notes = fmv_runner._build_notes(fmv)
        assert "manual_review=too_wide" in notes
        assert "bid_haircut" not in notes

    # ─── BUI-940: graded punt evidence in notes + table ───────────────────────

    def test_build_notes_carries_exact_sale_and_both_rungs_on_a_punt(self):
        fmv = {"window": None, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": "ladder_non_monotone", "grade_span": None,
               "bid_factor": 0.60, "grade_confidence": None,
               "graded": True, "certifier": "cgc", "label": "universal",
               "pricing_basis": None, "graded_ladder": None,
               "exact_sales_detail": [{"price": 700.0, "sold_date": "2026-09-17"}],
               "nearest_rungs": {
                   "below": {"grade": 4.0, "median": 1400.0, "n": 1.0},
                   "above": {"grade": 5.5, "median": 899.0, "n": 1.0}}}
        notes = fmv_runner._build_notes(fmv)
        assert "exact=$700@2026-09-17" in notes
        assert "below=4:$1400 n1" in notes
        assert "above=5.5:$899 n1" in notes
        assert "manual_review=ladder_non_monotone" in notes
        # Every token is a `|`-separated `key=value` pair, same shape the
        # rest of `fmv_notes` already uses — grep-on-`=` consumers survive.
        assert all("=" in tok for tok in notes.split(" | ")
                   if tok.startswith(("exact", "below", "above")))

    def test_build_notes_omits_evidence_tokens_on_a_pre_fetch_punt(self):
        """A `graded_punt` refusal never fetched comps, so there is no exact
        sale and no rung — the notes must not fabricate either."""
        fmv = {"window": None, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": "label_signature_series", "grade_span": None,
               "bid_factor": 0.60, "grade_confidence": None,
               "graded": True, "certifier": "cgc", "label": "signature_series",
               "pricing_basis": None, "graded_ladder": None,
               "exact_sales_detail": [], "nearest_rungs": None}
        notes = fmv_runner._build_notes(fmv)
        assert "manual_review=label_signature_series" in notes
        assert "exact=" not in notes
        assert "below=" not in notes
        assert "above=" not in notes

    def test_build_notes_evidence_never_appears_on_a_priced_row(self):
        """`flag_reason` is only ever set on a refusal, so a priced ladder
        row's own `exact_grade_sales=`/`slab_ladder=` tokens (already
        covered elsewhere) must never be duplicated by the punt-evidence
        block."""
        fmv = {"window": None, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": None, "grade_span": None, "bid_factor": 0.60,
               "grade_confidence": None, "graded": True, "certifier": "cgc",
               "label": "universal", "pricing_basis": "ladder",
               "n": 4, "exact_sales": [700.0], "exact_effective_n": 1.0,
               "exact_sales_detail": [{"price": 700.0, "sold_date": "2026-09-17"}],
               "nearest_rungs": {
                   "below": {"grade": 4.0, "median": 1400.0, "n": 1.0},
                   "above": {"grade": 5.5, "median": 899.0, "n": 1.0}},
               "graded_ladder": {"grade_below": 4.0, "grade_above": 5.5,
                                 "median_below": 1400.0, "median_above": 899.0,
                                 "target_grade": 4.5}}
        notes = fmv_runner._build_notes(fmv)
        assert notes.count("exact_grade_sales=") == 1
        assert "below=" not in notes
        assert "above=" not in notes

    def test_print_table_shows_evidence_in_the_fmv_cell_for_a_graded_punt(self, capsys):
        row = {
            "input": {"title": "Batman", "issue": "227", "grade": 4.5},
            "fmv": {"flag_reason": "ladder_non_monotone", "max_bid": None,
                    "n": 0, "confidence": None, "graded": True,
                    "exact_sales_detail": [
                        {"price": 700.0, "sold_date": "2026-09-17"}],
                    "nearest_rungs": {
                        "below": {"grade": 4.0, "median": 1400.0, "n": 1.0},
                        "above": {"grade": 5.5, "median": 899.0, "n": 1.0}}},
            "comp_count_total": 14, "queries_used": [], "db_row": None,
            "source": "fresh", "breaker_tripped": False,
        }
        fmv_runner._print_table([row])
        out = capsys.readouterr().out
        assert "manual:ladder_non_monotone" in out
        assert "exact=$700@2026-09-17" in out
        assert "below=4:$1400 n1" in out
        assert "above=5.5:$899 n1" in out

    def test_print_table_graded_punt_with_no_evidence_stays_blank(self, capsys):
        """The pre-fetch punt (`label_signature_series`, from
        `test_print_table_renders_a_graded_punt_row` above) has neither an
        exact sale nor a rung — the cell must render exactly as before,
        with no trailing evidence tokens and no crash."""
        row = {
            "input": {"title": "Batman", "issue": "227", "grade": 4.5},
            "fmv": {"flag_reason": "label_signature_series", "max_bid": None,
                    "n": 0, "confidence": None, "graded": True},
            "comp_count_total": 0, "queries_used": [], "db_row": None,
            "source": "fresh", "breaker_tripped": False,
        }
        fmv_runner._print_table([row])
        out = capsys.readouterr().out
        assert "manual:label_signature_series" in out
        assert "exact=" not in out
        assert "below=" not in out
        assert "above=" not in out

    def test_print_table_distinguishes_three_states(self, capsys):
        rows = [
            {"input": {"title": "Priced", "issue": "1", "grade": 8.0},
             "fmv": {"flag_reason": None, "fmv_low": 100, "fmv_high": 150,
                     "median": 125, "max_bid": 120, "n": 8, "cv_pct": "20%",
                     "confidence": "HIGH"}, "source": "fresh"},
            {"input": {"title": "Flagged", "issue": "2", "grade": 9.6},
             "fmv": {"flag_reason": "one_sided", "fmv_low": None, "fmv_high": None,
                     "median": None, "max_bid": None, "n": 5, "cv_pct": "n/a",
                     "confidence": "LOW"}, "source": "fresh"},
            {"input": {"title": "NoComps", "issue": "3", "grade": 7.0},
             "fmv": {"flag_reason": None, "fmv_low": None, "fmv_high": None,
                     "median": None, "max_bid": None, "n": 0, "cv_pct": "n/a",
                     "confidence": "LOW"}, "source": "fresh"},
        ]
        fmv_runner._print_table(rows)
        out = capsys.readouterr().out
        assert "manual:one_sided" in out   # flagged row
        assert "$100–$150" in out          # priced row
        assert "n/a" in out                # no-comps row
        # The flagged and no-comps rows must NOT render identically
        assert out.count("manual:one_sided") == 1

    # ─── BUI-306: interpolation + monotonicity presentation ──────────────────

    def test_build_notes_states_interpolation_explicitly(self):
        # §7: notes must state the price was interpolated (naming the buckets)
        # and that confidence is reduced — so an interpolated value is never
        # read as a direct comp.
        fmv = {"window": 2.0, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": None, "grade_span": 4.0, "bid_factor": 0.80,
               "grade_confidence": None, "interpolated": True,
               "interpolation": {"grade_below": 5.0, "grade_above": 9.0,
                                 "median_below": 50.0, "median_above": 310.0,
                                 "target_price": 180.0},
               "suspect_buckets": []}
        notes = fmv_runner._build_notes(fmv)
        assert "interpolated=grade 5→9" in notes
        assert "confidence reduced" in notes
        assert "manual_review" not in notes  # cleared once priced

    def test_build_notes_flags_suspect_grade_curve(self):
        # §5: a monotonicity violation is surfaced, not silently blended.
        fmv = {"window": 1.0, "cv_pct": "20%", "confidence": "MEDIUM",
               "flag_reason": None, "grade_span": 1.5, "bid_factor": 0.80,
               "interpolated": False, "interpolation": None,
               "suspect_buckets": [(7.0, 8.5)]}
        notes = fmv_runner._build_notes(fmv)
        assert "suspect_grade_curve=7>8.5" in notes

    def test_print_table_marks_interpolated_value(self, capsys):
        rows = [
            {"input": {"title": "Interp", "issue": "1", "grade": 7.0},
             "fmv": {"flag_reason": None, "interpolated": True,
                     "fmv_low": 180, "fmv_high": 180, "median": 180,
                     "max_bid": 140, "n": 3, "cv_pct": "n/a",
                     "confidence": "LOW"}, "source": "fresh"},
        ]
        fmv_runner._print_table(rows)
        out = capsys.readouterr().out
        assert "interp" in out           # marked, not a bare range
        assert "$180–$180" not in out    # never rendered as a real comp range

    def test_cached_interpolated_row_keeps_interp_marker(self):
        # BUI-306: an interpolated book persists a real number (flag cleared) and
        # is cache-reusable. On reuse it must still report interpolated=True from
        # the persisted notes, so it renders "$X interp" not "$X–$X".
        row = {"fmv_low": 180, "fmv_high": 180, "fmv_comps": 3,
               "fmv_confidence": "low",
               "fmv_notes": "window=±2.0 | interpolated=grade 5→9 "
                            "(median $50→$310); confidence reduced"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["interpolated"] is True

    def test_cached_priced_row_not_marked_interpolated(self):
        row = {"fmv_low": 100, "fmv_high": 150, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5 | cv=20%"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["interpolated"] is False

    def test_cached_interpolated_row_applies_haircut(self):
        # BUI-318: a cached interpolated row persists a plain "low" confidence, so
        # bid_factor("LOW", None) would return the full 0.80× and silently undo
        # the interpolated-LOW haircut on reuse. The reuse path must re-apply the
        # cap so a cached interpolated book bids at 0.60×, matching a fresh
        # recompute (no photo grade_confidence supplied).
        row = {"fmv_low": 180, "fmv_high": 180, "fmv_comps": 4,
               "fmv_confidence": "low",
               "fmv_notes": "window=±2.0 | interpolated=grade 5→9 "
                            "(median $50→$310); confidence reduced"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["interpolated"] is True
        assert out["bid_factor"] == fmv_math.INTERPOLATED_BID_FACTOR
        assert out["max_bid"] == fmv_math.clean_round(
            180 * fmv_math.INTERPOLATED_BID_FACTOR)

    def test_fmv_from_db_row_has_new_keys(self):
        row = {"fmv_low": 50, "fmv_high": 100, "fmv_comps": 8,
               "fmv_confidence": "high"}
        out = fmv_runner._fmv_from_db_row(row)
        assert "flag_reason" in out and out["flag_reason"] is None
        assert "grade_span" in out and out["grade_span"] is None

    def test_falsy_zero_fmv_high_yields_zero_max_bid_not_none(self):
        """BUI-182: a legitimate fmv_high of 0 must round to a 0 max_bid, not be
        nulled by a falsy check."""
        row = {"fmv_low": 0, "fmv_high": 0, "fmv_comps": 5,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["max_bid"] == 0

    def test_wide_window_caps_confidence_on_cached_reuse(self):
        """BUI-182: a stored row built past the wide-window boundary must reuse at
        MEDIUM even if its persisted confidence label is HIGH."""
        row = {"fmv_low": 60, "fmv_high": 100, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±1.5 | cv=20%"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["window"] == 1.5
        assert out["confidence"] == "MEDIUM"

    def test_narrow_window_keeps_stored_confidence(self):
        row = {"fmv_low": 60, "fmv_high": 100, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±1.0 | cv=20%"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["window"] == 1.0
        assert out["confidence"] == "HIGH"

    def test_unparseable_notes_window_is_none_and_no_cap(self):
        row = {"fmv_low": 60, "fmv_high": 100, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": ""}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["window"] is None
        assert out["confidence"] == "HIGH"


# ─── End-to-end (with mocks) ──────────────────────────────────────────────────

class TestRunEndToEnd:
    def test_cached_path_skips_subprocess(self, tmp_path, server_url, capsys):
        batch = [
            {"item_id": "1", "title": "X", "issue": "1", "year": 1990,
             "grade": 9.0, "locg_id": 100},
        ]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        cached_row = {
            "id": 1, "title": "X", "issue": "1", "year": 1990, "grade": 9.0,
            "fmv_low": 50, "fmv_high": 75, "fmv_comps": 8,
            "fmv_confidence": "high", "fmv_notes": "",
            "fmv_updated_at": "2026-05-09T00:00:00",
            "locg_id": 100, "locg_variant_id": None,
        }

        with patch("fmv_runner._db_lookup", return_value=cached_row), \
             patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
            fetch_mock.assert_not_called()  # cache hit → no subprocess

        out = json.loads(out_path.read_text())
        assert len(out) == 1
        assert out[0]["source"] == "cached"

    def test_fresh_path_runs_subprocess(self, tmp_path, server_url, capsys):
        batch = [
            {"item_id": "1", "title": "X", "issue": "1", "year": 1990,
             "grade": 9.0},  # no locg_id → must compute fresh
        ]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        fake_comps = [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]]
        fake_result = [{
            # _req_id echoes the original input index (BUI-174/187); the real
            # _fetch_comps + ebay-sold-comps carry it, so the mock must too.
            "input": {"_req_id": 0, "title": "X", "issue": "1", "year": 1990,
                      "grade": 9.0, "item_id": "1"},
            "comps": fake_comps,
            "queries_used": [{"tier": "base", "cached": False}],
        }]

        upserted = {"id": 99}
        with patch("fmv_runner._fetch_comps", return_value=fake_result), \
             patch("fmv_runner._upsert_fmv", return_value=upserted) as upsert:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
            upsert.assert_called_once()

        out = json.loads(out_path.read_text())
        assert out[0]["source"] == "fresh"
        assert out[0]["fmv"]["n"] == 5

    def test_interpolated_book_marked_in_json_output(self, tmp_path, server_url):
        # BUI-306 acceptance: end-to-end, an interpolated book's JSON output must
        # let a downstream consumer tell it from a real direct comp.
        batch = [{"item_id": "1", "title": "X-Men", "issue": "96", "year": 1975,
                  "grade": 7.0}]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        fake_result = [{
            "input": {"_req_id": 0, "title": "X-Men", "issue": "96",
                      "year": 1975, "grade": 7.0, "item_id": "1"},
            "comps": [_make_comp(40, 5.0), _make_comp(60, 5.0),
                      _make_comp(300, 9.0), _make_comp(320, 9.0)],
            "queries_used": [{"tier": "base", "cached": False}],
        }]
        with patch("fmv_runner._fetch_comps", return_value=fake_result), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 9}):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        fmv = json.loads(out_path.read_text())[0]["fmv"]
        assert fmv["interpolated"] is True
        assert fmv["interpolation"]["target_price"] == 180.0
        # BUI-990: the $180 point is floored to $140-$225 around it.
        assert fmv["fmv_high"] == 225 and fmv["flag_reason"] is None

    def test_no_server_url_fails(self, tmp_path):
        batch_path = tmp_path / "b.json"
        batch_path.write_text("[]")
        with pytest.raises(SystemExit):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False,
                           quiet=True, server_url=None)

    def test_fresh_results_mapped_by_id_not_position(self, tmp_path, server_url):
        """BUI-174/187: if the subprocess returns results in a different order,
        each book must still get ITS OWN comps — not its neighbour's."""
        batch = [
            {"item_id": "A", "title": "Aaa", "issue": "1", "year": 1990, "grade": 9.0},
            {"item_id": "B", "title": "Bbb", "issue": "2", "year": 1991, "grade": 9.0},
        ]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        low = [_make_comp(p, 9.0, product_id=f"l{p}") for p in [10, 11, 12, 13, 14]]
        high = [_make_comp(p, 9.0, product_id=f"h{p}") for p in
                [1000, 1100, 1200, 1300, 1400]]
        # Returned REVERSED relative to the input order; each carries its _req_id
        # (book A == idx 0 == low pool; book B == idx 1 == high pool).
        reordered = [
            {"input": {"_req_id": 1, "title": "Bbb", "issue": "2", "year": 1991,
                       "grade": 9.0, "item_id": "B"}, "comps": high, "queries_used": []},
            {"input": {"_req_id": 0, "title": "Aaa", "issue": "1", "year": 1990,
                       "grade": 9.0, "item_id": "A"}, "comps": low, "queries_used": []},
        ]
        with patch("fmv_runner._fetch_comps", return_value=reordered), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        out = json.loads(out_path.read_text())
        # Output stays in input order; book A keeps the LOW pool, book B the HIGH.
        assert out[0]["input"]["title"] == "Aaa"
        assert out[1]["input"]["title"] == "Bbb"
        assert out[0]["fmv"]["fmv_high"] < 100      # would be ~1300 if mapped by position
        assert out[1]["fmv"]["fmv_high"] > 500

    def test_result_count_mismatch_fails_loud(self, tmp_path, server_url):
        """A dropped result (count mismatch) must abort, never map positionally."""
        batch = [
            {"item_id": "A", "title": "Aaa", "issue": "1", "year": 1990, "grade": 9.0},
            {"item_id": "B", "title": "Bbb", "issue": "2", "year": 1991, "grade": 9.0},
        ]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))

        only_one = [{"input": {"_req_id": 0, "title": "Aaa", "issue": "1",
                               "year": 1990, "grade": 9.0, "item_id": "A"},
                     "comps": [], "queries_used": []}]
        with patch("fmv_runner._fetch_comps", return_value=only_one), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            with pytest.raises(SystemExit):
                fmv_runner.run(batch_path=str(batch_path), out_path=None,
                               max_age_days=7, force=False, quiet=True,
                               server_url=server_url)

    def test_missing_req_id_fails_loud(self, tmp_path, server_url):
        """A result without a _req_id (e.g. a stale ebay-sold-comps that doesn't
        echo it) must fail loud, not silently mis-map (version-skew guard)."""
        batch = [{"item_id": "A", "title": "Aaa", "issue": "1", "year": 1990,
                  "grade": 9.0}]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))

        no_id = [{"input": {"title": "Aaa", "issue": "1", "year": 1990,
                            "grade": 9.0, "item_id": "A"},
                  "comps": [], "queries_used": []}]
        with patch("fmv_runner._fetch_comps", return_value=no_id), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            with pytest.raises(SystemExit):
                fmv_runner.run(batch_path=str(batch_path), out_path=None,
                               max_age_days=7, force=False, quiet=True,
                               server_url=server_url)

    def test_fetch_comps_threads_req_id_into_subprocess_payload(self, tmp_path,
                                                                monkeypatch):
        """BUI-174/187 (fmv→ebay direction): _fetch_comps must send a _req_id with
        each book so the subprocess can echo it back."""
        captured = {}

        def fake_run(cmd, capture_output, text, timeout=None):
            # cmd = [bin, --batch, in_path, --out, out_path, --quiet, ...]
            in_path = cmd[cmd.index("--batch") + 1]
            out_path = cmd[cmd.index("--out") + 1]
            with open(in_path) as fh:
                captured["payload"] = json.load(fh)
            with open(out_path, "w") as fh:
                fh.write("[]")
            return type("R", (), {"returncode": 0, "stderr": ""})()

        monkeypatch.setattr(fmv_runner.shutil, "which", lambda _b: "/usr/bin/ebay")
        monkeypatch.setattr(fmv_runner.subprocess, "run", fake_run)

        books = [{"_idx": 3, "title": "X", "issue": "1"},
                 {"_idx": 7, "title": "Y", "issue": "2"}]
        fmv_runner._fetch_comps(books, force=False)

        sent_ids = [b["_req_id"] for b in captured["payload"]]
        assert sent_ids == [3, 7]
        assert all("_idx" not in b for b in captured["payload"])

    def test_fetch_comps_forwards_publisher_to_subprocess(self, tmp_path,
                                                          monkeypatch):
        """BUI-315: the book's publisher must reach ebay-sold-comps in the batch
        payload — that's what lets build_query activate the Marvel qualifier.
        Dropping it here silently disables the whole feature."""
        captured = {}

        def fake_run(cmd, capture_output, text, timeout=None):
            in_path = cmd[cmd.index("--batch") + 1]
            out_path = cmd[cmd.index("--out") + 1]
            with open(in_path) as fh:
                captured["payload"] = json.load(fh)
            with open(out_path, "w") as fh:
                fh.write("[]")
            return type("R", (), {"returncode": 0, "stderr": ""})()

        monkeypatch.setattr(fmv_runner.shutil, "which", lambda _b: "/usr/bin/ebay")
        monkeypatch.setattr(fmv_runner.subprocess, "run", fake_run)

        books = [{"_idx": 0, "title": "Amazing Spider-Man", "issue": "300",
                  "publisher": "Marvel"}]
        fmv_runner._fetch_comps(books, force=False)

        assert captured["payload"][0]["publisher"] == "Marvel"


# ─── _fetch_comps robustness (BUI-184) ────────────────────────────────────────

class TestFetchCompsRobustness:
    def _wire(self, monkeypatch):
        monkeypatch.setattr(fmv_runner.shutil, "which", lambda _b: "/usr/bin/ebay")

    def _book(self, idx=0):
        return {"_idx": idx, "title": "X", "issue": "1"}

    def test_timeout_fails_loud(self, monkeypatch):
        """A hung child must abort comic-fmv, not hang forever (BUI-184)."""
        self._wire(monkeypatch)

        def fake_run(cmd, capture_output, text, timeout=None):
            raise fmv_runner.subprocess.TimeoutExpired(cmd, timeout)

        monkeypatch.setattr(fmv_runner.subprocess, "run", fake_run)
        with pytest.raises(SystemExit):
            fmv_runner._fetch_comps([self._book()], force=False)

    def test_empty_output_fails_loud(self, monkeypatch):
        """returncode 0 but an empty out file must fail loud, not crash (BUI-184)."""
        self._wire(monkeypatch)

        def fake_run(cmd, capture_output, text, timeout=None):
            out_path = cmd[cmd.index("--out") + 1]
            with open(out_path, "w") as fh:
                fh.write("   ")
            return type("R", (), {"returncode": 0, "stderr": ""})()

        monkeypatch.setattr(fmv_runner.subprocess, "run", fake_run)
        with pytest.raises(SystemExit):
            fmv_runner._fetch_comps([self._book()], force=False)

    def test_unparseable_output_fails_loud(self, monkeypatch):
        """A partial/garbage out file fails loud with a clear error (BUI-184)."""
        self._wire(monkeypatch)

        def fake_run(cmd, capture_output, text, timeout=None):
            out_path = cmd[cmd.index("--out") + 1]
            with open(out_path, "w") as fh:
                fh.write("{not json")
            return type("R", (), {"returncode": 0, "stderr": ""})()

        monkeypatch.setattr(fmv_runner.subprocess, "run", fake_run)
        with pytest.raises(SystemExit):
            fmv_runner._fetch_comps([self._book()], force=False)

    def test_timeout_scales_with_batch_size(self, monkeypatch):
        self._wire(monkeypatch)
        seen = {}

        def fake_run(cmd, capture_output, text, timeout=None):
            seen["timeout"] = timeout
            out_path = cmd[cmd.index("--out") + 1]
            with open(out_path, "w") as fh:
                fh.write("[]")
            return type("R", (), {"returncode": 0, "stderr": ""})()

        monkeypatch.setattr(fmv_runner.subprocess, "run", fake_run)
        fmv_runner._fetch_comps([self._book(0), self._book(1), self._book(2)],
                                force=False)
        assert seen["timeout"] == (fmv_runner._SUBPROCESS_TIMEOUT_BASE
                                   + 3 * fmv_runner._SUBPROCESS_TIMEOUT_PER_BOOK)


# ─── BUI-346: title normalization at the buy→FMV handoff ─────────────────────

class TestTitleNormalizationHelpers:
    def test_strip_leading_article(self):
        assert fmv_runner._strip_leading_article("The Amazing Spider-Man") == "Amazing Spider-Man"
        assert fmv_runner._strip_leading_article("A Man Called X") == "Man Called X"
        assert fmv_runner._strip_leading_article("An X-Men Story") == "X-Men Story"
        assert fmv_runner._strip_leading_article("Amazing Spider-Man") == "Amazing Spider-Man"

    def test_strip_embedded_issue(self):
        assert fmv_runner._strip_embedded_issue("Amazing Spider-Man #50", "50") == "Amazing Spider-Man"
        assert fmv_runner._strip_embedded_issue("Amazing Spider-Man 50", "50") == "Amazing Spider-Man"
        # A different number (not the separate issue field) survives.
        assert fmv_runner._strip_embedded_issue("Spider-Man 2099", "50") == "Spider-Man 2099"
        # (?<!\d) guard: issue="99" must not chew into "2099".
        assert fmv_runner._strip_embedded_issue("X-Men 2099", "99") == "X-Men 2099"

    def test_normalize_book_title_acceptance(self):
        """BUI-346 acceptance criterion: a working-list row with
        title="The Amazing Spider-Man #50", issue="50" must normalize to the
        same title as a row already clean: title="Amazing Spider-Man",
        issue="50" — the real ASM #50 incident's doubled-phrase bug."""
        doubled = {"title": "The Amazing Spider-Man #50", "issue": "50"}
        clean = {"title": "Amazing Spider-Man", "issue": "50"}
        fmv_runner._normalize_book_title(doubled)
        fmv_runner._normalize_book_title(clean)
        assert doubled["title"] == clean["title"] == "Amazing Spider-Man"

    def test_normalize_book_title_noop_without_title_or_issue(self):
        no_title = {"issue": "50"}
        fmv_runner._normalize_book_title(no_title)
        assert no_title == {"issue": "50"}

        no_issue = {"title": "The Amazing Spider-Man #50"}
        fmv_runner._normalize_book_title(no_issue)
        assert no_issue["title"] == "The Amazing Spider-Man #50"  # untouched


class TestUsualRecord:
    """BUI-1687: a cover-name title is priced under the series' usual record."""

    @pytest.mark.parametrize("title,issue,year,usual", [
        ("INVINCIBLE IRON MAN", "55", 1973, "Iron Man"),
        ("Invincible Iron Man", "1", 1968, "Iron Man"),
        ("Invincible Iron Man", "332", 1996, "Iron Man"),
        ("Mighty Thor", "165", 1969, "Thor"),
        ("Hulk", "181", 1974, "Incredible Hulk"),
        ("Uncanny X-Men", "97", 1976, "X-Men"),
        ("Uncanny X-Men", "66", 1970, "X-Men"),
        ("X-Men", "201", 1986, "Uncanny X-Men"),
        # Another volume with the same name and issue number.
        ("Invincible Iron Man", "1", 2008, None),
        ("Invincible Iron Man", "7", 2015, None),
        ("Mighty Thor", "700", 2017, None),
        ("Mighty Thor", "5", 2016, None),
        ("Hulk", "10", 1978, None),
        ("Hulk", "1", 2008, None),
        ("X-Men", "142", 2003, None),
        ("X-Men", "5", 1992, None),
        ("Uncanny X-Men", "201", 1986, None),
        ("Uncanny X-Men", "1", 2013, None),
        # A year that does not fit the issue: the series start, or a reprint's.
        ("Invincible Iron Man", "55", 1968, None),
        ("Invincible Iron Man", "55", 1992, None),
        ("Invincible Iron Man", "55", None, None),
        ("Invincible Iron Man", "55A", 1973, None),
        ("Invincible Iron Man Epic", "55", 1973, None),
    ])
    def test_only_the_same_run_is_renamed(self, title, issue, year, usual):
        assert fmv_runner._usual_series_name(title, issue, year) == usual

    def use(self, book, stored=(), cover=()):
        """`stored` and `cover` are the years on file under each name."""
        def get(url, params, **kw):
            rows = stored if params["title"] == "Iron Man" else cover
            return None if rows is None else [
                {"title": params["title"], "issue": "55",
                 **(r if isinstance(r, dict) else {"year": r})} for r in rows]
        with patch("fmv_runner._get_json_or_warn", side_effect=get) as mock:
            fmv_runner._use_usual_record(book, "http://x")
        return book, mock

    @pytest.mark.parametrize("title,issue,year,usual", [
        ("Marvel The Invincible Iron Man", "63", 1973, "Iron Man"),
        ("Marvel Comics: The Invincible Iron Man", "63", 1973, "Iron Man"),
        ("MARVEL COMICS The Mighty Thor", "165", 1969, "Thor"),
        ("Marvel The Invincible Iron Man #63", "63", 1973, "Iron Man"),
    ])
    def test_a_publisher_prefix_still_reaches_the_usual_record(self, title, issue, year, usual):
        """BUI-1691."""
        book = {"title": title, "issue": issue, "year": year}
        fmv_runner._normalize_book_title(book)
        assert self.use(book)[0]["title"] == usual

    @pytest.mark.parametrize("title,issue,year,usual", [
        ("Marvel Comics Iron Man #63", "63", 1973, "Iron Man"),
        ("Marvel Comics Iron Man", "63", 1973, "Iron Man"),
        ("Marvel Comics Thor #165", "165", 1969, "Thor"),
        ("Marvel Comics Thor", "165", 1969, "Thor"),
        ("Marvel - The Mighty Thor", "165", 1969, "Thor"),
        ("Marvel - The Mighty Thor #165", "165", 1969, "Thor"),
        ("Marvel Comics, The Mighty Thor", "165", 1969, "Thor"),
        ("Marvel Comics, The Mighty Thor #165", "165", 1969, "Thor"),
        ("Marvel Comics Group The Invincible Iron Man", "63", 1973, "Iron Man"),
        ("Marvel Comics Group The Invincible Iron Man #63", "63", 1973, "Iron Man"),
        ("MARVEL COMICS GROUP - The Incredible Hulk", "181", 1974, "Incredible Hulk"),
        ("Marvel Comics \u2013 X-Men", "97", 1976, "X-Men"),
        ("Marvel, Uncanny X-Men", "201", 1986, "Uncanny X-Men"),
    ])
    def test_a_publisher_prefix_comes_off_a_usual_record_name(self, title, issue, year, usual):
        """BUI-1694."""
        book = {"title": title, "issue": issue, "year": year}
        fmv_runner._normalize_book_title(book)
        assert self.use(book)[0]["title"] == usual

    @pytest.mark.parametrize("title", [
        "Marvel Comics Group Iron Man Annual", "Marvel - Thor Corps",
        "Marvel Tales", "Marvel Team-Up", "Marvel Premiere", "DC Comics Presents",
        "Marvel Comics Presents", "Marvel Spotlight", "Marvel Two-in-One"])
    def test_a_series_named_for_its_publisher_keeps_its_name(self, title):
        book = {"title": title, "issue": "63", "year": 1973}
        fmv_runner._normalize_book_title(book)
        assert self.use(book)[0]["title"] == title

    def test_a_book_filed_only_under_the_cover_name_is_not_split(self):
        book, _ = self.use({"title": "Invincible Iron Man", "issue": "55",
                            "publication_year": 1972}, [2002], [1973])
        assert (book["title"], book["year"]) == ("Invincible Iron Man", 1973)

    @pytest.mark.parametrize("stored,cover", [
        ([1973], [{"year": None, "fmv_provenance": "hand"}]), (None, []), ([1973], None)])
    def test_a_hand_price_or_a_failed_lookup_leaves_the_book_alone(self, stored, cover):
        book, _ = self.use({"title": "Invincible Iron Man", "issue": "55",
                            "publication_year": 1973}, stored, cover)
        assert book == {"title": "Invincible Iron Man", "issue": "55"}

    def test_a_yearless_duplicate_does_not_hold_the_book(self):
        """The live case: comic 1277 (no year) beside comic 745 (1973)."""
        book, _ = self.use({"title": "INVINCIBLE IRON MAN", "issue": "55",
                            "publication_year": 1973}, [1973], [None])
        assert (book["title"], book["year"]) == ("Iron Man", 1973)

    def test_the_publication_year_fills_a_missing_year(self):
        book, _ = self.use({"title": "INVINCIBLE IRON MAN", "issue": "55",
                            "publication_year": 1973}, [1973, 2002])
        assert book == {"title": "Iron Man", "issue": "55", "year": 1973}

    @pytest.mark.parametrize("stored,year", [
        ([1973, 2002], 1973), ([1972, 1973], 1972), ([2002], 1972), ([None], 1972), ([], 1972),
        ([1971, 1973], 1972)])
    def test_a_stored_year_one_off_wins(self, stored, year):
        book, _ = self.use({"title": "Invincible Iron Man", "issue": "55", "year": 1972}, stored)
        assert book["year"] == year

    def test_any_other_book_is_untouched_and_costs_no_lookup(self):
        book, get = self.use({"title": "Iron Man", "issue": "55", "publication_year": 1973})
        assert book == {"title": "Iron Man", "issue": "55"}
        get.assert_not_called()

    def test_a_confirmed_year_outranks_the_publication_year(self):
        book, _ = self.use({"title": "Invincible Iron Man", "issue": "1", "year": 2008,
                            "publication_year": 1968})
        assert (book["title"], book["year"]) == ("Invincible Iron Man", 2008)

    def test_a_run_prices_the_listing_under_the_usual_record(self, tmp_path, server_url):
        batch = tmp_path / "batch.json"
        batch.write_text(json.dumps([{"item_id": "206781407407", "issue": "55", "grade": 4.0,
                                      "title": "THE INVINCIBLE IRON MAN", "publication_year": 1973}]))
        fetched = [{"input": {"_req_id": 0, "title": "Iron Man", "issue": "55", "year": 1973,
                              "grade": 4.0, "item_id": "206781407407"},
                    "comps": [], "queries_used": [{"tier": "base", "nkw": 0}]}]
        with patch("fmv_runner._get_json_or_warn", return_value=[]), \
             patch("fmv_runner._fetch_comps", return_value=fetched) as fetch, \
             patch("fmv_runner._upsert_fmv", return_value={"id": 745}) as upsert:
            fmv_runner.run(batch_path=str(batch), out_path=str(tmp_path / "out.json"),
                           max_age_days=7, force=False, quiet=True, server_url=server_url)
        sent = fetch.call_args_list[0].args[0][0]
        assert (sent["title"], sent["year"]) == ("Iron Man", 1973)
        saved = upsert.call_args_list[0].args[1]
        assert (saved["title"], saved["issue"], saved["year"]) == ("Iron Man", "55", 1973)


class TestRunNormalizesTitlesAtHandoff:
    def test_run_normalizes_titles_before_fetch_comps(self, tmp_path, server_url):
        """The batch read from disk (the buy→FMV handoff) must be normalized
        BEFORE it reaches _fetch_comps' subprocess call to ebay-sold-comps —
        not left for build_query's defense-in-depth alone to catch."""
        batch = [
            {"item_id": "1", "title": "The Amazing Spider-Man #50",
             "issue": "50", "year": 1967, "grade": 4.5},
        ]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        fake_result = [{
            "input": {"_req_id": 0, "title": "Amazing Spider-Man", "issue": "50",
                      "year": 1967, "grade": 4.5, "item_id": "1"},
            "comps": [], "queries_used": [{"tier": "base", "nkw": 0}],
        }]
        with patch("fmv_runner._fetch_comps", return_value=fake_result) as fetch_mock, \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        sent_books = fetch_mock.call_args[0][0]
        assert sent_books[0]["title"] == "Amazing Spider-Man"

    def test_run_normalized_title_reaches_db_upsert(self, tmp_path, server_url):
        # The DB `title` column is documented as "series name only, no issue
        # number" (fmv.md) — the normalized title must reach the upsert too,
        # not just the ebay-sold-comps subprocess call.
        batch = [
            {"item_id": "1", "title": "The Amazing Spider-Man #50",
             "issue": "50", "year": 1967, "grade": 4.5},
        ]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        fake_comps = [_make_comp(p, 4.5) for p in [400, 450, 500, 550, 600]]
        fake_result = [{
            "input": {"_req_id": 0, "title": "Amazing Spider-Man", "issue": "50",
                      "year": 1967, "grade": 4.5, "item_id": "1"},
            "comps": fake_comps,
            "queries_used": [{"tier": "base", "cached": False}],
        }]
        with patch("fmv_runner._fetch_comps", return_value=fake_result), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}) as upsert:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        upserted_input = upsert.call_args[0][1]
        assert upserted_input["title"] == "Amazing Spider-Man"


# ─── BUI-565: string `year` at the handoff + surfacing the per-book error ────

class TestYearCoercionHelpers:
    def test_coerce_year_accepts_the_shapes_identify_emits(self):
        assert fmv_runner._coerce_year("1976") == 1976
        assert fmv_runner._coerce_year("  1976 ") == 1976
        assert fmv_runner._coerce_year("1976.0") == 1976
        assert fmv_runner._coerce_year(1976) == 1976
        assert fmv_runner._coerce_year(1976.0) == 1976

    def test_coerce_year_returns_none_for_unusable_values(self):
        for bad in (None, "", "   ", "n/a", "c. 1976", [], {}, True, False):
            assert fmv_runner._coerce_year(bad) is None, bad

    def test_normalize_book_year_coerces_in_place(self):
        book = {"title": "X-Men", "issue": "101", "year": "1976"}
        fmv_runner._normalize_book_year(book)
        assert book["year"] == 1976

    def test_normalize_book_year_leaves_unparseable_values_alone(self):
        """Deliberate: a garbage year must reach ebay-sold-comps so it raises
        and becomes a VISIBLE per-book error. Silently dropping it would price
        the book off a different (year-less) search with no announcement."""
        book = {"title": "X-Men", "issue": "101", "year": "sometime in the 70s"}
        fmv_runner._normalize_book_year(book)
        assert book["year"] == "sometime in the 70s"

    def test_normalize_book_year_is_a_noop_without_a_year(self):
        book = {"title": "X-Men", "issue": "101"}
        fmv_runner._normalize_book_year(book)
        assert "year" not in book

    def test_string_year_reaches_is_vintage_gate(self):
        """`_is_vintage` tests `isinstance(year, (int, float))`, so a string
        year silently read as "not vintage" and skipped the CGC-proxy rescue.
        Normalizing at the handoff is what closes that."""
        book = {"title": "X-Men", "issue": "101", "year": "1976"}
        fmv_runner._normalize_book_year(book)
        assert fmv_runner._is_vintage({"input": book}) is True


class TestRunNormalizesYearAtHandoff:
    def test_run_sends_an_int_year_to_fetch_comps(self, tmp_path, server_url):
        """BUI-565 repro at the handoff: `/comic:identify` emits year as a
        string, and the string is what crashed ebay-sold-comps' first tier."""
        batch = [{"item_id": "800411934143", "title": "X-Men", "issue": "101",
                  "year": "1976", "grade": 7.5}]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        fake_comps = [_make_comp(p, 7.5) for p in [400, 450, 500, 550, 600]]
        fake_result = [{
            "input": {"_req_id": 0, "title": "X-Men", "issue": "101",
                      "year": 1976, "grade": 7.5, "item_id": "800411934143"},
            "comps": fake_comps,
            "queries_used": [{"tier": "base", "cached": False}],
        }]
        with patch("fmv_runner._fetch_comps", return_value=fake_result) as fetch_mock, \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}) as upsert:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        assert fetch_mock.call_args[0][0][0]["year"] == 1976
        # ...and the same int reaches the DB upsert body, so a re-run's
        # cache/identity lookup can't split on "1976" vs 1976.
        assert upsert.call_args[0][1]["year"] == 1976


class TestSoldCompsErrorIsSurfaced:
    """BUI-565's second half. `fetch_book_comps` already tags a per-book
    `error` when its fetch RAISED, but when the raise beat every tier the
    `queries_used` trail is EMPTY — and `_is_fetch_error`'s "no queries" guard
    reads empty as a genuine no-comps book. So the row fell through to BUI-44's
    unconditional upsert and came back as a clean n=0 with a real `comic_id`
    and a null `flag_reason`: invisible to BOTH of /comic:buy Step 3's guards.
    """

    def _errored_result(self, **over):
        result = {
            "input": {"title": "X-Men", "issue": "101", "year": "1976",
                      "grade": 7.5},
            "comps": [],
            "queries_used": [],
            "error": "'<' not supported between instances of 'str' and 'int'",
        }
        result.update(over)
        return result

    def test_errored_result_does_not_upsert(self, server_url):
        with patch("fmv_runner._upsert_fmv") as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                self._errored_result(),
                {"title": "X-Men", "issue": "101", "grade": 7.5},
                server_url=server_url)
        upsert_mock.assert_not_called()
        assert out["source"] == "error"
        assert out["fmv"] is None

    def test_errored_result_yields_a_null_comic_id(self, server_url):
        """The load-bearing assertion: /comic:buy Step 3's `comic_id: null`
        guard is what catches this book, so the row must NOT carry an id."""
        with patch("fmv_runner._upsert_fmv") as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                self._errored_result(),
                {"title": "X-Men", "issue": "101", "grade": 7.5},
                server_url=server_url)
        upsert_mock.assert_not_called()
        assert out["comic_id"] is None
        assert out["fmv_id"] is None

    def test_errored_result_propagates_the_upstream_message(self, server_url):
        with patch("fmv_runner._upsert_fmv"):
            out = fmv_runner._compute_and_upsert_one(
                self._errored_result(),
                {"title": "X-Men", "issue": "101", "grade": 7.5},
                server_url=server_url)
        assert out["error"].startswith("fetch-err")
        assert "'str' and 'int'" in out["error"]

    def test_errored_result_classifies_as_fetch_err(self, server_url):
        """It must RENDER as 'fetch-err' and join the run's fetch-err warning
        count — not as a bland 'n/a' that reads as an illiquid book."""
        with patch("fmv_runner._upsert_fmv"):
            out = fmv_runner._compute_and_upsert_one(
                self._errored_result(),
                {"title": "X-Men", "issue": "101", "grade": 7.5},
                server_url=server_url)
        assert fmv_runner._is_fetch_error(out) is True

    def test_partial_comps_alongside_an_error_still_bail(self, server_url):
        """Adversarial: a raise PART WAY through the tiers leaves a truncated
        pool of unknown size. Pricing off it is the same wrong answer, just
        quieter — and `_is_fetch_error`'s `comp_count_total` short-circuit
        would otherwise wave it straight through to the upsert."""
        comps = [_make_comp(p, 7.5) for p in [10, 11, 12, 13, 14]]
        with patch("fmv_runner._upsert_fmv") as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                self._errored_result(
                    comps=comps,
                    queries_used=[{"tier": "base", "nkw": 5}]),
                {"title": "X-Men", "issue": "101", "grade": 7.5},
                server_url=server_url)
        upsert_mock.assert_not_called()
        assert out["comic_id"] is None
        assert out["source"] == "error"
        assert fmv_runner._is_fetch_error(out) is True

    def test_clean_result_is_untouched(self, server_url):
        """Acceptance: a result WITHOUT an `error` key keeps the BUI-44
        unconditional-upsert behavior byte-for-byte, n=0 included."""
        with patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 3, "fmv_id": 4}) as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                {"input": {"title": "X-Men", "issue": "101", "year": 1976,
                           "grade": 7.5},
                 "comps": [], "queries_used": [{"tier": "base", "nkw": 0}]},
                {"title": "X-Men", "issue": "101", "grade": 7.5},
                server_url=server_url)
        upsert_mock.assert_called_once()
        assert out["source"] == "fresh"
        assert out["comic_id"] == 3

    def test_empty_error_message_still_bails(self, server_url):
        """Adversarial: sold_comps tags the key with `str(e)`, and an exception
        raised with no message stringifies to "". A truthiness test on that key
        would drop this book straight back into the upsert path the guard
        exists to prevent."""
        with patch("fmv_runner._upsert_fmv") as upsert_mock:
            out = fmv_runner._compute_and_upsert_one(
                self._errored_result(error=""),
                {"title": "X-Men", "issue": "101", "grade": 7.5},
                server_url=server_url)
        upsert_mock.assert_not_called()
        assert out["comic_id"] is None
        assert fmv_runner._is_fetch_error(out) is True

    def test_end_to_end_errored_book_never_gets_a_comic_id(
            self, tmp_path, server_url):
        """The whole chain, on the ticket's repro: `_fetch_comps` returns the
        subprocess JSON verbatim, so a per-book `error` reaches
        `_compute_and_upsert_one` — and must land in the written out.json as a
        row /comic:buy Step 3's `comic_id: null` guard will catch."""
        batch = [{"item_id": "800411934143", "title": "X-Men", "issue": "101",
                  "year": "1976", "grade": 7.5}]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"

        fake_result = [{
            "input": {"_req_id": 0, "title": "X-Men", "issue": "101",
                      "year": "1976", "grade": 7.5, "item_id": "800411934143"},
            "comps": [], "queries_used": [], "slab_comps": [],
            "breaker_tripped": False,
            "error": "'<' not supported between instances of 'str' and 'int'",
        }]
        with patch("fmv_runner._fetch_comps", return_value=fake_result), \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        upsert_mock.assert_not_called()
        rows = json.loads(out_path.read_text())
        assert len(rows) == 1
        assert rows[0]["comic_id"] is None
        assert rows[0]["source"] == "error"
        assert rows[0]["error"].startswith("fetch-err")
        # Not the pre-fix shape: a clean n=0 with a real comic_id.
        assert rows[0]["fmv"] is None

    def test_other_error_sources_are_not_mislabelled_fetch_err(self, server_url):
        """The `fetch_error` flag is deliberately narrower than
        `source == "error"`: a book with no usable grade never attempted a
        fetch, so labelling it 'fetch-err' would send an operator chasing an
        API outage that never happened."""
        out = fmv_runner._compute_and_upsert_one(
            {"input": {"title": "X-Men", "issue": "101"}, "comps": [],
             "queries_used": []},
            {"title": "X-Men", "issue": "101"}, server_url=server_url)
        assert out["source"] == "error"
        assert "no target grade" in out["error"]
        assert fmv_runner._is_fetch_error(out) is False


# ─── BUI-346: malformed/doubled query is 0-results, never fetch-err ──────────

class TestMalformedQueryIsNotFetchError:
    def test_doubled_title_zero_results_is_not_fetch_error(self):
        """The other half of BUI-346's acceptance criterion: a 0-results-on-
        all-tiers outcome caused by a malformed/empty query (e.g. the doubled
        "...#50 50" phrase before normalization) must NOT be reported as
        'fetch-err' — that implies a SerpApi quota/outage, sending an operator
        chasing the API key instead of noticing the query itself was bad. A
        malformed-but-syntactically-valid query still gets a clean 200 from
        SerpApi with zero organic_results — no 'error' key on any tier — so
        _is_fetch_error must read this as a genuine empty pool, not a fetch
        failure."""
        r = {
            "comp_count_total": 0,
            "queries_used": [
                {"tier": "base", "nkw": '"The Amazing Spider-Man #50 50" 1967',
                 "raw_results": 0, "new_comps": 0, "cached": False},
                {"tier": "broader", "nkw": '"The Amazing Spider-Man #50 50"',
                 "raw_results": 0, "new_comps": 0, "cached": False},
            ],
        }
        assert fmv_runner._is_fetch_error(r) is False


# ─── CGC-proxy rescue (BUI-348) ───────────────────────────────────────────────

def _graded_result(req_id, ladder_comps):
    """A graded ebay-sold-comps result echoing _req_id, carrying slab comps."""
    return {"input": {"_req_id": req_id}, "comps": ladder_comps, "queries_used": []}


def _slab(price, grade):
    """A slab comp as ebay-sold-comps returns it: grade + price + CGC in title."""
    return {"grade": grade, "price": price,
            "title": f"Amazing Spider-Man 50 CGC {grade}"}


_ASM50_SLABS = [
    _slab(636, 4.0), _slab(780, 5.0), _slab(880, 5.0),
    _slab(1200, 6.5), _slab(1800, 7.0), _slab(2143, 7.0),
]


def _certified(comps, certifier="cgc"):
    """The `certifier`-stamped shape `_slab_comps_only` returns (BUI-993) —
    build expectations against THIS, not the raw un-stamped fixture, for any
    assertion comparing to that function's output or to what `_post_comps`
    received from it. `comps` here simulate ebay-sold-comps' raw pool from
    an include_graded-only fetch, which never runs `parse_slab_fields` (see
    `_slab_comps_only`'s docstring) — so the fixtures themselves stay
    unstamped and this helper mirrors the stamp `_slab_comps_only` adds."""
    return [{**c, "certifier": certifier} for c in comps]


_ASM50_SLABS_CERTIFIED = _certified(_ASM50_SLABS)


class TestSlabCompsOnly:
    def test_keeps_cgc_and_cbcs_drops_raw(self):
        comps = [
            {"grade": 6.5, "price": 1200, "title": "ASM 50 CGC 6.5"},
            {"grade": 6.0, "price": 700, "title": "ASM 50 CBCS 6.0"},
            {"grade": 6.0, "price": 650, "title": "ASM 50 FN 6.0 raw"},  # raw → dropped
            {"grade": 5.5, "price": 600, "title": "ASM 50 ungraded VG/FN"},  # dropped
        ]
        out = fmv_runner._slab_comps_only(comps)
        prices = sorted(c["price"] for c in out)
        assert prices == [700, 1200]  # only the two certified slabs survive

    def test_drops_comps_missing_grade_or_price(self):
        comps = [
            {"grade": None, "price": 1200, "title": "ASM 50 CGC"},
            {"grade": 6.5, "price": None, "title": "ASM 50 CGC 6.5"},
        ]
        assert fmv_runner._slab_comps_only(comps) == []

    def test_stamps_certifier_from_the_matched_title(self):
        """BUI-993: comps reaching this function came off an include_graded
        -only fetch, which never routes through sold_comps.parse_slab_fields
        (that only fires for the BUI-524 inclusive tier / a graded_target
        base tier — see the docstring above). Before this fix the returned
        comp carried no `certifier` key at all, so `_comp_to_ledger_item`
        posted `certifier: null` and the comps ledger's CompItem model
        coerced that to `'none'` — a genuine CGC/CBCS slab comp silently
        landing on the raw-market sentinel (comp 16410)."""
        comps = [
            {"grade": 6.5, "price": 1200, "title": "ASM 50 CGC 6.5"},
            {"grade": 6.0, "price": 700, "title": "ASM 50 CBCS 6.0"},
        ]
        out = fmv_runner._slab_comps_only(comps)
        by_price = {c["price"]: c["certifier"] for c in out}
        assert by_price == {1200: "cgc", 700: "cbcs"}

    def test_double_space_between_certifier_and_grade_still_stamps_cgc(self):
        """BUI-993 regression: comp 16410's exact title (Batman #227, two
        spaces between "CGC" and the grade). The premise-check for this
        ticket found the double space was NOT what dropped the certifier —
        grade_tokens.resolve_certifier_token and sold_comps._SLAB_TITLE_RE
        already match "CGC" regardless of surrounding whitespace, since
        neither requires certifier/grade adjacency. The real defect was this
        function never stamping `certifier` on the comps it selects (see
        test_stamps_certifier_from_the_matched_title above); this case pins
        the exact reported title against that fix."""
        comps = [
            {"grade": 6.5, "price": 1275.0,
             "title": "Batman #227 CGC  6.5 - Fresh From CGC!"},
        ]
        out = fmv_runner._slab_comps_only(comps)
        assert out[0]["certifier"] == "cgc"

    def test_passes_through_label_and_page_quality_already_stamped(self):
        """BUI-998: sold_comps._run now stamps certifier/label/page_quality
        on every slab-titled comp at the source, including ones that land in
        the raw `comps` pool (an include_graded-only pass). This function
        must pass those through unchanged rather than dropping them the way
        it did when it only ever knew about `certifier`."""
        comps = [
            {"grade": 6.5, "price": 1200, "title": "ASM 50 CGC 6.5 White Pages",
             "certifier": "cgc", "label": "universal", "page_quality": "white"},
            {"grade": 9.8, "price": 3000,
             "title": "ASM 50 CGC 9.8 Signature Series Stan Lee",
             "certifier": "cgc", "label": "signature_series",
             "page_quality": "unknown"},
        ]
        out = fmv_runner._slab_comps_only(comps)
        by_price = {c["price"]: (c["certifier"], c["label"], c["page_quality"])
                    for c in out}
        assert by_price == {
            1200: ("cgc", "universal", "white"),
            3000: ("cgc", "signature_series", "unknown"),
        }

    def test_local_certifier_stamp_never_overrides_an_upstream_value(self):
        """The local regex fallback (`setdefault`) must defer to whatever
        sold_comps already stamped — it exists only for a stale
        ebay-sold-comps install that predates BUI-998, not to second-guess a
        fixed one."""
        comps = [
            {"grade": 6.5, "price": 1200, "title": "ASM 50 CGC 6.5",
             "certifier": "cgc"},
        ]
        out = fmv_runner._slab_comps_only(comps)
        assert out[0]["certifier"] == "cgc"


class TestIsUnpricedRaw:
    def test_n0_no_number_is_candidate(self):
        r = {"input": {"grade": 6.5}, "fmv": {"fmv_high": None, "interpolated": False}}
        assert fmv_runner._is_unpriced_raw(r) is True

    def test_priced_book_is_not_candidate(self):
        r = {"input": {"grade": 6.5}, "fmv": {"fmv_high": 200, "interpolated": False}}
        assert fmv_runner._is_unpriced_raw(r) is False

    def test_interpolated_book_is_not_candidate(self):
        r = {"input": {"grade": 6.5}, "fmv": {"fmv_high": 200, "interpolated": True}}
        assert fmv_runner._is_unpriced_raw(r) is False

    def test_no_numeric_grade_is_not_candidate(self):
        r = {"input": {"grade": None}, "fmv": {"fmv_high": None, "interpolated": False}}
        assert fmv_runner._is_unpriced_raw(r) is False


class TestIsThinOrLowConfidencePriced:
    """BUI-529: the ADDITIONAL cross-check candidate population — a book the
    raw math DID price, but thinly (n<5) or with LOW confidence. Disjoint from
    _is_unpriced_raw's population by construction (fmv_high is None there)."""

    def test_priced_thin_n_is_candidate(self):
        r = {"fmv": {"fmv_high": 200, "n": 3, "confidence": "MEDIUM",
                     "interpolated": False}}
        assert fmv_runner._is_thin_or_low_confidence_priced(r) is True

    def test_priced_low_confidence_is_candidate(self):
        r = {"fmv": {"fmv_high": 200, "n": 8, "confidence": "LOW",
                     "interpolated": False}}
        assert fmv_runner._is_thin_or_low_confidence_priced(r) is True

    def test_priced_healthy_is_not_candidate(self):
        r = {"fmv": {"fmv_high": 200, "n": 8, "confidence": "MEDIUM-HIGH",
                     "interpolated": False}}
        assert fmv_runner._is_thin_or_low_confidence_priced(r) is False

    def test_unpriced_is_not_candidate(self):
        # That population belongs to _is_unpriced_raw / the rescue, not here.
        r = {"fmv": {"fmv_high": None, "n": 0, "confidence": "LOW",
                     "interpolated": False}}
        assert fmv_runner._is_thin_or_low_confidence_priced(r) is False

    def test_interpolated_is_not_candidate(self):
        # BUI-306 §7 is its own already-reduced-confidence tier — out of scope.
        r = {"fmv": {"fmv_high": 200, "n": 1, "confidence": "LOW",
                     "interpolated": True}}
        assert fmv_runner._is_thin_or_low_confidence_priced(r) is False


class TestCgcProxyRescue:
    def test_sparse_high_value_book_is_rescued(self, server_url):
        books = [{"item_id": "1", "title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": None, "interpolated": False,
                             "flag_reason": None},
                     # The primary raw pass's unconditional upsert (BUI-44)
                     # already set this before the rescue ever runs.
                     "comic_id": 5,
                     "source": "fresh"}}
        upserts = []
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _ASM50_SLABS)]) as fetch_mock, \
             patch("fmv_runner._upsert_fmv",
                   side_effect=lambda *a, **k: upserts.append(a[2])
                   or {"comic_id": 7, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True) as post_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, books, server_url=server_url, force=False)
        # Graded pass ran with include_graded=True on the candidate book.
        graded_books = fetch_mock.call_args[0][0]
        assert graded_books[0]["include_graded"] is True
        assert graded_books[0]["_idx"] == 0
        # BUI-674: the slab-filtered subset of this second fetch is posted to
        # the ledger, using the comic_id ALREADY present from the primary
        # pass (5) — not the proxy re-upsert's comic_id (7), which hasn't
        # happened yet at post time. Never posts pool='raw'.
        post_mock.assert_called_once_with(server_url, 5, [], _ASM50_SLABS_CERTIFIED)
        # Result replaced with a proxy band, re-upserted, ids refreshed.
        assert fresh[0]["source"] == "cgc-proxy"
        assert fresh[0]["fmv"]["cgc_proxy"] is True
        assert 600 <= fresh[0]["fmv"]["fmv_low"] <= fresh[0]["fmv"]["fmv_high"] <= 680
        assert fresh[0]["fmv"]["confidence"] == "MEDIUM-LOW"
        assert fresh[0]["comic_id"] == 7 and fresh[0]["fmv_id"] == 9
        assert fresh[0]["db_row"] == {"comic_id": 7, "fmv_id": 9}
        assert len(upserts) == 1
        # The successful ledger post is reflected in comps_posted.
        assert fresh[0]["comps_posted"] is True

    def test_raw_anchor_is_passed_through_and_flag_fires(self, server_url):
        # BUI-980: the raw pass's own ungraded_anchor (computed off the
        # grade-less comps ITS fetch saw, before this rescue ever ran) must
        # be carried onto the proxy result and drive proxy_below_anchor —
        # ASM50's proxy band tops at $650, so an anchor median of $700 (n=18)
        # sits above it and fires.
        anchor = {"median": 700.0, "n": 18}
        books = [{"item_id": "1", "title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": None, "interpolated": False,
                             "flag_reason": None, "ungraded_anchor": anchor},
                     "comic_id": 5,
                     "source": "fresh"}}
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _ASM50_SLABS)]), \
             patch("fmv_runner._upsert_fmv",
                   side_effect=lambda *a, **k: {"comic_id": 7, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True):
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, books, server_url=server_url, force=False)
        assert fresh[0]["fmv"]["ungraded_anchor"] == anchor
        assert fresh[0]["fmv"]["proxy_below_anchor"] is True

    def test_raw_anchor_absent_leaves_flag_false(self, server_url):
        # No grade-less comps on the raw pass → no anchor → the flag can't
        # fire; ungraded_anchor stays None on the promoted proxy result too.
        books = [{"item_id": "1", "title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": None, "interpolated": False,
                             "flag_reason": None, "ungraded_anchor": None},
                     "comic_id": 5,
                     "source": "fresh"}}
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _ASM50_SLABS)]), \
             patch("fmv_runner._upsert_fmv",
                   side_effect=lambda *a, **k: {"comic_id": 7, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True):
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, books, server_url=server_url, force=False)
        assert fresh[0]["fmv"]["ungraded_anchor"] is None
        assert fresh[0]["fmv"]["proxy_below_anchor"] is False

    def test_modern_book_is_not_rescued(self, server_url):
        # The 0.50-0.55 factor is vintage-calibrated; a modern book (year >=
        # cutoff) must never reach the proxy even with a sparse raw pool.
        fresh = {0: {"input": {"grade": 9.8, "year": 2021}, "source": "fresh",
                     "fmv": {"fmv_high": None, "interpolated": False}}}
        with patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, [{"grade": 9.8, "year": 2021}],
                server_url=server_url, force=False)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()
        assert fresh[0]["source"] == "fresh"

    def test_book_without_year_is_not_rescued(self, server_url):
        # Conservative: no cover year → can't confirm vintage → no proxy.
        fresh = {0: {"input": {"grade": 6.5}, "source": "fresh",
                     "fmv": {"fmv_high": None, "interpolated": False}}}
        with patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, [{"grade": 6.5}], server_url=server_url, force=False)
        fetch_mock.assert_not_called()
        assert fresh[0]["source"] == "fresh"

    def test_proxy_upsert_failure_leaves_needs_manual(self, server_url, capsys):
        # A server blip on the best-effort proxy WRITE must not promote the
        # in-memory result to a price the DB doesn't hold, nor abort the run.
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": None, "interpolated": False},
                     "source": "fresh"}}
        books = [{"title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _ASM50_SLABS)]), \
             patch("fmv_runner._upsert_fmv", return_value=None), \
             patch("fmv_runner._post_comps", return_value=True):  # soft-fail
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, books, server_url=server_url, force=False)
        assert fresh[0]["source"] == "fresh"          # NOT promoted
        assert fresh[0]["fmv"].get("cgc_proxy") is None
        assert "CGC-proxy upsert failed" in capsys.readouterr().err

    def test_multi_candidate_maps_by_req_id_not_position(self, server_url):
        # Two vintage sparse candidates (idx 0 and 2); the graded pass returns
        # results in REVERSE order. Each must get its OWN ladder-derived band —
        # mapping by _req_id, never by list position (BUI-174/187).
        low_ladder = [_slab(636, 4.0), _slab(780, 5.0), _slab(880, 5.0),
                      _slab(1200, 6.5), _slab(1800, 7.0), _slab(2143, 7.0)]
        high_ladder = [_slab(1500, 6.0), _slab(1600, 6.0), _slab(2000, 8.0),
                       _slab(2100, 8.0), _slab(2600, 9.0), _slab(2700, 9.0)]
        fresh = {
            0: {"input": {"grade": 6.5, "year": 1967}, "source": "fresh",
                "fmv": {"fmv_high": None, "interpolated": False}},
            1: {"input": {"grade": 9.2, "year": 1975},   # priced → not a candidate
                "fmv": {"fmv_high": 100, "fmv_low": 80, "interpolated": False},
                "source": "fresh"},
            2: {"input": {"grade": 8.0, "year": 1968}, "source": "fresh",
                "fmv": {"fmv_high": None, "interpolated": False}},
        }
        books = [{"grade": 6.5, "year": 1967}, {"grade": 9.2, "year": 1975},
                 {"grade": 8.0, "year": 1968}]
        # Results deliberately reversed relative to candidate order.
        graded = [_graded_result(2, high_ladder), _graded_result(0, low_ladder)]
        with patch("fmv_runner._fetch_comps", return_value=graded), \
             patch("fmv_runner._upsert_fmv", return_value={"comic_id": 1}), \
             patch("fmv_runner._post_comps", return_value=True) as post_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, books, server_url=server_url, force=False)
        # BUI-674: each candidate's own slab ladder is posted once, mapped by
        # _req_id like the pricing itself — never swapped across candidates.
        assert post_mock.call_count == 2
        posted_by_ladder = {
            tuple(c["price"] for c in call.args[3]) for call in post_mock.call_args_list
        }
        assert tuple(c["price"] for c in low_ladder) in posted_by_ladder
        assert tuple(c["price"] for c in high_ladder) in posted_by_ladder
        # idx 0 priced off the low ladder (slab 6.5=$1200 → ~$600-650).
        assert 600 <= fresh[0]["fmv"]["fmv_low"] <= 660
        # idx 2 priced off the high ladder (slab 8.0=$2050 → ~$1025-1125).
        assert fresh[2]["fmv"]["fmv_low"] >= 1000
        # idx 1 (already priced) untouched.
        assert fresh[1]["source"] == "fresh"
        assert fresh[1]["fmv"].get("cgc_proxy") is None

    def test_priced_book_is_never_touched(self, server_url):
        # Regression invariant: a book the raw math already priced must not
        # trigger any graded fetch or upsert — proxy tier is strictly additive.
        priced_fmv = {"fmv_high": 150, "fmv_low": 100, "interpolated": False,
                      "confidence": "MEDIUM"}
        fresh = {0: {"input": {"grade": 9.2}, "fmv": dict(priced_fmv),
                     "source": "fresh"}}
        with patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, [{"grade": 9.2}], server_url=server_url, force=False)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()
        assert fresh[0]["fmv"] == priced_fmv  # unchanged
        assert fresh[0]["source"] == "fresh"

    def test_soft_fetch_failure_leaves_needs_manual(self, server_url, capsys):
        fresh = {0: {"input": {"grade": 6.5, "year": 1967}, "source": "fresh",
                     "fmv": {"fmv_high": None, "interpolated": False}}}
        with patch("fmv_runner._fetch_comps", return_value=None), \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, [{"grade": 6.5, "year": 1967}],
                server_url=server_url, force=False)
        upsert_mock.assert_not_called()
        assert fresh[0]["source"] == "fresh"          # not rescued
        assert fresh[0]["fmv"]["fmv_high"] is None
        assert "CGC-proxy graded fetch failed" in capsys.readouterr().err

    def test_thin_ladder_leaves_needs_manual(self, server_url):
        fresh = {0: {"input": {"grade": 6.5, "year": 1967}, "source": "fresh",
                     "fmv": {"fmv_high": None, "interpolated": False},
                     "comic_id": 5}}
        thin = [_slab(1200, 6.5)]  # 1 slab comp < MIN_LADDER_COMPS
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, thin)]), \
             patch("fmv_runner._upsert_fmv") as upsert_mock, \
             patch("fmv_runner._post_comps", return_value=True) as post_mock:
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, [{"grade": 6.5, "year": 1967}],
                server_url=server_url, force=False)
        upsert_mock.assert_not_called()
        assert fresh[0]["source"] == "fresh"
        assert fresh[0]["fmv"].get("cgc_proxy") is None  # never overwritten
        # BUI-674 / trap 2: the ladder was too thin to PRICE the book, but the
        # single slab comp it fetched was still a genuine market observation —
        # post it to the ledger (using the comic_id the primary raw pass
        # already resolved) even though no proxy band or re-upsert happens.
        post_mock.assert_called_once_with(server_url, 5, [], _certified(thin))
        assert fresh[0]["comps_posted"] is True


# ─── Always-on vintage cross-check (BUI-529) ──────────────────────────────────

class TestCgcCrossCheckApply:
    def test_flags_divergence_using_already_fetched_slab_comps(self, server_url):
        # BUI-524's inclusive tier already supplied enough slab comps — zero
        # extra fetch needed (the whole point of the two tickets feeding
        # each other).
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": 200, "fmv_low": 150, "median": 100.0,
                             "n": 3, "confidence": "MEDIUM-LOW",
                             "interpolated": False},
                     "source": "fresh",
                     "slab_comps": _ASM50_SLABS}}
        books = [{"title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        with patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1, "fmv_id": 2}) as upsert_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, books, server_url=server_url, force=False)
        fetch_mock.assert_not_called()  # no dedicated second fetch needed
        check = fresh[0]["fmv"]["cgc_cross_check"]
        assert check is not None
        assert check["diverges"] is True  # raw median 100 vs slab-implied 625
        # A flag, never a re-price — the priced number is untouched.
        assert fresh[0]["fmv"]["fmv_high"] == 200
        assert fresh[0]["fmv"]["fmv_low"] == 150
        upsert_mock.assert_called_once()

    def test_falls_back_to_dedicated_fetch_when_no_slab_comps(self, server_url):
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": 200, "fmv_low": 150, "median": 100.0,
                             "n": 3, "confidence": "MEDIUM-LOW",
                             "interpolated": False},
                     "source": "fresh", "comic_id": 1,
                     "slab_comps": []}}
        books = [{"title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _ASM50_SLABS)]) as fetch_mock, \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1, "fmv_id": 2}), \
             patch("fmv_runner._post_comps", return_value=True) as post_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, books, server_url=server_url, force=False)
        graded_books = fetch_mock.call_args[0][0]
        assert graded_books[0]["include_graded"] is True
        assert graded_books[0]["_idx"] == 0
        assert fresh[0]["fmv"]["cgc_cross_check"] is not None
        # BUI-676: this second fetch's slab-filtered subset is posted, using
        # the comic_id the primary pass already resolved.
        post_mock.assert_called_once_with(server_url, 1, [], _ASM50_SLABS_CERTIFIED)
        assert fresh[0]["comps_posted"] is True

    def test_skips_book_already_rescued_by_proxy(self, server_url):
        # n=3 (<5) would otherwise make this a candidate — the source guard
        # must be what excludes it, not the thinness predicate.
        fresh = {0: {"input": {"grade": 6.5, "year": 1967}, "source": "cgc-proxy",
                     "fmv": {"fmv_high": 650, "n": 3, "confidence": "MEDIUM-LOW",
                             "interpolated": False}}}
        with patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, [{"grade": 6.5, "year": 1967}],
                server_url=server_url, force=False)
        fetch_mock.assert_not_called()
        assert fresh[0]["fmv"].get("cgc_cross_check") is None

    def test_healthy_priced_book_not_touched(self, server_url):
        fresh = {0: {"input": {"grade": 9.2, "year": 1975}, "source": "fresh",
                     "fmv": {"fmv_high": 200, "n": 8, "confidence": "MEDIUM-HIGH",
                             "interpolated": False}}}
        with patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, [{"grade": 9.2, "year": 1975}],
                server_url=server_url, force=False)
        fetch_mock.assert_not_called()
        upsert_mock.assert_not_called()

    def test_modern_thin_book_not_touched(self, server_url):
        # The 0.50-0.55 factor is vintage-calibrated — a modern book must
        # never reach the cross-check even with a thin/LOW-confidence price.
        fresh = {0: {"input": {"grade": 9.2, "year": 2015}, "source": "fresh",
                     "fmv": {"fmv_high": 200, "n": 2, "confidence": "LOW",
                             "interpolated": False}}}
        with patch("fmv_runner._fetch_comps") as fetch_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, [{"grade": 9.2, "year": 2015}],
                server_url=server_url, force=False)
        fetch_mock.assert_not_called()

    def test_soft_fetch_failure_leaves_unflagged(self, server_url, capsys):
        fresh = {0: {"input": {"grade": 6.5, "year": 1967}, "source": "fresh",
                     "fmv": {"fmv_high": 200, "median": 100.0, "n": 2,
                             "confidence": "LOW", "interpolated": False},
                     "slab_comps": []}}
        with patch("fmv_runner._fetch_comps", return_value=None), \
             patch("fmv_runner._upsert_fmv") as upsert_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, [{"grade": 6.5, "year": 1967}],
                server_url=server_url, force=False)
        upsert_mock.assert_not_called()
        assert fresh[0]["fmv"].get("cgc_cross_check") is None
        assert "CGC cross-check graded fetch failed" in capsys.readouterr().err

    def test_upsert_failure_keeps_flag_in_memory_only(self, server_url, capsys):
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": 200, "fmv_low": 150, "median": 100.0,
                             "n": 3, "confidence": "MEDIUM-LOW",
                             "interpolated": False},
                     "source": "fresh",
                     "slab_comps": _ASM50_SLABS,
                     "db_row": {"comic_id": 1}}}
        books = [{"title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        with patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv", return_value=None):
            fmv_runner._apply_cgc_cross_check(
                fresh, books, server_url=server_url, force=False)
        fetch_mock.assert_not_called()
        # The flag IS set in memory even though the best-effort persistence
        # write failed — a write blip must not silently discard the finding.
        assert fresh[0]["fmv"]["cgc_cross_check"] is not None
        assert fresh[0]["db_row"] == {"comic_id": 1}  # unchanged, not clobbered
        assert "CGC cross-check notes update failed" in capsys.readouterr().err

    def test_thin_ladder_produces_no_flag(self, server_url):
        thin_ladder = [_slab(1200, 6.5)]
        fresh = {0: {"input": {"grade": 6.5, "year": 1967}, "source": "fresh",
                     "fmv": {"fmv_high": 200, "median": 100.0, "n": 2,
                             "confidence": "LOW", "interpolated": False},
                     "comic_id": 5, "slab_comps": []}}
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, thin_ladder)]) as fetch_mock, \
             patch("fmv_runner._upsert_fmv") as upsert_mock, \
             patch("fmv_runner._post_comps", return_value=True) as post_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, [{"grade": 6.5, "year": 1967}],
                server_url=server_url, force=False)
        fetch_mock.assert_called_once()
        upsert_mock.assert_not_called()
        assert fresh[0]["fmv"].get("cgc_cross_check") is None
        # BUI-676 / trap 2 companion: a ladder too thin to FLAG a divergence
        # still means these comps were genuinely observed — posted anyway.
        post_mock.assert_called_once_with(server_url, 5, [], _certified(thin_ladder))
        assert fresh[0]["comps_posted"] is True

    def test_rescue_pricing_for_unpriced_books_is_byte_identical(self, server_url):
        """Hard invariant (BUI-529 spec): promoting the CGC-proxy heuristic to
        an always-on cross-check must NOT alter the unpriced-book rescue's own
        pricing in any way. `_apply_cgc_proxy_rescue` is untouched by this
        ticket — this test locks that in by running the exact rescue fixture
        from TestCgcProxyRescue.test_sparse_high_value_book_is_rescued and
        pinning the identical output, so a future refactor that merges the two
        functions can't silently drift the unpriced path."""
        books = [{"item_id": "1", "title": "Amazing Spider-Man", "issue": "50",
                  "year": 1967, "grade": 6.5}]
        fresh = {0: {"input": {"title": "Amazing Spider-Man", "issue": "50",
                               "year": 1967, "grade": 6.5},
                     "fmv": {"fmv_high": None, "interpolated": False,
                             "flag_reason": None},
                     "source": "fresh"}}
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _ASM50_SLABS)]), \
             patch("fmv_runner._upsert_fmv",
                   side_effect=lambda *a, **k: {"comic_id": 7, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True):
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, books, server_url=server_url, force=False)
        assert fresh[0]["source"] == "cgc-proxy"
        assert fresh[0]["fmv"]["cgc_proxy"] is True
        assert 600 <= fresh[0]["fmv"]["fmv_low"] <= fresh[0]["fmv"]["fmv_high"] <= 680
        assert fresh[0]["fmv"]["confidence"] == "MEDIUM-LOW"
        # No $400-floor bypass leaked into the rescue path: cgc_proxy_fmv is
        # untouched, so a below-floor ladder still refuses to price (unlike
        # the cross-check, which explicitly drops that floor).
        assert fmv_math.cgc_proxy_fmv(
            [{"grade": 6.5, "price": 300, "title": "x CGC 6.5"},
             {"grade": 6.5, "price": 310, "title": "x CGC 6.5"},
             {"grade": 6.5, "price": 305, "title": "x CGC 6.5"}],
            target_grade=6.5,
        ) is None


# ─── BUI-921: the multi-book graded lot off the ladder ───────────────────────
#
# Every comp below is a real listing from the Batman #227 (1970) graded pass
# cached at ~/.cache/ebay-sold-comps on 2026-09-19 — the run BUI-921 was filed
# from. The `& Batman #232` entry is the contaminant: one price for two books,
# parsed as grade 4.0 at $1,399.99, which put the 4.0 rung ABOVE the genuine
# 4.5 ($700) / 5.5 ($899) / 6.0 ($900) rungs and made
# `monotonicity_violations` refuse the whole ladder.
_BATMAN227_LOT_TITLE = ("Batman #227 CGC 4.0 OW Pages (1970) & "
                        "Batman #232 CGC 6.0 White Pages (1971)")

_BATMAN227_SLABS = [
    {"product_id": "b1", "grade": 2.0, "price": 580.0,
     "title": "Batman #227 CGC 2.0 1970 4460404006"},
    {"product_id": "b2", "grade": 4.0, "price": 1399.99,
     "title": _BATMAN227_LOT_TITLE},
    {"product_id": "b3", "grade": 4.5, "price": 700.0,
     "title": "Batman #227 1970 CGC 4.5 3975479007 Neal Adams Cover Robin"},
    {"product_id": "b4", "grade": 5.5, "price": 899.0,
     "title": "Batman #227 CGC 5.5 1970 DC Neal Adams Never Pressed Or Cleaned"},
    {"product_id": "b5", "grade": 6.0, "price": 900.0,
     "title": "Batman #227 (1970) CGC 6.0 - Classic cover by Neal Adams"},
    {"product_id": "b6", "grade": 6.5, "price": 1350.0,
     "title": "Batman #227 1970 CGC FN+ 6.5 OW High Definition Scans**"},
    {"product_id": "b7", "grade": 6.5, "price": 1449.0,
     "title": "Batman #227 (DC 1970) CGC 6.5 FN+   OW Pages  Classic Cover"},
    {"product_id": "b8", "grade": 8.0, "price": 2372.0,
     "title": "Batman #227 - DC Comics 1970 CGC 8.0 Robin backup story"},
    {"product_id": "b9", "grade": 8.5, "price": 3000.0,
     "title": "Batman #227 1970 CGC 8.5 VF+ OW/W "},
    {"product_id": "b10", "grade": 8.5, "price": 3300.0,
     "title": "Batman #227 CGC 8.5 1970 4744708001"},
    {"product_id": "b11", "grade": 9.0, "price": 3255.0,
     "title": "Batman #227 Classic Cover Neal Adams High Grade DC 1970 CGC 9.0"},
]

_BATMAN227_CLEAN = [c for c in _BATMAN227_SLABS
                    if c["title"] != _BATMAN227_LOT_TITLE]

# BUI-993: this is the same book (Batman #227 (1970)) and the same
# CGC-proxy/cross-check fetch path that produced comp 16410's missing
# certifier — see `_certified`'s docstring above for why the raw fixture
# stays unstamped and expectations use this derived constant instead.
_BATMAN227_CLEAN_CERTIFIED = _certified(_BATMAN227_CLEAN)


def _batman227_thin_priced_row():
    """A vintage book the raw math DID price, thinly — the cross-check's
    `need_fetch` candidate shape (`slab_comps` empty, so BUI-524's inclusive
    tier supplied no ladder to reuse). Numbers are run 3 of the BUI-921
    trace: grade 6.0, ±1.0 window, n=4, LOW, $850-1200, median $975."""
    return {0: {"input": {"title": "Batman", "issue": "227", "year": 1970,
                          "grade": 6.0, "publisher": "dc"},
                "fmv": {"fmv_low": 850, "fmv_high": 1200, "median": 975,
                        "n": 4, "confidence": "LOW", "interpolated": False},
                "source": "fresh", "comic_id": 1021, "slab_comps": [],
                "queries_used": [{"tier": "base", "nkw": "raw -cgc -cbcs"}]}}


_BATMAN227_BOOKS = [{"item_id": "1", "title": "Batman", "issue": "227",
                     "year": 1970, "grade": 6.0, "publisher": "dc"}]


class TestCgcLadderIgnoresMultibookLot:
    """BUI-921/961 regression. `_slab_comps_only` no longer drops the lot
    itself (BUI-961 removed the runner-side duplicate detector — see the
    block comment above `_slab_comps_only`); ebay-sold-comps' own
    `admits_graded`-gated guards drop it before a graded-only fetch ever
    returns it (pinned in apps/ebay's own
    `TestMultibookGradedLot`/`TestGradedIdentityGuardsInFetch`). These tests
    now mock `_fetch_comps`/`fresh_fmvs[idx]["slab_comps"]` with the
    ALREADY-CLEAN pool a fixed fetch would actually return, and pin that the
    runner still folds the pass into `queries_used`/`slab_comps`
    (`_record_graded_pass`, BUI-921's surviving lesson) and prices off it
    correctly."""

    def test_the_lot_is_what_inverts_the_raw_ladder(self):
        # Pins the mechanism, not just the symptom: with the lot in, the
        # ladder is non-monotone; with it out, it is clean.
        dirty = fmv_math.bucket_medians(_BATMAN227_SLABS)
        assert fmv_math.monotonicity_violations(dirty) == [(4.0, 4.5)]
        clean = fmv_math.bucket_medians(_BATMAN227_CLEAN)
        assert fmv_math.monotonicity_violations(clean) == []

    def test_cross_check_flags_divergence_after_a_dedicated_fetch(self, server_url):
        fresh = _batman227_thin_priced_row()
        # BUI-961: the mocked fetch returns _BATMAN227_CLEAN, not the dirty
        # _BATMAN227_SLABS — a real ebay-sold-comps graded-only fetch would
        # already have dropped the lot before this function ever saw it.
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _BATMAN227_CLEAN)]) as fetch_mock, \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1021, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True):
            fmv_runner._apply_cgc_cross_check(
                fresh, _BATMAN227_BOOKS, server_url=server_url, force=False)
        fetch_mock.assert_called_once()
        assert fetch_mock.call_args[0][0][0]["include_graded"] is True
        check = fresh[0]["fmv"]["cgc_cross_check"]
        assert check is not None
        # The certified 6.0 sold at $900; the raw band topped out at $1200.
        assert check["slab_price"] == 900.0
        assert check["diverges"] is True
        assert 4.0 not in check["ladder"]
        assert check["n"] == 10
        # A flag, never a re-price (BUI-529) — the priced band is untouched.
        assert fresh[0]["fmv"]["fmv_low"] == 850
        assert fresh[0]["fmv"]["fmv_high"] == 1200

    def test_lot_is_not_posted_to_the_comps_ledger(self, server_url):
        # BUI-961: a lot is not an observation of THIS comic at that grade —
        # ebay-sold-comps now excludes it from the fetch itself (rather than
        # the runner filtering it before posting), so the mocked fetch
        # already returns the clean pool.
        fresh = _batman227_thin_priced_row()
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _BATMAN227_CLEAN)]), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1021, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True) as post_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, _BATMAN227_BOOKS, server_url=server_url, force=False)
        post_mock.assert_called_once_with(
            server_url, 1021, [], _BATMAN227_CLEAN_CERTIFIED)
        assert fresh[0]["comps_posted"] is True

    def test_graded_second_fetch_is_visible_on_the_emitted_row(self, server_url):
        """The reporting half of BUI-921: the fetch fired on every run and the
        emitted row said nothing about it — no graded entry in `queries_used`,
        `slab_comps` still 0 — which is why the bug was filed as "the graded
        fetch never fires"."""
        fresh = _batman227_thin_priced_row()
        graded = {"input": {"_req_id": 0}, "comps": _BATMAN227_CLEAN,
                  "queries_used": [{"tier": "base", "nkw": "graded-only"}]}
        with patch("fmv_runner._fetch_comps", return_value=[graded]), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1021, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True):
            fmv_runner._apply_cgc_cross_check(
                fresh, _BATMAN227_BOOKS, server_url=server_url, force=False)
        assert [q["nkw"] for q in fresh[0]["queries_used"]] == [
            "raw -cgc -cbcs", "graded-only"]
        assert fresh[0]["slab_comps"] == _BATMAN227_CLEAN_CERTIFIED

    def test_all_error_graded_trail_never_invents_a_fetch_err(self, server_url):
        """The fold must not let a graded pass's failure be read as the RAW
        pass's (BUI-143/`_is_fetch_error`): an empty raw trail plus an
        all-error graded trail would satisfy that predicate's `all(...)` arm
        and report a book whose raw fetch was fine as a provider outage."""
        fresh = _batman227_thin_priced_row()
        fresh[0]["queries_used"] = []
        fresh[0]["comp_count_total"] = 0
        graded = {"input": {"_req_id": 0}, "comps": [],
                  "queries_used": [{"tier": "base", "nkw": "g",
                                    "error": "provider down"}]}
        with patch("fmv_runner._fetch_comps", return_value=[graded]), \
             patch("fmv_runner._upsert_fmv") as upsert_mock, \
             patch("fmv_runner._post_comps", return_value=None):
            fmv_runner._apply_cgc_cross_check(
                fresh, _BATMAN227_BOOKS, server_url=server_url, force=False)
        assert fresh[0]["queries_used"] == []
        assert fmv_runner._is_fetch_error(fresh[0]) is False
        upsert_mock.assert_not_called()  # nothing to flag off an empty ladder

    def test_a_mixed_graded_trail_is_still_recorded(self, server_url):
        """The guard above is narrow: a graded trail that is not ALL error
        (one tier failed, another succeeded) must still be recorded."""
        fresh = _batman227_thin_priced_row()
        fresh[0]["queries_used"] = []
        graded = {"input": {"_req_id": 0}, "comps": _BATMAN227_CLEAN,
                  "queries_used": [{"tier": "base", "nkw": "g1",
                                    "error": "timeout"},
                                   {"tier": "broader", "nkw": "g2"}]}
        with patch("fmv_runner._fetch_comps", return_value=[graded]), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1021, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True):
            fmv_runner._apply_cgc_cross_check(
                fresh, _BATMAN227_BOOKS, server_url=server_url, force=False)
        assert [q["nkw"] for q in fresh[0]["queries_used"]] == ["g1", "g2"]

    def test_reused_bui524_ladder_needs_no_runner_side_refilter(
            self, server_url):
        """The zero-extra-spend path: BUI-524's inclusive tier already
        supplied the ladder. BUI-961: that tier's own fetch is now
        `admits_graded`-gated in ebay-sold-comps (`route_slabs=True` is part
        of the OR), so `slab_comps` arrives here already lot-free — this
        pins that the runner trusts it as-is rather than re-filtering."""
        fresh = _batman227_thin_priced_row()
        fresh[0]["slab_comps"] = list(_BATMAN227_CLEAN)
        with patch("fmv_runner._fetch_comps") as fetch_mock, \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1021, "fmv_id": 9}), \
             patch("fmv_runner._post_comps") as post_mock:
            fmv_runner._apply_cgc_cross_check(
                fresh, _BATMAN227_BOOKS, server_url=server_url, force=False)
        fetch_mock.assert_not_called()   # no extra provider spend
        post_mock.assert_not_called()    # already posted by the primary pass
        check = fresh[0]["fmv"]["cgc_cross_check"]
        assert check is not None and 4.0 not in check["ladder"]

    def test_rescue_prices_an_unpriced_book_off_the_cleaned_ladder(
            self, server_url):
        """Run 2 of the BUI-921 trace: grade 6.0 at the auto ±2.0 window came
        back `too_wide`/unpriced, so the BUI-348 rescue — not the cross-check
        — owned the book, and the same inverted ladder left it needs_manual.
        BUI-961: the mocked fetch now returns the already-clean pool, since a
        real graded-only fetch would never return the lot."""
        fresh = {0: {"input": {"title": "Batman", "issue": "227", "year": 1970,
                              "grade": 6.0, "publisher": "dc"},
                     "fmv": {"fmv_high": None, "interpolated": False,
                             "flag_reason": "too_wide"},
                     "source": "fresh", "comic_id": 1021,
                     "queries_used": [{"tier": "base", "nkw": "raw -cgc -cbcs"}]}}
        with patch("fmv_runner._fetch_comps",
                   return_value=[_graded_result(0, _BATMAN227_CLEAN)]), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1021, "fmv_id": 9}), \
             patch("fmv_runner._post_comps", return_value=True):
            fmv_runner._apply_cgc_proxy_rescue(
                fresh, _BATMAN227_BOOKS, server_url=server_url, force=False)
        assert fresh[0]["source"] == "cgc-proxy"
        ladder = fresh[0]["fmv"]["cgc_ladder"]
        assert ladder["slab_price"] == 900.0 and 4.0 not in ladder["ladder"]
        assert fresh[0]["fmv"]["confidence"] == "MEDIUM-LOW"
        # Reporting fold applies to the rescue tier too.
        assert fresh[0]["slab_comps"] == _BATMAN227_CLEAN_CERTIFIED


class TestRunCrossChecksAThinPricedVintageBook:
    """BUI-921 done-when, through `run()`: the caller level the direct
    `_apply_cgc_cross_check` tests above cannot see. A thin-but-priced vintage
    book must reach the `need_fetch` branch, issue a graded-only query that is
    VISIBLE in the emitted row, populate `slab_comps`, and land a non-null
    `cgc_cross_check`."""

    def test_graded_query_slab_comps_and_verdict_all_land(self, server_url):
        raw_comps = [
            {"product_id": "r1", "grade": 5.5, "price": 850,
             "title": "Batman 227 1970 VG/FN", "sold_date": "2026-08-01"},
            {"product_id": "r2", "grade": 6.0, "price": 1000,
             "title": "Batman 227 1970 FN", "sold_date": "2026-08-02"},
            {"product_id": "r3", "grade": 6.5, "price": 1100,
             "title": "Batman 227 1970 FN+", "sold_date": "2026-08-03"},
            {"product_id": "r4", "grade": 6.0, "price": 1200,
             "title": "Batman 227 1970 FN raw", "sold_date": "2026-08-04"},
        ]

        def fake_fetch(books, *, force, hard_fail=True):
            out = []
            for b in books:
                graded = bool(b.get("include_graded"))
                out.append({
                    "input": {k: v for k, v in b.items() if k != "_idx"}
                             | {"_req_id": b["_idx"]},
                    # BUI-961: a real include_graded fetch already excludes
                    # the multi-book lot at the source, so the fake serves
                    # the clean pool rather than _BATMAN227_SLABS.
                    "comps": _BATMAN227_CLEAN if graded else raw_comps,
                    "slab_comps": [],
                    "queries_used": [{
                        "tier": "base",
                        "nkw": ('"Batman 227" 1970'
                                if graded
                                else '"Batman 227" 1970 -cgc -cbcs -graded -slab'),
                    }],
                })
            return out

        with patch("fmv_runner._read_batch",
                   return_value=[dict(_BATMAN227_BOOKS[0])]), \
             patch("fmv_runner._db_lookup", return_value=[]), \
             patch("fmv_runner._db_lookup_by_identity", return_value=[]), \
             patch("fmv_runner._ping_fmv_heartbeat"), \
             patch("fmv_runner._fetch_comps", side_effect=fake_fetch) as fetch_mock, \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1021, "fmv_id": 9}), \
             patch("fmv_runner._write_json") as write_mock:
            fmv_runner.run(batch_path="x.json", out_path="out.json",
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        # Two fetches: the raw pass, then the cross-check's graded-only one.
        assert fetch_mock.call_count == 2
        assert fetch_mock.call_args_list[1][0][0][0]["include_graded"] is True

        row = write_mock.call_args[0][1][0]
        nkws = [q["nkw"] for q in row["queries_used"]]
        assert len(nkws) == 2
        assert "-cgc -cbcs -graded -slab" in nkws[0]
        assert "-cgc -cbcs -graded -slab" not in nkws[1]   # the graded-only pass
        assert row["slab_comps"] == _BATMAN227_CLEAN_CERTIFIED
        check = row["fmv"]["cgc_cross_check"]
        assert check is not None
        assert check["diverges"] is True
        assert 4.0 not in check["ladder"]


class TestCgcProxyNotesAndTable:
    def test_notes_carry_cgc_proxy_token(self):
        proxy = fmv_math.cgc_proxy_fmv(_ASM50_SLABS, target_grade=6.5)
        proxy["first_party_count"] = 0
        notes = fmv_runner._build_notes(proxy)
        assert "CGC proxy" in notes
        assert "bid_haircut" in notes and "cgc_proxy" in notes

    def test_notes_annotate_n_as_graded_ladder_not_raw_depth(self):
        """BUI-350 (issue 2): `fmv_comps`/`n` for a proxy row is the GRADED
        ladder's comp count (here len(_ASM50_SLABS) == 6), not raw-market
        liquidity. A machine consumer reading `fmv_notes` in isolation (e.g.
        the calibration report) must be able to tell the two apart — assert
        the note explicitly names `n=<ladder count>` alongside the caveat,
        not just the bare "CGC proxy" token."""
        proxy = fmv_math.cgc_proxy_fmv(_ASM50_SLABS, target_grade=6.5)
        proxy["first_party_count"] = 0
        assert proxy["n"] == len(_ASM50_SLABS) == 6
        notes = fmv_runner._build_notes(proxy)
        assert "n=6 is graded-ladder comps, not raw-market depth" in notes

    def test_notes_carry_envelope_clamped_token_when_clamp_fires(self):
        # BUI-369: a lone (n=1) off-trend-high 6.5 slab ($1900) bracketed by
        # trustworthy 5.0/7.0 neighbors triggers the BUI-349 envelope clamp
        # (same fixture shape as fmv_math's
        # test_lone_offtrend_exact_slab_clamped_end_to_end). The notes must
        # explicitly flag the clamp so the slab_price vs. ladder[target]
        # mismatch reads as intentional, not a bug.
        offtrend = [_slab(800, 5.0), _slab(860, 5.0),
                    _slab(1900, 6.5),
                    _slab(1800, 7.0), _slab(2143, 7.0)]
        proxy = fmv_math.cgc_proxy_fmv(offtrend, target_grade=6.5)
        assert proxy["cgc_ladder"]["envelope_clamped"] is True
        proxy["first_party_count"] = 0
        notes = fmv_runner._build_notes(proxy)
        assert "envelope_clamped=" in notes
        assert "raw exact $1900" in notes
        # `:g` formatting matches the existing "CGC proxy: slab …" token's
        # precision (6 significant digits), same as production code.
        assert "clamped $1686.12" in notes

    def test_notes_omit_envelope_clamped_token_when_clamp_does_not_fire(self):
        # ASM #50 shape: the lone 6.5 slab sits BELOW its envelope, so the
        # clamp never fires. The notes must be unchanged from the pre-BUI-369
        # shape — no envelope_clamped token at all.
        proxy = fmv_math.cgc_proxy_fmv(_ASM50_SLABS, target_grade=6.5)
        assert proxy["cgc_ladder"]["envelope_clamped"] is False
        proxy["first_party_count"] = 0
        notes = fmv_runner._build_notes(proxy)
        assert "envelope_clamped" not in notes
        assert "CGC proxy" in notes  # unaffected: existing token still present


class TestProxyBelowAnchorNotes:
    """BUI-980: the proxy-vs-anchor flag's notes token + cache-hit recovery,
    mirroring TestAnchorDivergesNotes's coverage of the sibling BUI-534 flag."""

    def test_notes_carry_token_when_flag_fires(self):
        anchor = {"median": 700.0, "n": 18}
        proxy = fmv_math.cgc_proxy_fmv(_ASM50_SLABS, target_grade=6.5,
                                       ungraded_anchor=anchor)
        assert proxy["proxy_below_anchor"] is True
        proxy["first_party_count"] = 0
        notes = fmv_runner._build_notes(proxy)
        assert "ungraded_anchor=$700 (n=18 raw)" in notes
        assert "proxy_below_anchor=1" in notes

    def test_notes_omit_token_when_flag_does_not_fire(self):
        anchor = {"median": 100.0, "n": 18}  # well below the ASM50 band
        proxy = fmv_math.cgc_proxy_fmv(_ASM50_SLABS, target_grade=6.5,
                                       ungraded_anchor=anchor)
        assert proxy["proxy_below_anchor"] is False
        proxy["first_party_count"] = 0
        notes = fmv_runner._build_notes(proxy)
        assert "ungraded_anchor=$100 (n=18 raw)" in notes
        assert "proxy_below_anchor" not in notes

    def test_notes_omit_token_when_key_absent(self):
        fmv = {"cv_pct": "20%", "confidence": "MEDIUM-LOW"}
        notes = fmv_runner._build_notes(fmv)
        assert "proxy_below_anchor" not in notes

    def test_cached_row_recovers_flag_from_notes(self):
        row = {"fmv_low": 600, "fmv_high": 650, "fmv_comps": 6,
               "fmv_confidence": "medium-low",
               "fmv_notes": ("window=n/a | cv=n/a | label=MEDIUM-LOW | "
                             "ungraded_anchor=$700 (n=18 raw) | "
                             "proxy_below_anchor=1")}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["proxy_below_anchor"] is True

    def test_cached_row_without_token_recovers_false(self):
        row = {"fmv_low": 600, "fmv_high": 650, "fmv_comps": 6,
               "fmv_confidence": "medium-low",
               "fmv_notes": "window=n/a | cv=n/a | label=MEDIUM-LOW"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["proxy_below_anchor"] is False

    def test_db_row_shape_parity_carries_proxy_below_anchor(self):
        computed = fmv_math.compute_fmv([{"price": 100, "grade": 9.2}],
                                        target_grade=9.2)
        assert "proxy_below_anchor" in computed
        row = {"fmv_low": 100, "fmv_high": 150, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5 | cv=20%"}
        projected = fmv_runner._fmv_from_db_row(row)
        assert "proxy_below_anchor" in projected

    def test_print_table_renders_flagged_proxy_row_without_crashing(self, capsys):
        anchor = {"median": 700.0, "n": 18}
        proxy = fmv_math.cgc_proxy_fmv(_ASM50_SLABS, target_grade=6.5,
                                       ungraded_anchor=anchor)
        assert proxy["proxy_below_anchor"] is True
        proxy["first_party_count"] = 0
        row = {"input": {"title": "Amazing Spider-Man", "issue": "50",
                         "grade": 6.5},
               "fmv": proxy, "source": "cgc-proxy"}
        fmv_runner._print_table([row])  # must not raise
        out = capsys.readouterr().out
        assert "cgc" in out

    def test_brief_row_renders_flagged_proxy_row_without_crashing(self):
        anchor = {"median": 700.0, "n": 18}
        proxy = fmv_math.cgc_proxy_fmv(_ASM50_SLABS, target_grade=6.5,
                                       ungraded_anchor=anchor)
        assert proxy["proxy_below_anchor"] is True
        proxy["first_party_count"] = 0
        row = {"input": {"item_id": "1"}, "fmv": proxy,
               "comic_id": 7, "fmv_id": 9, "source": "cgc-proxy"}
        brief = fmv_runner._brief_row(row)  # must not raise
        assert "proxy_below_anchor=1" in brief["fmv_notes"]


class TestFmvRefreshHeartbeat:
    """BUI-624: the `fmv-refresh` heartbeat (contract: BUI-602).

    The success definition is deliberately NOT "comic-fmv exited 0" — BUI-593
    is exactly a run that exited 0 while the write 422'd and the book was
    stored nowhere. So the ping is gated on a PERSISTED row: at least one
    `/api/comics` upsert that came back carrying an fmv_id.

    Both directions are pinned, because the two failures cost differently.
    Pinging when nothing persisted certifies the BUI-593 shape as health — the
    expensive, silent error. Failing to ping when something did persist makes a
    working pipeline look dead — loud, and cheap to fix.
    """

    def _batch(self):
        return [
            {"item_id": "1", "title": "Lot", "issue": "1", "year": 1990,
             "grade": 9.0},
            {"item_id": "2", "title": "Solo", "issue": "1", "year": 1990,
             "grade": 9.0},
        ]

    def _results(self):
        comps = [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]]
        return [
            {"input": {"_req_id": i, "title": title, "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": str(i + 1)},
             "comps": comps,
             "queries_used": [{"tier": "base", "cached": False}]}
            for i, title in enumerate(["Lot", "Solo"])
        ]

    def _run(self, tmp_path, server_url, results, upsert):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))
        with patch("fmv_runner._fetch_comps", return_value=results), \
             patch("fmv_runner._upsert_fmv", side_effect=upsert), \
             patch("fmv_runner.requests.post") as post:
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        return post

    @staticmethod
    def _ok_upsert(server_url, inp, fmv, hard_fail=True):
        return {"comic_id": 99, "fmv_id": 5}

    @staticmethod
    def _all_rejected(server_url, inp, fmv, hard_fail=True):
        raise fmv_runner._UpsertRejected("multi-issue lot listing")

    def test_persisted_batch_pings_once(self, tmp_path, server_url):
        post = self._run(tmp_path, server_url, self._results(), self._ok_upsert)

        assert post.call_count == 1, "one ping per BATCH, never one per book"
        assert post.call_args[0][0] == f"{server_url}/api/heartbeat/fmv-refresh"
        assert "2" in post.call_args.kwargs["params"]["detail"]

    def test_all_writes_rejected_does_not_ping(self, tmp_path, server_url):
        """The BUI-593 shape itself: every fetch succeeded, every write 422'd,
        every book stored nowhere — and `comic-fmv` still exits 0. Silence is
        mandatory here, or the heartbeat certifies the very failure it exists
        to expose."""
        post = self._run(tmp_path, server_url, self._results(),
                         self._all_rejected)

        assert post.call_count == 0

    def test_fetch_errors_do_not_ping(self, tmp_path, server_url):
        """A book whose fetch raised bails before the upsert (BUI-565), so it
        persists nothing and contributes nothing to the heartbeat."""
        results = self._results()
        for r in results:
            r["comps"] = []
            r["error"] = "provider timeout"

        post = self._run(tmp_path, server_url, results, self._ok_upsert)

        assert post.call_count == 0

    def test_one_survivor_is_enough_to_ping(self, tmp_path, server_url):
        """The refresh DID run and DID store something. A partially-rejected
        batch reports its skips loudly on stderr; the heartbeat answers the
        narrower question "is this pipeline alive at all", and it is."""
        def upsert(server_url_, inp, fmv, hard_fail=True):
            if inp.get("title") == "Lot":
                raise fmv_runner._UpsertRejected("multi-issue lot listing")
            return {"comic_id": 99, "fmv_id": 5}

        post = self._run(tmp_path, server_url, self._results(), upsert)

        assert post.call_count == 1
        assert "1" in post.call_args.kwargs["params"]["detail"]

    def test_nothing_persisted_is_silence_not_a_zero_ping(self, server_url):
        with patch("fmv_runner.requests.post") as post:
            fmv_runner._ping_fmv_heartbeat(server_url, persisted=0)
        post.assert_not_called()

    def test_a_failed_ping_never_fails_the_run(self, server_url, capsys):
        """The heartbeat is a backstop under comic-fmv's reporting, not a gate
        in front of it. A watchdog able to fail a real FMV batch would cost
        more than the silence it exists to break."""
        with patch("fmv_runner.requests.post",
                   side_effect=fmv_runner.requests.ConnectionError("down")):
            fmv_runner._ping_fmv_heartbeat(server_url, persisted=3)

        assert "heartbeat ping failed" in capsys.readouterr().err

    def test_a_non_2xx_ping_is_reported_not_swallowed(self, server_url, capsys):
        """A 404 (job missing from a stale server's JOB_CONTRACTS) must surface
        — otherwise the operator sees a green run and a watchdog going stale
        with nothing connecting the two."""
        resp = MagicMock()
        resp.raise_for_status.side_effect = fmv_runner.requests.HTTPError("404")
        with patch("fmv_runner.requests.post", return_value=resp):
            fmv_runner._ping_fmv_heartbeat(server_url, persisted=1)

        assert "heartbeat ping failed" in capsys.readouterr().err

    def test_cached_proxy_row_recovers_marker_and_caps_bid(self):
        # A persisted proxy row: fmv_confidence collapses to "low", notes carry
        # the "CGC proxy" token. On reuse the factor must be re-capped at the
        # proxy rung (not the full 0.80×) and the marker recovered.
        row = {"fmv_low": 600, "fmv_high": 650, "fmv_comps": 6,
               "fmv_confidence": "low",
               "fmv_notes": "window=±0.5 | CGC proxy: slab 6.5=$1200 × 0.5-0.55 raw"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["cgc_proxy"] is True
        assert out["bid_factor"] <= fmv_math.CGC_PROXY_BID_FACTOR
        assert out["max_bid"] == fmv_math.clean_round(650 * out["bid_factor"])

    def test_cached_non_proxy_row_unaffected(self):
        row = {"fmv_low": 100, "fmv_high": 150, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5 | cv=20%"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["cgc_proxy"] is False

    def test_db_row_shape_parity_with_compute_fmv(self):
        # The cache-reuse projection must carry every key compute_fmv emits, so
        # downstream readers can iterate either dict uniformly (guards the
        # effective_n / cgc_proxy drift the reviewers flagged).
        computed = fmv_math.compute_fmv([{"price": 100, "grade": 9.2}],
                                        target_grade=9.2)
        row = {"fmv_low": 100, "fmv_high": 150, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5 | cv=20%"}
        projected = fmv_runner._fmv_from_db_row(row)
        # BUI-522: `ungraded_anchor` is the one compute_fmv key the cache-reuse
        # projection legitimately CANNOT carry — it's the median of the dropped
        # grade-less comps, which aren't persisted, so a cached row can't
        # reconstruct it. Unlike the bid-affecting keys this parity test exists
        # to guard (effective_n / cgc_proxy), it's purely informational and read
        # via `.get`, so its absence on a cached row is correct, not drift.
        for key in computed:
            if key == "ungraded_anchor":
                continue
            assert key in projected, f"_fmv_from_db_row missing key {key!r}"


class TestCgcCrossCheckNotes:
    def test_notes_carry_diverges_token(self):
        fmv = {"cv_pct": "20%", "confidence": "MEDIUM-LOW",
               "cgc_cross_check": {"implied_raw": 625, "raw_median": 100,
                                   "divergence_pct": 5.25, "diverges": True}}
        notes = fmv_runner._build_notes(fmv)
        assert "cgc_cross_check=DIVERGES" in notes
        assert "slab_implied=$625" in notes
        assert "raw_median=$100" in notes
        assert "(525%)" in notes

    def test_notes_carry_ok_token_when_no_divergence(self):
        fmv = {"cv_pct": "20%", "confidence": "MEDIUM",
               "cgc_cross_check": {"implied_raw": 625, "raw_median": 600,
                                   "divergence_pct": 0.0417, "diverges": False}}
        notes = fmv_runner._build_notes(fmv)
        assert "cgc_cross_check=ok" in notes

    def test_notes_omit_token_when_absent(self):
        fmv = {"cv_pct": "20%", "confidence": "HIGH"}
        notes = fmv_runner._build_notes(fmv)
        assert "cgc_cross_check" not in notes


class TestWidthFloorNotes:
    """BUI-990: a floored band is marked in fmv_notes so band_compare can tell
    it apart, and the flag survives a cache hit."""

    def test_fresh_floored_band_writes_token(self):
        comps = [_make_comp(p, 9.0) for p in [85, 90, 95, 100, 105, 110, 115]]
        fmv = fmv_math.compute_fmv(comps, target_grade=9.0)
        assert fmv["width_floored"] is True
        notes = fmv_runner._build_notes(fmv)
        assert "width_floor=0.40" in notes.split(" | ")

    def test_unfloored_band_writes_no_token(self):
        comps = [_make_comp(p, 9.0) for p in [50, 75, 100, 125, 150, 175]]
        fmv = fmv_math.compute_fmv(comps, target_grade=9.0)
        assert fmv["width_floored"] is False
        assert "width_floor" not in fmv_runner._build_notes(fmv)

    def test_cached_row_recovers_flag_and_bids_off_stored_high(self):
        row = {"fmv_low": 80, "fmv_high": 120, "fmv_comps": 7,
               "fmv_confidence": "high",
               "fmv_notes": "window=±0.5 | cv=10% | label=HIGH | width_floor=0.40"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["width_floored"] is True
        assert out["max_bid"] == fmv_math.clean_round(0.80 * 120)
        row["fmv_notes"] = "window=±0.5 | cv=10% | label=HIGH"
        assert fmv_runner._fmv_from_db_row(row)["width_floored"] is False


class TestAnchorDivergesNotes:
    def test_notes_carry_token_when_diverges(self):
        fmv = {"cv_pct": "20%", "confidence": "MEDIUM-LOW",
               "ungraded_anchor": {"median": 224.8, "n": 36},
               "anchor_diverges": True}
        notes = fmv_runner._build_notes(fmv)
        assert "ungraded_anchor=$224.8 (n=36 raw)" in notes
        assert "anchor_diverges=1" in notes

    def test_notes_omit_token_when_not_diverging(self):
        fmv = {"cv_pct": "20%", "confidence": "HIGH",
               "ungraded_anchor": {"median": 100.0, "n": 10},
               "anchor_diverges": False}
        notes = fmv_runner._build_notes(fmv)
        assert "ungraded_anchor=$100 (n=10 raw)" in notes
        assert "anchor_diverges" not in notes

    def test_notes_omit_token_when_key_absent(self):
        fmv = {"cv_pct": "20%", "confidence": "HIGH"}
        notes = fmv_runner._build_notes(fmv)
        assert "anchor_diverges" not in notes

    def test_cached_row_recovers_flag_from_notes(self):
        row = {"fmv_low": 400, "fmv_high": 425, "fmv_comps": 6,
               "fmv_confidence": "medium-low",
               "fmv_notes": ("window=±0.5 | cv=5% | label=MEDIUM-LOW | "
                             "ungraded_anchor=$224.8 (n=36 raw) | "
                             "anchor_diverges=1")}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["anchor_diverges"] is True

    def test_cached_row_without_token_recovers_false(self):
        row = {"fmv_low": 100, "fmv_high": 150, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5 | cv=20%"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["anchor_diverges"] is False

    def test_db_row_shape_parity_carries_anchor_diverges(self):
        """Unlike `ungraded_anchor` (genuinely unreconstructible on a cache
        hit), `anchor_diverges` recovers from notes and so IS carried by
        `_fmv_from_db_row` — the shared shape-parity fixture
        (test_db_row_shape_parity_with_compute_fmv) already pins this since
        it doesn't exempt this key."""
        computed = fmv_math.compute_fmv([{"price": 100, "grade": 9.2}],
                                        target_grade=9.2)
        assert "anchor_diverges" in computed
        row = {"fmv_low": 100, "fmv_high": 150, "fmv_comps": 8,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5 | cv=20%"}
        projected = fmv_runner._fmv_from_db_row(row)
        assert "anchor_diverges" in projected


# ─── --brief projection (BUI-362) ─────────────────────────────────────────────

class TestBriefProjection:
    """`_brief_row` must project the ten linkage/pricing fields under exactly
    the names /comic:buy's Step 3 documents — item_id, comic_id, fmv_id,
    max_bid, flag_reason, confidence, fmv_low, fmv_high, fmv_notes (BUI-505),
    source (BUI-549) — across all row sources."""

    BRIEF_KEYS = {"item_id", "comic_id", "fmv_id", "max_bid",
                  "flag_reason", "confidence", "fmv_low", "fmv_high",
                  "fmv_notes", "source",
                  # BUI-930: the price identity + basis. Null on a raw row.
                  "certifier", "label", "pricing_basis",
                  # BUI-949: the short provenance cell. Additive — every key
                  # above is unchanged.
                  "provenance",
                  # BUI-954: the active-ask ceiling. Additive — null on every
                  # row without one.
                  "active_ask_low", "active_ask_n",
                  # BUI-1569: what to do with a refused book. Additive.
                  "proposal",
                  # BUI-1219: the median, five-tier bid tier, and what
                  # max_bid was built from. Additive.
                  "median", "bid_tier", "bid_basis",
                  # BUI-1242: a slab row's pre-widening band top. Additive.
                  "bid_high",
                  # BUI-1497: the wish-list tier, and the bid before its
                  # minimum raised it. Additive.
                  "wish_tier", "default_max_bid"}

    def test_fresh_row_projects_top_level_ids(self):
        row = {
            "input": {"item_id": "111", "title": "X", "issue": "1", "grade": 9.0},
            "fmv": {"max_bid": 80, "flag_reason": None, "confidence": "HIGH",
                    "fmv_low": 90, "fmv_high": 100, "trimmed_pool": [1, 2, 3],
                    "cv_pct": "10%", "bid_factor": 0.80, "n": 5},
            "comp_count_total": 5, "queries_used": [{"tier": "base"}],
            "db_row": {"id": 42, "comic_id": 42, "fmv_id": 7},
            "comic_id": 42, "fmv_id": 7, "source": "fresh",
        }
        brief = fmv_runner._brief_row(row)
        assert set(brief) == self.BRIEF_KEYS
        assert brief == {"item_id": "111", "comic_id": 42, "fmv_id": 7,
                         "proposal": None,  # BUI-1569: not refused
                         "max_bid": 80, "flag_reason": None,
                         "confidence": "HIGH", "fmv_low": 90, "fmv_high": 100,
                         "fmv_notes": "window=n/a | cv=10% | label=HIGH",
                         "source": "fresh",
                         # BUI-930: a RAW row projects nulls, not the
                         # 'none'/'universal' sentinels.
                         "certifier": None, "label": None,
                         "pricing_basis": None,
                         # BUI-949: 0.80 is BASE_BID_FACTOR (no haircut), so
                         # no `haircut` token.
                         "provenance": "direct n5",
                         # BUI-954: a priced row never fetches an ask ceiling.
                         "active_ask_low": None, "active_ask_n": None,
                         # BUI-1219: absent on this hand-built fmv dict.
                         "median": None, "bid_tier": None, "bid_basis": None,
                         "bid_high": None,
                         # BUI-1497: no tier passed in.
                         "wish_tier": None, "default_max_bid": None}

    def test_fresh_row_fmv_notes_matches_upsert_notes(self):
        # BUI-505: the brief line's fmv_notes must be exactly what
        # `_upsert_fmv` sent the server for this row (same fmv dict, same pure
        # `_build_notes` call) — no drift between the two.
        fmv = {"max_bid": 48, "flag_reason": None, "confidence": "LOW",
               "fmv_low": 90, "fmv_high": 100, "cv_pct": "n/a",
               "bid_factor": 0.60, "grade_confidence": "low"}
        row = {
            "input": {"item_id": "999", "title": "X", "issue": "1"},
            "fmv": fmv, "db_row": {"id": 1, "comic_id": 1, "fmv_id": 1},
            "comic_id": 1, "fmv_id": 1, "source": "fresh",
        }
        brief = fmv_runner._brief_row(row)
        assert brief["fmv_notes"] == fmv_runner._build_notes(fmv)
        assert "bid_haircut=0.60" in brief["fmv_notes"]

    def test_cached_row_falls_back_to_db_row_ids(self):
        # A cached _stitch row has NO top-level comic_id/fmv_id — its ids live
        # on the GET /api/comics db_row as `id` / `fmv_id`.
        row = {
            "input": {"item_id": "222", "title": "X", "issue": "1"},
            "fmv": {"max_bid": 60, "flag_reason": None, "confidence": "MEDIUM",
                    "fmv_low": 60, "fmv_high": 75},
            "db_row": {"id": 5, "fmv_id": 9, "fmv_low": 60, "fmv_high": 75,
                       "fmv_notes": "window=±0.5 | cv=20% | label=MEDIUM"},
            "source": "cached",
        }
        brief = fmv_runner._brief_row(row)
        assert brief["comic_id"] == 5
        assert brief["fmv_id"] == 9
        assert brief["max_bid"] == 60
        assert brief["fmv_low"] == 60
        assert brief["fmv_high"] == 75
        assert brief["source"] == "cached"
        # Cached path reads the persisted fmv_notes verbatim off db_row rather
        # than recomputing it (the reconstructed cached fmv dict is a lossy
        # projection missing fields like first_party_count — see
        # _fmv_from_db_row — so recomputing could drop tokens the original had).
        assert brief["fmv_notes"] == "window=±0.5 | cv=20% | label=MEDIUM"

    def test_error_row_projects_nulls_not_missing_keys(self):
        # A _stitch error row (no comps, no cache) has neither top-level ids
        # nor a db_row nor an fmv dict — every pricing/linkage field is null,
        # but every key must still exist for a uniform downstream reader.
        # `source` and `provenance` are the deliberate exceptions: `source`
        # (BUI-549) carries the row's real source ("error") rather than null,
        # precisely so a --brief consumer can tell rows like this apart from
        # each other; `provenance` (BUI-949) is never null by design — "n/a"
        # is its own sentinel for "no comps, no known reason" (an ordinary
        # `error` source has no skip-state token to name, unlike the
        # skipped_lookup_error case below).
        row = {
            "input": {"item_id": "333", "title": "X", "issue": "1"},
            "fmv": None, "db_row": None, "source": "error",
            "error": "no comps fetched and no cache",
        }
        brief = fmv_runner._brief_row(row)
        assert set(brief) == self.BRIEF_KEYS
        assert brief["item_id"] == "333"
        assert brief["source"] == "error"
        assert brief["provenance"] == "n/a"
        assert all(brief[k] is None
                   for k in self.BRIEF_KEYS - {"item_id", "source", "provenance"})

    def test_skipped_lookup_error_row_has_distinct_source(self):
        # BUI-549: the whole point of adding `source` — a skipped_lookup_error
        # row (comics-server lookup FAILED) must be distinguishable in
        # --brief from an ordinary unpriced/error row, even though every
        # pricing field is null in both cases. BUI-949's `provenance` carries
        # the same distinction as its own dedicated token (`skip:unverified`,
        # matching `_print_table`'s column) rather than the bland "n/a" an
        # ordinary no-comps/error row gets — reusing the BUI-143 fix rather
        # than reopening it.
        row = {
            "input": {"item_id": "555", "title": "X", "issue": "1"},
            "fmv": None, "db_row": None, "source": "skipped_lookup_error",
            "error": "BUI-544: skipped, hand-priced provenance unverifiable",
        }
        brief = fmv_runner._brief_row(row)
        assert set(brief) == self.BRIEF_KEYS
        assert brief["source"] == "skipped_lookup_error"
        assert brief["provenance"] == "skip:unverified"
        assert all(brief[k] is None
                   for k in self.BRIEF_KEYS - {"item_id", "source", "provenance"})

    def test_skipped_hand_priced_row_has_distinct_source(self):
        # A hand-priced skip (BUI-533) is NOT the same source as a
        # lookup-error skip — the row is untouched in both cases, but for
        # opposite reasons (protection vs. a failed check).
        row = {
            "input": {"item_id": "666", "title": "X", "issue": "1"},
            "fmv": {"max_bid": 48, "flag_reason": None, "confidence": "LOW",
                    "fmv_low": 40, "fmv_high": 50},
            "db_row": {"id": 2, "fmv_id": 4,
                       "fmv_notes": "hand § anchored"},
            "source": "skipped_hand_priced",
        }
        brief = fmv_runner._brief_row(row)
        assert brief["source"] == "skipped_hand_priced"

    def test_needs_manual_row_projects_flag_reason_with_real_comic_id(self):
        # BUI-86: a flagged book still upserts a stub (real comic_id) but has
        # no max_bid — the brief line is how the orchestrator gates on it.
        row = {
            "input": {"item_id": "444", "title": "X", "issue": "1"},
            "fmv": {"max_bid": None, "flag_reason": "one_sided",
                    "confidence": "LOW", "cv_pct": "n/a"},
            "db_row": {"id": 8, "comic_id": 8, "fmv_id": 3},
            "comic_id": 8, "fmv_id": 3, "source": "fresh",
        }
        brief = fmv_runner._brief_row(row)
        assert brief["comic_id"] == 8
        assert brief["max_bid"] is None
        assert brief["flag_reason"] == "one_sided"
        assert brief["fmv_low"] is None
        assert brief["fmv_high"] is None
        assert "manual_review=one_sided" in brief["fmv_notes"]

    def test_partial_fmv_dict_degrades_notes_to_none_instead_of_crashing(self):
        # `_build_notes` reads a couple of fmv keys directly (not via .get) —
        # a partial fmv dict (e.g. a lightweight test double, or any future
        # caller that doesn't build the full compute_fmv/cgc_proxy_fmv shape)
        # must not blow up the whole brief projection over a cosmetic field.
        row = {
            "input": {"item_id": "1"}, "fmv": {"max_bid": 10},
            "db_row": None, "comic_id": 1, "fmv_id": 2, "source": "fresh",
        }
        brief = fmv_runner._brief_row(row)
        assert brief["max_bid"] == 10
        assert brief["fmv_notes"] is None

    def test_print_brief_emits_one_json_line_per_row(self, capsys):
        rows = [
            {"input": {"item_id": "1"}, "fmv": {"max_bid": 10},
             "db_row": None, "comic_id": 1, "fmv_id": 2, "source": "fresh"},
            {"input": {"item_id": "2"}, "fmv": None, "db_row": None,
             "source": "error"},
        ]
        fmv_runner._print_brief(rows)
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert len(lines) == 2
        parsed = [json.loads(ln) for ln in lines]
        assert parsed[0]["item_id"] == "1" and parsed[0]["max_bid"] == 10
        assert parsed[1]["item_id"] == "2" and parsed[1]["max_bid"] is None

    def test_run_brief_prints_projection(self, tmp_path, server_url, capsys):
        # End-to-end: --quiet suppresses the table but --brief still prints
        # the JSON lines, carrying the ids the upsert returned.
        batch = [{"item_id": "1", "title": "X", "issue": "1", "year": 1990,
                  "grade": 9.0}]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))

        fake_result = [{
            "input": {"_req_id": 0, "title": "X", "issue": "1", "year": 1990,
                      "grade": 9.0, "item_id": "1"},
            "comps": [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]],
            "queries_used": [{"tier": "base", "cached": False}],
        }]
        upserted = {"id": 42, "comic_id": 42, "fmv_id": 7}
        with patch("fmv_runner._fetch_comps", return_value=fake_result), \
             patch("fmv_runner._upsert_fmv", return_value=upserted):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           brief=True, server_url=server_url)

        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert len(lines) == 1
        brief = json.loads(lines[0])
        assert brief["item_id"] == "1"
        assert brief["comic_id"] == 42
        assert brief["fmv_id"] == 7
        assert brief["max_bid"] is not None
        assert brief["confidence"]
        assert brief["source"] == "fresh"

    def test_run_without_brief_prints_no_json_lines(self, tmp_path, server_url,
                                                    capsys):
        batch = [{"item_id": "1", "title": "X", "issue": "1", "year": 1990,
                  "grade": 9.0}]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))

        fake_result = [{
            "input": {"_req_id": 0, "title": "X", "issue": "1", "year": 1990,
                      "grade": 9.0, "item_id": "1"},
            "comps": [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]],
            "queries_used": [{"tier": "base", "cached": False}],
        }]
        with patch("fmv_runner._fetch_comps", return_value=fake_result), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 42}):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        assert capsys.readouterr().out.strip() == ""


# ─── BUI-588 / BUI-581: query-rewrite signals from ebay-sold-comps ────────────

class TestVariantDroppedSignal:
    """A pool that only exists because the book's variant term was dropped
    prices the BASE cover. That trade must reach the caller, not be buried in a
    clean-looking row (BUI-588)."""

    def _priced_result(self, **extra):
        result = {
            "input": {"title": "Uncanny X-Men", "issue": "281", "year": 1991,
                      "grade": 9.2},
            "comps": [_make_comp(p, 9.2) for p in [20, 22, 24, 26, 28]],
        }
        result.update(extra)
        return result

    def _book(self):
        return {"title": "Uncanny X-Men", "issue": "281", "grade": 9.2,
                "variant": "White Logo 1st Print"}

    def test_dropped_variant_becomes_a_needs_manual_flag(self, server_url):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._priced_result(variant_dropped="White Logo 1st Print"),
                self._book(), server_url=server_url)
        assert out["fmv"]["flag_reason"] == "variant_dropped"
        # /comic:buy Step 3 gates on flag_reason AND on the absent number.
        assert out["fmv"]["max_bid"] is None
        assert out["fmv"]["fmv_low"] is None

    def test_absent_signal_prices_normally(self, server_url):
        """The overwhelmingly common path must be untouched."""
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._priced_result(), self._book(), server_url=server_url)
        assert out["fmv"]["flag_reason"] is None
        assert out["fmv"]["max_bid"] is not None

    def test_flag_reaches_the_db_row(self, server_url):
        """`fmv_flag_reason` is the structured column /comic:verify and the
        upsert's stale-price clearing both read — the notes token alone is not
        enough."""
        upsert = MagicMock(return_value={"id": 1})
        with patch("fmv_runner._upsert_fmv", upsert):
            fmv_runner._compute_and_upsert_one(
                self._priced_result(variant_dropped="White Logo 1st Print"),
                self._book(), server_url=server_url)
        fmv_arg = upsert.call_args.args[2]
        assert fmv_arg["flag_reason"] == "variant_dropped"

    def test_notes_name_the_dropped_term(self, server_url):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._priced_result(variant_dropped="White Logo 1st Print"),
                self._book(), server_url=server_url)
        notes = fmv_runner._build_notes(out["fmv"])
        assert "variant_dropped=White Logo 1st Print" in notes
        assert "manual_review=variant_dropped" in notes

    def test_notes_keep_the_term_when_a_pool_reason_wins_the_flag(self, server_url):
        """A shape reason takes the flag slot, but WHAT was traded away to get a
        pool at all is still the thing a human needs in order to judge the
        row — it must not be lost."""
        one_sided = {
            "input": {"title": "FF", "issue": "63", "year": 1967, "grade": 9.6},
            "comps": [_make_comp(p, 9.0) for p in [40, 42, 44, 45, 41]],
            "variant_dropped": "2nd Printing Gold Cover",
        }
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                one_sided, {"title": "FF", "issue": "63", "grade": 9.6},
                server_url=server_url)
        assert out["fmv"]["flag_reason"] == "one_sided"
        notes = fmv_runner._build_notes(out["fmv"])
        assert "variant_dropped=2nd Printing Gold Cover" in notes

    def test_notes_omit_the_token_when_nothing_was_dropped(self, server_url):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._priced_result(), self._book(), server_url=server_url)
        assert "variant_dropped" not in fmv_runner._build_notes(out["fmv"])


class TestNonUsdDroppedSignal:
    """BUI-678: ebay-sold-comps' BUI-675 currency gate can reject EVERY comp
    a response returned — a successful fetch (queries_used carries no
    'error') that the parse discarded, not a fetch-err and not necessarily a
    genuine no-comps book. The same invisible-clean-n=0 shape this codebase
    has been burned by before (BUI-565/570/593): make it observable, don't
    reclassify it."""

    def _priced_result(self, **extra):
        result = {
            "input": {"title": "New X-Men", "issue": "128", "year": 2002,
                      "grade": 9.0},
            "comps": [_make_comp(p, 9.0) for p in [20, 22, 24, 26, 28]],
        }
        result.update(extra)
        return result

    def _empty_result(self, non_usd_dropped, **extra):
        result = {
            "input": {"title": "New X-Men", "issue": "128", "year": 2002,
                      "grade": 9.0},
            "comps": [],
            "queries_used": [{"tier": "base", "nkw": "x", "raw_results": non_usd_dropped,
                              "new_comps": 0, "non_usd_dropped": non_usd_dropped,
                              "cached": False, "outcome": "live"}],
            "non_usd_dropped": non_usd_dropped,
        }
        result.update(extra)
        return result

    def _book(self):
        return {"title": "New X-Men", "issue": "128", "grade": 9.0}

    def test_absent_signal_defaults_to_zero(self, server_url):
        """The overwhelmingly common path this ticket never touches must
        still carry a real 0 — a consumer relying on `.get(...)` needs to
        tell "checked, none dropped" apart from "field never existed"."""
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._priced_result(), self._book(), server_url=server_url)
        assert out["fmv"]["non_usd_dropped"] == 0
        assert out["fmv"]["flag_reason"] is None
        assert out["fmv"]["max_bid"] is not None

    def test_currency_emptied_pool_is_flagged_and_unpriced(self, server_url):
        """BUI-1029: an empty pool is flagged too_sparse like any n=0 row (no
        new reason for the currency case). The non_usd_dropped count, not the
        flag, still tells a currency-emptied pool from a genuine no-comps
        book."""
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._empty_result(26), self._book(), server_url=server_url)
        assert out["fmv"]["flag_reason"] == "too_sparse"
        assert out["fmv"]["fmv_low"] is None
        assert out["fmv"]["max_bid"] is None
        assert out["fmv"]["non_usd_dropped"] == 26

    def test_is_fetch_error_stays_false(self, server_url):
        """Do NOT widen _is_fetch_error's classification (explicit BUI-678
        scope boundary): a currency-rejected response has a clean,
        error-free queries_used entry — it IS a successful fetch — so it
        must never enter the fetch-err count/warning."""
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._empty_result(26), self._book(), server_url=server_url)
        assert out.get("fetch_error") is not True
        assert fmv_runner._is_fetch_error({
            "comp_count_total": out["comp_count_total"],
            "queries_used": out["queries_used"],
        }) is False

    def test_note_prints_to_stderr_when_non_zero(self, server_url, capsys):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            fmv_runner._compute_and_upsert_one(
                self._empty_result(26), self._book(), server_url=server_url)
        err = capsys.readouterr().err
        assert "26 non-USD comp(s)" in err
        assert "currency gate" in err

    def test_no_note_when_nothing_was_dropped(self, server_url, capsys):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            fmv_runner._compute_and_upsert_one(
                self._priced_result(), self._book(), server_url=server_url)
        err = capsys.readouterr().err
        assert "currency gate" not in err

    def test_notes_name_the_drop_count(self, server_url):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._empty_result(26), self._book(), server_url=server_url)
        assert "non_usd_dropped=26" in fmv_runner._build_notes(out["fmv"])

    def test_notes_omit_the_token_when_nothing_was_dropped(self, server_url):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._priced_result(), self._book(), server_url=server_url)
        assert "non_usd_dropped" not in fmv_runner._build_notes(out["fmv"])

    def test_table_renders_a_third_category_not_bare_na(self, capsys):
        """BUI-678's own scope: distinct from BOTH `fetch-err` (BUI-143) and
        a genuine no-comps `n/a` — reading either into a currency-gate drop
        is exactly the failure this ticket exists to close."""
        rows = [
            {"input": {"title": "New X-Men", "issue": "128", "grade": 9.0},
             "fmv": {"fmv_low": None, "non_usd_dropped": 26},
             "comp_count_total": 0,
             "queries_used": [{"tier": "base", "nkw": "x"}],
             "source": "fresh"},
        ]
        fmv_runner._print_table(rows)
        out = capsys.readouterr().out
        assert "0 comps (26 non-USD dropped)" in out
        assert "fetch-err" not in out

    def test_table_still_renders_bare_na_for_a_genuine_no_comps_book(self, capsys):
        """Regression guard: a book with no non_usd_dropped signal at all
        (the ordinary illiquid case) must keep rendering the plain 'n/a' —
        this ticket must not repaint every empty pool."""
        rows = [
            {"input": {"title": "Nobody Buys This", "issue": "1", "grade": 9.0},
             "fmv": {"fmv_low": None},
             "comp_count_total": 0,
             "queries_used": [{"tier": "base", "nkw": "x"}],
             "source": "fresh"},
        ]
        fmv_runner._print_table(rows)
        out = capsys.readouterr().out
        assert "n/a" in out
        assert "non-USD dropped" not in out


class TestRunNonUsdDroppedSummary:
    """run()'s unconditional (not --quiet-gated) aggregate warning — same
    shape as the skip-count/comps-post-failure lines it sits beside, so an
    operator relying on `--brief` alone still learns some rows lost comps to
    the BUI-675 gate."""

    def _batch(self):
        return [
            {"item_id": "1", "title": "A", "issue": "1", "year": 1990,
             "grade": 9.0},
            {"item_id": "2", "title": "B", "issue": "1", "year": 1990,
             "grade": 9.0},
        ]

    def _fake_results(self):
        comps = [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]]
        return [
            {"input": {"_req_id": 0, "title": "A", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "1"},
             "comps": [], "queries_used": [{"tier": "base", "cached": False}],
             "non_usd_dropped": 26},
            {"input": {"_req_id": 1, "title": "B", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "2"},
             "comps": comps, "queries_used": [{"tier": "base", "cached": False}]},
        ]

    @staticmethod
    def _upsert_side_effect(server_url, inp, fmv, hard_fail=True):
        if inp.get("title") == "A":
            return {"comic_id": 1, "fmv_id": 10}
        return {"comic_id": 2, "fmv_id": 20}

    def test_one_book_affected_is_counted_and_reported(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))

        with patch("fmv_runner._fetch_comps", return_value=self._fake_results()), \
             patch("fmv_runner._upsert_fmv", side_effect=self._upsert_side_effect):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        cap = capsys.readouterr()
        assert "1 book(s) had comps dropped" in cap.err
        assert "26 comp(s) total" in cap.err
        assert "currency gate" in cap.err
        # Both books still priced normally — this is diagnostic-only.
        assert "not a fetch error" in cap.err.lower()

    def test_no_line_when_nothing_dropped(self, tmp_path, server_url, capsys):
        """All-clean run stays silent about this — no happy-path noise."""
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))
        results = self._fake_results()
        results[0]["comps"] = [_make_comp(p, 9.0) for p in [10, 12, 14, 16, 18]]
        del results[0]["non_usd_dropped"]

        with patch("fmv_runner._fetch_comps", return_value=results), \
             patch("fmv_runner._upsert_fmv", side_effect=self._upsert_side_effect):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)

        cap = capsys.readouterr()
        assert "comps dropped by the BUI-675 currency gate" not in cap.err


class TestMastheadSwapSignal:
    def _result(self, **extra):
        result = {
            "input": {"title": "Uncanny X-Men", "issue": "69", "year": 1970,
                      "grade": 5.0},
            "comps": [_make_comp(p, 5.0) for p in [12, 14, 15, 16, 18]],
        }
        result.update(extra)
        return result

    def test_swapped_masthead_is_named_in_the_notes(self, server_url):
        """BUI-581: the comps came from the other name this series carried.
        Saying so keeps the number auditable — a reader comparing the row's
        title to the pool would otherwise have no way to know."""
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._result(masthead_swapped_to="X-Men"),
                {"title": "Uncanny X-Men", "issue": "69", "grade": 5.0},
                server_url=server_url)
        assert "masthead=X-Men" in fmv_runner._build_notes(out["fmv"])

    def test_a_swap_does_not_withhold_the_price(self, server_url):
        """Unlike a dropped variant, the alias pool is the SAME book under its
        other name — comparable, so it prices normally."""
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._result(masthead_swapped_to="X-Men"),
                {"title": "Uncanny X-Men", "issue": "69", "grade": 5.0},
                server_url=server_url)
        assert out["fmv"]["flag_reason"] is None
        assert out["fmv"]["max_bid"] is not None

    def test_no_token_when_the_callers_masthead_was_used(self, server_url):
        with patch("fmv_runner._upsert_fmv", return_value={"id": 1}):
            out = fmv_runner._compute_and_upsert_one(
                self._result(),
                {"title": "Uncanny X-Men", "issue": "69", "grade": 5.0},
                server_url=server_url)
        assert "masthead=" not in fmv_runner._build_notes(out["fmv"])


# ─── Cross-grade inversion sweep (BUI-583) ────────────────────────────────────

def _crow(comic_id, grade, low, high, title="X-Men", issue="83", year=None):
    """One `GET /api/comics` row (comic joined to one of its fmv rows)."""
    return {"id": comic_id, "title": title, "issue": issue, "year": year,
            "grade": grade, "fmv_low": low, "fmv_high": high}


class TestFetchInversions:
    def _get(self, rows):
        return patch("fmv_runner._get_json_or_warn", return_value=rows)

    def test_reports_the_motivating_pair(self, server_url):
        with self._get([_crow(812, 4.0, 35.0, 70.0), _crow(812, 7.0, 5.0, 45.0)]):
            got = fmv_runner.fetch_inversions(server_url)
        assert len(got) == 1
        f = got[0]
        assert (f["comic_id"], f["lower_grade"], f["higher_grade"]) == (812, 4.0, 7.0)
        assert (f["lower_low"], f["lower_high"]) == (35.0, 70.0)
        assert (f["higher_low"], f["higher_high"]) == (5.0, 45.0)

    def test_clean_table_reports_nothing(self, server_url):
        with self._get([_crow(1, 4.0, 30.0, 40.0), _crow(1, 7.0, 80.0, 100.0)]):
            assert fmv_runner.fetch_inversions(server_url) == []

    def test_groups_by_comic_id_not_title_issue_year(self, server_url):
        """A base cover and its Newsstand variant are separate comics rows
        sharing title/issue/year. They price differently and legitimately so —
        grouping on those fields would manufacture an inversion between them."""
        rows = [_crow(10, 9.0, 200.0, 240.0, title="Iron Man", issue="124", year=1979),
                _crow(11, 4.0, 20.0, 30.0, title="Iron Man", issue="124", year=1979)]
        with self._get(rows):
            assert fmv_runner.fetch_inversions(server_url) == []

    def test_unpriced_stub_rows_do_not_invert(self, server_url):
        with self._get([_crow(5, 4.0, 35.0, 70.0), _crow(5, 9.0, None, None)]):
            assert fmv_runner.fetch_inversions(server_url) == []

    def test_rows_without_a_grade_are_ignored(self, server_url):
        """A comics row with no fmv row at all LEFT JOINs to grade=None."""
        with self._get([_crow(7, None, None, None), _crow(7, 6.0, 10.0, 20.0)]):
            assert fmv_runner.fetch_inversions(server_url) == []

    def test_failed_read_returns_none_not_empty(self, server_url):
        """R11-shaped: a failed call must never render as 'no inversions'."""
        with patch("fmv_runner._get_json_or_warn",
                   return_value=fmv_runner._LOOKUP_FAILED):
            assert fmv_runner.fetch_inversions(server_url) is None

    def test_non_list_body_returns_none(self, server_url):
        with self._get({"unexpected": "shape"}):
            assert fmv_runner.fetch_inversions(server_url) is None


class TestRunInversionSweep:
    def test_missing_server_url_exits_1(self):
        with pytest.raises(SystemExit) as e:
            fmv_runner.run_inversion_sweep(server_url=None)
        assert e.value.code == 1

    def test_failed_read_exits_1_without_a_verdict(self, server_url, capsys):
        with patch("fmv_runner.fetch_inversions", return_value=None):
            with pytest.raises(SystemExit) as e:
                fmv_runner.run_inversion_sweep(server_url=server_url)
        assert e.value.code == 1
        assert "no verdict rendered" in capsys.readouterr().err

    def test_clean_sweep_reports_and_returns(self, server_url, capsys):
        with patch("fmv_runner.fetch_inversions", return_value=[]):
            fmv_runner.run_inversion_sweep(server_url=server_url)
        assert "No cross-grade FMV inversions found." in capsys.readouterr().out

    def test_findings_are_printed_with_both_bands(self, server_url, capsys):
        finding = {"comic_id": 812, "title": "X-Men", "issue": "83", "year": None,
                   "lower_grade": 4.0, "lower_low": 35.0, "lower_high": 70.0,
                   "higher_grade": 7.0, "higher_low": 5.0, "higher_high": 45.0}
        with patch("fmv_runner.fetch_inversions", return_value=[finding]):
            fmv_runner.run_inversion_sweep(server_url=server_url)
        out = capsys.readouterr().out
        assert "1 cross-grade FMV inversion(s)" in out
        assert "X-Men #83" in out
        assert "$35-70" in out and "$5-45" in out
        # The advisory contract must be stated wherever findings are shown.
        assert "no price was changed" in out


# ─── BUI-714: the CGC-proxy tier stays vintage-only (measured) ────────────────
#
# Both fixtures are real slab ladders, returned by ONE `include_graded` pass on
# the named book, measured 2026-08-09. `_slab`'s hardcoded ASM-50 title is inert
# here: `cgc_proxy_fmv` reads only (grade, price) — title filtering happens
# upstream in `_slab_comps_only` — so only the grades and prices below carry
# meaning.

# Invincible #2 (2003), the book BUI-714 was filed for. Nine slab comps,
# monotonic, well clear of the $400 value floor — and still refused, because a
# modern key's certified copies sit at 9.2+ while the raw copy we are bidding on
# is graded 8.0. Across all 8 modern books measured, 3 of 57 slab comps (5%)
# were at or below grade 8.5.
_INVINCIBLE_2_MODERN_LADDER = [
    _slab(550.0, 9.2),
    _slab(700.0, 9.6), _slab(761.0, 9.6), _slab(761.0, 9.6),
    _slab(800.0, 9.6), _slab(900.0, 9.6),
    _slab(1350.0, 9.8), _slab(1499.0, 9.8), _slab(2500.0, 9.8),
]

# Invincible #61 (2009). Monotonic and deep enough, and it DOES reach the target
# grade — this one is refused by the value floor instead ($261 < $400). The
# second-most-common refusal in the measurement, pinned so a future modern
# attempt cannot quietly lower the floor to gain coverage.
_INVINCIBLE_61_MODERN_LADDER = [
    _slab(200.0, 7.0),
    _slab(261.0, 9.2),
    _slab(400.0, 9.8), _slab(450.0, 9.8), _slab(474.95, 9.8),
    _slab(500.0, 9.8), _slab(550.0, 9.8),
]


class TestModernCgcProxyStaysRefused:
    """BUI-714 was closed as a measured no-ship. Two independent things have to
    stay true for that decision to hold, and each is pinned here because each
    is a plausible future edit:

    1. `_is_vintage` keeps refusing a modern year. Relaxing it is the literal
       change BUI-714 proposed.
    2. Even if someone DID relax it, the no-extrapolation guard still refuses
       the motivating book — so a modern extension is inert unless that money
       guard is ALSO relaxed. Do not relax it: the measurement found zero
       usable modern raw:slab calibration cells at or below grade 8.5, so a
       band published there would rest on an unmeasured factor.

    See docs/solutions/best-practices/modern-cgc-proxy-factor-is-unmeasurable.md
    """

    def test_gate_still_refuses_a_modern_year(self):
        assert fmv_runner._is_vintage({"input": {"year": 2003}}) is False
        assert fmv_runner._is_vintage({"input": {"year": 1999}}) is True

    def test_missing_year_still_fails_closed(self):
        """Four of the five live modern candidates (Invincible #2/#7/#10/#13)
        carry no `comics.year` at all — the gate must stay conservative."""
        assert fmv_runner._is_vintage({"input": {}}) is False

    def test_modern_ladder_refuses_the_grade_we_actually_bid(self):
        """The real Invincible #2 ladder + the real target grade (8.0) → None.
        This is the no-extrapolation guard, NOT the year gate and NOT the
        factor: no recalibration of the factor can make this book price."""
        assert fmv_math.cgc_proxy_fmv(
            _INVINCIBLE_2_MODERN_LADDER, target_grade=8.0) is None

    def test_the_same_ladder_does_price_inside_its_observed_range(self):
        """Guards against the test above passing for a boring reason (a broken
        fixture). The ladder is trustworthy and clears the value floor — it is
        specifically the 8.0 target, below every observed slab, that is
        refused."""
        priced = fmv_math.cgc_proxy_fmv(
            _INVINCIBLE_2_MODERN_LADDER, target_grade=9.6)
        assert priced is not None
        assert priced["cgc_proxy"] is True
        assert priced["confidence"] == fmv_math.CGC_PROXY_CONFIDENCE

    def test_every_live_modern_candidate_grade_is_refused(self):
        """The five candidates BUI-714 names (Invincible #2/#7/#10/#11/#13) are
        graded 7.5, 8.0, 8.0, 8.0 and 8.5. None is inside a modern slab ladder's
        observed range. (The wider live modern needs_manual population runs
        7.5-9.0; the 9.0 rows are cheap mid-run books the $400 floor refuses —
        see test_modern_ladder_under_the_value_floor_is_refused.)"""
        for grade in (7.5, 8.0, 8.5):
            assert fmv_math.cgc_proxy_fmv(
                _INVINCIBLE_2_MODERN_LADDER, target_grade=grade) is None, grade

    def test_modern_ladder_under_the_value_floor_is_refused(self):
        """A modern ladder that DOES reach the target grade is still refused
        when the slab price is under CGC_PROXY_MIN_SLAB_PRICE. Pins the second
        refusal reason so coverage can't be bought by lowering the floor."""
        assert fmv_math.cgc_proxy_fmv(
            _INVINCIBLE_61_MODERN_LADDER, target_grade=9.2) is None
        # Not refused for lack of a reachable price — the ladder resolves here.
        ladder = fmv_math.bucket_medians(_INVINCIBLE_61_MODERN_LADDER)
        counts = fmv_math.bucket_counts(_INVINCIBLE_61_MODERN_LADDER)
        slab, _ = fmv_math._cgc_ladder_price_and_clamp(ladder, 9.2, counts=counts)
        assert slab == 261.0
        assert slab < fmv_math.CGC_PROXY_MIN_SLAB_PRICE


class TestPrintTableCertifiedRows:
    """BUI-928 follow-up, kept for BUI-930: a row that never reached pricing
    carries `confidence: None`, and `_print_table`'s `:<12` format spec
    crashed on it during the live spike-batch probe, before any --brief line
    was emitted. The rows that can carry it changed; the crash must not come
    back."""

    def test_print_table_renders_a_graded_punt_row(self, capsys):
        row = {
            "input": {"title": "Batman", "issue": "227", "grade": 4.5},
            "fmv": {"flag_reason": "label_signature_series", "max_bid": None,
                    "n": 0, "confidence": None, "graded": True},
            "comp_count_total": 0, "queries_used": [], "db_row": None,
            "source": "fresh", "breaker_tripped": False,
        }
        fmv_runner._print_table([row])
        out = capsys.readouterr().out
        assert "label_signature_series" in out

    def test_print_table_renders_a_schema_mismatch_row(self, capsys):
        row = {
            "input": {"title": "Batman", "issue": "227", "grade": 4.5},
            "fmv": None,
            "comp_count_total": 0, "queries_used": [], "db_row": None,
            "source": "skipped_schema_mismatch", "breaker_tripped": False,
        }
        fmv_runner._print_table([row])
        out = capsys.readouterr().out
        assert "skip:schema" in out
        assert "skipped_schema_mismatch" in out


# ─── Graded (slab) pricing mode — BUI-930 ────────────────────────────────────

class TestCertifierSupportProbe:
    """Plan R29: ONE read decides whether this server can tell a slab price
    apart from a raw one, BEFORE any certified row is looked up, fetched or
    written. The discriminator is the mere PRESENCE of the `certifier` key —
    the BUI-777 `"variant" in r` pattern — because on a VALUE test an old
    server's silence is indistinguishable from a genuine raw `'none'`."""

    def _get(self, payload, status=200):
        resp = MagicMock()
        resp.json.return_value = payload
        resp.raise_for_status.return_value = None
        if status != 200:
            resp.raise_for_status.side_effect = (
                fmv_runner.requests.exceptions.HTTPError(response=resp))
            resp.status_code = status
        return MagicMock(return_value=resp)

    def test_rows_carrying_certifier_pass(self, server_url):
        with patch("fmv_runner.requests.get",
                   self._get([{"id": 1, "certifier": "none",
                                "fmv_bid_high": None}])):
            assert fmv_runner._probe_certifier_support(server_url) is True

    def test_a_null_certifier_still_proves_the_column_is_served(self, server_url):
        """`list_comics` LEFT-JOINs `fmv`, so a comic with no price row at all
        comes back with `certifier: null`. The KEY is the proof, not a value."""
        with patch("fmv_runner.requests.get",
                   self._get([{"id": 1, "certifier": None,
                                "fmv_bid_high": None}])):
            assert fmv_runner._probe_certifier_support(server_url) is True

    def test_rows_without_the_key_fail(self, server_url):
        with patch("fmv_runner.requests.get",
                   self._get([{"id": 1, "title": "X", "grade": 9.0}])):
            assert fmv_runner._probe_certifier_support(server_url) is False

    def test_an_empty_list_fails_closed(self, server_url):
        """Inconclusive, not reassuring: a server with no comics on file
        cannot demonstrate its own schema, and "don't know" is not "yes" on
        the one check standing between a slab price and the raw row."""
        with patch("fmv_runner.requests.get", self._get([])):
            assert fmv_runner._probe_certifier_support(server_url) is False

    def test_a_failed_read_fails_closed(self, server_url):
        with patch("fmv_runner.requests.get",
                   side_effect=fmv_runner.requests.RequestException("boom")):
            assert fmv_runner._probe_certifier_support(server_url) is False

    def test_a_non_list_body_fails_closed(self, server_url):
        with patch("fmv_runner.requests.get",
                   self._get({"detail": "nope"})):
            assert fmv_runner._probe_certifier_support(server_url) is False

    def test_it_narrows_by_grade_first_then_falls_back(self, server_url):
        """The narrow query is a few dozen rows against the whole table; the
        unfiltered one is the only query guaranteed to answer if the table
        holds anything at all."""
        calls = []

        def _get(url, params=None, timeout=None):
            calls.append(params)
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = ([] if params.get("grade") is not None
                                      else [{"id": 1, "certifier": "none",
                                             "fmv_bid_high": None}])
            return resp

        with patch("fmv_runner.requests.get", _get):
            assert fmv_runner._probe_certifier_support(server_url,
                                                       grade=9.8) is True
        assert calls == [{"grade": 9.8}, {}]


class TestProbeFailureRefusesEveryCertifiedRow:
    def _batch(self):
        return [
            {"item_id": "1", "title": "Slab", "issue": "1", "year": 1990,
             "grade": 9.0, "certifier": "cgc"},
            {"item_id": "2", "title": "Raw", "issue": "1", "year": 1990,
             "grade": 9.0},
        ]

    def test_zero_fetch_zero_post_and_no_lookup_for_the_certified_row(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(self._batch()))
        out_path = tmp_path / "out.json"
        fetch_mock = MagicMock(return_value=[
            {"input": {"_req_id": 1, "title": "Raw", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "2"},
             "comps": [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]],
             "queries_used": [{"tier": "base", "cached": False}]},
        ])
        upsert_mock = MagicMock(return_value={"comic_id": 99, "fmv_id": 5})
        lookup_mock = MagicMock(return_value=[])
        with patch("fmv_runner._fetch_comps", fetch_mock), \
             patch("fmv_runner._upsert_fmv", upsert_mock), \
             patch("fmv_runner._db_lookup_by_identity", lookup_mock), \
             patch("fmv_runner._probe_certifier_support", return_value=False):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        out = json.loads(out_path.read_text())

        slab_row = out[0]
        assert slab_row["source"] == "skipped_schema_mismatch"
        assert slab_row["fmv"] is None
        assert slab_row["db_row"] is None

        # ZERO fetch for it, ZERO upsert for it, and ZERO lookups about it.
        sent = fetch_mock.call_args.args[0]
        assert [b["title"] for b in sent] == ["Raw"]
        assert upsert_mock.call_count == 1
        assert upsert_mock.call_args.args[1]["title"] == "Raw"
        assert all(c.kwargs.get("title") != "Slab"
                   for c in lookup_mock.call_args_list)

        # The raw book in the same batch prices normally.
        assert out[1]["source"] == "fresh"
        assert out[1]["comic_id"] == 99

        err = capsys.readouterr().err
        assert "certifier" in err and "deploy" in err.lower()

    def test_the_probe_is_not_run_at_all_for_an_all_raw_batch(
            self, tmp_path, server_url):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps([self._batch()[1]]))
        probe = MagicMock(return_value=True)
        with patch("fmv_runner._fetch_comps", return_value=[
                    {"input": {"_req_id": 0, "title": "Raw", "issue": "1",
                               "year": 1990, "grade": 9.0, "item_id": "2"},
                     "comps": [_make_comp(p, 9.0) for p in [50, 55, 60]],
                     "queries_used": [{"tier": "base"}]}]), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 1, "fmv_id": 2}), \
             patch("fmv_runner._probe_certifier_support", probe):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        probe.assert_not_called()


class TestGradedPoolMerge:
    """The live + ledger merge `_compute_graded_one` does before the math."""

    def test_duplicate_product_id_counts_once_and_live_wins(self):
        live = [_make_slab_comp(1000, 9.4, "dup", sold_date="2026-09-01")]
        ledger = [{"product_id": "dup", "price": 400, "grade": 9.4,
                   "first_seen_at": "2026-01-01"},
                  {"product_id": "other", "price": 1100, "grade": 9.4,
                   "sold_date": "2026-08-20"}]
        pool = fmv_runner._merge_slab_pool(live, ledger)
        assert len(pool) == 2
        assert sorted(c["price"] for c in pool) == [1000.0, 1100.0]

    def test_a_comp_without_a_product_id_is_kept(self):
        live = [{"price": 1000, "grade": 9.4, "sold_date": "2026-09-01"},
                {"price": 1100, "grade": 9.4, "sold_date": "2026-09-02"}]
        assert len(fmv_runner._merge_slab_pool(live, [])) == 2

    def test_unusable_prices_and_grades_are_dropped(self):
        live = [{"product_id": "a", "price": None, "grade": 9.4},
                {"product_id": "b", "price": 100, "grade": None},
                {"product_id": "c", "price": True, "grade": 9.4},
                {"product_id": "d", "price": 900, "grade": 9.4}]
        pool = fmv_runner._merge_slab_pool(live, [])
        assert [c["product_id"] for c in pool] == ["d"]

    def test_the_pool_projection_drops_ledger_bookkeeping(self):
        ledger = [{"product_id": "x", "price": 900, "grade": 9.4,
                   "sold_date": "2026-09-01", "seen_count": 4,
                   "conflict_count": 1, "provenance": "live"}]
        pool = fmv_runner._merge_slab_pool([], ledger)
        assert "seen_count" not in pool[0]
        assert "conflict_count" not in pool[0]

    def test_dropped_ids_skips_the_matching_ledger_row(self):
        # BUI-946
        ledger = [{"product_id": "bad", "price": 50, "grade": 9.4,
                   "sold_date": "2026-09-01"},
                  {"product_id": "good", "price": 1000, "grade": 9.4,
                   "sold_date": "2026-09-01"}]
        pool = fmv_runner._merge_slab_pool([], ledger, dropped_ids={"bad"})
        assert [c["product_id"] for c in pool] == ["good"]

    def test_dropped_ids_never_removes_a_live_comp(self):
        # BUI-946: a live comp sharing a dropped id was never appended to
        # `live` by fetch_book_comps in the first place (the guard drops it
        # before returning), so dropped_ids can only ever thin the LEDGER
        # side — this pins that dropped_ids is not applied to `live` too.
        live = [_make_slab_comp(1000, 9.4, "same-id")]
        ledger = [{"product_id": "same-id", "price": 400, "grade": 9.4,
                   "sold_date": "2026-01-01"}]
        pool = fmv_runner._merge_slab_pool(live, ledger, dropped_ids={"same-id"})
        assert len(pool) == 1
        assert pool[0]["price"] == 1000.0

    def test_dropped_ids_compares_as_strings(self):
        # BUI-946 adversarial case: an int product_id on one side and a str
        # on the other must still match — the same normalization the
        # existing dedupe key uses.
        ledger = [{"product_id": 12345, "price": 50, "grade": 9.4,
                   "sold_date": "2026-09-01"}]
        pool = fmv_runner._merge_slab_pool([], ledger, dropped_ids={"12345"})
        assert pool == []

    def test_dropped_ids_defaults_to_no_filtering(self):
        # BUI-946: every existing caller (no dropped_ids kwarg) reproduces
        # the pre-BUI-946 unfiltered merge exactly.
        ledger = [{"product_id": "x", "price": 900, "grade": 9.4,
                   "sold_date": "2026-09-01"}]
        assert fmv_runner._merge_slab_pool([], ledger) == \
            fmv_runner._merge_slab_pool([], ledger, dropped_ids=None)


class TestIdentityAwareDedupe:
    """BUI-936: a cross-provider duplicate — different `product_id`, same
    grade/price/sold-date/title — collapses to ONE comp in the slab merge.

    `_merge_slab_pool`'s pre-existing `product_id` dedupe (`TestGradedPoolMerge`
    above) can't catch this: two providers scraping the SAME eBay listing can
    each report a different `product_id` for it (see `_comp_identity_key`'s
    docstring). These tests exercise the second, identity-keyed pass added on
    top of it.
    """

    def test_a_cross_provider_duplicate_collapses_to_one_comp(self):
        live = [{"product_id": "ebay-itm-111",
                 "title": "CGC 9.4 Amazing Spider-Man 300", "price": 1200,
                 "grade": 9.4, "sold_date": "2026-08-01",
                 "certifier": "cgc", "label": "universal"}]
        ledger = [{"product_id": "serp-999888",
                   "title": "CGC 9.4 Amazing Spider-Man 300", "price": 1200,
                   "grade": 9.4, "sold_date": "2026-08-01",
                   "certifier": "cgc", "label": "universal"}]
        pool = fmv_runner._merge_slab_pool(live, ledger)
        assert len(pool) == 1
        # LIVE WINS, same direction as the product_id-keyed dedupe.
        assert pool[0]["product_id"] == "ebay-itm-111"

    def test_title_case_and_whitespace_differences_still_match(self):
        live = [{"product_id": "a",
                 "title": "  CGC 9.4  Amazing Spider-Man 300 ",
                 "price": 1200, "grade": 9.4, "sold_date": "2026-08-01"}]
        ledger = [{"product_id": "b",
                   "title": "cgc 9.4 amazing spider-man 300",
                   "price": 1200, "grade": 9.4, "sold_date": "2026-08-01"}]
        pool = fmv_runner._merge_slab_pool(live, ledger)
        assert len(pool) == 1

    def test_two_different_sales_sharing_price_grade_and_date_are_kept(self):
        # The adversarial boundary the ticket calls out: a price+grade+date
        # match alone must NOT collapse two genuinely different sales — here
        # a base copy and a newsstand copy that happened to sell for the same
        # price on the same day. Distinct titles keep them apart.
        live = [{"product_id": "a", "title": "CGC 9.4 Amazing Spider-Man 300",
                 "price": 1200, "grade": 9.4, "sold_date": "2026-08-01"}]
        ledger = [{"product_id": "b",
                   "title": "CGC 9.4 Amazing Spider-Man 300 Newsstand",
                   "price": 1200, "grade": 9.4, "sold_date": "2026-08-01"}]
        pool = fmv_runner._merge_slab_pool(live, ledger)
        assert len(pool) == 2

    def test_a_missing_title_is_not_force_matched(self):
        # Conservative default: with no title on either side the identity
        # key can't be built at all, so two comps that coincidentally share
        # price+grade+date are kept rather than risk a false collapse.
        live = [{"product_id": "a", "price": 1200, "grade": 9.4,
                 "sold_date": "2026-08-01"}]
        ledger = [{"product_id": "b", "price": 1200, "grade": 9.4,
                   "sold_date": "2026-08-01"}]
        pool = fmv_runner._merge_slab_pool(live, ledger)
        assert len(pool) == 2

    def test_a_different_sold_date_is_not_force_matched(self):
        live = [{"product_id": "a", "title": "CGC 9.4 Amazing Spider-Man 300",
                 "price": 1200, "grade": 9.4, "sold_date": "2026-08-01"}]
        ledger = [{"product_id": "b",
                   "title": "CGC 9.4 Amazing Spider-Man 300",
                   "price": 1200, "grade": 9.4, "sold_date": "2026-08-15"}]
        pool = fmv_runner._merge_slab_pool(live, ledger)
        assert len(pool) == 2


class TestGradedAsOf:
    """The one thing `_pin_graded_as_of` must not be allowed to hide."""

    def test_the_real_helper_reads_todays_calendar_date(self):
        assert _REAL_GRADED_AS_OF() == date.today()


class TestGradedLedgerAdvisoryEffectiveNFloor:
    """BUI-936: `_graded_ledger_advisory`'s depth floor gates on the SAME
    weighted, identity-aware effective-n notion `graded_fmv`'s exact tier
    prices off (`fmv_math.graded_pool` + `fmv_math.bucket_effective_n`), not
    raw ledger row count.
    """

    def _row(self, product_id, *, price, sold_date, grade=9.4):
        return {"product_id": product_id, "title": f"CGC {grade} comic {price}",
                "price": price, "grade": grade, "sold_date": sold_date,
                "certifier": "cgc", "label": "universal", "comic_id": 77}

    def _inp(self):
        return {"title": "Fantastic Four", "issue": "46", "year": 1961}

    def test_three_stale_rows_clear_row_count_but_not_effective_n(self):
        # Aged against the pinned as_of (2026-09-21, BUI-948): the newest of
        # the three is 20 days old and weighs 1.0; the other two are 91-365
        # days old, at fmv_math.GRADED_STALE_WEIGHT (0.5) each — effective
        # n = 2.0, under LEDGER_ADVISORY_MIN_POOL (3), even though the raw row
        # count (3) would have cleared the pre-BUI-936 floor.
        rows = [
            self._row("p1", price=1000, sold_date="2026-09-01"),
            self._row("p2", price=1050, sold_date="2026-02-01"),
            self._row("p3", price=1100, sold_date="2026-01-01"),
        ]
        with patch("fmv_runner._fetch_ledger_comps", return_value=rows):
            out = fmv_runner._graded_ledger_advisory(
                "http://test-server", inp=self._inp(), target_grade=9.4,
                certifier="cgc", label="universal", page_quality=None)
        assert out is None

    def test_a_pool_with_effective_n_at_the_floor_still_prices(self):
        # Non-vacuity: two full-weight (fresh) rows plus two half-weight
        # (stale) rows reach effective n == 3 and price — proving the None
        # above is the floor refusing a thin pool, not a broken pool always
        # refusing.
        rows = [
            self._row("p1", price=1000, sold_date="2026-09-01"),
            self._row("p2", price=1050, sold_date="2026-08-25"),
            self._row("p3", price=1100, sold_date="2026-02-01"),
            self._row("p4", price=1150, sold_date="2026-01-01"),
        ]
        with patch("fmv_runner._fetch_ledger_comps", return_value=rows):
            out = fmv_runner._graded_ledger_advisory(
                "http://test-server", inp=self._inp(), target_grade=9.4,
                certifier="cgc", label="universal", page_quality=None)
        assert out is not None
        assert out["fmv"]["max_bid"] is None
        assert out["fmv"]["fmv_high"] is not None

    def test_a_cross_provider_duplicate_lowers_effective_n_below_the_floor(self):
        # BUI-936's two fixes compound: without the identity dedupe, this
        # pool's raw weighted sum would be 3.0 (three FRESH rows, each
        # weight 1.0) and would clear the floor on effective n alone — but
        # p3 is a duplicate of p2 (same price/grade/date/title, a different
        # product_id, as if a second provider reported the same sale).
        # Deduped down to 2 genuine sales, effective n is 2.0, under the
        # floor.
        rows = [
            self._row("p1", price=1000, sold_date="2026-09-01"),
            self._row("p2", price=1050, sold_date="2026-08-15"),
            self._row("p3", price=1050, sold_date="2026-08-15"),  # dup of p2
        ]
        with patch("fmv_runner._fetch_ledger_comps", return_value=rows):
            out = fmv_runner._graded_ledger_advisory(
                "http://test-server", inp=self._inp(), target_grade=9.4,
                certifier="cgc", label="universal", page_quality=None)
        assert out is None


class TestGradedLedgerRead:
    """`_fetch_ledger_comps` is the ONE function in apps/fmv allowed to GET
    the comps ledger (the AST tripwire in the overlay's test_fmv_history.py
    enforces it), so the slab read goes through it too."""

    def _rows(self):
        return [
            {"product_id": "a", "price": 1000, "grade": 9.4,
             "certifier": "cgc", "label": "universal"},
            {"product_id": "b", "price": 400, "grade": 9.4,
             "certifier": "cbcs", "label": "universal"},
            {"product_id": "c", "price": 3000, "grade": 9.4,
             "certifier": "cgc", "label": "signature_series"},
            {"product_id": "d", "price": 900, "grade": 9.4},
        ]

    def test_slab_pool_is_filtered_to_one_certifier_and_label(self, server_url):
        with patch("fmv_runner._get_json_or_warn", return_value=self._rows()):
            rows = fmv_runner._fetch_ledger_comps(
                server_url, title="X", issue="1", year=1990, pool="slab",
                certifier="cgc", label="universal")
        assert [r["product_id"] for r in rows] == ["a"]

    def test_a_row_missing_the_key_is_dropped_from_a_slab_read(self, server_url):
        """Fail-closed in the expensive direction: an unkeyed `pool='slab'`
        row could be a CBCS sale about to be priced into a CGC ladder."""
        with patch("fmv_runner._get_json_or_warn", return_value=self._rows()):
            rows = fmv_runner._fetch_ledger_comps(
                server_url, title="X", issue="1", year=1990, pool="slab",
                certifier="cgc", label="universal")
        assert all(r["product_id"] != "d" for r in rows)

    def test_the_raw_read_is_unchanged(self, server_url):
        captured = {}

        def _fake(url, *, params, **kw):
            captured.update(params)
            return self._rows()

        with patch("fmv_runner._get_json_or_warn", _fake):
            rows = fmv_runner._fetch_ledger_comps(
                server_url, title="X", issue="1", year=1990)
        assert captured["pool"] == "raw"
        assert len(rows) == 4          # no certifier/label filtering at all


class TestGradedPersistence:
    def _fmv(self, **over):
        fmv = fmv_math.graded_punt("no_certifier_pool", certifier="cgc",
                                   label="universal")
        fmv.update(over)
        return fmv

    def test_upsert_body_carries_the_identity_and_basis(self, server_url):
        fmv = self._fmv(flag_reason=None, fmv_low=1000, fmv_high=1200,
                        n=3, pricing_basis="ladder")
        with patch("fmv_runner._post_json",
                   return_value={"comic_id": 1, "fmv_id": 2,
                                 "certifier": "cgc"}) as post:
            fmv_runner._upsert_fmv(server_url,
                                   {"title": "X", "issue": "1", "grade": 9.4},
                                   fmv)
        body = post.call_args.args[1]
        assert body["certifier"] == "cgc"
        assert body["label"] == "universal"
        assert body["pricing_basis"] == "ladder"

    def test_a_raw_upsert_body_sends_none_of_the_three(self, server_url):
        """The raw path must not move. The server's own contract is that an
        absent certifier MEANS raw, and it DERIVES `pricing_basis` from the
        notes when the field is omitted — sending our own would override that
        derivation with a duplicate of it."""
        raw = fmv_math.compute_fmv(
            [{"price": p, "grade": 9.0, "product_id": str(p)}
             for p in (50, 55, 60, 65, 70)], target_grade=9.0)
        with patch("fmv_runner._post_json",
                   return_value={"comic_id": 1, "fmv_id": 2}) as post:
            fmv_runner._upsert_fmv(server_url,
                                   {"title": "X", "issue": "1", "grade": 9.0},
                                   raw)
        body = post.call_args.args[1]
        assert "certifier" not in body
        assert "label" not in body
        assert "pricing_basis" not in body

    def test_a_missing_certifier_echo_refuses_to_link_the_row(self, server_url):
        """The SECOND check, never the gate. Reaching it means the probe
        passed and the server then failed to echo, which is not a state this
        code can reason about — so it refuses to hand back ids a slab bid
        could be linked to."""
        fmv = self._fmv(flag_reason=None, fmv_low=1000, fmv_high=1200)
        with patch("fmv_runner._post_json",
                   return_value={"comic_id": 1, "fmv_id": 2}):
            with pytest.raises(fmv_runner._UpsertRejected) as exc:
                fmv_runner._upsert_fmv(
                    server_url, {"title": "X", "issue": "1", "grade": 9.4}, fmv)
        assert "certifier" in str(exc.value)

    def test_a_wrong_certifier_echo_also_refuses(self, server_url):
        fmv = self._fmv(flag_reason=None, fmv_low=1000, fmv_high=1200)
        with patch("fmv_runner._post_json",
                   return_value={"comic_id": 1, "fmv_id": 2,
                                 "certifier": "none"}):
            with pytest.raises(fmv_runner._UpsertRejected):
                fmv_runner._upsert_fmv(
                    server_url, {"title": "X", "issue": "1", "grade": 9.4}, fmv)


class TestGradedCacheHit:
    """The stored-label collapse trap: `_confidence_to_db_label` writes LOW
    and MEDIUM-LOW alike as 'low', so the stored confidence cannot carry the
    0.60 signal back. `pricing_basis` is the column that can."""

    def test_a_ladder_row_reproduces_low_and_the_sixty_percent_cap(self):
        row = {"fmv_low": 1000, "fmv_high": 1200, "fmv_comps": 5,
               "fmv_confidence": "low", "fmv_notes": "window=n/a | basis=ladder",
               "certifier": "cgc", "label": "universal",
               "pricing_basis": "ladder"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["confidence"] == "LOW"
        assert out["bid_factor"] == 0.60
        assert out["max_bid"] == fmv_math.clean_round(1200 * 0.60)
        assert out["graded"] is True
        assert out["certifier"] == "cgc"
        assert out["pricing_basis"] == "ladder"

    def test_a_ladder_row_is_not_rescued_by_a_reworded_note(self):
        """BUI-769's lesson: a notes prefix fails OPEN on a reword. The column
        holds even when the note says nothing at all."""
        row = {"fmv_low": 1000, "fmv_high": 1200, "fmv_comps": 5,
               "fmv_confidence": "low", "fmv_notes": "hand-adjusted, see thread",
               "certifier": "cgc", "label": "universal",
               "pricing_basis": "ladder"}
        assert fmv_runner._fmv_from_db_row(row)["bid_factor"] == 0.60

    def test_a_direct_graded_row_keeps_the_full_factor(self):
        row = {"fmv_low": 1000, "fmv_high": 1200, "fmv_comps": 5,
               "fmv_confidence": "medium", "fmv_notes": "window=n/a",
               "certifier": "cgc", "label": "universal",
               "pricing_basis": "direct"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["bid_factor"] == fmv_math.BASE_BID_FACTOR

    def test_a_raw_interpolated_row_with_no_column_still_bids_sixty(self):
        """The fallback the column does not replace: a row written before
        `pricing_basis` existed carries only the BUI-306 notes token."""
        row = {"fmv_low": 180, "fmv_high": 180, "fmv_comps": 4,
               "fmv_confidence": "low",
               "fmv_notes": ("window=±2.0 | cv=n/a | label=LOW | "
                             "interpolated=grade 5→9 (median $50→$310); "
                             "confidence reduced")}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["interpolated"] is True
        assert out["bid_factor"] == 0.60
        assert out["max_bid"] == fmv_math.clean_round(180 * 0.60)
        assert out["graded"] is False

    def test_the_interpolated_basis_column_restores_it_too(self):
        row = {"fmv_low": 180, "fmv_high": 180, "fmv_comps": 4,
               "fmv_confidence": "low", "fmv_notes": "window=±2.0",
               "pricing_basis": "interpolated"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["interpolated"] is True
        assert out["bid_factor"] == 0.60

    def test_a_raw_row_with_no_identity_columns_is_unchanged(self):
        row = {"fmv_low": 100, "fmv_high": 120, "fmv_comps": 6,
               "fmv_confidence": "high", "fmv_notes": "window=±0.5"}
        out = fmv_runner._fmv_from_db_row(row)
        assert out["graded"] is False
        assert out["certifier"] == "none"
        assert out["bid_factor"] == fmv_math.BASE_BID_FACTOR


class TestHandPricedGuardIsCertifierAware:
    """A hand-priced RAW 9.6 and a cgc 9.6 are two different rows now. Each
    must protect itself and neither must protect the other."""

    def _rows(self):
        return [
            {"title": "X-Men", "issue": "1", "grade": 9.6, "variant": None,
             "certifier": "none", "label": "universal",
             "fmv_provenance": "hand", "fmv_notes": "hand § raw"},
            {"title": "X-Men", "issue": "1", "grade": 9.6, "variant": None,
             "certifier": "cgc", "label": "universal",
             "fmv_provenance": "machine", "fmv_notes": "basis=direct"},
        ]

    def _lookup(self, server_url, **kw):
        with patch("fmv_runner._get_json_or_warn", return_value=self._rows()):
            return fmv_runner._db_lookup_by_identity(
                server_url, title="X-Men", issue="1", grade=9.6,
                variant=None, **kw)

    def test_a_certified_lookup_never_sees_the_raw_hand_priced_row(
            self, server_url, real_identity_lookup):
        rows = self._lookup(server_url, certifier="cgc", label="universal")
        assert [r["certifier"] for r in rows] == ["cgc"]

    def test_a_raw_lookup_never_sees_the_slab_row(self, server_url,
                                                  real_identity_lookup):
        rows = self._lookup(server_url)
        assert [r["certifier"] for r in rows] == ["none"]

    def test_a_certified_lookup_names_the_certifier_in_the_query(
            self, server_url, real_identity_lookup):
        captured = {}

        def _fake(url, *, params, **kw):
            captured.update(params)
            return []

        with patch("fmv_runner._get_json_or_warn", _fake):
            fmv_runner._db_lookup_by_identity(
                server_url, title="X-Men", issue="1", grade=9.6, variant=None,
                certifier="cgc", label="universal")
        assert captured["certifier"] == "cgc"

    def test_a_raw_lookup_sends_no_certifier_param(self, server_url,
                                                   real_identity_lookup):
        captured = {}

        def _fake(url, *, params, **kw):
            captured.update(params)
            return []

        with patch("fmv_runner._get_json_or_warn", _fake):
            fmv_runner._db_lookup_by_identity(
                server_url, title="X-Men", issue="1", grade=9.6, variant=None)
        assert "certifier" not in captured

    def test_rows_from_an_old_server_are_matched_not_dropped(
            self, server_url, real_identity_lookup):
        """BUI-777's deploy-skew rule, copied: a row that does not CARRY the
        key came from a server that cannot answer the question. Reading that
        silence as `'none'` would make a certified book match NOTHING, and a
        book with an empty candidate set RECOMPUTES — so a hand-priced row
        would go from protected to overwritten by a version skew alone."""
        old_rows = [{"title": "X-Men", "issue": "1", "grade": 9.6,
                     "variant": None, "fmv_provenance": "hand",
                     "fmv_notes": "hand § raw"}]
        with patch("fmv_runner._get_json_or_warn", return_value=old_rows):
            rows = fmv_runner._db_lookup_by_identity(
                server_url, title="X-Men", issue="1", grade=9.6, variant=None)
        assert len(rows) == 1


class TestGradedRunEndToEnd:
    """`run` -> `_compute_graded_one` -> upsert, with the fetch faked."""

    def _slab_result(self, req_id=0, **over):
        result = {
            "input": {"_req_id": req_id, "title": "Batman", "issue": "227",
                      "year": 1974, "grade": 4.5, "item_id": "1",
                      "certifier": "cgc"},
            "comps": [],
            "slab_comps": [
                _make_slab_comp(700, 4.5, "e0", sold_date="2026-09-01"),
                _make_slab_comp(900, 4.0, "e1", sold_date="2026-08-20"),
                _make_slab_comp(1400, 5.5, "e2", sold_date="2026-08-10"),
                _make_slab_comp(1500, 6.0, "e3", sold_date="2026-08-05"),
            ],
            "queries_used": [{"tier": "base", "cached": False}],
            "printing_dropped": 2, "printing_unverified": 1,
        }
        result.update(over)
        return result

    def _book(self, **over):
        book = {"item_id": "1", "title": "Batman", "issue": "227",
                "year": 1974, "grade": 4.5, "certifier": "cgc"}
        book.update(over)
        return book

    def _run(self, book, result, tmp_path, server_url, ledger=None,
             upsert=None):
        batch_path = tmp_path / "b.json"
        batch_path.write_text(json.dumps([book]))
        out_path = tmp_path / "o.json"
        upsert_mock = upsert or MagicMock(
            return_value={"comic_id": 42, "fmv_id": 7, "certifier": "cgc"})
        post_comps = MagicMock(return_value=True)
        with patch("fmv_runner._fetch_comps",
                   return_value=([result] if result else [])), \
             patch("fmv_runner._upsert_fmv", upsert_mock), \
             patch("fmv_runner._post_comps", post_comps), \
             patch("fmv_runner._fetch_ledger_comps", return_value=ledger or []), \
             patch("fmv_runner._probe_certifier_support", return_value=True):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        return json.loads(out_path.read_text())[0], upsert_mock, post_comps

    def test_the_lone_exact_sale_is_not_the_price(self, tmp_path, server_url):
        row, upsert, _ = self._run(self._book(), self._slab_result(),
                                   tmp_path, server_url)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "ladder"
        assert fmv["fmv_high"] != 700
        assert fmv["bid_factor"] == 0.60
        assert row["comic_id"] == 42
        # The persisted notes name the sale that was seen and rejected, so an
        # auditor can tell the guard RAN rather than assume it.
        persisted = fmv_runner._build_notes(upsert.call_args.args[2])
        assert "$700" in persisted
        assert "NOT used as the price" in persisted
        assert "basis=ladder" in persisted
        assert "certifier=cgc" in persisted

    def _bracketed_slab_result(self):
        """BUI-952: the base fixture with ONE number moved — the 4.5 sale at
        $1,000 instead of $700, i.e. inside the $900 (4.0) / $1,400 (5.5)
        bracket instead of below it. Everything else is identical, so a diff
        between this test and `test_the_lone_exact_sale_is_not_the_price`
        above is exactly the rule."""
        return self._slab_result(slab_comps=[
            _make_slab_comp(1000, 4.5, "e0", sold_date="2026-09-01"),
            _make_slab_comp(900, 4.0, "e1", sold_date="2026-08-20"),
            _make_slab_comp(1400, 5.5, "e2", sold_date="2026-08-10"),
            _make_slab_comp(1500, 6.0, "e3", sold_date="2026-08-05"),
        ])

    def test_a_bracketed_lone_sale_prices_at_the_sale(
            self, tmp_path, server_url):
        row, upsert, _ = self._run(self._book(), self._bracketed_slab_result(),
                                   tmp_path, server_url)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "lone_sale"
        assert fmv["bid_high"] == fmv["median"] == 1000
        # BUI-1242: published band is the sale +/-15%; the bid rides 1000.
        assert (fmv["fmv_low"], fmv["fmv_high"]) == (850, 1150)
        assert upsert.call_args.args[2]["bid_high"] == 1000
        assert fmv["bid_factor"] == 0.70
        assert fmv["max_bid"] == fmv_math.clean_round(1000 * 0.70)
        # The basis rides the brief line, which is what Step 4/5 of
        # /comic:buy read and what a cache hit reproduces the haircut from.
        assert fmv_runner._brief_row(row)["pricing_basis"] == "lone_sale"
        # ...and the basis is POSTED, not left to the server's notes-token
        # derivation, which knows nothing about this tier.
        assert upsert.call_args.args[2]["pricing_basis"] == "lone_sale"

        persisted = fmv_runner._build_notes(upsert.call_args.args[2])
        assert "basis=lone_sale" in persisted
        assert "lone_sale=$1000 bracket $900-$1400" in persisted
        assert "rungs 4→5.5" in persisted
        assert "IS the price" in persisted

    def test_a_cached_lone_sale_row_keeps_its_seventy_percent_cap(self):
        """The stored-label collapse trap (BUI-930's reason for the column):
        `fmv_confidence` persists as a bare 'low', so a cache hit must read
        `pricing_basis` to know this row is capped at 0.70 and its confidence
        is LOW by the tier rather than earned."""
        cached = fmv_runner._fmv_from_db_row(
            {"fmv_low": 1000, "fmv_high": 1000, "fmv_comps": 1,
             "fmv_confidence": "low",
             "fmv_notes": "window=n/a | certifier=cgc | label=universal "
                          "| basis=lone_sale",
             "pricing_basis": "lone_sale", "certifier": "cgc",
             "label": "universal"})
        assert cached["confidence"] == "LOW"
        assert cached["bid_factor"] == 0.70
        assert cached["max_bid"] == fmv_math.clean_round(1000 * 0.70)

    def test_ledger_comps_join_the_pool(self, tmp_path, server_url):
        """A second 4.5 sale from the ledger lifts the exact bucket to
        effective n 2 and flips the book from `ladder` to `direct`."""
        ledger = [{"product_id": "L1", "price": 760, "grade": 4.5,
                   "sold_date": "2026-08-25", "certifier": "cgc",
                   "label": "universal", "page_quality": "unknown"}]
        row, _, _ = self._run(self._book(), self._slab_result(), tmp_path,
                              server_url, ledger=ledger)
        assert row["fmv"]["pricing_basis"] == "direct"
        assert row["fmv"]["exact_effective_n"] == 2.0

    def test_ledger_row_sharing_a_dropped_product_id_is_excluded(
            self, tmp_path, server_url):
        """BUI-946: a ledger comp whose product_id the live fetch's guards
        just excluded must NOT join the pool — the exact defect this ticket
        fixes (a stored pre-guard copy re-admitting the same listing).
        Mirrors test_ledger_comps_join_the_pool's shape (a would-be second
        4.5 sale) but this one must NOT flip the book to `direct`."""
        ledger = [{"product_id": "L1", "price": 760, "grade": 4.5,
                   "sold_date": "2026-08-25", "certifier": "cgc",
                   "label": "universal", "page_quality": "unknown"}]
        result = self._slab_result(
            graded_identity_dropped_ids=[{"product_id": "L1", "code": "cross_title"}])
        row, upsert, _ = self._run(self._book(), result, tmp_path, server_url,
                                   ledger=ledger)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "ladder"
        assert fmv["exact_effective_n"] == 1.0
        assert fmv["ledger_dropped"] == 1
        persisted = fmv_runner._build_notes(upsert.call_args.args[2])
        assert "ledger_dropped=1" in persisted

    def test_ledger_row_with_an_unrelated_product_id_is_kept(
            self, tmp_path, server_url):
        """The flip side: a dropped id that does NOT match any ledger row's
        product_id changes nothing — same outcome as
        test_ledger_comps_join_the_pool, plus ledger_dropped==0 and no
        ledger_dropped= note token (falsy-gated)."""
        ledger = [{"product_id": "L1", "price": 760, "grade": 4.5,
                   "sold_date": "2026-08-25", "certifier": "cgc",
                   "label": "universal", "page_quality": "unknown"}]
        result = self._slab_result(
            graded_identity_dropped_ids=[{"product_id": "some-other-id",
                                          "code": "store_variant"}])
        row, upsert, _ = self._run(self._book(), result, tmp_path, server_url,
                                   ledger=ledger)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "direct"
        assert fmv["exact_effective_n"] == 2.0
        assert fmv["ledger_dropped"] == 0
        persisted = fmv_runner._build_notes(upsert.call_args.args[2])
        assert "ledger_dropped=" not in persisted

    def test_missing_graded_identity_dropped_ids_key_is_tolerated(
            self, tmp_path, server_url):
        """An older `ebay-sold-comps` binary predates BUI-946 and never sets
        this key at all — comic-fmv must not crash, and must fall back to
        the pre-BUI-946 unfiltered merge (a ledger row just joins, exactly
        like test_ledger_comps_join_the_pool)."""
        ledger = [{"product_id": "L1", "price": 760, "grade": 4.5,
                   "sold_date": "2026-08-25", "certifier": "cgc",
                   "label": "universal", "page_quality": "unknown"}]
        result = self._slab_result()
        assert "graded_identity_dropped_ids" not in result
        row, _, _ = self._run(self._book(), result, tmp_path, server_url,
                              ledger=ledger)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "direct"
        assert fmv["exact_effective_n"] == 2.0
        assert fmv["ledger_dropped"] == 0

    def test_only_the_live_slab_comps_are_archived(self, tmp_path, server_url):
        ledger = [{"product_id": "L1", "price": 760, "grade": 4.5,
                   "sold_date": "2026-08-25", "certifier": "cgc",
                   "label": "universal"}]
        _, _, post_comps = self._run(self._book(), self._slab_result(),
                                     tmp_path, server_url, ledger=ledger)
        raw_arg, slab_arg = post_comps.call_args.args[2:4]
        assert raw_arg == []
        assert [c["product_id"] for c in slab_arg] == ["e0", "e1", "e2", "e3"]

    def test_a_comp_of_another_certifier_never_enters_the_pool(
            self, tmp_path, server_url):
        result = self._slab_result()
        result["slab_comps"].append(
            _make_slab_comp(99999, 4.5, "cbcs1", certifier="cbcs"))
        row, _, _ = self._run(self._book(), result, tmp_path, server_url)
        assert row["fmv"]["exact_effective_n"] == 1.0
        assert row["fmv"]["pricing_basis"] == "ladder"

    def test_a_signature_series_target_punts_with_no_fetch(
            self, tmp_path, server_url):
        batch_path = tmp_path / "b.json"
        batch_path.write_text(json.dumps(
            [self._book(label="signature_series")]))
        out_path = tmp_path / "o.json"
        fetch = MagicMock(return_value=[])
        upsert = MagicMock(return_value={"comic_id": 42, "fmv_id": 7,
                                         "certifier": "cgc"})
        with patch("fmv_runner._fetch_comps", fetch), \
             patch("fmv_runner._upsert_fmv", upsert), \
             patch("fmv_runner._probe_certifier_support", return_value=True):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        row = json.loads(out_path.read_text())[0]
        assert row["fmv"]["flag_reason"] == "label_signature_series"
        assert row["fmv"]["max_bid"] is None
        fetch.assert_not_called()
        assert row["comic_id"] == 42          # still linked (BUI-44 parity)

    def test_a_bin_listing_keeps_the_band_and_withholds_the_cap(
            self, tmp_path, server_url):
        ledger = [{"product_id": "L1", "price": 760, "grade": 4.5,
                   "sold_date": "2026-08-25", "certifier": "cgc",
                   "label": "universal"}]
        row, upsert, _ = self._run(self._book(listing_type="BIN"),
                                   self._slab_result(), tmp_path, server_url,
                                   ledger=ledger)
        fmv = row["fmv"]
        assert fmv["fmv_low"] is not None and fmv["fmv_high"] is not None
        assert fmv["max_bid"] is None
        assert fmv["flag_reason"] is None     # it PRICED; it just has no cap
        assert "BIN" in fmv_runner._build_notes(fmv)
        # R34: the price is still written.
        assert upsert.call_count == 1

    def test_provider_outage_prices_advisory_from_slab_comps_only(
            self, tmp_path, server_url, capsys):
        outage = self._slab_result(
            comps=[], slab_comps=[],
            queries_used=[{"tier": "base", "error": "RateLimiter 10001"}])
        ledger = [
            {"product_id": "L1", "price": 700, "grade": 4.5,
             "sold_date": "2026-09-01", "certifier": "cgc",
             "label": "universal"},
            {"product_id": "L2", "price": 720, "grade": 4.5,
             "sold_date": "2026-08-28", "certifier": "cgc",
             "label": "universal"},
            {"product_id": "L3", "price": 900, "grade": 4.0,
             "sold_date": "2026-08-20", "certifier": "cgc",
             "label": "universal"},
        ]
        row, upsert, _ = self._run(self._book(), outage, tmp_path, server_url,
                                   ledger=ledger)
        assert row["source"] == "ledger-advisory"
        assert row["fmv"]["fmv_high"] is not None
        assert row["fmv"]["max_bid"] is None
        assert row["comic_id"] is None
        upsert.assert_not_called()
        assert "NO bid cap" in capsys.readouterr().err

    def test_provider_outage_with_too_few_stored_comps_is_a_plain_fetch_err(
            self, tmp_path, server_url):
        outage = self._slab_result(
            comps=[], slab_comps=[],
            queries_used=[{"tier": "base", "error": "RateLimiter 10001"}])
        ledger = [{"product_id": "L1", "price": 700, "grade": 4.5,
                   "sold_date": "2026-09-01", "certifier": "cgc",
                   "label": "universal"}]
        row, upsert, _ = self._run(self._book(), outage, tmp_path, server_url,
                                   ledger=ledger)
        assert row["source"] == "error"
        assert row["fmv"] is None
        upsert.assert_not_called()

    def test_a_graded_row_is_never_handed_to_the_raw_rescue_tiers(self):
        priced = {"input": {"title": "X", "issue": "1", "year": 1967,
                            "grade": 4.5},
                  "fmv": fmv_math.graded_punt("no_certifier_pool",
                                              certifier="cgc",
                                              label="universal"),
                  "source": "fresh"}
        assert fmv_runner._is_unpriced_raw(priced) is False
        thin = dict(priced)
        thin["fmv"] = {**priced["fmv"], "fmv_high": 1200, "n": 2,
                       "confidence": "LOW"}
        assert fmv_runner._is_thin_or_low_confidence_priced(thin) is False

    def test_a_letter_grade_is_coerced_before_the_punt_is_written(
            self, tmp_path, server_url):
        """`POST /api/comics` types `grade` as a float. A wish-list batch can
        carry `"VF+"`, and the punt path upserts too — posting the string
        would 422 the whole write and lose the punt's own record of WHY the
        book is unpriceable."""
        book = self._book(grade="VF+", label="restored")
        batch_path = tmp_path / "b.json"
        batch_path.write_text(json.dumps([book]))
        upsert = MagicMock(return_value={"comic_id": 5, "fmv_id": 6,
                                         "certifier": "cgc"})
        with patch("fmv_runner._fetch_comps", return_value=[]), \
             patch("fmv_runner._upsert_fmv", upsert), \
             patch("fmv_runner._probe_certifier_support", return_value=True):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        posted_inp = upsert.call_args.args[1]
        assert posted_inp["grade"] == 8.5
        assert upsert.call_args.args[2]["flag_reason"] == "label_restored"

    def test_a_slab_comp_with_no_certifier_is_refused_not_assumed(
            self, tmp_path, server_url):
        """Fail-closed against package skew: an `ebay-sold-comps` that
        predates BUI-929 returns slab comps with no `certifier`/`label`, and
        those could be ANY certifier. Dropping them costs a hand-priced book;
        assuming they match costs a CBCS ladder priced as CGC."""
        result = self._slab_result()
        for comp in result["slab_comps"]:
            comp.pop("certifier")
            comp.pop("label")
        row, _, _ = self._run(self._book(), result, tmp_path, server_url)
        assert row["fmv"]["flag_reason"] == "no_certifier_pool"
        assert row["fmv"]["max_bid"] is None

    def test_a_cached_bin_row_does_not_grow_a_cap_on_the_second_run(
            self, tmp_path, server_url):
        """R34 has to survive a cache hit. A cache hit recomputes `max_bid`
        from the stored `fmv_high`, so without the rule on this path the
        SECOND run of the same BIN listing quietly hands back the cap the
        first run withheld."""
        book = self._book(listing_type="BIN", locg_id=555)
        cached_row = {"fmv_low": 1000, "fmv_high": 1200, "fmv_comps": 4,
                      "fmv_confidence": "low", "fmv_notes": "basis=direct",
                      "certifier": "cgc", "label": "universal",
                      "pricing_basis": "direct", "locg_id": 555,
                      "grade": 4.5, "locg_variant_id": None}
        out = fmv_runner._stitch([book], {0: cached_row}, {}, {}, {}, {}, {})
        fmv = out[0]["fmv"]
        assert fmv["fmv_high"] == 1200
        assert fmv["max_bid"] is None
        assert fmv["bin_listing"] is True

    def test_a_cached_auction_row_keeps_its_cap(self, tmp_path, server_url):
        book = self._book(listing_type="Auction", locg_id=555)
        cached_row = {"fmv_low": 1000, "fmv_high": 1200, "fmv_comps": 4,
                      "fmv_confidence": "low", "fmv_notes": "basis=direct",
                      "certifier": "cgc", "label": "universal",
                      "pricing_basis": "direct", "locg_id": 555,
                      "grade": 4.5, "locg_variant_id": None}
        out = fmv_runner._stitch([book], {0: cached_row}, {}, {}, {}, {}, {})
        assert out[0]["fmv"]["max_bid"] is not None

    def test_a_raw_bin_row_is_untouched(self):
        """R34 is scoped to certified rows; this ticket must not move the raw
        path's behaviour for a BIN listing one way or the other."""
        book = {"item_id": "1", "title": "X", "issue": "1", "grade": 9.0,
                "listing_type": "BIN", "locg_id": 7}
        cached_row = {"fmv_low": 100, "fmv_high": 120, "fmv_comps": 6,
                      "fmv_confidence": "high", "fmv_notes": "window=±0.5",
                      "locg_id": 7, "grade": 9.0, "locg_variant_id": None}
        out = fmv_runner._stitch([book], {0: cached_row}, {}, {}, {}, {}, {})
        assert out[0]["fmv"]["max_bid"] is not None
        assert "bin_listing" not in out[0]["fmv"]

    def test_the_table_marks_a_graded_row_with_its_certifier(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "b.json"
        batch_path.write_text(json.dumps([self._book()]))
        with patch("fmv_runner._fetch_comps",
                   return_value=[self._slab_result()]), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 42, "fmv_id": 7,
                                 "certifier": "cgc"}), \
             patch("fmv_runner._post_comps", return_value=True), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._probe_certifier_support", return_value=True):
            fmv_runner.run(batch_path=str(batch_path), out_path=None,
                           max_age_days=7, force=False, quiet=False,
                           server_url=server_url)
        out = capsys.readouterr().out
        assert "cgc-ldr" in out


# ─── BUI-947: the exclusion stamp ─────────────────────────────────────────────


class _FakeResponse:
    """The three attributes `_post_comps_exclusions` reads off a response."""

    def __init__(self, status_code=200, payload=None, bad_json=False):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._payload = payload if payload is not None else {}
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        """Only the unrelated heartbeat POST calls this; the exclusion stamp
        reads `status_code`/`ok` itself so a 404 stays a value, not a raise."""
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def _graded_harness():
    """`TestGradedRunEndToEnd`'s book/result/run helpers, reused rather than
    re-copied. They touch no instance state, so an instance made here behaves
    identically; inheriting the class instead would re-collect every one of
    its tests under a second name."""
    return TestGradedRunEndToEnd()


def _ledger_row(product_id="L1", comic_id=42):
    return {"product_id": product_id, "comic_id": comic_id, "price": 760,
            "grade": 4.5, "sold_date": "2026-08-25", "certifier": "cgc",
            "label": "universal", "page_quality": "unknown"}


# ─── BUI-957: the page-quality row's own reporting ────────────────────────────

class TestPageQualityRowReporting:
    """Two residuals BUI-937 left in what a page-quality row SAYS about
    itself, pinned on rendered rows rather than on the dicts behind them.

    Both are reporting defects, not pricing ones — no assertion here moves a
    price — so they are pinned where a reader meets them: the `fmv_notes`
    string and the `_print_table` line (BUI-928: a row shape is only pinned
    once something renders that exact row).
    """

    def _white_result(self, slab_comps, **over):
        return _graded_harness()._slab_result(slab_comps=slab_comps, **over)

    def _white_book(self):
        return _graded_harness()._book(page_quality="white")

    # Two white 4.5 sales carry the exact bucket to effective n 2, so the row
    # prices `direct` off them while the 4.0/5.5/6.0 rungs (read from every
    # quality) supply the envelope. The pool is 5 comps; the band is 2.
    _SCOPED_DIRECT_COMPS = [
        _make_slab_comp(700, 4.5, "w0", sold_date="2026-09-01",
                        page_quality="white"),
        _make_slab_comp(760, 4.5, "w1", sold_date="2026-08-28",
                        page_quality="white"),
        _make_slab_comp(900, 4.0, "e1", sold_date="2026-08-20"),
        _make_slab_comp(1400, 5.5, "e2", sold_date="2026-08-10"),
        _make_slab_comp(1500, 6.0, "e3", sold_date="2026-08-05"),
    ]

    def test_scoped_direct_row_counts_the_whole_pool_in_its_notes(
            self, tmp_path, server_url):
        """Residual 3. `slab_pool=` and the `live=`/`ledger=` pair beside it
        count one population; before BUI-957 the scoped `direct` row printed
        `slab_pool=2 (live=5 ledger=0)` — a pool smaller than its own live
        count, which reads as a bug in the fetch rather than as scoping."""
        h = _graded_harness()
        row, upsert, _ = h._run(self._white_book(),
                                self._white_result(self._SCOPED_DIRECT_COMPS),
                                tmp_path, server_url)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "direct"
        assert fmv["page_quality"] == "white"
        assert fmv["page_quality_fallback"] is False   # scoping SUCCEEDED
        assert fmv["n"] == 2                           # the band is the pair
        notes = fmv_runner._build_notes(upsert.call_args.args[2])
        assert "slab_pool=5 (live=5 ledger=0)" in notes
        assert "page_quality=white" in notes
        # No fallback fired, so the token carries no parenthetical at all.
        assert "page_quality=white (" not in notes

    def test_the_scoped_direct_row_renders(self, tmp_path, server_url, capsys):
        """BUI-928: the row above, through `_print_table` — the surface an
        operator actually reads at the Buy It Now stop."""
        h = _graded_harness()
        row, _, _ = h._run(self._white_book(),
                           self._white_result(self._SCOPED_DIRECT_COMPS),
                           tmp_path, server_url)
        capsys.readouterr()
        fmv_runner._print_table([row])
        out = capsys.readouterr().out
        assert "Batman" in out
        assert "exact n2" in out        # the provenance cell, unchanged

    def _ladder_row(self, tmp_path, server_url):
        """(BUI-1217: the other-grade comps state a DIFFERENT quality, "cream";
        `unknown` comps now count as matches and would keep the pool whole.)
        A scoped row that reaches the LADDER tier. The two white 4.5 sales
        above would price `direct`, so the exact bucket is thinned to one
        STALE white sale (weight 0.5, under the exact tier's floor of 2.0 and
        under the lone-sale tier's freshness bar) while a second white comp at
        another grade keeps the scoping itself alive (2 matches)."""
        comps = [
            _make_slab_comp(700, 4.5, "w0", sold_date="2026-01-05",
                            page_quality="white"),      # stale: weight 0.5
            _make_slab_comp(905, 4.0, "w1", sold_date="2026-08-21",
                            page_quality="white"),
            _make_slab_comp(900, 4.0, "e1", sold_date="2026-08-20",
                            page_quality="cream"),
            _make_slab_comp(1400, 5.5, "e2", sold_date="2026-08-10",
                            page_quality="cream"),
            _make_slab_comp(1500, 6.0, "e3", sold_date="2026-08-05",
                            page_quality="cream"),
        ]
        return _graded_harness()._run(
            self._white_book(), self._white_result(comps), tmp_path,
            server_url)

    def test_scoped_ladder_row_no_longer_claims_starvation(
            self, tmp_path, server_url):
        """Residual 2. BUI-939 named this reason `ladder_starved` when the
        widen was CONDITIONAL on the scoped ladder running short of rungs.
        BUI-937 made the ladder read every quality unconditionally, so the
        value fired on every scoped ladder row and named a cause that can no
        longer happen — the rungs here were never scoped, never short, and
        nothing was widened back."""
        row, upsert, _ = self._ladder_row(tmp_path, server_url)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "ladder"
        assert fmv["page_quality_fallback"] is True
        assert fmv["page_quality_fallback_reason"] == "ladder_reads_all_qualities"
        notes = fmv_runner._build_notes(upsert.call_args.args[2])
        assert ("page_quality=white (exact bucket scoped to same-quality but "
                "unpriced; ladder rungs read every quality)") in notes
        # The retired wording, named so a revert is visible as a test failure.
        assert "too thin for the ladder" not in notes
        assert "widened to all qualities" not in notes

    def test_the_scoped_ladder_row_renders(self, tmp_path, server_url, capsys):
        """BUI-928, for the ladder shape."""
        row, _, _ = self._ladder_row(tmp_path, server_url)
        capsys.readouterr()
        fmv_runner._print_table([row])
        out = capsys.readouterr().out
        assert "Batman" in out
        assert "pq widened" in out      # the provenance cell's own token

    def test_the_other_fallback_reason_still_reads_differently(
            self, tmp_path, server_url):
        """The two reasons share one boolean, so the rename must not have
        collapsed them: a single white comp is `too_few_matches` — nothing was
        ever scoped — and its note keeps BUI-930's original wording."""
        comps = [
            _make_slab_comp(700, 4.5, "w0", sold_date="2026-09-01",
                            page_quality="white"),
            _make_slab_comp(900, 4.0, "e1", sold_date="2026-08-20",
                            page_quality="cream"),
            _make_slab_comp(1400, 5.5, "e2", sold_date="2026-08-10",
                            page_quality="cream"),
            _make_slab_comp(1500, 6.0, "e3", sold_date="2026-08-05",
                            page_quality="cream"),
        ]
        h = _graded_harness()
        row, upsert, _ = h._run(self._white_book(),
                                self._white_result(comps), tmp_path,
                                server_url)
        fmv = row["fmv"]
        assert fmv["page_quality_fallback"] is True
        assert fmv["page_quality_fallback_reason"] == "too_few_matches"
        notes = fmv_runner._build_notes(upsert.call_args.args[2])
        assert "(no 2+ same-quality comps; pooled all qualities)" in notes


class TestCompsExclusionStamp:
    """BUI-947: `comic-fmv` makes BUI-946's in-memory drop DURABLE by posting
    the dropped ledger rows to `POST /api/comics/comps/exclude`.

    Every test here also asserts the book still PRICED. That is the point of
    the ticket's fail-soft requirement: a ledger-bookkeeping write must never
    be able to take down the number the operator is about to bid on.
    """

    @pytest.fixture(autouse=True)
    def _reset_unsupported_flag(self):
        """`_COMPS_EXCLUDE_UNSUPPORTED` is process-global by design (one 404
        silences the rest of the run). Reset it around every test so an
        ordering accident can't make a later test pass for the wrong reason."""
        fmv_runner._COMPS_EXCLUDE_UNSUPPORTED = False
        yield
        fmv_runner._COMPS_EXCLUDE_UNSUPPORTED = False

    def _run_with_stamp(self, tmp_path, server_url, *, dropped_ids,
                        ledger, responses=None, side_effect=None):
        h = _graded_harness()
        calls = []

        def _fake_post(url, json=None, **kwargs):
            # `run()` also POSTs the BUI-602 heartbeat through this same
            # module attribute; only the exclusion stamp is under test here,
            # so everything else is answered 200 and not recorded.
            if not url.endswith("/api/comics/comps/exclude"):
                return _FakeResponse(200, {})
            calls.append({"url": url, "body": json})
            if side_effect is not None:
                raise side_effect
            queue = responses or []
            if len(calls) <= len(queue):
                return queue[len(calls) - 1]
            return _FakeResponse(200, {"stamped": len(json["product_ids"])})

        result = h._slab_result(graded_identity_dropped_ids=dropped_ids)
        with patch("fmv_runner.requests.post", _fake_post):
            row, _upsert, _posted = h._run(
                h._book(), result, tmp_path, server_url, ledger=ledger)
        return row, calls

    def test_a_dropped_ledger_row_is_stamped_on_the_server(
            self, tmp_path, server_url):
        row, calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()])
        assert len(calls) == 1
        assert calls[0]["url"] == f"{server_url}/api/comics/comps/exclude"
        assert calls[0]["body"] == {"comic_id": 42, "product_ids": ["L1"],
                                    "code": "cross_title"}
        assert row["comps_excluded_posted"] == 1
        assert row["fmv"]["ledger_dropped"] == 1
        assert row["fmv"]["fmv_high"] is not None

    def test_each_code_is_its_own_call(self, tmp_path, server_url):
        """The endpoint stamps one reason per call, so the reason written on
        every row is the reason that call carried — never a batch's majority."""
        row, calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"},
                         {"product_id": "L2", "code": "store_variant"}],
            ledger=[_ledger_row("L1"), _ledger_row("L2")])
        bodies = sorted((c["body"]["code"], tuple(c["body"]["product_ids"]))
                        for c in calls)
        assert bodies == [("cross_title", ("L1",)),
                          ("store_variant", ("L2",))]
        assert row["comps_excluded_posted"] == 2

    def test_nothing_is_posted_when_nothing_was_dropped(
            self, tmp_path, server_url):
        """The common case by far. A run that drops nothing must not touch the
        endpoint at all — including on a server that does not have it."""
        row, calls = self._run_with_stamp(
            tmp_path, server_url, dropped_ids=[], ledger=[_ledger_row()])
        assert calls == []
        assert row["comps_excluded_posted"] == 0
        assert row["fmv"]["ledger_dropped"] == 0

    def test_a_dropped_id_with_no_stored_row_posts_nothing(
            self, tmp_path, server_url):
        """A guard-dropped LIVE comp that was never archived has nothing to
        stamp. Posting its id anyway would only fill the server's `not_found`."""
        row, calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "never-stored", "code": "printing"}],
            ledger=[_ledger_row()])
        assert calls == []
        assert row["comps_excluded_posted"] == 0

    def test_a_404_is_silent_after_the_first_and_never_fails_the_run(
            self, tmp_path, server_url, capsys):
        """An older comics server has no such route. The book must still
        price, and the run must say so ONCE rather than once per book."""
        row, calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()],
            responses=[_FakeResponse(404)])
        assert len(calls) == 1
        assert row["comps_excluded_posted"] == 0
        assert row["fmv"]["fmv_high"] is not None
        assert fmv_runner._COMPS_EXCLUDE_UNSUPPORTED is True
        err = capsys.readouterr().err
        assert "POST /api/comics/comps/exclude" in err

        # A second book in the same process must not re-ask.
        _, calls2 = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()])
        assert calls2 == []

    def test_a_transport_error_never_touches_the_price(
            self, tmp_path, server_url):
        """Unlike the 404, a connection error is transient — it must warn and
        continue, and must NOT silence stamping for the rest of the run."""
        row, calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()],
            side_effect=requests.ConnectionError("boom"))
        assert len(calls) == 1
        assert row["comps_excluded_posted"] == 0
        assert row["fmv"]["fmv_high"] is not None
        assert fmv_runner._COMPS_EXCLUDE_UNSUPPORTED is False

    def test_a_500_never_touches_the_price(self, tmp_path, server_url):
        row, _calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()],
            responses=[_FakeResponse(500)])
        assert row["comps_excluded_posted"] == 0
        assert row["fmv"]["fmv_high"] is not None
        assert fmv_runner._COMPS_EXCLUDE_UNSUPPORTED is False

    def test_rows_straddling_two_books_are_not_stamped(
            self, tmp_path, server_url):
        """`comic_id` comes from the rows themselves. Two distinct ids means
        the read straddled books, and stamping the wrong book's pool is worse
        than not stamping at all."""
        row, calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"},
                         {"product_id": "L2", "code": "cross_title"}],
            ledger=[_ledger_row("L1", comic_id=42),
                    _ledger_row("L2", comic_id=43)])
        assert calls == []
        assert row["comps_excluded_posted"] == 0

    def test_an_unparseable_2xx_body_is_not_credited(
            self, tmp_path, server_url):
        """The stamp probably landed, but this count must never claim more
        than the server confirmed."""
        row, calls = self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()],
            responses=[_FakeResponse(200, bad_json=True)])
        assert len(calls) == 1
        assert row["comps_excluded_posted"] == 0

    def test_the_summary_warns_when_a_drop_went_unstamped(
            self, tmp_path, server_url, capsys):
        """`ledger_dropped=1, stamped=0` is the silent-nothing-stored shape
        this module keeps getting burned by, so `run()` says it out loud."""
        self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()],
            responses=[_FakeResponse(500)])
        assert "were STAMPED excluded in the ledger" in capsys.readouterr().err

    def test_the_summary_is_quiet_when_every_drop_was_stamped(
            self, tmp_path, server_url, capsys):
        self._run_with_stamp(
            tmp_path, server_url,
            dropped_ids=[{"product_id": "L1", "code": "cross_title"}],
            ledger=[_ledger_row()])
        assert "STAMPED excluded" not in capsys.readouterr().err

    def test_the_ledger_read_never_asks_for_excluded_rows(self, server_url):
        """The other half of the stamp, at `_merge_slab_pool`'s ledger INPUT:
        the server hides a stamped row by DEFAULT, and this caller — the one
        sanctioned ledger read in the pricing path, feeding both the live
        graded merge and `_graded_ledger_advisory` — must never opt back in.
        Sending `include_excluded=true` here would re-admit every row this
        ticket exists to keep out, silently."""
        captured = {}

        def _fake(url, *, params, **kw):
            captured.update(params)
            return []

        with patch("fmv_runner._get_json_or_warn", _fake):
            fmv_runner._fetch_ledger_comps(
                server_url, title="Invincible", issue="1", year=2003,
                pool="slab", certifier="cgc", label="universal")
        assert "include_excluded" not in captured
        assert captured["pool"] == "slab"


# ─── BUI-950 — the slab watch set (read-only, prints and exits) ──────────────


class TestRunListSlabWatch:
    """Mirrors TestRunInversionSweep's coverage shape for the third
    read-only report mode: missing-server-url, failed-read, empty-set, and
    a populated-set print."""

    def test_missing_server_url_exits_1(self):
        with pytest.raises(SystemExit) as e:
            fmv_runner.run_list_slab_watch(server_url=None)
        assert e.value.code == 1

    def test_failed_read_exits_1_without_a_list(self, server_url, capsys):
        with patch("fmv_runner._get_json_or_warn",
                   return_value=fmv_runner._LOOKUP_FAILED):
            with pytest.raises(SystemExit) as e:
                fmv_runner.run_list_slab_watch(server_url=server_url)
        assert e.value.code == 1
        assert "no list rendered" in capsys.readouterr().err

    def test_non_dict_body_exits_1(self, server_url, capsys):
        """A malformed (non-dict) response must not degrade into a silently
        empty list — same R11-shaped contract as fetch_inversions."""
        with patch("fmv_runner._get_json_or_warn", return_value=[1, 2, 3]):
            with pytest.raises(SystemExit) as e:
                fmv_runner.run_list_slab_watch(server_url=server_url)
        assert e.value.code == 1

    def test_empty_set_reports_zero_and_returns(self, server_url, capsys):
        with patch("fmv_runner._get_json_or_warn",
                   return_value={"threshold": 100.0, "count": 0, "items": []}):
            fmv_runner.run_list_slab_watch(server_url=server_url)
        out = capsys.readouterr().out
        assert "0 book(s)" in out
        assert "threshold $100" in out

    def test_populated_set_prints_one_line_per_book(self, server_url, capsys):
        body = {
            "threshold": 100.0,
            "count": 2,
            "items": [
                {"comic_id": 812, "title": "X-Men", "issue": "83", "year": 1975,
                 "raw_high": 250.0, "reason": "threshold", "certifier": "cgc"},
                {"comic_id": 5, "title": "Unpriced Book", "issue": "1",
                 "year": None, "raw_high": None, "reason": "hand",
                 "certifier": "cgc"},
            ],
        }
        with patch("fmv_runner._get_json_or_warn", return_value=body):
            fmv_runner.run_list_slab_watch(server_url=server_url)
        out = capsys.readouterr().out
        assert "2 book(s)" in out
        assert "X-Men #83 (1975)" in out
        assert "threshold" in out and "cgc" in out
        assert "raw_high=$250" in out
        assert "Unpriced Book #1" in out
        assert "raw_high=—" in out


# ─── BUI-949: the provenance cell ──────────────────────────────────────────────

class TestProvenanceCell:
    """Pins the `provenance` cell's token vocabulary for the two reads it
    serves (the Buy It Now stop, the auction approval gate) — one exact
    certified row, one ladder certified row, one refused certified row, and
    one raw direct row with a grade-confidence haircut. Built from the
    structured fmv dict + `pricing_basis` only (BUI-949's own constraint),
    never by parsing `fmv_notes` — so these are deliberately independent of
    `_graded_note_parts`'/`_build_notes`' token spelling."""

    def test_exact_tier_certified_row_names_the_tier_and_count(
            self, tmp_path, server_url):
        """A second 4.5 sale (from the ledger) lifts the exact bucket to
        effective n 2 and flips the book from `ladder` to `direct` — the same
        fixture `test_ledger_comps_join_the_pool` pins for `pricing_basis`.
        Two comps land in the exact bucket (the live $700 sale plus the
        ledger's $760 sale), so the count is 2."""
        h = _graded_harness()
        ledger = [_ledger_row()]
        row, _, _ = h._run(h._book(), h._slab_result(), tmp_path, server_url,
                           ledger=ledger)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "direct"
        assert fmv["n"] == 2
        assert fmv_runner._provenance(row) == "exact n2"
        assert fmv_runner._brief_row(row)["provenance"] == "exact n2"

    def test_ladder_tier_certified_row_names_the_tier_and_rung_count(
            self, tmp_path, server_url):
        """The base slab fixture: a lone $700 exact sale (never the price —
        BUI-940) with three neighbour rungs at 4.0/5.5/6.0, all full-weight
        and each anchor-eligible (`GRADED_LADDER_MIN_BUCKET_N == 1`) — the
        floor `GRADED_LADDER_MIN_RUNGS` needs to price rather than refuse."""
        h = _graded_harness()
        row, _, _ = h._run(h._book(), h._slab_result(), tmp_path, server_url)
        fmv = row["fmv"]
        assert fmv["pricing_basis"] == "ladder"
        assert fmv_runner._provenance(row) == "ladder 3 rungs"
        assert fmv_runner._brief_row(row)["provenance"] == "ladder 3 rungs"

    def test_lone_sale_certified_row_names_the_sale(
            self, tmp_path, server_url):
        """BUI-952: the cell names the one price the row rests on, so an
        operator reading it at the approval gate knows not to expect a band
        behind the number."""
        h = _graded_harness()
        row, _, _ = h._run(h._book(), h._bracketed_slab_result(), tmp_path,
                           server_url)
        assert row["fmv"]["pricing_basis"] == "lone_sale"
        assert fmv_runner._provenance(row) == "lone sale $1000"
        assert fmv_runner._brief_row(row)["provenance"] == "lone sale $1000"
        assert len(fmv_runner._provenance(row)) <= 24

    def test_lone_sale_cell_survives_a_cache_hit(self):
        """Built from `fmv_high`, not `lone_sale_bracket` — a cached row does
        not carry the bracket, and the cell must degrade to the same string
        rather than to a bare basis name (the gap the `ladder` cell has)."""
        fmv = {"graded": True, "pricing_basis": "lone_sale", "fmv_low": 1000,
               "fmv_high": 1000, "max_bid": 700, "flag_reason": None, "n": 0}
        row = {"input": {"item_id": "1", "title": "X", "issue": "1"},
               "fmv": fmv, "comic_id": 1, "fmv_id": 1, "source": "cache"}
        assert fmv_runner._provenance(row) == "lone sale $1000"

    def test_refused_ladder_row_names_the_refusal(self, tmp_path, server_url):
        """Drop one of the three neighbour rungs (keep only 4.0 and 5.5) so
        only 2 anchor-eligible rungs remain — below `GRADED_LADDER_MIN_RUNGS`
        (3) — and the row refuses `ladder_too_thin` instead of pricing."""
        h = _graded_harness()
        result = h._slab_result(slab_comps=[
            _make_slab_comp(700, 4.5, "e0", sold_date="2026-09-01"),
            _make_slab_comp(900, 4.0, "e1", sold_date="2026-08-20"),
            _make_slab_comp(1400, 5.5, "e2", sold_date="2026-08-10"),
        ])
        row, _, _ = h._run(h._book(), result, tmp_path, server_url)
        fmv = row["fmv"]
        assert fmv["flag_reason"] == "ladder_too_thin"
        assert fmv_runner._provenance(row) == "refused ladder_too_thin"
        assert fmv_runner._brief_row(row)["provenance"] == "refused ladder_too_thin"

    def test_raw_direct_row_names_the_grade_confidence_haircut(self):
        """A LOW photo grade_confidence (`/comic:grade`) out-ranks a
        MEDIUM-LOW fmv-pool confidence, so it alone is the binding input in
        `bid_factor`'s `min(rank(fmv), rank(grade))` — the cell must say
        `grade`, not `fmv` or `both`. Verified against the real
        `fmv_math.bid_factor`, not a hand-picked factor, so this can't drift
        from the function it's attributing."""
        factor = fmv_math.bid_factor("MEDIUM-LOW", "low")
        assert factor == 0.60  # sanity: this IS the haircut being attributed
        fmv = {"fmv_low": 90, "fmv_high": 100, "confidence": "MEDIUM-LOW",
               "grade_confidence": "low", "bid_factor": factor, "n": 7,
               "max_bid": 60, "flag_reason": None}
        row = {"input": {"item_id": "1", "title": "X", "issue": "1"},
               "fmv": fmv, "comic_id": 1, "fmv_id": 1, "source": "fresh"}
        assert fmv_runner._provenance(row) == "direct n7 haircut grade"
        assert fmv_runner._brief_row(row)["provenance"] == "direct n7 haircut grade"

    def test_ledger_advisory_row_is_not_mislabeled_fetch_err(self):
        """A ledger-advisory row's `_is_fetch_error(r)` is True BY DESIGN
        (`run()`'s BUI-663 hook keeps it inside the fetch-err warning/count
        on purpose — it has a real priced band underneath, from stored comps,
        after the live fetch failed). The provenance cell must still read
        `ledger-advisory`, not `fetch-err` — the same precedence
        `_print_table` already gives its FMV column, and losing it here would
        silently drop the one fact this row exists to carry: a band exists."""
        fmv = {"ledger_advisory": True, "flag_reason": None,
               "fmv_low": 200, "fmv_high": 300, "max_bid": None}
        row = {"input": {"item_id": "1", "title": "X", "issue": "1"},
               "fmv": fmv, "comic_id": None, "fmv_id": None,
               "source": fmv_runner.SOURCE_LEDGER_ADVISORY,
               "comp_count_total": 0,
               "queries_used": [{"tier": "base", "error": "quota"}]}
        assert fmv_runner._is_fetch_error(row)  # sanity: the trap condition
        assert fmv_runner._provenance(row) == "ledger-advisory"
        assert fmv_runner._brief_row(row)["provenance"] == "ledger-advisory"

    def test_refused_raw_row_appends_the_ask_ceiling(self):
        """BUI-954: the token appends to the existing refused-row cell — it
        never replaces the flag_reason a reader needs first."""
        fmv = {"flag_reason": "too_wide", "fmv_low": None, "fmv_high": None,
               "max_bid": None, "active_ask_low": 650.0, "active_ask_n": 3}
        row = {"input": {"item_id": "1", "title": "X", "issue": "1"},
               "fmv": fmv, "comic_id": 1, "fmv_id": 1, "source": "fresh"}
        assert (fmv_runner._provenance(row)
                == "too_wide — asks from $650 (n3)")
        assert (fmv_runner._brief_row(row)["provenance"]
                == "too_wide — asks from $650 (n3)")

    def test_refused_certified_row_appends_the_ask_ceiling(self):
        fmv = {"flag_reason": "label_signature_series", "fmv_low": None,
               "fmv_high": None, "max_bid": None, "graded": True,
               "certifier": "cgc", "label": "signature_series",
               "active_ask_low": 1495.0, "active_ask_n": 1}
        row = {"input": {"item_id": "1", "title": "X", "issue": "1"},
               "fmv": fmv, "comic_id": 1, "fmv_id": 1, "source": "fresh"}
        assert (fmv_runner._provenance(row)
                == "refused label_signature_series — asks from $1495 (n1)")

    def test_refused_row_without_an_ask_ceiling_is_unchanged(self):
        """No `active_ask_n` (the fetch never ran, failed, or found nothing)
        → the cell is exactly the bare reason, byte-for-byte what it was
        before BUI-954."""
        fmv = {"flag_reason": "too_sparse", "fmv_low": None,
               "fmv_high": None, "max_bid": None}
        row = {"input": {"item_id": "1", "title": "X", "issue": "1"},
               "fmv": fmv, "comic_id": 1, "fmv_id": 1, "source": "fresh"}
        assert fmv_runner._provenance(row) == "too_sparse"


class TestActiveAskCeiling:
    """BUI-954: `_fetch_active_asks` (the ebay-fetch subprocess wrapper) and
    `_maybe_attach_active_ask_ceiling` (the row-level gate that calls it).

    Every test here mocks the subprocess boundary — never a real network
    call — matching this file's own stated contract."""

    # ── _build_notes' ask_ceiling= token ────────────────────────────────

    def test_build_notes_includes_ask_ceiling_on_a_refused_row(self):
        fmv = {"window": None, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": "too_wide", "active_ask_low": 650.0,
               "active_ask_n": 3}
        notes = fmv_runner._build_notes(fmv)
        assert "manual_review=too_wide" in notes
        assert "ask_ceiling=$650 (n3)" in notes

    def test_build_notes_omits_ask_ceiling_when_absent(self):
        fmv = {"window": None, "cv_pct": "n/a", "confidence": "LOW",
               "flag_reason": "too_wide"}
        assert "ask_ceiling" not in fmv_runner._build_notes(fmv)

    def test_build_notes_never_adds_ask_ceiling_to_a_priced_row(self):
        """Defense in depth: even if a caller mistakenly stashed
        active_ask_n on a PRICED fmv, `_build_notes` gates on `flag`, so the
        token still can't appear — a priced row's notes read exactly as
        they did before BUI-954."""
        fmv = {"window": 0.5, "cv_pct": "10%", "confidence": "HIGH",
               "flag_reason": None, "active_ask_low": 650.0,
               "active_ask_n": 3, "bid_factor": fmv_math.BASE_BID_FACTOR}
        assert "ask_ceiling" not in fmv_runner._build_notes(fmv)

    # ── _maybe_attach_active_ask_ceiling ────────────────────────────────

    def _refused_raw_row(self, **fmv_over):
        fmv = {"flag_reason": "too_wide", "fmv_low": None, "fmv_high": None,
               "max_bid": None}
        fmv.update(fmv_over)
        return {"input": {"title": "X", "issue": "1", "grade": 8.0},
               "fmv": fmv, "source": "fresh"}

    def _refused_certified_row(self, **fmv_over):
        fmv = {"flag_reason": "label_signature_series", "fmv_low": None,
               "fmv_high": None, "max_bid": None, "graded": True,
               "certifier": "cgc", "label": "signature_series"}
        fmv.update(fmv_over)
        return {"input": {"title": "X", "issue": "1", "grade": 4.5},
               "fmv": fmv, "source": "fresh"}

    def _priced_row(self):
        return {"input": {"title": "X", "issue": "1", "grade": 8.0},
               "fmv": {"flag_reason": None, "fmv_low": 90, "fmv_high": 100,
                       "max_bid": 80},
               "source": "fresh"}

    def test_fetches_and_attaches_on_a_refused_raw_row(self):
        row = self._refused_raw_row()
        with patch("fmv_runner._fetch_active_asks",
                   return_value={"low": 650.0, "n": 3}) as mock_fetch:
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        mock_fetch.assert_called_once_with("X", "1", 8.0, certifier=None,
                                           label=None)
        assert row["fmv"]["active_ask_low"] == 650.0
        assert row["fmv"]["active_ask_n"] == 3
        # Never touches the priced fields (the ticket's own invariant).
        assert row["fmv"]["fmv_low"] is None
        assert row["fmv"]["fmv_high"] is None
        assert row["fmv"]["max_bid"] is None

    def test_a_string_grade_on_a_refused_raw_row_still_fetches(self):
        """Batch input carries `grade` as a string ("5.5", "VG 4.0"); the
        gate must coerce it, not skip the row (live probe, 2026-09-22)."""
        row = self._refused_raw_row()
        row["input"]["grade"] = "8.0"
        with patch("fmv_runner._fetch_active_asks",
                   return_value={"low": 650.0, "n": 3}) as mock_fetch:
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        mock_fetch.assert_called_once_with("X", "1", 8.0, certifier=None,
                                           label=None)
        assert row["fmv"]["active_ask_n"] == 3

    def test_an_unreadable_grade_skips_the_fetch(self):
        row = self._refused_raw_row()
        row["input"]["grade"] = "mystery"
        with patch("fmv_runner._fetch_active_asks") as mock_fetch:
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        mock_fetch.assert_not_called()

    def test_fetches_with_certifier_and_label_on_a_refused_certified_row(self):
        row = self._refused_certified_row()
        with patch("fmv_runner._fetch_active_asks",
                   return_value={"low": 1495.0, "n": 1}) as mock_fetch:
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        mock_fetch.assert_called_once_with("X", "1", 4.5, certifier="cgc",
                                           label="signature_series")
        assert row["fmv"]["active_ask_low"] == 1495.0
        assert row["fmv"]["active_ask_n"] == 1
        assert row["fmv"]["fmv_low"] is None
        assert row["fmv"]["fmv_high"] is None
        assert row["fmv"]["max_bid"] is None

    def test_never_fetches_for_a_priced_row(self):
        """The structural guard: a row the CGC-proxy rescue or cross-check
        already priced (fmv_high set) must never trigger a search — this is
        what keeps a priced run from slowing down or spending eBay quota."""
        row = self._priced_row()
        with patch("fmv_runner._fetch_active_asks") as mock_fetch:
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        mock_fetch.assert_not_called()
        assert "active_ask_low" not in row["fmv"]
        assert "active_ask_n" not in row["fmv"]
        assert row["fmv"]["fmv_low"] == 90
        assert row["fmv"]["fmv_high"] == 100
        assert row["fmv"]["max_bid"] == 80

    def test_never_fetches_for_a_fetch_error_row(self):
        """`fmv` is None on a fetch-err/skip row — never a dict with
        `flag_reason` — so the guard must not crash or fetch."""
        row = {"input": {"title": "X", "issue": "1", "grade": 8.0},
               "fmv": None, "source": "error"}
        with patch("fmv_runner._fetch_active_asks") as mock_fetch:
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        mock_fetch.assert_not_called()

    def test_subprocess_failure_leaves_the_row_untouched(self):
        """A fail-soft `_fetch_active_asks` return of None (binary missing,
        timeout, bad exit, bad JSON) must leave the refused row exactly as
        it was — no active_ask_low/n key at all, not even null."""
        row = self._refused_raw_row()
        before = json.loads(json.dumps(row))  # deep copy for comparison
        with patch("fmv_runner._fetch_active_asks", return_value=None):
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        assert row == before
        assert "active_ask_low" not in row["fmv"]
        assert "active_ask_n" not in row["fmv"]

    def test_skips_when_grade_is_missing(self):
        row = self._refused_raw_row()
        row["input"]["grade"] = None
        with patch("fmv_runner._fetch_active_asks") as mock_fetch:
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        mock_fetch.assert_not_called()

    # ── _fetch_active_asks itself ───────────────────────────────────────

    def test_fetch_active_asks_warns_and_returns_none_when_binary_missing(
            self, capsys):
        with patch("fmv_runner.shutil.which", return_value=None):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        assert "not found on PATH" in capsys.readouterr().err

    def test_fetch_active_asks_warns_and_returns_none_on_nonzero_exit(
            self, capsys):
        fake = MagicMock(returncode=1, stdout="", stderr="boom")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        assert "boom" in capsys.readouterr().err

    def test_fetch_active_asks_warns_and_returns_none_on_timeout(self, capsys):
        import subprocess as _subprocess
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run",
                   side_effect=_subprocess.TimeoutExpired(cmd="ebay-fetch",
                                                          timeout=30)):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        assert "timed out" in capsys.readouterr().err

    def test_fetch_active_asks_warns_and_returns_none_on_bad_json(self, capsys):
        fake = MagicMock(returncode=0, stdout="not json", stderr="")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        assert "unparseable" in capsys.readouterr().err

    def test_fetch_active_asks_returns_none_when_n_is_zero(self, capsys):
        """`n == 0` means the search ran fine and found nothing to show —
        not a failure, but nothing to attach either. It must stay SILENT
        (BUI-971): warning on every ask-less book would drown the one line
        that means an outage."""
        fake = MagicMock(returncode=0, stdout=json.dumps({"low": None, "n": 0}),
                         stderr="")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        assert capsys.readouterr().err == ""

    # ── errored search vs genuine zero (BUI-971) ────────────────────────

    def test_fetch_active_asks_warns_on_a_browse_search_error(self, capsys):
        """`ebay-fetch --active-asks` exits 0 with an `error` key when the
        Browse search itself fails. That must warn and return None, exactly
        like a timeout or bad JSON — never pass silently."""
        payload = {"low": None, "n": None,
                   "error": "Error searching by keyword: HTTP 401: "
                            "Invalid access token"}
        fake = MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        err = capsys.readouterr().err
        assert "search failed" in err
        assert "HTTP 401" in err
        assert "X #1" in err

    def test_fetch_active_asks_warns_even_if_the_error_payload_says_n_zero(
            self, capsys):
        """Defense in depth: the `error` key is checked BEFORE the n/low
        guard, so an outage cannot slip through the silent zero path even if
        some future producer emits `n: 0` alongside the error."""
        payload = {"low": None, "n": 0, "error": "Network error searching "
                                                 "by keyword: timed out"}
        fake = MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        assert "search failed" in capsys.readouterr().err

    def test_fetch_active_asks_warns_on_a_non_dict_payload(self, capsys):
        """A bare list/string is as unusable as unparseable text — and
        reaching `.get` on it would raise out of a fail-soft helper."""
        fake = MagicMock(returncode=0, stdout=json.dumps([1, 2]), stderr="")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake):
            result = fmv_runner._fetch_active_asks(
                "X", "1", 8.0, certifier=None, label=None)
        assert result is None
        assert "unparseable" in capsys.readouterr().err

    def test_a_browse_error_warns_on_the_refused_row_and_attaches_nothing(
            self, capsys):
        """The ticket's Done-when, at the row level: a Browse HTTP error
        surfaces as a warning on the refused row, and never as an `n: 0`
        ceiling silently missing."""
        row = self._refused_raw_row()
        before = json.loads(json.dumps(row))
        payload = {"low": None, "n": None,
                   "error": "Error searching by keyword: HTTP 500: boom"}
        fake = MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake):
            fmv_runner._maybe_attach_active_ask_ceiling(row)
        assert row == before
        assert "active_ask_low" not in row["fmv"]
        assert "active_ask_n" not in row["fmv"]
        assert "search failed" in capsys.readouterr().err

    def test_fetch_active_asks_returns_the_parsed_result_on_success(self):
        fake = MagicMock(returncode=0,
                         stdout=json.dumps({"low": 1495.0, "n": 3}), stderr="")
        with patch("fmv_runner.shutil.which", return_value="/usr/bin/ebay-fetch"), \
             patch("fmv_runner.subprocess.run", return_value=fake) as mock_run:
            result = fmv_runner._fetch_active_asks(
                "X", "50", 4.5, certifier="cgc", label="signature_series")
        assert result == {"low": 1495.0, "n": 3}
        cmd = mock_run.call_args.args[0]
        assert cmd[:3] == ["ebay-fetch", "--active-asks", "X #50"]
        assert "--certifier" in cmd and "cgc" in cmd
        assert "--label" in cmd and "signature_series" in cmd


class TestActiveAskCeilingRunEndToEnd:
    """`run()`'s wiring for BUI-954 — the fetch fires on a refused row of
    EACH path (raw, certified) after every pricing decision has settled,
    and never on a priced row."""

    def test_refused_raw_row_gets_the_ceiling_in_a_live_run(
            self, tmp_path, server_url):
        # year=2015 (not vintage) keeps the CGC-proxy rescue/cross-check
        # tiers — both gated on `_is_vintage` — from firing a SECOND fetch,
        # so this book's only fetch is the primary comps one plus (once
        # refused) the active-ask one under test.
        batch = [{"item_id": "1", "title": "FF", "issue": "63", "year": 2015,
                  "grade": 9.6}]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"
        # Every comp sits at 9.0, one full grade below the 9.6 target — a
        # real fmv_math `one_sided` refusal (mirrors
        # TestComputeOne.test_grade_window_threads_through_without_bypassing_guard).
        comps = [_make_comp(p, 9.0) for p in [40, 42, 44, 45, 41]]
        fake_result = [{
            "input": {"_req_id": 0, "title": "FF", "issue": "63",
                      "year": 2015, "grade": 9.6, "item_id": "1"},
            "comps": comps, "queries_used": [{"tier": "base"}],
        }]
        with patch("fmv_runner._fetch_comps", return_value=fake_result), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}), \
             patch("fmv_runner._fetch_active_asks",
                   return_value={"low": 300.0, "n": 2}) as mock_fetch:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        row = json.loads(out_path.read_text())[0]
        assert row["fmv"]["flag_reason"] == "one_sided"
        assert row["fmv"]["active_ask_low"] == 300.0
        assert row["fmv"]["active_ask_n"] == 2
        # The invariant the ticket pins: the ceiling never becomes a price.
        assert row["fmv"]["fmv_low"] is None
        assert row["fmv"]["fmv_high"] is None
        assert row["fmv"]["max_bid"] is None
        mock_fetch.assert_called_once()
        _, kwargs = mock_fetch.call_args
        assert kwargs["certifier"] is None
        assert kwargs["label"] is None

    def test_refused_certified_punt_row_gets_the_ceiling_in_a_live_run(
            self, tmp_path, server_url):
        batch = [{"item_id": "1", "title": "Batman", "issue": "227",
                  "year": 1974, "grade": 4.5, "certifier": "cgc",
                  "label": "signature_series"}]
        batch_path = tmp_path / "b.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "o.json"
        with patch("fmv_runner._fetch_comps", return_value=[]), \
             patch("fmv_runner._upsert_fmv",
                   return_value={"comic_id": 42, "fmv_id": 7,
                                "certifier": "cgc"}), \
             patch("fmv_runner._probe_certifier_support", return_value=True), \
             patch("fmv_runner._fetch_active_asks",
                   return_value={"low": 1495.0, "n": 1}) as mock_fetch:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        row = json.loads(out_path.read_text())[0]
        assert row["fmv"]["flag_reason"] == "label_signature_series"
        assert row["fmv"]["active_ask_low"] == 1495.0
        assert row["fmv"]["active_ask_n"] == 1
        assert row["fmv"]["fmv_low"] is None
        assert row["fmv"]["fmv_high"] is None
        assert row["fmv"]["max_bid"] is None
        _, kwargs = mock_fetch.call_args
        assert kwargs["certifier"] == "cgc"
        assert kwargs["label"] == "signature_series"

    def test_a_priced_row_in_the_same_batch_never_triggers_a_fetch(
            self, tmp_path, server_url):
        """One priced book, one refused book, ONE batch — proves the ask
        fetch is per-refused-row, not per-batch, and a priced neighbour
        doesn't leak a spurious fetch onto it."""
        batch = [
            {"item_id": "1", "title": "X", "issue": "1", "year": 2015,
             "grade": 8.0},  # will price cleanly
            {"item_id": "2", "title": "FF", "issue": "63", "year": 2015,
             "grade": 9.6},  # will refuse one_sided
        ]
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps(batch))
        out_path = tmp_path / "out.json"
        priced_comps = [_make_comp(p, 8.0) for p in [10, 11, 12, 13, 14]]
        refused_comps = [_make_comp(p, 9.0) for p in [40, 42, 44, 45, 41]]
        fake_results = [
            {"input": {"_req_id": 0, "title": "X", "issue": "1", "year": 2015,
                      "grade": 8.0, "item_id": "1"},
             "comps": priced_comps, "queries_used": [{"tier": "base"}]},
            {"input": {"_req_id": 1, "title": "FF", "issue": "63",
                      "year": 2015, "grade": 9.6, "item_id": "2"},
             "comps": refused_comps, "queries_used": [{"tier": "base"}]},
        ]
        with patch("fmv_runner._fetch_comps", return_value=fake_results), \
             patch("fmv_runner._upsert_fmv", return_value={"id": 1}), \
             patch("fmv_runner._fetch_active_asks",
                   return_value={"low": 300.0, "n": 2}) as mock_fetch:
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        out = json.loads(out_path.read_text())
        priced_row = next(r for r in out if r["input"]["item_id"] == "1")
        refused_row = next(r for r in out if r["input"]["item_id"] == "2")
        assert priced_row["fmv"]["flag_reason"] is None
        assert "active_ask_low" not in priced_row["fmv"]
        assert refused_row["fmv"]["flag_reason"] == "one_sided"
        assert refused_row["fmv"]["active_ask_low"] == 300.0
        mock_fetch.assert_called_once()  # only the refused book fetched



# ─── BUI-951: `comic-fmv --slab-watch-collect` ─────────────────────────────────

from datetime import datetime, timedelta, timezone  # noqa: E402 — appended (BUI-951)


def _watch_item(comic_id, title, issue, year=None, certifier="cgc",
                raw_high=250.0, reason="threshold"):
    return {"comic_id": comic_id, "title": title, "issue": issue, "year": year,
            "raw_high": raw_high, "reason": reason, "certifier": certifier}


def _watch_body(items):
    return {"threshold": 100.0, "count": len(items), "items": items}


def _ledger_ts_row(days_old, *, certifier="cgc", product_id="L1", field="observed_at"):
    ts = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    row = {"product_id": product_id, "price": 700.0, "grade": 9.0,
           "sold_date": "2026-08-01", "certifier": certifier, "label": "universal"}
    row[field] = ts
    return row


def _collect_result(req_id, title, issue, year, *, certifier="cgc",
                    slab_comps=None, comps=None, error=None,
                    queries_used=None, graded_identity_dropped_ids=None):
    return {
        "input": {"_req_id": req_id, "title": title, "issue": issue,
                  "year": year, "certifier": certifier},
        "comps": comps if comps is not None else [],
        "slab_comps": slab_comps if slab_comps is not None else [],
        "queries_used": (queries_used if queries_used is not None
                         else [{"tier": "base", "cached": False}]),
        "error": error,
        "graded_identity_dropped_ids": graded_identity_dropped_ids or [],
    }


class TestParseLedgerTimestamp:
    def test_iso_with_offset_round_trips(self):
        dt = fmv_runner._parse_ledger_timestamp("2026-08-25T12:00:00+00:00")
        assert dt == datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)

    def test_sqlite_naive_string_is_assumed_utc(self):
        """`last_seen_at` is SQLite's own `datetime('now')` — naive, UTC."""
        dt = fmv_runner._parse_ledger_timestamp("2026-08-25 12:00:00")
        assert dt == datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)

    def test_z_suffix_is_normalized(self):
        dt = fmv_runner._parse_ledger_timestamp("2026-08-25T12:00:00Z")
        assert dt == datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)

    def test_garbage_and_none_return_none(self):
        assert fmv_runner._parse_ledger_timestamp("not a date") is None
        assert fmv_runner._parse_ledger_timestamp(None) is None
        assert fmv_runner._parse_ledger_timestamp("") is None
        assert fmv_runner._parse_ledger_timestamp(12345) is None


class TestSlabLedgerFreshest:
    def test_empty_rows_is_none(self):
        assert fmv_runner._slab_ledger_freshest([]) is None

    def test_all_unparseable_is_none(self):
        rows = [{"observed_at": "garbage", "last_seen_at": None}]
        assert fmv_runner._slab_ledger_freshest(rows) is None

    def test_picks_the_max_across_rows_and_fields(self):
        rows = [
            {"observed_at": "2026-08-01T00:00:00+00:00", "last_seen_at": None},
            {"observed_at": None, "last_seen_at": "2026-08-20 00:00:00"},
        ]
        freshest = fmv_runner._slab_ledger_freshest(rows)
        assert freshest == datetime(2026, 8, 20, tzinfo=timezone.utc)


class TestSlabWatchMaxRequests:
    def test_override_wins(self, monkeypatch):
        monkeypatch.setenv("SLAB_WATCH_MAX_REQUESTS", "5")
        assert fmv_runner._slab_watch_max_requests(10) == 10

    def test_env_var_parses(self, monkeypatch):
        monkeypatch.setenv("SLAB_WATCH_MAX_REQUESTS", "5")
        assert fmv_runner._slab_watch_max_requests(None) == 5

    def test_invalid_env_warns_and_falls_back(self, monkeypatch, capsys):
        monkeypatch.setenv("SLAB_WATCH_MAX_REQUESTS", "not-a-number")
        assert (fmv_runner._slab_watch_max_requests(None)
               == fmv_runner._SLAB_WATCH_COLLECT_DEFAULT_MAX_REQUESTS)
        assert "does not parse" in capsys.readouterr().err

    def test_default_with_nothing_set(self, monkeypatch):
        monkeypatch.delenv("SLAB_WATCH_MAX_REQUESTS", raising=False)
        assert (fmv_runner._slab_watch_max_requests(None)
               == fmv_runner._SLAB_WATCH_COLLECT_DEFAULT_MAX_REQUESTS)


class TestSlabWatchCollectRun:
    """`comic-fmv --slab-watch-collect` end to end, HTTP/subprocess faked."""

    def test_missing_server_url_returns_2_no_ping(self):
        with patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=None)
        assert code == 2
        post.assert_not_called()

    def test_failed_watch_set_read_returns_2_no_ping(self, server_url, capsys):
        with patch("fmv_runner._get_json_or_warn",
                   return_value=fmv_runner._LOOKUP_FAILED), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)
        assert code == 2
        assert "did not start" in capsys.readouterr().err
        post.assert_not_called()

    def test_skip_by_21_days_freshness(self, server_url, capsys):
        """A book with a slab observation inside the 21-day window is
        skipped without spending a provider request; a book with none (or a
        stale one) is queued for fetch."""
        items = [_watch_item(1, "Fresh Book", "1"),
                 _watch_item(2, "Stale Book", "1")]

        def ledger_side_effect(_server, *, title, issue, year, pool, certifier):
            assert pool == "slab"
            if title == "Fresh Book":
                return [_ledger_ts_row(5)]
            return [_ledger_ts_row(30)]  # older than the 21-day window

        fetch = MagicMock(return_value=[
            _collect_result(0, "Stale Book", "1", None),
        ])
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", side_effect=ledger_side_effect), \
             patch("fmv_runner._fetch_comps", fetch), \
             patch("fmv_runner._post_comps", return_value=None), \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 0
        sent_books = fetch.call_args.args[0]
        assert [b["title"] for b in sent_books] == ["Stale Book"]
        out = capsys.readouterr().out
        assert "2 book(s) in the watch set" in out
        assert "1 skipped" in out
        assert "1 fetched" in out
        post.assert_called_once()

    def test_cap_stops_the_run_and_reports_leftovers(self, server_url, capsys):
        items = [_watch_item(1, "B", "1"), _watch_item(2, "C", "1"),
                 _watch_item(3, "D", "1")]
        fetch = MagicMock(return_value=[_collect_result(0, "B", "1", None)])
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._fetch_comps", fetch), \
             patch("fmv_runner._post_comps", return_value=None), \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(
                server_url=server_url, max_requests=1)

        assert code == 0  # nothing ATTEMPTED failed — the cap isn't a failure
        sent_books = fetch.call_args.args[0]
        assert len(sent_books) == 1
        assert sent_books[0]["title"] == "B"
        err = capsys.readouterr().err
        assert "cap (1) reached" in err
        assert "C #1" in err and "D #1" in err
        assert "B #1" not in err.split("cap (1) reached")[1]  # only leftovers named
        post.assert_called_once()  # the cap alone must not suppress the ping

    def test_write_failure_suppresses_the_ping(self, server_url):
        items = [_watch_item(1, "B", "1")]
        result = _collect_result(
            0, "B", "1", None,
            slab_comps=[_make_slab_comp(700, 9.0, "s0")])
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._fetch_comps", return_value=[result]), \
             patch("fmv_runner._post_comps", return_value=False), \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 1
        post.assert_not_called()

    def test_all_skipped_run_still_pings(self, server_url, capsys):
        """'Zero results is a success' — every book fresh means zero fetches,
        and that is still a completed, healthy run."""
        items = [_watch_item(1, "A", "1"), _watch_item(2, "B", "1")]
        fetch = MagicMock()
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps",
                   return_value=[_ledger_ts_row(1)]), \
             patch("fmv_runner._fetch_comps", fetch), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 0
        fetch.assert_not_called()
        post.assert_called_once()
        assert post.call_args.args[0] == f"{server_url}/api/heartbeat/slab-watch-collect"

    def test_the_cbcs_hand_case_picks_the_cbcs_certifier(self, server_url):
        """A future per-book grader override on the watch-set item must be
        honoured, not silently overwritten with the "cgc" default — and a
        CGC comp that rides along in the same graded-only response must not
        be posted for a CBCS target (the identity guard, same as the live
        pricing path's `live_slab` filter)."""
        items = [_watch_item(1, "Detective Comics", "27", certifier="cbcs")]
        result = _collect_result(
            0, "Detective Comics", "27", None, certifier="cbcs",
            slab_comps=[
                _make_slab_comp(500, 9.0, "cbcs1", certifier="cbcs"),
                _make_slab_comp(9999, 9.0, "cgc-noise", certifier="cgc"),
            ])
        post_comps = MagicMock(return_value=True)
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]) as ledger, \
             patch("fmv_runner._fetch_comps", return_value=[result]) as fetch, \
             patch("fmv_runner._post_comps", post_comps), \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post"):
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 0
        assert fetch.call_args.args[0][0]["certifier"] == "cbcs"
        assert ledger.call_args.kwargs["certifier"] == "cbcs"
        posted_comic_id, raw_arg, slab_arg = post_comps.call_args.args[1:4]
        assert posted_comic_id == 1
        assert raw_arg == []
        assert [c["product_id"] for c in slab_arg] == ["cbcs1"]

    def test_a_fetch_error_is_not_mistaken_for_zero_comps(self, server_url, capsys):
        """BUI-565/570 class: a per-book crash surfaces as `result["error"]`
        set, not as an empty `slab_comps` list read as a genuine zero."""
        items = [_watch_item(1, "B", "1")]
        result = _collect_result(0, "B", "1", None, error="provider timeout")
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._fetch_comps", return_value=[result]), \
             patch("fmv_runner._post_comps") as post_comps, \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 1
        post_comps.assert_not_called()  # never posts from a failed fetch
        post.assert_not_called()
        assert "fetch-err" in capsys.readouterr().err

    def test_all_queries_errored_is_also_a_fetch_failure(self, server_url):
        """The other BUI-565/570 shape: no per-book raise, but every query in
        the trail carries its own `error` — `_is_fetch_error`'s signal."""
        items = [_watch_item(1, "B", "1")]
        result = _collect_result(
            0, "B", "1", None,
            queries_used=[{"tier": "base", "error": "RateLimiter 10001"}])
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._fetch_comps", return_value=[result]), \
             patch("fmv_runner._post_comps") as post_comps, \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 1
        post_comps.assert_not_called()
        post.assert_not_called()

    def test_total_fetch_failure_returns_1_no_ping(self, server_url, capsys):
        items = [_watch_item(1, "B", "1")]
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._fetch_comps", return_value=None), \
             patch("fmv_runner.requests.post") as post:
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 1
        post.assert_not_called()
        assert "batch comp fetch failed" in capsys.readouterr().err

    def test_malformed_watch_item_is_skipped_not_fatal(self, server_url, capsys):
        items = [{"comic_id": None, "title": "No Id", "issue": "1",
                 "certifier": "cgc"},
                 _watch_item(2, "Fine Book", "1")]
        fetch = MagicMock(return_value=[_collect_result(0, "Fine Book", "1", None)])
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._fetch_comps", fetch), \
             patch("fmv_runner._post_comps", return_value=None), \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post"):
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 0
        sent_books = fetch.call_args.args[0]
        assert [b["title"] for b in sent_books] == ["Fine Book"]
        assert "malformed watch-set item" in capsys.readouterr().err

    def test_summary_counts_rows_posted_and_dropped_by_guards(
            self, server_url, capsys):
        items = [_watch_item(1, "B", "1")]
        result = _collect_result(
            0, "B", "1", None,
            slab_comps=[
                _make_slab_comp(700, 9.0, "s0", certifier="cgc"),
                _make_slab_comp(900, 9.2, "s1", certifier="cgc"),
                # A different certifier's comp rides along in the same
                # response (BUI-929) and must be excluded, not posted.
                _make_slab_comp(9999, 9.0, "s2", certifier="cbcs"),
            ])
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[]), \
             patch("fmv_runner._fetch_comps", return_value=[result]), \
             patch("fmv_runner._post_comps", return_value=True), \
             patch("fmv_runner._post_comps_exclusions", return_value=0), \
             patch("fmv_runner.requests.post"):
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 0
        out = capsys.readouterr().out
        assert "1 book(s) in the watch set" in out
        assert "0 skipped" in out
        assert "1 fetched" in out
        assert "2 slab row(s) posted" in out
        assert "1 row(s) dropped by identity guards" in out

    def test_ledger_dropped_ids_are_stamped_via_the_shared_exclusion_helper(
            self, server_url):
        """Reuses `_post_comps_exclusions` exactly as the live pricing path's
        `_compute_graded_one` does (BUI-946/947): a stored ledger row sharing
        a product_id this run's guards just dropped gets stamped."""
        items = [_watch_item(1, "B", "1")]
        stored = _ledger_ts_row(30, product_id="L1")  # stale -> not skipped
        result = _collect_result(
            0, "B", "1", None,
            graded_identity_dropped_ids=[{"product_id": "L1", "code": "cross_title"}])
        exclusions = MagicMock(return_value=1)
        with patch("fmv_runner._get_json_or_warn", return_value=_watch_body(items)), \
             patch("fmv_runner._fetch_ledger_comps", return_value=[stored]), \
             patch("fmv_runner._fetch_comps", return_value=[result]), \
             patch("fmv_runner._post_comps", return_value=None), \
             patch("fmv_runner._post_comps_exclusions", exclusions), \
             patch("fmv_runner.requests.post"):
            code = fmv_runner.run_slab_watch_collect(server_url=server_url)

        assert code == 0
        dropped_rows_arg = exclusions.call_args.args[1]
        assert [r["product_id"] for r in dropped_rows_arg] == ["L1"]


class TestEmptyPoolFlag:
    """BUI-1029: an n=0 row ends with a flag_reason, except where a flagged
    upsert would wipe an existing price."""

    def _post(self, server_url, comps):
        result = {"input": {"title": "Thor .5", "issue": "137", "grade": 8.0},
                  "comps": comps}
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"comic_id": 7, "fmv_id": 3, "id": 7}
        with patch("fmv_runner.requests.post", return_value=mock_resp) as post:
            fmv_runner._compute_and_upsert_one(
                result, {"title": "Thor .5", "issue": "137", "grade": 8.0},
                server_url=server_url)
        return post.call_args.kwargs["json"]

    def test_zero_raw_comps_posts_flag(self, server_url):
        assert self._post(server_url, [])["fmv_flag_reason"] == "too_sparse"

    def test_comps_present_none_in_window_posts_flag(self, server_url):
        comps = [_make_comp(p, 1.0) for p in (10, 11, 12, 13, 14, 15)]
        body = self._post(server_url, comps)
        assert body["fmv_comps"] == 0
        assert body["fmv_flag_reason"] == "too_sparse"
        assert body["fmv_high"] is None

    def test_priced_row_keeps_null_flag_stub(self, server_url, monkeypatch):
        monkeypatch.setattr(fmv_runner, "_db_lookup_by_identity",
                            lambda *a, **k: [{"fmv_low": 10, "fmv_high": 20}])
        assert self._post(server_url, [])["fmv_flag_reason"] is None

    def test_lookup_failure_keeps_null_flag_stub(self, server_url, monkeypatch):
        def boom(*a, **k):
            raise fmv_runner._DbLookupFailed("down")
        monkeypatch.setattr(fmv_runner, "_db_lookup_by_identity", boom)
        assert self._post(server_url, [])["fmv_flag_reason"] is None

    def test_print_table_renders_flagged_n0_row(self, capsys):
        rows = [{"input": {"title": "Thor .5", "issue": "137", "grade": 8.0},
                 "fmv": {"flag_reason": "too_sparse", "fmv_low": None,
                         "fmv_high": None, "median": None, "max_bid": None,
                         "n": 0, "cv_pct": "n/a", "confidence": "LOW"},
                 "source": "fresh"}]
        fmv_runner._print_table(rows)
        out = capsys.readouterr().out
        assert "manual:too_sparse" in out
        assert "Thor .5" in out


class TestListingTitleRefusal:
    """BUI-1225: a listing-style `title` is refused per-row before any
    lookup, fetch, or upsert."""

    @pytest.mark.parametrize("title", [
        "X-Men # 97 - 1st Lilandra Fine/VF Cond",
        "Amazing Spider-Man - Key Issue",
        "Hulk NM- copy",
        "Hulk VF/NM",
        "Hulk Near Mint",
        "Hulk Condition report",
    ])
    def test_noise_detected(self, title):
        assert fmv_runner._listing_title_noise(title)

    @pytest.mark.parametrize("title", [
        "X-Men", "The Amazing Spider-Man", "Giant-Size X-Men",
        "Marvel Team-Up", "Spider-Man 2099", "Conan the Barbarian",
        "Fantastic Four", "Nova", "Avengers Vs. X-Men", None,
    ])
    def test_real_series_names_pass(self, title):
        assert fmv_runner._listing_title_noise(title) is None

    def test_zero_lookup_fetch_and_upsert_for_flagged_row(
            self, tmp_path, server_url, capsys):
        batch_path = tmp_path / "batch.json"
        batch_path.write_text(json.dumps([
            {"item_id": "1", "title": "X-Men # 97 - 1st Lilandra Fine/VF Cond",
             "issue": "97", "year": 1976, "grade": 9.0},
            {"item_id": "2", "title": "Raw", "issue": "1", "year": 1990,
             "grade": 9.0},
        ]))
        out_path = tmp_path / "out.json"
        fetch_mock = MagicMock(return_value=[
            {"input": {"_req_id": 1, "title": "Raw", "issue": "1",
                       "year": 1990, "grade": 9.0, "item_id": "2"},
             "comps": [_make_comp(p, 9.0) for p in [50, 55, 60, 65, 70]],
             "queries_used": [{"tier": "base", "cached": False}]},
        ])
        upsert_mock = MagicMock(return_value={"comic_id": 99, "fmv_id": 5})
        lookup_mock = MagicMock(return_value=[])
        with patch("fmv_runner._fetch_comps", fetch_mock), \
             patch("fmv_runner._upsert_fmv", upsert_mock), \
             patch("fmv_runner._db_lookup_by_identity", lookup_mock):
            fmv_runner.run(batch_path=str(batch_path), out_path=str(out_path),
                           max_age_days=7, force=False, quiet=True,
                           server_url=server_url)
        out = json.loads(out_path.read_text())
        assert out[0]["source"] == "skipped_listing_title"
        assert out[0]["fmv"] is None
        assert "BUI-1225" in out[0]["error"]
        sent = fetch_mock.call_args.args[0]
        assert [b["title"] for b in sent] == ["Raw"]
        assert upsert_mock.call_count == 1
        assert upsert_mock.call_args.args[1]["title"] == "Raw"
        assert all("Lilandra" not in str(c) for c in lookup_mock.call_args_list)
        assert out[1]["source"] == "fresh"
        assert "listing title" in capsys.readouterr().err


class TestCachedMediumLowParity:
    """BUI-1228: a stored 'low' collapses MEDIUM-LOW and LOW; the cache hit
    must reproduce the fresh run's photo-grade haircut for MEDIUM-LOW."""

    @staticmethod
    def _comps(prices):
        return [{"price": p, "grade": 8.0, "product_id": str(i), "title": ""}
                for i, p in enumerate(prices)]

    @staticmethod
    def _row(fresh):
        return {
            "fmv_low": fresh["fmv_low"], "fmv_high": fresh["fmv_high"],
            "fmv_comps": fresh["n"], "fmv_median": fresh["median"],
            "fmv_bid_tier": fresh["bid_tier"],
            "fmv_confidence": fmv_runner._confidence_to_db_label(
                fresh["confidence"]),
            "fmv_notes": "window=1.0 | cv=n/a | label=" + fresh["confidence"],
        }

    @pytest.mark.parametrize("gc", ["high", "medium", "medium-low", "low"])
    def test_medium_low_cache_hit_matches_fresh(self, gc):
        fresh = fmv_math.compute_fmv(self._comps([20, 50, 100]), 8.0,
                                     grade_confidence=gc)
        assert fresh["confidence"] == "MEDIUM-LOW"
        cached = fmv_runner._fmv_from_db_row(self._row(fresh), gc)
        assert cached["bid_factor"] == fresh["bid_factor"]
        assert cached["max_bid"] == fresh["max_bid"]

    def test_medium_low_photo_graded_bids_070(self):
        fresh = fmv_math.compute_fmv(self._comps([20, 50, 100]), 8.0,
                                     grade_confidence="high")
        assert fresh["bid_factor"] == 0.70
        cached = fmv_runner._fmv_from_db_row(self._row(fresh), "high")
        assert cached["bid_factor"] == 0.70

    def test_low_cache_hit_stays_060(self):
        fresh = fmv_math.compute_fmv(self._comps([20, 50]), 8.0,
                                     grade_confidence="high")
        row = self._row(fresh)
        assert row["fmv_bid_tier"] == "VERY LOW"
        assert fmv_runner._fmv_from_db_row(row, "high")["bid_factor"] == 0.60

    def test_low_row_without_tier_stays_conservative(self):
        fresh = fmv_math.compute_fmv(self._comps([20, 50, 100]), 8.0,
                                     grade_confidence="high")
        row = self._row(fresh)
        row["fmv_bid_tier"] = None  # row written before BUI-1219
        assert fmv_runner._fmv_from_db_row(row, "high")["bid_factor"] == 0.60
