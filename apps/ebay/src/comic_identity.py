#!/usr/bin/env python3
"""comic_identity: deterministic freeform-title → comic-identity logic.

BUI-253 Step 1 consolidated the title-parsing / deterministic reject helpers
that used to live in seller_scan.py (grown across BUI-135, BUI-221,
BUI-226..245, BUI-261) so seller_scan.py, wishlist_sellers.py, and
(eventually) a standalone comic-identify CLI + the LLM skills all share ONE
implementation instead of re-deriving these rules. Every symbol from Step 1
is unchanged from its seller_scan.py original and is re-exported from
seller_scan.py so no caller had to change.

BUI-253 Step 2 adds the genuinely new title→identity logic on top of those
helpers: identify_comic() (freeform title → ComicIdentity — series, issue,
year, volume, edition, lot detection + expansion), and score_against_wish()
(the fuzzy-match scorer extracted out of seller_scan.match_listing so the
scoring math lives alongside the identity it scores against). See the
docstrings on identify_comic and ComicIdentity for the extraction rules and
confidence scale.

Co-located with its two code consumers (seller_scan.py, wishlist_sellers.py)
in apps/ebay/src — NOT a packages/ workspace package, since the overlay never
parses freeform eBay titles and there is no cross-repo consumer today.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field

# BUI-327: paren-year / plausible-year / edition-classification helpers moved
# out to comic_identity_year.py (this file had grown to ~1560 lines after
# BUI-316) — re-exported here (same convention BUI-253 Step 1 used for the
# seller_scan.py -> comic_identity.py move) so no existing caller had to
# change. See comic_identity_year.py's module docstring for the cluster
# boundaries and why _classify_edition_kind's back-reference into this module
# is a deferred (call-time) import rather than a top-level one.
from grade_tokens import (  # BUI-932/BUI-934
    resolve_certifier_token,
    strip_certification_tokens,
)

from comic_identity_year import (  # noqa: F401 — re-exported for callers
    _all_title_years,
    _ANNUAL_RE,
    _BARE_YEAR_RE,
    _classify_edition_kind,
    _coerce_publication_year,
    _COLLECTED_EDITION_MARKERS,
    _FACSIMILE_MARKERS,
    _GIANT_SIZE_RE,
    _is_plausible_year,
    _KING_SIZE_RE,
    _MAX_PLAUSIBLE_YEAR,
    _MIN_PLAUSIBLE_YEAR,
    _PROMO_REPRINT_MARKERS,
    _title_paren_years,
    _title_cover_date_years,
    _TREASURY_RE,
    confident_cover_year,
)

# ─── Text normalization ────────────────────────────────────────────────────

_STOPWORDS = frozenset({"the", "a", "an", "of", "and", "in", "vol", "comics"})


def _normalize(text):
    """Lowercase and strip non-alphanumeric characters."""
    return re.sub(r"[^a-z0-9 ]", " ", text.lower())


# BUI-135: numeric grade tokens (CGC/CBCS slab grades and raw grade shorthand)
# look like "7.0", "8.5", "9.2", "9.4". _normalize() replaces the "." with a
# space, orphaning the integer part ("7.0" -> "7 0"); match_listing's bare-\bN\b
# issue branch then matched that orphaned "7" as wish issue #7, producing
# false positives at score 1.00 (seller comichunterlv: 61 of 62 false). Strip
# the whole decimal-grade token *before* normalizing so neither half survives.
# This catches the raw forms too ("F/VF 7.0", "VF/NM 9.0") which the
# certifier-token skip guard in main() (BUI-934: grade_tokens.resolve_
# certifier_token) does NOT — they carry no certifier name at all.
_GRADE_RE = re.compile(r"\b\d{1,2}\.\d\b")

# BUI-135 (code-review follow-up): a grade written WITHOUT a decimal still
# orphans into a fake issue number ("VF/NM 9" -> bare "9" matched wish #9).
# Strip a bare integer ONLY when it's prefixed by a grade-letter token
# (VF, NM, FN, GD, VG, F, G, optionally combined like "F/VF" or "NM+"), so we
# kill grade-shorthand digits without touching a plain "\bN\b" that has no
# grade word in front of it (e.g. "X-Men 9" or "#9" must still match issue 9 —
# the matcher's loose bias is preserved).
_GRADE_LETTER_RE = re.compile(
    r"\b(?:VF|NM|FN|GD|VG|F|G)(?:[/+-]*(?:VF|NM|FN|GD|VG|F|G))*[/+-]*\s*\d{1,2}\b",
    re.IGNORECASE,
)


def _strip_grades(text):
    """Remove grade tokens so their digits can't be mistaken for an issue
    number. Covers decimal grades ('7.0', '9.4') and grade-letter-prefixed
    bare integers ('VF 9', 'VF/NM 9', 'NM 8', 'FN+ 6'). A plain bare integer
    with no grade-letter prefix is deliberately left alone so a real issue
    number ('X-Men 9', '#9') still matches. See BUI-135.

    BUI-932: also strips certifier names (CGC/CBCS), the Signature Series
    abbreviation (SS), and page-quality tokens (OW/W, White Pages, ...) via
    grade_tokens.strip_certification_tokens, so a certified title's own
    _title_norm reads the same as its raw counterpart once include_graded
    lets it reach this matching path — see that function's docstring."""
    text = _GRADE_RE.sub(" ", text)
    text = _GRADE_LETTER_RE.sub(" ", text)
    text = strip_certification_tokens(text)
    return text


def _series_tokens(series):
    """Return significant tokens from a series name."""
    return [t for t in _normalize(series).split() if len(t) >= 2 and t not in _STOPWORDS]


# ─── Edition patterns ──────────────────────────────────────────────────────
# Edition words that signal a special printing type.  If a listing title
# contains one but the wish-item series does NOT, the listing is an obvious
# non-match and can be rejected before fuzzy scoring (hard_reject rule 2).
# Giant[-\s]Size and King[-\s]Size match both hyphenated and spaced forms.
# "special" is intentionally excluded: it's a common cover/variant descriptor
# ("Special Edition cover", "Holiday Special variant") and a hard-reject on
# bare \bspecial\b causes too many false negatives (BUI-221 Finding 3).
_EDITION_PATTERNS = [
    re.compile(r"\bannual\b", re.IGNORECASE),
    re.compile(r"\bgiant[\s-]size\b", re.IGNORECASE),
    re.compile(r"\bking[\s-]size\b", re.IGNORECASE),
    re.compile(r"\btreasury\b", re.IGNORECASE),
]

# BUI-261: shared building block for the generic numeric-list branches below.
# Matches one lot "member": an optional '#' + a 1-3 digit run, bounded so it
# can never bind to part of a longer run (a 4-digit YEAR, or the "6" in a SKU
# token like "X6" — \b requires a non-word char on both sides, and a letter
# immediately touching a digit is NOT a boundary) and never bind to half of a
# decimal grade ("9.4/9.6" — the lookaround pair excludes any digit run that
# is directly preceded or followed by a '.').  This is what makes the generic
# separator-chain branches below safe to add without regressing the BUI-243
# guards (year-span carve-out, SKU tokens) or false-firing on grade ratios.
_LOT_MEMBER = r"#?\s*(?<!\.)\b\d{1,3}\b(?!\.\d)"

# Multi-comic-lot signals.  Any match → listing is a bundle, not a single issue.
_LOT_RE = re.compile(
    r"\blot\s+of\b"           # "lot of"
    r"|\b\d+\s+lot\b"         # "5 lot", "10-comic lot"
    r"|\blot\s+\d+"           # "lot 5", "lot 10"
    # BUI-261: bare "lot" catch-all. Comics titles essentially never use "lot"
    # as anything but a bundle signal, so this alone subsumes the three
    # narrower branches above — they're kept for documentation/history and
    # because their tests assert the exact substrings.
    r"|\blot\b"
    r"|\bcollection\b"         # "complete collection", "run collection"
    r"|\bcomplete\s+run\b"     # "complete run"
    r"|\bcomplete\s+set\b"     # BUI-243: "complete set" (full-run bundles)
    r"|\bset\s+of\b"          # "set of 10"
    r"|#\d+\s*-\s*#?\d+"      # issue range: "#1-#10" or "#1-10" (# required on
                               # the first number so bare "YYYY-YYYY" run ranges
                               # in single-issue titles don't false-reject)
    # BUI-243: quantity-word-prefixed ranges — "Books 1-4", "issues 2-4", "issue 1-6".
    # The bare-number range branch requires a quantity word as prefix so that a bare
    # "YYYY-YYYY" year-span in a single-issue title (e.g. "ASM #4 1962-1963") never
    # matches.  '#' is handled by the existing #\d+-#?\d+ branch above.
    # The \d{1,3} bound (NOT \d+) is load-bearing: it stops a 4-digit YEAR span that
    # follows the quantity word — e.g. "First Issue 1962-1963", "Key Issue 1962-1964",
    # "issue 1963-1964" — from being read as an issue range. Issue numbers in a range
    # are 1-3 digits; a >999 issue in a range is vanishingly rare (and the failure
    # direction there is a missed lot-reject, which is the safe side).
    r"|\b(?:books?|issues?)\s*\d{1,3}\s*-\s*#?\d{1,3}\b"
    # BUI-243: spelled-out range — "issues 1 through 6", "books 1 through 4"
    r"|\b(?:books?|issues?)\s+\d{1,3}\s+through\s+\d{1,3}\b"
    # BUI-261: bare "#N through M" / "N through M" — the branch above requires
    # a literal "issues"/"books" word; real titles often drop it entirely
    # (e.g. "The Eternals #1 through 10").
    r"|#\d{1,3}\s+through\s+\d{1,3}\b"
    r"|\b\d{1,3}\s+through\s+\d{1,3}\b"
    # BUI-261: generic numeric-list detector — 3+ members chained by any mix
    # of comma/slash/ampersand/dash ("164/165/166/168", "33,45,50,53,63,81,86",
    # "92-93-94-95-96", "#64, #65 & #66"). Requiring 2+ separators (3+ members)
    # for a comma/dash-only chain preserves the BUI-221/BUI-243 carve-out for a
    # bare 2-member dash pair ("129-150", "1962-1963") — those stay ambiguous
    # (year span / price span) and are intentionally left alone.
    rf"|{_LOT_MEMBER}(?:\s*[,/&-]\s*{_LOT_MEMBER}){{2,}}"
    # BUI-261 (PR review fix): a 2-member AMPERSAND pair is unambiguous on its
    # own — "&" is never used to write a single number or a year/price span
    # ("Dark Knight Returns # 1 & 3"). "/" is deliberately EXCLUDED from this
    # 2-member branch (unlike the 3+ member branch above): "/" is overloaded
    # in real listings with ratio/incentive variants and half-issues — "ASM
    # #300 1/100 variant", "Batman #92 1/25 variant", "Batman #1/2" (a Wizard
    # half-issue) are all genuine SINGLE-issue titles, not lots, and hard_reject
    # must never drop a genuine single-issue copy. A genuine 2-member slash
    # LOT ("STRANGE TALES 164/165") falls through to Haiku instead — the safe
    # under-reject direction; a 3+ member slash chain ("164/165/166") is still
    # caught by the branch above.
    rf"|{_LOT_MEMBER}\s*&\s*{_LOT_MEMBER}"
    # BUI-1201: a space-separated run that ENDS in a dash range — "Amazing
    # Spider-man 1 2 3 4 5 6 7 8 9 10 11 12-50 All CGC 4.0". Needs 3+ spaced
    # members before the range, so 4+ numbers in all. The bare spaced run
    # ("Batman 655 656 657 658") stays comp-only (BUI-637), and a 2-member
    # dash pair ("129-150", "Reprints #180 181") stays unmatched.
    rf"|{_LOT_MEMBER}(?:\s+{_LOT_MEMBER}){{2,}}\s*-\s*{_LOT_MEMBER}",
    re.IGNORECASE,
)

# ─── Lot count vs. parsed-range mismatch (BUI-261) ───────────────────────────

_LOT_STATED_COUNT_RE = re.compile(r"\blot\s+of\s+(\d{1,3})\b", re.IGNORECASE)
_LOT_ISSUE_RANGE_RE = re.compile(r"#\s*(\d{1,3})\s*-\s*#?\s*(\d{1,3})\b")


def lot_count_mismatch(title: str) -> bool:
    """Return True if a stated "Lot of N" count contradicts the size of an
    explicit "#start-end" issue range also present in the title.

    Example: "Lot of 11 Comics ... #1-10" claims 11 books over a range that
    only spans 10 issues — a parsing red flag worth surfacing rather than
    silently trusting either number.

    FAIL-OPEN (BUI-261): this is a diagnostic flag for a caller to act on
    (e.g. log a warning, or double-check before expanding a lot into
    constituent issues) — not a rejection gate; _LOT_RE already hard-rejects
    anything phrased as "lot of N" regardless of what this returns. Returns
    False whenever the stated count or an explicit range is missing, or the
    range is malformed (end < start) — ambiguous input is never reported as
    a mismatch.
    """
    stated_m = _LOT_STATED_COUNT_RE.search(title or "")
    if not stated_m:
        return False
    stated = int(stated_m.group(1))

    range_m = _LOT_ISSUE_RANGE_RE.search(title)
    if not range_m:
        return False
    start, end = int(range_m.group(1)), int(range_m.group(2))
    if end < start:
        return False
    return (end - start + 1) != stated


# ─── Series-volume (era) disambiguation (BUI-226) ────────────────────────────
# Helpers for matching listings against the correct series era/volume.
#
# series_year_range is ported from
# packages/locg-cli/src/locg/collection_cache.py — keep in sync if the locg
# source changes.  The locg version uses the same _DASH_CLASS / regex shapes;
# they are inlined here because apps/ebay is NOT a uv workspace member and
# cannot import locg.

_ERA_DASH_CLASS = r"[-–—−]"  # ASCII hyphen, en-dash, em-dash, minus
_ERA_YEAR_RANGE_RE = re.compile(
    rf"\((\d{{4}})\s*{_ERA_DASH_CLASS}\s*(\d{{4}}|Present)\)", re.IGNORECASE
)
_ERA_BARE_YEAR_RE = re.compile(r"\s*\(\d{4}\)")
_ERA_OPEN_END = 9999  # sentinel for "(YYYY - Present)" open-ended ranges


def series_year_range(series_name: str) -> "tuple[int, int] | None":
    """Extract (begin_year, end_year) from a decorated LOCG series name, or None.

    Ported from packages/locg-cli/src/locg/collection_cache.py.
    ``(YYYY - Present)`` → open-ended (begin_year, 9999).
    A bare single year ``(YYYY)`` → (YYYY, YYYY) — not open-ended.
    Dash variants (en/em-dash) are accepted.

    Examples:
      "The Amazing Spider-Man (Vol. 1) (1963 - 1998)"  → (1963, 1998)
      "The Amazing Spider-Man (2022 - Present)"         → (2022, 9999)
      "Wolverine (1988)"                                → (1988, 1988)
    """
    if not series_name:
        return None
    m = _ERA_YEAR_RANGE_RE.search(series_name)
    if m:
        begin = int(m.group(1))
        end_tok = m.group(2)
        end = _ERA_OPEN_END if end_tok.lower() == "present" else int(end_tok)
        return (begin, end)
    bare = _ERA_BARE_YEAR_RE.search(series_name)
    if bare:
        yr = int(bare.group(0).strip().strip("()"))
        return (yr, yr)
    return None


def series_volume(series_name: str) -> "int | None":
    """Extract the volume number from a decorated LOCG series name, or None.

    Handles "(Vol. N)" and "(Volume N)" (case-insensitive).

    Examples:
      "The Amazing Spider-Man (Vol. 1) (1963 - 1998)" → 1
      "Wolverine (Volume 2) (1982 - 2003)"             → 2
      "Batman #100"                                    → None
    """
    m = re.search(r"\(Vol(?:ume)?\.?\s*(\d+)\)", series_name or "", re.IGNORECASE)
    return int(m.group(1)) if m else None


# BUI-327: the plausible cover-year window (_is_plausible_year and its two
# bounds) and _title_paren_years now live in comic_identity_year.py (imported
# and re-exported above) — see that module's docstring for the full cluster
# this belongs to.


def _title_volume(title: str) -> "int | None":
    """Extract an explicit volume number from a listing title, or None.

    Matches "vol N", "vol. N", "volume N" (case-insensitive, word-boundary).
    Parenthesized years are handled separately by _title_paren_years.

    Examples:
      "Amazing Spider-Man Vol 3 #7"  → 3
      "X-Men Volume 1 #94"           → 1
      "Amazing Spider-Man #7 VF"     → None
    """
    m = re.search(r"\bvol(?:ume)?\.?\s*(\d+)\b", title or "", re.IGNORECASE)
    return int(m.group(1)) if m else None


def era_mismatch(
    title: str,
    series_name: "str | None",
    release_year: "str | None" = None,  # BUI-240
) -> bool:
    """Return True (reject) only when the listing title clearly contradicts the wish era.

    FAIL-OPEN design (BUI-226): a false reject (dropping a genuine in-era copy
    the user wants) is worse than a false accept.  Returns False whenever a
    needed signal is missing from either side.  Only two high-precision signals:

      1. Parenthesized years in the title vs. the wish-item issue year or,
         as fallback, the series year range:

         - Signal 1 (BUI-240 — takes priority when ``release_year`` available):
           If ``release_year`` parses to a 4-digit int ``iy`` AND the title
           has at least one parenthesized year, reject if NONE of the title's
           years fall within ``[iy-1, iy+1]``.  This is strictly tighter than
           the range check: a 1999 listing for ASM Vol. 1 is rejected when the
           wished issue has release_year=1963 (iy±1=[1962,1964] excludes 1999),
           even though 1999=end+1 was within the series-range tolerance band.
           The year the series began is accepted too (BUI-1635): "Daredevil #16
           (1964)" is the 1966 book, cited by its series.

         - Signal 1-fallback (existing BUI-226 behavior): if ``release_year``
           is absent or unparseable, compare against the series year range with
           ±1 tolerance (BUI-214 cover-vs-onsale skew).

         - Titles with NO parenthesized year fail-open regardless of
           ``release_year`` (bare years are left to Haiku — unchanged).

      2. Explicit "vol N" in the title vs. the series volume number — e.g.
         "X-Men Vol 2 #94" vs. a Vol. 1 wish item.

    Bare/ambiguous years (no parentheses) and any other signals are left to
    the Haiku verify step.
    """
    if not series_name:
        return False

    # Signal 1: parenthesized years in title vs. issue release year or series year range.
    yrs = _title_paren_years(title)
    if yrs:
        # BUI-240: per-issue release year takes priority over series-range (tighter gate).
        iy: "int | None" = None
        if release_year is not None:
            try:
                parsed = int(str(release_year).strip())
                if len(str(parsed)) == 4:
                    iy = parsed
            except (ValueError, TypeError):
                pass

        if iy is not None:
            # Per-issue year available: reject if NONE of the title years are within
            # ±1. Sellers also cite the year the wish's series began (BUI-1635).
            began = (series_year_range(series_name) or (None,))[0]
            if not any(iy - 1 <= yr <= iy + 1 or yr == began for yr in yrs):
                return True
        else:
            # No per-issue year: fall back to series-range check (BUI-226).
            yr_range = series_year_range(series_name)
            if yr_range is not None:
                begin, end = yr_range
                if not any(begin - 1 <= yr <= end + 1 for yr in yrs):
                    return True

    # Signal 2: explicit volume in title vs. series volume.
    title_vol = _title_volume(title)
    if title_vol is not None:
        wish_vol = series_volume(series_name)
        if wish_vol is not None and title_vol != wish_vol:
            return True

    return False


def publication_year_mismatch(
    aspects: "dict | None",
    series_name: "str | None",
    release_year: "str | None" = None,
) -> bool:
    """Return True (reject) when item-specifics clearly contradict the wish series era.

    FAIL-OPEN design (BUI-229): returns False when any needed signal is missing.

    Priority:
      1. ``Publication Year`` present and parseable as a 4-digit int: reject iff
         outside ``[begin-1, end+1]`` (same ±1 tolerance as era_mismatch).
      2. ``Publication Year`` absent: conservative fallback using the ``Era`` aspect
         and the per-issue release year (BUI-231):
         - Parse ``release_year`` (4-char string from prepare_wish_items) into
           ``iy`` (int) if possible.
         - If ``Era`` contains "modern age":
           * ``iy is not None`` and ``iy < 1992`` → return True (reject: the wished
             issue predates Modern Age but the listing's Era says Modern Age).
           * ``iy is None`` and series range ``end < 1992`` → return True (old
             series-end fallback: preserves behavior when no per-issue year).
         - Otherwise → return False (fail-open).

    Reuses ``series_year_range`` for the year range.
    """
    if not aspects or not series_name:
        return False
    yr_range = series_year_range(series_name)
    if yr_range is None:
        return False
    begin, end = yr_range

    pub_year_raw = aspects.get("Publication Year")
    if pub_year_raw is not None:
        try:
            pub_year = int(str(pub_year_raw).strip())
        except (ValueError, TypeError):
            return False  # unparseable → fail-open
        if len(str(pub_year)) != 4:
            return False  # not a 4-digit year → fail-open
        return not (begin - 1 <= pub_year <= end + 1)

    # Publication Year absent — Era fallback (BUI-231: gate on per-issue year).
    era = str(aspects.get("Era", "")).lower()
    if "modern age" in era:
        # Parse per-issue release year if provided.
        iy: "int | None" = None
        if release_year is not None:
            try:
                parsed = int(str(release_year).strip())
                if len(str(parsed)) == 4:
                    iy = parsed
            except (ValueError, TypeError):
                pass
        if iy is not None:
            # Issue year known: reject only when it predates Modern Age.
            return iy < 1992
        else:
            # No per-issue year: fall back to series-end (pre-BUI-231 behavior).
            return end < 1992
    return False


# ─── Reprint / non-original-format lexicon (BUI-227) ────────────────────────
# Unambiguous markers that indicate a reprint, collected edition, or otherwise
# non-original single-issue format.  Conservative: only terms that would NEVER
# appear in a genuine first-print single-issue listing.  Do NOT add "variant"
# or other terms that legitimately appear on original copies.

_REPRINT_MARKERS: frozenset[str] = frozenset({
    "facsimile",
    "facsimilie",  # BUI-1009: common misspelling (seen on a real Wolverine #1
    # / X-Men #101 comp listing — extra "i"). Kept in sync with
    # comic_identity_year._FACSIMILE_MARKERS, same convention as "retold"/
    # "anniversary edition" above. "facsimlie" and "facimile" were also
    # candidate spellings but measured ZERO hits over the live
    # ~/.comics-server/db.sqlite comps corpus (16,825 rows) and were dropped
    # rather than added on inference — see docs/audit/2026-09-29-bui-1009-
    # ledger-matches.json for the measurement.
    "fascimile",  # BUI-1009: transposed-letter misspelling (2 corpus hits:
    # a Detective Comics #400 and an ASM #300 listing, both FOIL facsimiles).
    "wizard ace",  # BUI-1621: Wizard's "Ace Edition" mail-away reprints of
    "ace edition",  # key first issues ("Daredevil # 1 Wizard Ace Edition")
    "true believers",
    "marvel tales",
    "epic collection",
    "omnibus",
    "trade paperback",
    "tpb",
    "2nd printing",
    "second printing",
    "retold",  # BUI-253 PR-review fix (S1): sold_comps.py's manual-fallback
    # lexicon already flagged "retold" as a reprint marker; comic_identity's
    # lexicon was missing it entirely.
    "anniversary edition",  # BUI-959: kept in sync with
    # comic_identity_year._PROMO_REPRINT_MARKERS (same "retold" convention)
    # so should_reject's deterministic path rejects an "Nth Anniversary
    # Edition" reprint too, not just identify_comic's edition classification.
    # Deliberately NOT bare "anniversary" — see the measurement note next to
    # _PROMO_REPRINT_MARKERS in comic_identity_year.py: a genuine original
    # issue is routinely sold as an "Nth Anniversary Issue"/"Variant", and
    # those must keep matching.
})


def _reprint_reject(title: str) -> bool:
    """Return True if the listing title contains a non-original-format marker.

    Case-insensitive; each marker is matched as a whole word or phrase (not a
    substring of another word) using look-around assertions.
    """
    return _marker_hit(title, _REPRINT_MARKERS)


# ─── Digital-code / no-physical-comic lexicon (BUI-230) ──────────────────────
# Markers that indicate the listing is a DIGITAL REDEEM CODE or otherwise has no
# physical comic — never what a raw-comic buyer wants.  Conservative: only
# phrases that mean "this IS just a code / there is no physical book".  Do NOT
# add a bare "digital code": many genuine physical modern comics are sold "with
# digital code" as a bonus, and rejecting those would be a false negative.
_DIGITAL_MARKERS: frozenset[str] = frozenset({
    "no physical",
    "code only",
    "digital only",
    "digital copy only",
})


def _digital_reject(title: str) -> bool:
    """Return True if the listing is a digital code / no-physical-comic offer.

    Case-insensitive whole-word/phrase match (same mechanism as _reprint_reject).
    Conservative by design — see _DIGITAL_MARKERS: a title that merely says it
    "includes/with digital code" alongside a physical book is NOT rejected.
    """
    return _marker_hit(title, _DIGITAL_MARKERS)


# ─── Trading-card / TCG lexicon (BUI-232) ────────────────────────────────────
# Markers that categorically identify a trading card or TCG product rather than
# a comic book.  Conservative: only terms that would NEVER appear in a genuine
# comic listing.  "psa", "card", and "marvel" are intentionally excluded as too
# ambiguous.  "panini" is also excluded because Panini Comics / Marvel UK is a
# legitimate comic publisher, so "panini" alone is not unambiguous (BUI-221 F7).

_TRADING_CARD_MARKERS: frozenset[str] = frozenset({
    "fleer",
    "topps",
    "upper deck",
    "skybox",
    "mtg",
    "magic the gathering",
    "trading card",
    "trading cards",
    # BUI-253 PR-review fix (S1): these four brand names were in
    # sold_comps.py's manual-fallback lexicon but never made it into this
    # deterministic lexicon — a real coverage gap on the primary path.
    "donruss",
    "impel",
    "keepsake",
    "signagraph",
})


def _trading_card_reject(title: str) -> bool:
    """Return True if the listing title is a trading card or TCG product.

    Case-insensitive whole-word/phrase match (same mechanism as _reprint_reject
    and _digital_reject).  Only categorically trading-card/TCG terms are in the
    marker set — ambiguous terms are excluded.
    """
    return _marker_hit(title, _TRADING_CARD_MARKERS)


# ─── Foreign-edition / foreign-market reprint lexicon (BUI-239) ──────────────
# Markers that categorically identify a foreign-language or foreign-market
# reprint rather than an original US edition — never what a collector buying
# original first-print copies wants.
#
# CONSERVATIVE DESIGN (BUI-239): bare nationality / language ADJECTIVES
# ("mexican", "spanish", "french", "german", "italian") are intentionally
# excluded from this deterministic set.  They carry a small but real risk of
# false-positives: "Spanish" can be a story-arc adjective, a character name or
# descriptor, or a variant-cover language label that does not indicate a foreign
# reprint.  Those bare-adjective cases are delegated to the Haiku layer (Layer 2)
# for semantic judgment.  Only HIGH-PRECISION, unambiguous publisher names and
# edition phrases are included here:
#   - "la prensa" / "novedades" — well-known Mexican reprint publishers
#     (BUI-239 repro titles all contain "la prensa")
#   - "ediciones" / "edicion" — Spanish-language "editions"/"edition" words;
#     when they appear in an English-language eBay title the context is
#     unambiguously foreign (e.g. "AMAZING SPIDER-MAN #10 EDICION mexican la prensa")
#   - "en español" — "in Spanish" with the ñ character (U+00F1).  The
#     (?<!\w)…(?!\w) boundary regex is Unicode-aware (Python 3 default), so ñ
#     is treated as a word character and boundaries are correct.
#   - "espanol" — ASCII variant without the tilde; common in eBay titles that
#     drop accent marks.  Both forms are included to catch either spelling.
#   - "spanish edition" / "foreign edition" — explicit English-language phrases
#     that unambiguously name the edition type.

_FOREIGN_EDITION_MARKERS: frozenset[str] = frozenset({
    "la prensa",       # Mexican reprint publisher (BUI-239 primary repro)
    "novedades",       # Mexican reprint publisher (Novedades Editores)
    "ediciones",       # Spanish "editions" — unambiguous in English eBay titles
    "edicion",         # Spanish "edition" — BUI-239 repro: "EDICION mexican la prensa"
    "en español",      # "in Spanish" with ñ (U+00F1); Unicode-boundary-safe
    "espanol",         # ASCII variant (no accent) — common in eBay titles
    "spanish edition", # explicit English phrase
    "foreign edition", # generic foreign-edition marker
    # BUI-1201: the slab-deals ASM #50 probe (BUI-1188) found German,
    # Swedish, and Italian editions passing this gate. Still no bare
    # nationality words (BUI-239): only market-specific publisher names and
    # "<nationality> edition"/"foreign ed" phrases. "Canadian", "UK",
    # "Australian", and "pence" are deliberately absent — those name price
    # variants of the US printing, which a collector can want.
    "foreign ed",      # "RARE 1968 SWEDISH Foreign Ed" (abbreviated)
    "williams verlag", # German Marvel licensee (1970s)
    "williams-verlag",
    "williams forlag", # Swedish Marvel licensee
    "williams förlag",
    "bastei",          # German publisher
    "semic",           # Swedish/Nordic publisher (Semic Press)
    "editoriale corno",  # Italian Marvel licensee
    "panini",          # licensed European/Latin American editions (BUI-563)
    "ebal",            # Brazilian publisher
    "editora abril",   # Brazilian publisher
    *(f"{nat} edition" for nat in (
        "german", "swedish", "italian", "french", "dutch", "danish",
        "norwegian", "finnish", "greek", "turkish", "brazilian",
        "portuguese", "japanese", "yugoslavian", "mexican",
    )),
})


def _foreign_edition_reject(title: str) -> bool:
    """Return True if the listing title indicates a foreign-language or
    foreign-market reprint (e.g. Mexican La Prensa, Spanish-language edition).

    Case-insensitive whole-word/phrase match (same mechanism as _reprint_reject,
    _digital_reject, and _trading_card_reject).  Conservative by design — see
    _FOREIGN_EDITION_MARKERS: bare nationality/language adjectives ("mexican",
    "spanish", "french", etc.) are intentionally excluded to avoid false
    positives on story-arc titles or character descriptors.  Those bare-adjective
    cases are handled by the Haiku semantic layer.  BUI-239.
    """
    return _marker_hit(title, _FOREIGN_EDITION_MARKERS)


# ─── Later-printing / non-first-print reject (BUI-244) ────────────────────────
# Rejects "Second Print", "2nd Printing", "3rd Print", "later printing",
# "reprint", "reprints", etc. — later pressings that carry only a fraction of
# the first-print value (e.g. Batman: Vengeance of Bane #1 first print = $150+;
# second print = $5-$20).
#
# Conservative keep-list — these must NOT be filtered:
#   - "Newsstand" / "Direct" — original print-run distribution variants,
#     identical content to the regular first print.
#   - "First Print" / "1st Print" — explicitly an original copy.
# Bare "printing" (no ordinal prefix) is left to Haiku to avoid false positives
# on condition descriptors.  Facsimile is already handled by _reprint_reject —
# leave it.  BUI-244.

# BUI-645 split the original single pattern into its two alternations so the
# comp path can adopt ONE of them.  _LATER_PRINTING_RE is recomposed from the
# halves below and is behavior-identical to the pre-BUI-645 literal, so
# _second_print_reject and every caller of it are untouched.
#
#   ORDINAL — "this copy IS a later pressing".  The ordinal is what carries the
#   claim, so the phrase can only describe the copy being sold.
#
#   BARE — "reprint"/"reprints".  Ambiguous by construction: it states a
#   RELATION between the book and some other book, and the title alone does not
#   say which side of that relation is for sale.  Fine on the purchase path
#   (where a wish item pins the intended book, so a false reject costs one
#   skipped listing), NOT fine on the comp path — see the block above
#   is_comp_excluded's _comp_later_printing_reject call for the corpus
#   measurement that separates them.
_LATER_PRINTING_ORDINAL_RE = re.compile(
    r"(?<!\w)(?:2nd|3rd|4th|5th|second|third|fourth|fifth|later)\s+print(?:ing|s)?(?!\w)",
    re.IGNORECASE,
)

_BARE_REPRINT_RE = re.compile(r"(?<!\w)reprints?(?!\w)", re.IGNORECASE)

_LATER_PRINTING_RE = re.compile(
    f"{_LATER_PRINTING_ORDINAL_RE.pattern}|{_BARE_REPRINT_RE.pattern}",
    re.IGNORECASE,
)


def _second_print_reject(title: str) -> bool:
    """Return True if the listing title indicates a later printing / non-first-press copy.

    Catches "Second Print", "2nd Printing", "3rd Print", "later printing",
    "reprint", "reprints" — all of which signal a later pressing with a fraction
    of the first-print value.

    Conservative keep-list (returns False for these — must NOT be filtered):
      - "Newsstand" / "Direct" — original print-run distribution variants.
      - "First Print" / "1st Print" — explicitly an original copy.
    Facsimile and "Second Printing" (full word) are also handled by
    _reprint_reject; both functions may fire on the same title — that is fine
    (belt-and-suspenders).  BUI-244.
    """
    return bool(_LATER_PRINTING_RE.search(title or ""))


# ─── Distribution-variant extraction (BUI-295) ───────────────────────────────
# Surface the original-print *distribution* variant named in a listing title as
# a short canonical label, so callers (comic-identify -> /comic:collection-add's
# identify_data.variant_text) don't re-derive it with ad-hoc regex each run.
# These are the same variants the _second_print_reject keep-list protects
# (Newsstand / Direct — identical content, different market channel), plus
# Whitman (the bagged direct-market variant). They are NOT reprints — those are
# rejected upstream. First match wins in listed order; "" when none is present,
# matching the identify_data.variant_text "omit or empty" contract.
#
# Newsstand: allow "newsstand", "news stand", "news-stand".
# Direct: require an explicit qualifier (edition/market/sales). Bare "direct" is
# common listing filler ("ships direct from estate", "buy direct") and a false
# "Direct Edition" label corrupts the recorded collection — precision over
# recall, so an unqualified "Direct" stays "". "director"/"directed" can't match
# either way (a whitespace-bounded "direct" must be followed by the qualifier).
_VARIANT_PATTERNS = [
    ("Newsstand", re.compile(r"(?<!\w)news[\s-]?stand(?!\w)", re.IGNORECASE)),
    (
        "Direct Edition",
        re.compile(r"(?<!\w)direct\s+(?:edition|market|sales)(?!\w)", re.IGNORECASE),
    ),
    ("Whitman", re.compile(r"(?<!\w)whitman(?!\w)", re.IGNORECASE)),
]


def extract_variant_text(title: str) -> str:
    """Return a short canonical distribution-variant label for a listing title.

    Detects the original-print distribution variants collectors distinguish
    (Newsstand / Direct Edition / Whitman) and returns "" when none is present.
    First match wins in listed order. Case-insensitive. "Direct" requires an
    edition/market/sales qualifier so bare filler ("ships direct") does not
    false-match; this is a precision-first extractor, not an exhaustive one —
    non-distribution variants (price/cover/sketch) are left to the caller.
    """
    for label, pat in _VARIANT_PATTERNS:
        if pat.search(title or ""):
            return label
    return ""


# ─── hard_reject / should_reject (BUI-221/245) ───────────────────────────────


def hard_reject(title, series, issue, include_graded=False):
    """Return True if the listing title is an obvious non-match for this wish item.

    Conservative pre-filter: only drops clear mismatches — never rejects a
    genuine single-issue copy.  Callers (e.g. the wishlist-sellers funnel)
    should call this before match_listing to shrink the candidate pool cheaply.

    Rules applied in order:
      1. Certified slab — any certifier token (CGC/CBCS/PGX, via
         grade_tokens.resolve_certifier_token) in title.  This scan is
         raw/ungraded only by default; mirrors the existing certifier-token
         skip in main() so callers using hard_reject get that guard for
         free. BUI-934: word-boundary matched, so it doesn't false-hit on a
         certifier token embedded in an unrelated word. BUI-932:
         ``include_graded=True`` skips this rule so a certified listing can
         reach the rest of the chain instead of being dropped outright.
      2. Edition mismatch — title contains Annual / Giant-Size / Giant Size /
         King-Size / King Size / Special / Treasury (word-boundary,
         case-insensitive) but the wish-item ``series`` does NOT contain that
         same word.  Example: "Avengers Annual #1" is rejected for a wish item
         whose series is "The Avengers", but kept for "Avengers Annual".
      3. Multi-comic lot — title matches a lot/collection/complete-run/set-of
         or issue-range pattern (e.g. "#1–#10"). Still applies when
         include_graded=True: a lot of slabs is still a lot, not a single
         purchasable book (BUI-932 test: "a lot titled with slabs is still
         rejected by the lot rule").
      4. Missing issue number — if ``issue`` is not None, the normalised title
         must contain it as a bounded token (#N or bare N), using the same
         word-boundary regex as match_listing so the two are consistent.
    """
    # Rule 1: certified slab (BUI-934: any known certifier token, not just CGC)
    if not include_graded and resolve_certifier_token(title) is not None:
        return True

    # Rule 2: edition mismatch
    for pat in _EDITION_PATTERNS:
        if pat.search(title) and not pat.search(series):
            return True

    # Rule 3: multi-comic lot
    if _LOT_RE.search(title):
        # BUI-261 (PR review fix): surface a stated-count vs parsed-range
        # contradiction instead of silently trusting either number — e.g.
        # "Lot of 11 Comics ... #1-10" claims 11 books over a 10-issue range.
        # hard_reject is the single choke point both should_reject call sites
        # (seller_scan.main() and wishlist_sellers.match_results_for_wish)
        # already run through, so this is the cheapest place to flag it live.
        if lot_count_mismatch(title):
            print(
                f"Warning: lot count/range mismatch in title: {title!r}",
                file=sys.stderr,
            )
        return True

    # Rule 4: missing issue number (same logic as match_listing)
    if issue is not None:
        title_norm = _normalize(_strip_grades(title))
        issue_pat = re.compile(
            r"(?:#\s*" + re.escape(issue) + r"\b|\b" + re.escape(issue) + r"\b)"
        )
        if not issue_pat.search(title_norm):
            return True

    return False


# ─── Shared deterministic reject chain (BUI-245) ──────────────────────────────
# Single source of truth for the deterministic gate chain, consulted by both
# seller_scan.main() and wishlist_sellers.match_results_for_wish() so the two
# candidate loops can never drift apart on what counts as an obvious non-match.


def should_reject(
    title: str,
    series: str,
    issue: "str | None",
    series_name: "str | None" = None,
    release_year: "str | None" = None,
    include_graded: bool = False,
) -> bool:
    """Return True if *title* is a deterministic non-match for this wish item.

    Runs the full gate chain in order — the first gate to fire wins:
      1. hard_reject       — CGC slab, edition mismatch, multi-comic lot,
                              missing issue number.
      2. era_mismatch      — parenthesized year or explicit volume clearly
                              contradicts the wish series era (BUI-226/BUI-240).
      3. _reprint_reject   — facsimile / omnibus / TPB / etc. (BUI-227).
      4. _digital_reject   — digital-code / no-physical-comic offer (BUI-230).
      5. _trading_card_reject — trading card / TCG product (BUI-232).
      6. _foreign_edition_reject — foreign-language/-market reprint (BUI-239).
      7. _second_print_reject   — later printing / non-first-print (BUI-244).
      8. modern_variant_mismatch — later-era variant cover of the wished
                              book, relative to the wish era (BUI-1201).
      9. stated_volume_mismatch — an unparenthesized publication year or a
                              masthead that names another volume (BUI-1621).

    *series_name* and *release_year* are optional — pass them whenever the
    caller has a decorated LOCG series name / per-issue release year so the
    era-gate signals can fire; omitting them just fails those checks open.

    *include_graded* (BUI-932, default False) is forwarded to hard_reject's
    CGC-slab rule only — every other gate in the chain applies to a
    certified listing exactly as it would to a raw one.
    """
    if hard_reject(title, series, issue, include_graded=include_graded):
        return True
    if era_mismatch(title, series_name, release_year):
        return True
    if _reprint_reject(title):
        return True
    if _digital_reject(title):
        return True
    if _trading_card_reject(title):
        return True
    if _foreign_edition_reject(title):
        return True
    if _second_print_reject(title):
        return True
    if modern_variant_mismatch(title, series_name, release_year):
        return True
    if stated_volume_mismatch(title, series_name, release_year):
        return True
    return False


# ─── Modern variant of an earlier book (BUI-1201) ────────────────────────────
# "Amazing Spider-Man #50 Capullo Variant Marvel Comics 2024 CGC 9.8" carries
# the series name and issue number of the 1967 book, so every gate above
# passes it. Bare "variant" cannot reject it on its own: vintage books have
# genuine variants (pence, 30/35-cent, Whitman, Mark Jewelers, Canadian
# price), and a wish for a 2019 book whose listing says "variant" may be
# exactly the book wanted. The rule is therefore RELATIVE to the wish's era:
#
#   1. A variant-cover token plus stated years that ALL fall after the wish
#      era's upper bound (release_year + 1, else the series' end year + 1).
#      One in-era year anywhere keeps the listing ("ASM #4 VARIANT 1963").
#   2. With no year at all, only tokens that did not exist before 1990
#      (ratio "1:25", "incentive", "LGY") reject, and only for a wish whose
#      era ends before 1990.
#
#   3. With no year, "<modern cover artist or brand> variant" for the same
#      pre-1990 wishes (BUI-1621): "Avengers #1 Skottie Young variant" cannot
#      be the 1963 book, whichever relaunch it is.
#
# A later year WITHOUT a variant token is not enough ("Hulk #181 1st
# Wolverine, Logan movie 2017" is the real book); slab_deals keeps that
# broader year check as a slab-only extra. FAIL-OPEN: no wish era (no
# release_year and no closed series range) never rejects.
_VARIANT_TOKEN_RE = re.compile(
    r"\bvariants?\b|\bvirgin\b|\bincentive\b|\blgy\b|(?<![\d.])1:\d{2,4}\b",
    re.IGNORECASE,
)
_POST_1990_VARIANT_RE = re.compile(
    r"\bincentive\b|\blgy\b|(?<![\d.])1:\d{2,4}\b", re.IGNORECASE,
)
_MODERN_VARIANT_ERA = 1990
# Cover artists and brands whose variants all postdate 1990. An unlisted name
# is not dropped; seller-scan shows it with a "year not confirmed" note.
_MODERN_VARIANT_NAME_RE = re.compile(
    r"\b(?:skottie\s+young|artgerm(?:\s+lau)?|checchetto|tedesco|garcin|nakayama"
    r"|castellini|yardin|andrews|alex\s+ross|hitch|cheung|stegman|chew"
    r"|momoko|dell['\u2019]?otto|marvel\s+studios|disney)"
    r"\s+(?:virgin\s+)?variant\b",
    re.IGNORECASE,
)
_PRICE_RE = re.compile(r"\$\s*[\d,]+(?:\.\d+)?")
_NON_COVER_YEAR_RE = re.compile(
    r"\b(?:pressed|graded|cgc|cbcs|pgx|slabbed|signed|cleaned)\s+\d{4}\b"
    r"|\b\d{4}\s+(?:movie|film|tv|show|holder|label|slab|slabbed)\b",
    re.IGNORECASE,
)


def _wish_era_upper(series_name: "str | None", release_year: "str | None") -> "int | None":
    """Latest plausible cover year for the wished book, or None (unknown)."""
    if release_year is not None:
        try:
            iy = int(str(release_year).strip())
        except (ValueError, TypeError):
            iy = None
        if iy is not None and _is_plausible_year(iy):
            return iy + 1
    rng = series_year_range(series_name) if series_name else None
    if rng is not None and rng[1] != _ERA_OPEN_END:
        return rng[1] + 1
    return None


def modern_variant_mismatch(
    title: str,
    series_name: "str | None" = None,
    release_year: "str | None" = None,
) -> bool:
    """True when *title* is a later-era variant cover of the wished book.

    See the block comment above for the two rules and why each is bounded.
    """
    if not _VARIANT_TOKEN_RE.search(title or ""):
        return False
    upper = _wish_era_upper(series_name, release_year)
    if upper is None:
        return False
    # A price ("$1999 OBO") or a service/media date ("Pressed 2023", "CGC
    # 2023 holder", "CGC 9.0 2023 slab", "Venom 2018 movie") is not a cover
    # year.
    years = _all_title_years(_NON_COVER_YEAR_RE.sub(" ", _PRICE_RE.sub(" ", title)))
    if years:
        return min(years) > upper
    return upper <= _MODERN_VARIANT_ERA and bool(
        _POST_1990_VARIANT_RE.search(title) or _MODERN_VARIANT_NAME_RE.search(title)
    )


# ─── Stated volume and year (BUI-1621) ───────────────────────────────────────
# A bare year in a title is usually too ambiguous to reject on, but one written
# right beside the publisher or the word "comic" ("Comic 1984", "Marvel 1990",
# "DC1978") states when the book came out. A span ("Marvel 1963-1998") is not
# a cover date.
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_PUBLISHED_YEAR_RE = re.compile(
    rf"\b(?:marvel|dc|image|comics?)[\s,]*(?:{_MONTH}\s+)?((?:19|20)\d\d)\b(?!\s*[-/\u2013]\s*\d)"
    r"|(?<![-/\u2013\d])\b((?:19|20)\d\d)\s+(?:marvel|dc|image|comics?)\b",
    re.IGNORECASE,
)

# Mastheads a wish-list name shares with a later series: (title pattern, first
# year, last year). "Marvel Super-Heroes Secret Wars" is only the 1984 series;
# the 2015 one is plain "Secret Wars".
_MASTHEAD_ERAS = (
    (re.compile(r"\bsuper[\s-]?hero(?:es)?[\s:-]+secret\s+wars\b", re.IGNORECASE), 1984, 1985),
)

_AGE_YEARS = (
    (re.compile(r"\bgolden\s+age\b", re.IGNORECASE), 1938, 1956),
    (re.compile(r"\bsilver\s+age\b", re.IGNORECASE), 1956, 1970),
    (re.compile(r"\bbronze\s+age\b", re.IGNORECASE), 1970, 1985),
)


def _parse_year(value) -> "int | None":
    """*value* as a plausible cover year, or None."""
    try:
        year = int(str(value).strip())
    except (ValueError, TypeError):
        return None
    return year if _is_plausible_year(year) else None


def _cover_years(title: str) -> "list[int]":
    """Every year in *title* that could be its cover date."""
    clean = _NON_COVER_YEAR_RE.sub(" ", _PRICE_RE.sub(" ", title or ""))
    years = _all_title_years(clean) + _title_cover_date_years(clean)
    # "DC1978": no word boundary, so _all_title_years misses it.
    years += [int(a or b) for a, b in _PUBLISHED_YEAR_RE.findall(clean)]
    return years


def stated_volume_mismatch(
    title: str,
    series_name: "str | None" = None,
    release_year: "str | None" = None,
) -> bool:
    """True when *title* states a masthead or publication year that belongs to
    another volume than the wished issue. Needs the wish's own issue year;
    anything less clear is kept and noted by volume_check().
    """
    wish_year = _parse_year(release_year)
    if wish_year is None:
        return False
    for pattern, first, last in _MASTHEAD_ERAS:
        if pattern.search(title or "") and not first - 1 <= wish_year <= last + 1:
            return True

    clean = _NON_COVER_YEAR_RE.sub(" ", _PRICE_RE.sub(" ", title or ""))
    stated = [int(a or b) for a, b in _PUBLISHED_YEAR_RE.findall(clean)]
    if not stated or any(abs(y - wish_year) <= 2 for y in _cover_years(title)):
        return False
    # Sellers also write the year the volume began ("Fantastic Four #100
    # Marvel 1961"), which says nothing against the issue.
    rng = series_year_range(series_name) if series_name else None
    return not (rng and any(abs(y - rng[0]) <= 1 for y in stated))


# ─── Early X-Men sold as "Uncanny X-Men" (BUI-1625) ──────────────────────────
# One series, renamed at #142 (1981) with its numbering kept. Sellers use the
# later name for the early issues too, and the AI check read it as another
# series.
_UNCANNY_RE = re.compile(r"\b(?:the\s+)?uncanny\s+(x[\s-]?men)\b", re.IGNORECASE)
_XMEN_WISH_RE = re.compile(
    r"^(the\s+)?x[\s-]?men(\s+(?:king[\s-]size\s+)?annual)?\s*#(\d+)$", re.IGNORECASE
)
_XMEN_LAST_ISSUE, _XMEN_LAST_ANNUAL, _XMEN_RENAMED = 141, 5, 1981
_LATER_VOLUME_RE = re.compile(r"\bv(?:ol(?:ume)?)?\.?\s*(?:[2-9]|1\d)\b", re.IGNORECASE)


def classic_xmen_title(
    title: str,
    wish_name: str,
    series_name: "str | None" = None,
    release_year: "str | None" = None,
) -> "str | None":
    """*title* with "Uncanny X-Men" written as "X-Men", or None.

    Only when the wish is an issue or annual from before the rename and the
    listing states no later year or volume.
    """
    wish = _XMEN_WISH_RE.match((wish_name or "").strip())
    if not wish or not _UNCANNY_RE.search(title or ""):
        return None
    the, annual, number = wish.groups()
    if not 1 <= int(number) <= (_XMEN_LAST_ANNUAL if annual else _XMEN_LAST_ISSUE):
        return None

    years = _cover_years(title)
    if _LATER_VOLUME_RE.search(title) or (years and min(years) > _XMEN_RENAMED + 1):
        return None
    wish_year = _parse_year(release_year)
    if wish_year is None and series_name:
        wish_year = (series_year_range(series_name) or (None,))[0]
    # An undated "X-Men #5" could be the 1991 series, unless the listing's own
    # year says otherwise.
    classic = wish_year <= _XMEN_RENAMED if wish_year is not None else bool(the or years)
    return _UNCANNY_RE.sub(r"\1", title) if classic else None


# Issue numbers only one volume of a series ever reached: (first, last issue,
# first, last year). The lower bounds sit above the longest other volume
# (Golden Age Daredevil 134, Amazing Spider-Man 93, Avengers 84, Fantastic Four 70, Strange Tales 19);
# the upper ones sit below #500, where relaunches took the old numbering back.
_SINGLE_VOLUME_ISSUES = {
    "amazing spider man": (120, 441, 1973, 1998),
    "avengers": (120, 402, 1974, 1996),
    "daredevil": (135, 380, 1976, 1998),
    "fantastic four": (120, 416, 1972, 1996),
    "strange tales": (100, 188, 1962, 1976),
}


def _single_volume_issue(wish_name: "str | None", title_years: "list[int]") -> bool:
    """True when the issue number alone settles which volume a listing is."""
    m = re.match(r"^(?:the\s+)?(.+?)\s*#(\d+)$", (wish_name or "").strip().lower())
    entry = _SINGLE_VOLUME_ISSUES.get(re.sub(r"[^a-z]+", " ", m.group(1)).strip()) if m else None
    if entry is None:
        return False
    first, last, from_year, to_year = entry
    return first <= int(m.group(2)) <= last and all(
        from_year - 1 <= y <= to_year + 1 for y in title_years
    )


def volume_check(
    title: str,
    series_name: "str | None" = None,
    release_year: "str | None" = None,
    aspects: "dict | None" = None,
    wish_name: "str | None" = None,
) -> "tuple[str, str | None]":
    """How well a listing's volume is known: ``(verdict, note)``.

    For a listing should_reject() already kept. Verdicts:
      - "confirmed": the title, or eBay's Publication Year, agrees with the wish,
        or only one volume ever reached *wish_name*'s issue number.
      - "mismatch": Publication Year falls outside the wished series. A year
        before the wish is only "unclear" when the series range is unknown,
        because sellers often enter the year the volume began.
      - "unclear": nothing settles it. The caller keeps the listing and shows
        *note*, since a missed book costs more than an extra line.
    """
    wish_year = _parse_year(release_year)
    rng = series_year_range(series_name) if series_name else None

    def agrees(year):
        if wish_year is not None:
            return abs(year - wish_year) <= 1
        return rng is not None and rng[0] - 1 <= year <= rng[1] + 1

    title_vol = _title_volume(title)
    if title_vol is not None and title_vol == series_volume(series_name or ""):
        return "confirmed", None
    title_years = _cover_years(title)
    if any(agrees(y) for y in title_years):
        return "confirmed", None
    if wish_year is not None and any(
        pattern.search(title or "") and first <= wish_year <= last
        for pattern, first, last in _AGE_YEARS
    ):
        return "confirmed", None

    if wish_year is None and rng is None:
        if _single_volume_issue(wish_name, title_years):
            return "confirmed", None
        return "unclear", "volume not confirmed: wish-list row has no year"
    wish_text = str(wish_year) if wish_year is not None else series_name

    published = _parse_year((aspects or {}).get("Publication Year"))
    if published is not None:
        if agrees(published):
            return "confirmed", None
        if rng is not None:
            outside = not rng[0] - 1 <= published <= rng[1] + 1
        else:
            outside = published > wish_year + 2
        if outside:
            return "mismatch", f"eBay lists it as published {published}, wish is {wish_text}"
        return "unclear", f"year unclear: eBay says {published}, wish is {wish_text}"
    if title_years:
        return "unclear", f"year unclear: title says {title_years[0]}, wish is {wish_text}"
    # Only once eBay's own year has been looked up, since that can still show
    # a mismatch.
    if aspects is not None and _single_volume_issue(wish_name, title_years):
        return "confirmed", None
    return "unclear", f"year not confirmed: listing gives none, wish is {wish_text}"


# ─── FMV comp-exclusion (BUI-269) ────────────────────────────────────────────
# sold_comps.py (apps/ebay/src/sold_comps.py, run automatically by comic-fmv
# via ebay-sold-comps) carried a THIRD, independently hand-maintained copy of
# the lot/reprint/foreign-edition/trading-card exclude logic above, and it had
# drifted: sold_comps knew about UK/pence/Norway/Australia/Italian/Spain
# market markers that never made it into this module, and vice versa. BUI-269
# reconciles the two so comic_identity is the single source of truth.
#
# The bare geographic/market markers below are deliberately kept OUT of
# _FOREIGN_EDITION_MARKERS above rather than merged into it: that lexicon
# feeds hard_reject/should_reject, which gate a real purchase decision
# (wishlist-sellers, identify_comic) and are intentionally conservative about
# bare nationality words (BUI-239) — a false reject there costs a missed
# purchase. is_comp_excluded() below only decides whether to drop ONE
# comparable listing from an FMV price average; a false exclude there just
# shrinks the comp pool slightly, a much cheaper mistake. So the two paths
# share the same reprint/trading-card/foreign-edition base but the
# comp-exclusion path additionally unions in these higher-risk markers.
#
# BUI-770 sub-case A — "ukpv" MEASURED AND DELIBERATELY NOT ADDED.  The bare
# "uk" below catches every spelled-out form ("UK Price Variant", "UK Edition"),
# and _marker_hit's trailing (?!\w) makes it blind to "UKPV", the abbreviation
# sellers actually use.  The gap is real and the fix is a one-token addition at
# precision 1.000 (5 of 5 corpus hits are genuine UK pence variants).  It is not
# shipped because the ORACLE says it costs money in the wrong direction:
#
#   Headline (926 offline-corpus pools, each priced at its own median comp
#   grade): fmv_high UP 1 / DOWN 0 / NULLED 1.  The single up-move is the whole
#   finding — on "Amazing Spider-Man 17" (1964) dropping the $255.63 UKPV comp
#   takes the ±0.5 window below MIN_NARROW_POOL, so build_pool WIDENS and admits
#   a $415.00 and a $161.46 comp: trimmed pool [250, 255.63, 300, 375] becomes
#   [161.46, 250, 300, 375, 415], fmv_high 325 -> 400, max_bid $250 -> $325.
#   Excluding the wrong-market comp RAISES the cap on a Silver Age key by $75
#   (BUI-646 mechanism A).  The nulled pool is the other cost: a 2-comp
#   "Amazing Spider-Man 45" pool [47.00, 73.99] loses its second member and goes
#   too_sparse, i.e. priceable -> needs_manual.
#
#   Sharp test (members above their pool's Q75 at >=3x the pool median): 0.
#
# The ticket's premise was step 4b — the class sits ABOVE its pools' medians
# (4 of 5, at 1.22x), therefore on the inflating side.  That is true and it is
# not sufficient, which is the transferable part: fmv_high is a weighted Q75,
# not the median, and every member of this class sits AT OR BELOW its pool's
# Q75 ($255.63 vs Q75 $255.63 and $300; $73.99 vs Q75 $90.00 and $67.24).  A
# comp between the median and Q75 is holding the Q75 DOWN, so removing it
# raises the cap.  Read step 4b against the quantile the number is actually
# built from.  Same verdict and same reason as BUI-668's withheld half: a
# genuine precision-1.000 regex bug whose fix buys no downside protection.
# Pinned by test_ukpv_abbreviation_is_deliberately_not_excluded.
_FMV_FOREIGN_MARKET_MARKERS: frozenset[str] = frozenset({
    "uk",
    "pence",
    "9d variant",
    "rare brazil",
    "rare mexico",
    "norway",
    "australia",
    "italian",
    "spain",
    "ebal",
})

# Non-comic collectibles sold_comps also excluded alongside its trading-card
# markers (action figures, die-cast-scale toys) — precise phrases with no
# bare-adjective false-positive risk, so no split-lexicon caveat needed here.
#
# "johnny lightning" (a die-cast toy brand) lives here, NOT in
# _TRADING_CARD_MARKERS: that trading-card set feeds should_reject/hard_reject
# (the purchase-decision path), and BUI-269's scope is comp-pool exclusion, so
# a comp-only marker belongs in this comp-only set — not a widening of the
# conservative purchase-reject lexicon.
#
# BUI-770 sub-case B: the PLURAL spellings. _marker_hit's trailing (?!\w) makes
# a singular-only entry blind to "Action Figures", which is how sellers actually
# title a multi-figure lot. _TRADING_CARD_MARKERS above already carries both
# "trading card" and "trading cards"; this sibling set was left singular-only, so
# the two lexicons disagreed about a spelling neither of them meant to allow.
#
# Shipped as a CORRECTNESS fix with a measured-zero price effect, not a pricing
# win. Oracle over the 926-pool offline provider corpus (18,628 kept comps):
# 4 newly-excluded titles, 3 pools touched, and fmv_high moves in 0 of 926 pools
# at each pool's median comp grade AND at every point of the 13-point CGC ladder
# — in BOTH directions. The mechanism is BUI-638's: all 4 carry no parseable
# grade, so fmv_math.build_pool drops them before pricing (they read 2.86x their
# pools' median and 2 clear the sharp test, which is exactly why the grade-less
# check has to be run rather than assumed). The value is that the lexicon stops
# lying about what it covers: a seller who writes "X-Men #97 Action Figures ...
# VF 8.0" WOULD reach a priced pool, and the singular-only entry would miss it.
_FMV_COLLECTIBLE_MARKERS: frozenset[str] = frozenset({
    "action figure",
    "action figures",
    "1:6 scale",
    "collectible figure",
    "collectible figures",
    "johnny lightning",
})

# Multi-issue lot shapes that the pre-BUI-269 sold_comps HARD_EXCLUDE_RE caught
# but the shared _LOT_RE (purchase-decision path) does NOT: a SPACE-separated
# hash-issue list ("#1 #2", "#1 #2 #3") and a 2-MEMBER COMMA pair ("#64, #65").
# _LOT_RE's comma branch needs 3+ members and it has no space separator, so
# without this a 2-3 book lot would leak into the FMV comp pool and inflate the
# average (a false-INCLUDE — the expensive direction). Kept comp-only (checked
# by is_comp_excluded, never merged into _LOT_RE) so it can't make the
# conservative purchase path reject more (BUI-239). The comma member is bounded
# to 1-3 digits so "#1, 2018" (a hash then a YEAR) is not mistaken for a lot.
_FMV_LOT_RE = re.compile(
    r"""
    \#\d+\s+\#\d+                    # space-separated hash issues: "#1 #2" (any length)
    | \#\d{1,4}\s*,\s*\#?\d{1,3}(?!\.\d)\b   # 2-member comma pair: "#64, #65" / "#64, 65"
                                             # (?!\.\d): don't match a decimal grade
                                             # after a comma, e.g. "#300, 9.8 CGC"
    """,
    re.IGNORECASE | re.VERBOSE,
)

# BUI-598: a BARE (un-'#'-anchored) issue range paired with a run/set word —
# "X-Men 94-300 FULL RUN NM Marvel 1975" (@$6500), "Amazing Spider-Man 1-100
# SET", "Watchmen 1-12 Run, Complete".  _LOT_RE catches "#94-#143" (its range
# branch requires a '#' on the first number) and "complete run"/"complete
# set"/"set of", but nothing catches a bare range next to "FULL RUN"/"SET".
# Such a lot is grade-tagged like any single issue, survives hard_exclude, and
# then prices ONE issue at the whole run's price: the $6500 comp above alone
# moved X-Men #94 @9.2 from "no bid" to a $3825 max bid.
#
# WHY THE KEYWORD IS REQUIRED, and not the range alone.  Measured over the
# 12,506 unique titles in the offline provider cache (10,326 surviving
# hard_exclude today), a bare 1-3 digit range fires on 77 kept titles, and the
# ones WITHOUT a run/set word include genuine single-issue comps and non-comp
# junk we must not silently drop for the wrong reason:
#   "CAPTAIN AMERICA # 100, Vol. 1, Marvel 1967, Kirby, VG+/FN- (2-/2-3)"
#       -> "2-3" is GRADE notation, not an issue range
#   "Ultimate X-Men #21 Peach Momoko Connecting Covers 1-3 ..."
#       -> single issue; "1-3" numbers the connecting COVERS
#   "Kotobukiya ... Cyclops & Beast 1-10 Scale ArtFXPlus"   -> statue scale
#   "... Men's Tactical Boots 3330 7-14 CLOSEOUT"           -> shoe sizes
# Requiring the co-occurring run/set word takes the newly-excluded set to 10 of
# 10,326 (0.097%), all 10 hand-verified genuine multi-book lots — precision
# 1.00, zero legitimate comps lost.  That is the BUI-347 discipline: widen the
# comp exclusion only where it has been re-validated against the corpus.
#
# Recall is deliberately partial, and BUI-629 MEASURED that the remainder is not
# worth closing.  65 kept corpus titles carry a bare range with no run/set word;
# 42 are genuine lots ("Uncanny X-Men 144-147 - 1981 Claremont", "The Uncanny
# X-Men 250-299 Marvel Comics x44").  They are still admitted as comps.  That is
# fine, and the reason is mechanical rather than lexical:
#
#   35 of the 42 carry NO parseable grade, so fmv_math.build_pool drops them
#   before pricing happens at all; IQR-trim removes 4 more.  Only 3 of 42 ever
#   reach a priced pool, all cheap ($18, $39.99, $39.99) and near the pool
#   median.  An ORACLE that excludes all 42 with perfect precision — better than
#   any rule could do — moves fmv_high (Q75) in 3 of 493 pools, worst case 9.6%
#   ($6.79 -> $6.14).  Of the 112 kept comps that DO survive into a priced pool
#   above Q75 at >=3x the pool median (the only comps that can inflate an FMV),
#   ZERO are in this class; they are genuine high-grade single-issue keys.
#
# The class BUI-598 caught was expensive AND grade-tagged (max $6500 @ 9.4 — the
# comp that manufactured a $3825 bid cap).  This residual is cheap (median
# $49.48) and mostly grade-less.  The premise "a lot comp inflates FMV" is true
# of the former and measurably false of the latter.
#
# Seventeen candidate second signals were measured against the corpus.  Only the
# explicit count token ("(N)", "xN", "N issues/comics/books") reached precision
# 1.00, at recall 0.262 — and that precision is an artifact of the range gate,
# not of the signal: ungated, "xN" fires on poster dimensions (11"x17"), magnets
# (2"x3") and SKU codes (X54-9, X78-157), and bare "(N)" fires mostly on SINGLE
# issues where it is a seller's inventory index ("Uncanny X-Men 104 1st App.
# Starjammers VG/FN (7)") plus a shorthand cover year ("Absolute Green Lantern 9
# (26)").  Price-vs-pool signals score well but are UNIMPLEMENTABLE here:
# is_comp_excluded/hard_exclude take a bare title and run per-comp at
# sold_comps.py:1549, before any pool exists.  Everything else (span magnitude,
# lot vocabulary, number-group density, pick-lexicon subtraction) tops out at
# 0.95 precision and drops genuine single-issue comps.  Left open on purpose.
#
# A DIFFERENT shape, measured in the same pass, IS worth catching and is now
# caught by _fmv_spaced_number_run_lot below (BUI-637): a space-separated
# bare-number list ("X-Men 46 47 48 49 50 51 52 1995 VF/NM ...", $20 @ 6.7x its
# pool median).  Unlike this class it is grade-tagged, so it survives into a
# priced pool — the property that makes a lot comp actually expensive.  Don't
# confuse the two when reading this comment.
#
# Kept comp-only (checked by is_comp_excluded, never merged into _LOT_RE) for
# the BUI-239 reason: _LOT_RE also feeds should_reject/hard_reject on the
# purchase-decision path, where a false lot-reject drops a book you want.
#
# The \d{1,3} bound on each member is load-bearing and is inherited unchanged
# from _LOT_MEMBER: it stops a 4-digit YEAR SPAN ("Absolute Martian Manhunter
# #1-11 (2025-2026)", "FANTASTIC FOUR ... (1975-1983)") from reading as an
# issue range, and _LOT_MEMBER's (?<!\.)/(?!\.\d) pair stops a decimal grade
# pair ("CGC 9.8 - 9.6") from binding.  Measured: 0 year-span bindings across
# the 36 corpus titles carrying an explicit YYYY-YYYY span.
#
# NOTE: unlike _FMV_LOT_RE above, this pattern must NOT be compiled re.VERBOSE.
# _LOT_MEMBER contains a literal '#', which VERBOSE would read as a comment
# start and silently swallow the rest of the pattern.  _LOT_RE has the same
# constraint for the same reason.
#
# Separator class: ASCII hyphen-minus plus the typographic dashes eBay sellers
# actually use to write a range — U+2010 hyphen, U+2011 non-breaking hyphen,
# U+2012 figure dash, U+2013 en dash ("Venom #1–4 (2018) Shiver Set").
# U+2014 EM DASH is deliberately excluded: in listing titles it separates
# phrases ("Detective Comics 575-578 — 1987 Barr, McFarlane & Alcala"), not
# range endpoints, so admitting it would invent ranges out of punctuation.
_FMV_RANGE_DASHES = "-‐‑‒–"
_FMV_BARE_RANGE_RE = re.compile(
    rf"{_LOT_MEMBER}\s*[{_FMV_RANGE_DASHES}]\s*{_LOT_MEMBER}", re.IGNORECASE
)
_FMV_RUN_SET_RE = re.compile(r"\b(?:runs?|sets?)\b", re.IGNORECASE)

# A real run/set spans at least three issues (hi - lo >= 2).  This guard costs
# nothing measurable — all 10 corpus lots the rule catches span 3 to 206 issues
# — but it neutralizes the nearest observed false-positive shape: adjacent-
# integer pairs are how sellers write GRADE notation and box codes, e.g. the
# genuine single-issue comp "CAPTAIN AMERICA # 100, Vol. 1, Marvel 1967,
# Kirby, VG+/FN- (2-/2-3)", which is one word ("Kirby run") away from being
# dropped without it.  It also rejects descending pairs, which are never
# ranges ("Captain America #100 – 1:10 Scale Figure").  A genuine 2-issue
# set is the accepted miss: the other comp-only shapes ("#94 #95", "#94, #95")
# already cover the common way those are written, and mispricing against a
# 2-book lot is a bounded error where a full run is a catastrophic one.
_FMV_MIN_RANGE_SPAN = 2


def _fmv_run_range_lot(title: str) -> bool:
    """True if *title* pairs a bare issue range with a run/set word (BUI-598).

    Order-independent on purpose: real listings write it both ways —
    "1-10 Set Cover ..." and "... PRINT SET! 1-6".
    """
    if not _FMV_RUN_SET_RE.search(title):
        return False
    for match in _FMV_BARE_RANGE_RE.finditer(title):
        # Exactly two digit runs per match, guaranteed by _LOT_MEMBER's single
        # bounded \d{1,3}. Unpacking strictly (rather than slicing) is
        # deliberate: if _LOT_MEMBER ever grows a second digit group, this
        # raises in the test suite instead of silently degrading a money filter.
        low, high = (int(n) for n in re.findall(r"\d+", match.group(0)))
        if high - low >= _FMV_MIN_RANGE_SPAN:
            return True
    return False


# BUI-637: a SPACE-separated bare-number issue enumeration — "X-Men 46 47 48
# 49 50 51 52 1995 VF/NM Rare Newsstand Variants" (@$20, 6.7x its pool median),
# "Batman #655 656 657 658 1st Damian Wayne NM Set" (@$105 into a pool whose
# single-issue median is ~$16).  Nothing above catches this shape: _FMV_LOT_RE
# needs a '#' on at least the first TWO members, _LOT_RE's generic list branch
# needs a separator from [,/&-] (a plain space is not one), and
# _fmv_run_range_lot needs a bare RANGE plus a run/set word — this is an
# enumeration with neither.
#
# WHY THIS ONE IS WORTH CATCHING WHERE BUI-629's RESIDUAL WAS NOT.  The
# distinguishing property is grade-tagging, not lot-ness: 14 of the 57 corpus
# comps this rule drops carry a parsed grade, so they survive
# fmv_math.build_pool into a PRICED pool, where BUI-629's class was 35/42
# grade-less and priced nothing.  Measured over the 493-response offline cache
# (13,797 kept comps / 10,263 kept unique titles), removing them moves fmv_high
# in 2 of 493 pools at each pool's median comp grade, and in 6 of 493 across a
# 10-point sweep of the CGC ladder.  That count is small; the MAGNITUDE is what
# justifies the rule.  On "Batman 655" fmv_high falls 100 -> 40 (-60%) at grade
# 9.2-9.4 and 90 -> 35 (-61%) at 8.5, because four of that pool's comps are the
# same 4-issue Damian Wayne SET priced as if it were issue #655 alone — a
# bid cap of $80 where $32 is right.  BUI-629's oracle, by contrast, topped out
# at 9.6% ($6.79 -> $6.14), which is why it was closed Won't Do.  Same shape of
# evidence, two orders of magnitude apart in money.
#
# BUI-665 FOLLOW-UP — THIS RULE RAISED A REAL BID CAP, AND THAT WAS CORRECT.
# BUI-646's leave-one-out sweep found that on the "X-Men 54" pool at grade 8.5
# this rule's (correct) removal of a $20 17-issue run widened the IQR fence
# enough to re-admit a $139.99 comp it had been suppressing: fmv_high 30 -> 80,
# max_bid 25 -> 60.  BUI-665 asked the narrow question — is that $139.99 itself
# pollution?  Hand-checked on the same corpus: NO.  It is
# "X-MEN 54 (VF-) 1st ALEX SUMMERS! ... 1969 Marvel k727", a genuine RAW,
# single-issue, first-print copy of the very book being priced, parsed at 7.5,
# not slabbed and not a lot.  The same corpus's graded pool brackets it (CGC 8.0
# $160/$125, CGC 6.5 $99, raw 7.0 $103, raw 8.0 $91) and that pool ALSO holds a
# raw VF+ 8.5 at $159.99, so a $60 cap at grade 8.5 is if anything conservative.
# **The pre-BUI-637 $25 cap was the wrong number; the $20 lot comp had been
# holding the fence shut.**  No comp-exclusion gap here — closed, no code.
#
# CAVEAT (BUI-668) on the bracket above: the "raw VF+ 8.5 at $159.99"
# corroborator is "X-Men #54 in VF+ 8.5 COND from 1969! Marvel very fine
# unrestored C166" — and the pipeline DROPS it, because LOCAL_EXCLUDE_RE's
# `restored` branch is substring-matched and so also fires on "unrestored".
# The conclusion stands (the graded comps alone bracket it), but that one comp
# is outside the pool it is cited as being in.  Un-dropping it was measured
# under BUI-668 and deliberately NOT shipped: 1 of 483 priced pools moves, UP
# +28.6%, net +$95 cap-RAISING across the CGC ladder — correct on identity,
# worth no downside protection.
#
# The CLASS was characterized too, since a one-pool anecdote proves nothing.
# Re-running the leave-one-out sweep on the post-BUI-645 tree (so, after two
# more exclusions landed than BUI-646 measured — a re-measurement, not a
# contradiction of its 7-of-34) gives 38 up-moves where the removed comp was
# priced above the published fmv_high, 11 of them via IQR-fence re-admit, across
# 8 distinct pools.  Every one read by hand:
#   6  re-admit a GENUINE raw single-issue comp of the right book (Absolute
#      Flash #2 x3 -> $10.67, Watchmen #1 -> $68, Moon Knight #15 -> $30,
#      X-Men #78 -> $89).  The wider cap is the honest one; nothing to fix.
#   2  re-admit a SIGNED/COA copy (Wolverine #75, "Signed Adam Kubert w/ COA
#      DF #2589/7500", $32.50).  sold_comps.LOCAL_EXCLUDE_RE carried
#      `signed\s+by` and `signature\s+series` but not a bare "Signed <name>",
#      so this slipped through — the one real exclusion gap in the class.
#      CLOSED by BUI-668: that branch is now a word-bounded `signed` with a
#      `(?<!not\s)` guard.  Measured before shipping — the class sits at 2.22x
#      its pools' median with 84 of 99 members above it, scores 8 on the sharp
#      test (BUI-629 and BUI-667 both scored 0), and moves max_bid DOWN 12 /
#      UP 4 across the CGC ladder.  Cap-LOWERING, which is why it shipped.
#   1  re-admits a 1:100 VIRGIN incentive variant (Wolverine #50, $28.00).
#   1  re-admits a DIFFERENT BOOK (Tales to Astonish #90 at $265 inside the
#      "Hulk 1" pool) — query contamination, not comp exclusion.
#   1  is a graded-tier pool behaving as designed (FF #16, a CGC 4.5 re-entering
#      a CGC pool).
# So the class is 8 pools, its largest single move is X-Men #78's fmv_high
# 40 -> 70 (max_bid 30 -> 60), and only ONE pool in it is a comp-exclusion gap
# at all — and that pool's re-admitted comp is a signed copy, i.e. the fix would
# belong in LOCAL_EXCLUDE_RE, not here.  Do not build a "re-admit
# guard": the mechanism is the IQR trim doing its job on the pool it was handed,
# and BUI-646 already ruled that by design.
#
# WHY FOUR MEMBERS, AND WHY STRICTLY ASCENDING.  Hand-labeling every kept
# corpus title that carries a >=3-member spaced bare-number run (65 titles: 61
# genuine multi-issue lots, 4 non-comic products, 0 genuine single issues)
# gives, for this rule: precision 1.000 against the only failure that costs
# money (dropping a genuine single-issue comp — 0 of 52), precision 0.962
# against "is a real multi-book lot" (the 2 misses are paracord listings whose
# "10 25 50 100 ft" lengths are not issues; they were polluting a comp pool
# anyway), recall 0.820 of the >=3 class.
#
# Both bounds were measured, not guessed:
#   - THREE members also scores precision 1.000 / recall 0.984 on this corpus,
#     and was still declined.  It buys no measured money: the one extra pool it
#     moves goes UP (20 -> 25) and None -> 5.  And it has a concrete unmeasured
#     failure shape — a single issue that REPRINTS an arc ("King Size Hulk #1
#     ... Reprints #180 181", a real corpus title) needs only one more number
#     to false-fire, and nothing downstream would catch it.  Precision over
#     recall on the money path; revisit only with corpus evidence, per BUI-347.
#     BUI-645 UPDATE: this blocker is NOT closed.  BUI-645 wired a later-
#     printing check into is_comp_excluded, but only the ORDINAL half ("2nd
#     Print"); the bare "reprint"/"reprints" half — the half that would catch
#     "Reprints #180 181" — was measured on this same corpus and REJECTED for
#     the comp path, because it deletes the X-Men #67-93 all-reprint issues'
#     own comps from their own pools (see _comp_later_printing_reject above).
#     So the FOUR-member floor still stands on its original reasoning.
#   - TWO members is measurably UNSAFE and is the reason a count gate exists at
#     all.  It fires on 27 extra kept titles, and the generators are ordinary
#     single-issue notation: ratio variants ("Uncanny X-Men #19 1:100" -> 19 1),
#     cent variants ("The X-Men #99 25 Cent Variant" -> 99 25), SKU/cover codes
#     ("The Uncanny X-Men #20 720 Cover A" -> 20 720), reprint-of references
#     ("Reprints #180 181"), FigPin part numbers ("MARVEL 438 439") and toy
#     scales ("X-Men 97 6\" Figure").  Those are books we must keep.
#   - STRICTLY ASCENDING is the co-occurring signal: a real issue enumeration
#     counts up.  It is evaluated on the longest ASCENDING CONSECUTIVE SLICE
#     inside a whitespace-joined numeric run, not on the whole run, so a
#     leading non-issue number cannot defeat it OR manufacture it — "X Men '92
#     2 3 4" yields [92, 2, 3, 4] whose longest ascending slice is 3, below the
#     gate (an accepted miss), and "Marvel Kotobukiya ArtFX+ X-Men 92 97 1/10
#     Scale Set" yields [92, 97, 1] -> 2, keeping a statue listing from being
#     called a lot for the wrong reason.
#
# The \d{1,3} member bound and the decimal-grade lookarounds are inherited
# unchanged from _LOT_MEMBER and are load-bearing here too: a 4-digit YEAR can
# never join a run (verified on "X-Men 46 47 48 49 50 51 52 1995", where 1995
# is correctly excluded), and a grade pair cannot ("CLASSIC X-MEN 41 42 43 44
# 45 NM 9.4 9.6" yields only [41..45]).
#
# Kept comp-only — checked by is_comp_excluded, never merged into _LOT_RE —
# for the BUI-239 reason: _LOT_RE feeds should_reject/hard_reject on the
# purchase-decision path, where a false lot-reject drops a book you want.
#
# NOTE: like _fmv_run_range_lot and _LOT_RE, this pattern must NOT be compiled
# re.VERBOSE — _LOT_MEMBER contains a literal '#', which VERBOSE would read as
# a comment start and silently swallow the rest of the pattern.
_FMV_SPACED_RUN_RE = re.compile(
    rf"{_LOT_MEMBER}(?:\s+{_LOT_MEMBER})+", re.IGNORECASE
)
_FMV_MIN_SPACED_RUN = 4


def _longest_ascending_run(numbers: "list[int]") -> int:
    """Length of the longest strictly-ascending CONSECUTIVE slice of *numbers*.

    Total by construction: 0 for an empty list, 1 for a singleton. The caller's
    regex guarantees >=2 members today, but a seeded `best = 1` would report a
    phantom run of 1 for [] if that ever loosened, so the degenerate cases are
    answered explicitly rather than left to the accumulator's initial value.
    """
    if len(numbers) < 2:
        return len(numbers)
    best = current = 1
    for prev, nxt in zip(numbers, numbers[1:]):
        current = current + 1 if nxt > prev else 1
        best = max(best, current)
    return best


def _fmv_spaced_number_run_lot(title: str) -> bool:
    """True if *title* enumerates >=4 ascending issue numbers separated only by
    whitespace (BUI-637) — "Batman #655 656 657 658", "Spawn 1 2 3 4 5".

    Comp-only. See the block comment above for the corpus measurement that set
    the 4-member floor and the strictly-ascending requirement.
    """
    for match in _FMV_SPACED_RUN_RE.finditer(title or ""):
        numbers = [int(n) for n in re.findall(r"\d+", match.group(0))]
        if _longest_ascending_run(numbers) >= _FMV_MIN_SPACED_RUN:
            return True
    return False


# ─── Copy-count comp exclusion (BUI-1009) ───────────────────────────────────
# A seller lists N copies of the SAME issue under one sale and reports one
# price for the lot — "Uncanny X-Men #239 X2 - 1st Print Mr. Sinister Cover"
# (grades "9.0,8.5"), "SUPERMAN THE MAN OF STEEL 18 X2 BOTH VF". Neither shape
# is caught by _LOT_RE/_FMV_LOT_RE/_fmv_run_range_lot/_fmv_spaced_number_run_lot
# above: there is no issue LIST and no "lot"/"set"/"run" word, just a bare
# copy-count token next to a single issue number. Comp-only (BUI-269
# convention, same as _FMV_LOT_RE): buying an "X2" listing still gets you the
# book(s) named, so the purchase-decision path (should_reject/_LOT_RE) is
# deliberately left untouched — only the FMV comp pool, where a 2-copy price
# would otherwise price ONE copy at a 2-copy sum, is affected.
#
# Corpus measurement (BUI-1009, live ~/.comics-server/db.sqlite comps table,
# 16,825 rows, docs/audit/2026-09-29-bui-1009-ledger-matches.json): a bare
# `\bx\s?2\b` token fires on 2 titles that are NOT copy-count and that the
# guards below exist to exclude —
#   "Uncanny X-Men #212 ... WP SS X2 Claremont Leonardi" — Signature Series
#     double-SIGNED (one book, two autographs, not two copies) — excluded via
#     the `(?<!ss\s)` lookbehind.
#   "... Death of Professor X 2.5 LOW GRADE KEY" — a decimal GRADE fragment
#     ("X" the letter, then "2.5") — excluded via `(?!\.\d)`, the same
#     construct _LOT_MEMBER uses above for the identical reason.
# A third false-positive class named in the ticket — "X2"/"X2: X-Men United"
# as a MOVIE reference — has zero hits in this corpus but is structurally
# distinct (the token is immediately followed by "X-Men"/":"), so it is
# guarded defensively via `(?!\s*[:\-]?\s*x-?men)` even though unmeasured.
#
# EM REVIEW ROUND (still BUI-1009): the first cut above allowed an internal
# space in the bare form (`x\s?2`) and had no guard on what follows the
# reversed form's "x" — both false-fire on an ISSUE NUMBER that merely sits
# next to an X-titled series, which is common and unrelated to copy count:
#   "Giant-Size X-Men #2 X-Men 1975" / "X-Factor #2 X-Force" / "X-Men 2
#     X-Men Legends" — the REVERSED form read "#2 X-Men"/"2 X-Force" as
#     "2x", because \b sits between "X" and the following "-" just fine.
#     Fixed with `(?![a-zA-Z-])` after the reversed form: a genuine "2x"/
#     "2 x" copy count is never itself followed immediately by a hyphen or
#     another letter — "2 x VF- comics" (the one real corpus case) has a
#     SPACE there, so the guard leaves it untouched.
#   "Generation X 2 CGC" / "Malcolm X 2" — the BARE form's optional internal
#     space let a standalone series-ending "X" ("Generation X", "Malcolm X",
#     same shape as "Professor X" above) plus a separate issue/sequel number
#     read as "X 2". None of the 8 real corpus hits for this branch ever
#     needed the space (they are all glued "X2"), so the fix is simply to
#     require it: the bare form is now `\bx2\b` (no `\s?`), which drops the
#     "X 2" shape entirely rather than trying to distinguish it further.
#     `(?![a-zA-Z-])` is also added here for the same "X2-Men"/"X2-Force"-
#     style continuation the reversed form guards against, even though \b
#     already blocks a directly-glued letter — kept explicit for parity.
# Re-measured after tightening: the 8 true-positive corpus rows are
# unchanged (see docs/audit/2026-09-29-bui-1009-ledger-matches.json).
_FMV_COPY_COUNT_LOT_RE = re.compile(
    r"""
    \(\s*x\s?2\s*\)                          # "(x2)" parenthetical copy count
    | (?<!ss\s)\bx2\b(?!\.\d)(?![a-zA-Z-])(?!\s*[:\-]?\s*x-?men)
                                              # bare "X2" (glued, no internal
                                              # space): not preceded by "SS "
                                              # (signature count), not a
                                              # decimal-grade fragment, not
                                              # continuing into another letter
                                              # or hyphen, not the "X2"/"X2:
                                              # X-Men United" movie reference
    | \b2\s?x\b(?!\.\d)(?![a-zA-Z-])         # reversed "2x"/"2 x": not a
                                              # decimal-grade fragment, not
                                              # continuing into another letter
                                              # or hyphen ("#2 X-Men", "#2
                                              # X-Force" are issue 2 of THIS
                                              # book followed by a different
                                              # series mentioned afterward,
                                              # not a copy count)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _fmv_copy_count_lot(title: str) -> bool:
    """True if *title* names a multi-COPY sale of one issue via an "X2"/"2X"
    token rather than an issue list (BUI-1009). Comp-only — see block comment
    above."""
    return bool(_FMV_COPY_COUNT_LOT_RE.search(title or ""))


# ─── Later-printing comp exclusion (BUI-645) ─────────────────────────────────
# is_comp_excluded ran _reprint_reject but never _second_print_reject, so a
# later pressing entered an FMV comp pool priced as if it were a first print.
# _reprint_reject's lexicon carries only "2nd printing"/"second printing" (the
# -ing spellings), so "#15 2nd Print", "3rd Print", "Fourth Printing" and
# "Fifth Printing" all survived.
#
# This wires in the ORDINAL half of _second_print_reject ONLY, and deliberately
# leaves the bare "reprint"/"reprints" half on the purchase path where it
# already lives.  That split is the whole finding, and it was measured, not
# assumed, on the same 493-response offline cache as BUI-637 (13,740 kept comps
# / 10,211 kept unique titles).
#
# ORDINAL half — 87 newly-excluded unique titles / 93 comps, 41 grade-bearing.
#   Precision 1.000 against the only failure that costs money (dropping a
#   genuine first-print single-issue comp): 0 of 87, all hand-checked.  Every
#   hit is either a later pressing of the very book being priced, or a lot
#   bundling a 1st + a later print — neither is a single-issue first-print
#   comp.  fmv_high moves in 5 of 493 pools at each pool's median comp grade,
#   all correct: Ghost Rider #15 15->10 (-33%, 14 of that pool's comps are 2nd
#   prints), Incredible Hulk #377 15->10 (-33%, 12 comps), Watchmen #1 35->30
#   (-14%), and Absolute Martian Manhunter #1 20->25 / 25->30 (later prints
#   were cheap and dragging the first-print pool DOWN — removing a comp can
#   raise fmv_high, because build_pool widens progressively; BUI-646).
#
# BARE half — 62 newly-excluded titles, and measurably UNSAFE on the comp path.
#   X-Men vol.1 #67-93 (1970-1975) were published as all-reprint issues, so
#   their listings honestly say "reprints #28" — yet each is a genuine, unique,
#   first-print issue with a real market ($20-$75 here).  The bare token cannot
#   tell "this copy IS a later pressing" from "this book CONTAINS reprinted
#   material", so it deletes those books' own comps from their own pools:
#     X-Men #76  fmv_high 30 -> None   (5 genuine comps dropped -> unpriceable)
#     X-Men #79  fmv_high 60 -> None   (2 dropped -> unpriceable)
#     X-Men #72  fmv_high 40 -> 50     (+25% cap on a book whose comps we just
#                                       deleted — the overbid direction)
#     X-Men #75  fmv_high None -> 35   (a correctly-unpriceable book gets a
#                                       price from a thinner pool)
#   The #76 pool is not emptied — it goes 14 grade-bearing comps to 9.  It goes
#   unpriceable because the dropped comps (g=3.5/4.5/3.5/6.0/4.5) sat NEAREST
#   the 4.75 target, so removing them destroys the bracketing that build_pool's
#   progressive widening needs.  Fewer comps, no price, and on #72 a HIGHER
#   cap — the non-monotonicity BUI-646 documents, in its costly direction.
#   Across the CGC-ladder sweep the asymmetry is unambiguous: the bare half is
#   UP 29 / DOWN 2 cells with 19 more nulled, versus the ordinal half's UP 13 /
#   DOWN 6 / 1 nulled.  A rule that mostly RAISES caps and destroys pools is
#   not a comp-exclusion rule.  Same-corpus, same-pass control pair (BUI-637).
#
# BUI-667 — THE REPRINT-*FORMAT* RESIDUAL IS MEASURED AND CLOSED.  DO NOT
# EXTEND _REPRINT_MARKERS WITH NAMED REPRINT LINES.  The BARE-half note above
# left a residual: reprint-FORMAT titles (Classic X-Men, Marvel's Greatest
# Comics, Marvel Super Action, Marvel Milestone, Marvel Legends reprints, JC
# Penney) still enter comp pools, and the proposed fix was a _REPRINT_MARKERS
# lexicon extension matched as series identity rather than a bare token.  The
# oracle bound was measured first, on this same 493-response corpus, per
# docs/solutions/best-practices/size-the-oracle-ceiling-before-designing-a-classifier.md:
#
#   Hand-labelled class     86 unique reprint-FORMAT COMIC titles (the naive
#                           lexicon matches 197 — "marvel legends" alone sweeps
#                           in ~110 Hasbro action figures and accessories, which
#                           is its own reason to keep that phrase OUT of
#                           _REPRINT_MARKERS: _marker_hit matches the whole
#                           title, so the entry would fire on every toy listing).
#   Grade-bearing            27 of 86.  The other 59 never reach a priced pool
#                           at all — build_pool drops them (the BUI-629 mechanism).
#   ORACLE @ P=1.000        fmv_high moves in 2 of 493 pools at each pool's
#                           median comp grade: UP 1 / DOWN 0 / NULLED 1.
#                           "X-Men 44" 45 -> 50 (+11%, max_bid 35 -> 40) and
#                           "X-Men 81" 15 -> None (a priced book made unpriceable).
#   CGC-ladder sweep        UP 23 / DOWN 5 / NULLED 15 / REVIVED 6.  Worst:
#                           "X-Men 83" @7.0 fmv_high 45 -> 180 (4x the cap).
#   Sharp test              0 class members sit above their pool's Q75 at >=3x
#                           the pool median — the only place a comp can inflate.
#
# **ZERO pools where the exclusion lowers a cap, at either sampling.**  The
# asymmetry matches the BARE half's rejection shape (UP 29 / DOWN 2 / 19 nulled)
# almost exactly, and for the same reason, which is the transferable part:
# THIS CLASS IS CORRECTLY IDENTIFIED AS POLLUTION AND SITS BELOW THE POOL MEDIAN.
# A Classic X-Men #41 at $5.19 genuinely is the wrong book for pricing X-Men
# (1963) #41 — but it is DEPRESSING that pool, not inflating it, so deleting it
# moves the quantiles UP.  Correct-on-identity and profitable-to-exclude are
# independent properties; only the second one is worth code on the money path.
# Re-open only with corpus evidence of this class landing ABOVE a pool's Q75.
#
# Keep-list holds: 1,307 kept titles carrying Newsstand / Direct / 1st Print /
# First Print are untouched by the ordinal half, and 0 of the 12,418 corpus
# titles use a negation ("not a 2nd print"), so there is no negation trap.
#
# Comp-only, per BUI-239: should_reject/hard_reject/_LOT_RE are not touched,
# and _second_print_reject itself is byte-for-byte unchanged for its purchase-
# path callers (should_reject step 7, comic_identity_year._classify_edition_kind).
def _comp_later_printing_reject(title: str) -> bool:
    """Return True if *title* names an ordinal later printing ("2nd Print").

    The comp-path half of _second_print_reject: ordinal printings only, never
    the bare "reprint"/"reprints" token.  See the block comment above for the
    corpus measurement that made that split.  BUI-645.
    """
    return bool(_LATER_PRINTING_ORDINAL_RE.search(title or ""))


_RETOLD_REPRINT_CONTEXT_RE = re.compile(r"(?<!\w)(?:reprint(?:s|ed)?|retold\s+edition)(?!\w)", re.IGNORECASE)
_REPRINT_MARKERS_NO_RETOLD: frozenset[str] = _REPRINT_MARKERS - {"retold"}


def _comp_reprint_reject(title: str) -> bool:
    """Comp-pool reprint check (BUI-1236).  Same as _reprint_reject except a
    bare "retold" is a KEY DESCRIPTION, not a reprint ("Amazing Spider-Man
    #94 Origin Retold" — the issue retells Spider-Man's origin).  "retold"
    counts only alongside reprint context: any other reprint marker
    (facsimile, Marvel Tales, ...) or the word "reprint".  The purchase path
    (should_reject / _reprint_reject) keeps the stricter bare-"retold" rule.
    """
    if _marker_hit(title, _REPRINT_MARKERS_NO_RETOLD):
        return True
    return bool(
        _marker_hit(title, frozenset({"retold"}))
        and _RETOLD_REPRINT_CONTEXT_RE.search(title or "")
    )


def is_comp_excluded(title: str) -> bool:
    """Return True if *title* should be excluded as an eBay-sold-listing FMV
    comparable (BUI-269 — the single source of truth for
    sold_comps.hard_exclude()'s lot/reprint/foreign-edition/trading-card
    checks).

    Unlike should_reject/hard_reject, there is no candidate wish (series,
    issue) to compare against here — sold_comps only has a bare sold-listing
    title — so this reuses the WISH-INDEPENDENT reject helpers (lot
    detection, reprint/trading-card/foreign-edition lexicons) plus the
    comp-exclusion-only market/collectible markers above. It does NOT run
    hard_reject's issue-number-missing or edition-vs-series checks (both
    require a wish item) or era_mismatch/_digital_reject (sold_comps has its
    own separate condition/grading excludes for concerns those don't cover).
    """
    if _LOT_RE.search(title or ""):
        return True
    if _FMV_LOT_RE.search(title or ""):  # BUI-269: comp-only lot shapes _LOT_RE misses
        return True
    if _fmv_run_range_lot(title or ""):  # BUI-598: bare issue range + "run"/"set"
        return True
    if _fmv_spaced_number_run_lot(title or ""):  # BUI-637: "#655 656 657 658"
        return True
    if _fmv_copy_count_lot(title or ""):  # BUI-1009: "#239 X2", "18 X2 BOTH"
        return True
    if _comp_reprint_reject(title):  # BUI-1236: "retold" needs reprint context
        return True
    if _comp_later_printing_reject(title):  # BUI-645: "#15 2nd Print"
        return True
    if _trading_card_reject(title):
        return True
    if _foreign_edition_reject(title):
        return True
    if _marker_hit(title, _FMV_FOREIGN_MARKET_MARKERS):
        return True
    if _marker_hit(title, _FMV_COLLECTIBLE_MARKERS):
        return True
    return False


# ═══════════════════════════════════════════════════════════════════════════
# BUI-253 Step 2: standalone freeform-title → comic-identity extraction.
#
# Everything above this line is Step 1 (moved verbatim from seller_scan.py).
# Everything below is genuinely new: nothing in this codebase previously
# turned a bare eBay title into a structured identity without a KNOWN wish
# item to score it against — match_listing/hard_reject/should_reject all
# require a candidate wish (series, issue) to compare a title to. identify_comic
# is the reverse direction: title alone in, best-effort structured guess out.
# ═══════════════════════════════════════════════════════════════════════════


@dataclass
class ComicIdentity:
    """Best-effort structured identity extracted from a freeform eBay title.

    Fields:
      title               — the original, unmodified input title. Kept on the
                             object so score_against_wish() can score this
                             identity against a wish item without needing the
                             raw string passed around separately.
      series              — extracted series name (literal substring of the
                             title, NOT normalized against any canonical
                             series list — see "X-Men vs Uncanny X-Men" below).
                             None if extraction failed entirely.
      issue               — the single extracted issue number as a string
                             (matches the "#N"/"N" convention used throughout
                             this module), or None for a lot (see is_lot) or
                             an unparseable title.
      year                — best-guess 4-digit publication year, or None.
                             Parenthesized years are preferred (high
                             precision); a bare/embedded year is used only
                             when no parenthesized one is present.
      volume              — explicit "Vol N"/"Volume N" number from the
                             title, or None.
      edition             — one of "single-issue" (default), "annual",
                             "giant-size", "king-size", "treasury",
                             "collected" (HC/TPB/Omnibus/Epic Collection —a
                             single purchasable SKU, not a multi-issue lot),
                             "facsimile", or "reprint" (later
                             printing / promotional reprint). See
                             _classify_edition_kind for the priority order.
      is_lot              — True if the title matches the deterministic lot
                             signals in _LOT_RE (BUI-243/BUI-261).
      constituent_issues  — for a lot, the best-effort list of individual
                             issue numbers the lot appears to bundle (see
                             _expand_lot_issues). [] means "known bundle,
                             contents not parseable" — NOT "not a lot".
      reject_reasons      — human-readable notes on why a caller might not
                             want this listing as a genuine single raw issue
                             (CGC slab, lot, digital-only, trading card,
                             foreign edition, collected edition, facsimile,
                             later printing, lot count/range mismatch,
                             ambiguous year, or failed extraction). Additive,
                             never mutually exclusive with a populated series
                             /issue — e.g. a facsimile still gets a normal
                             series/issue extraction AND a reject_reasons note.
      confidence          — float in [0.0, 1.0], confidence in the EXTRACTED
                             FIELDS being correct (not a judgment about
                             whether the listing is "wanted" — that's what
                             reject_reasons is for). Tiers, highest to
                             lowest:
                               1.0  — explicit "#N" issue + non-empty series
                                      + at most one distinct year mention.
                               0.8  — same as 1.0 but multiple DISTINCT year
                                      mentions in the title (ambiguous era —
                                      e.g. a "(1962-1963)" run-year span).
                               0.6  — a "collected" edition with no issue
                                      number — expected/correct for a
                                      HC/TPB/Omnibus, not a parse failure.
                               0.5  — a lot whose constituent_issues WERE
                                      parsed; or a single issue whose number
                                      was only found via the bare-digit
                                      fallback (no explicit "#").
                               0.35 — a lot whose constituent_issues were
                                      parsed BUT also flagged with a
                                      count/range mismatch (contradictory
                                      signals in the same title).
                               0.3  — a lot whose constituent_issues could
                                      NOT be parsed at all; or a non-lot
                                      title with no resolvable issue number.
                               0.0  — empty/blank title.

    X-Men vs Uncanny X-Men: identify_comic never canonicalizes or reduces the
    extracted series text — "X-Men #142" and "Uncanny X-Men #142" produce
    series="X-Men" and series="Uncanny X-Men" respectively, because these are
    two different LOCG series with different histories/volumes, not the same
    series with an ignorable adjective. Any future fuzzy series-matching layer
    must compare on the literal extracted text, not a "core" reduced form.
    """

    title: str
    series: "str | None" = None
    issue: "str | None" = None
    year: "int | None" = None
    volume: "int | None" = None
    edition: str = "single-issue"
    is_lot: bool = False
    constituent_issues: "list[str]" = field(default_factory=list)
    reject_reasons: "list[str]" = field(default_factory=list)
    confidence: float = 0.0
    # Internal cache — the grade-stripped + normalized title, computed once by
    # identify_comic() so score_against_wish() never has to recompute it per
    # wish item (match_listing scores ONE title against potentially hundreds
    # of wish items). Not part of the public field contract above.
    _title_norm: str = ""
    # Internal: series had a leading year removed ("2016 Batman" → "Batman").
    # The sniper will not price such a book until its year is confirmed (BUI-1695).
    _leading_year_dropped: bool = False


# BUI-327: the edition-kind classification cluster (_ANNUAL_RE, _TREASURY_RE,
# _GIANT_SIZE_RE, _KING_SIZE_RE, _COLLECTED_EDITION_MARKERS,
# _FACSIMILE_MARKERS, _PROMO_REPRINT_MARKERS, _classify_edition_kind) now
# lives in comic_identity_year.py (imported and re-exported above).
# _classify_edition_kind calls back into _marker_hit (below) and
# _second_print_reject via a deferred import — see that module's docstring.


def _marker_hit(title: str, markers: "frozenset[str]") -> bool:
    """Whole-word/phrase, case-insensitive membership check (same mechanism
    as _reprint_reject et al.).

    BUI-770 sub-case C — the (?<!\\w) lookbehind treats a DIGIT as a word
    character, so a marker a seller fused to a preceding number is invisible
    ("X-MEN #101 2024FACSIMILE", "Marvel Feature #1facsimile", "2TPB").
    Loosening it to (?<![^\\W\\d]) — "not preceded by a LETTER" — was measured
    and is deliberately NOT applied, for two independent reasons:

    1. IT CANNOT BE DONE HERE WITHOUT WIDENING THE PURCHASE PATH (BUI-239).
       This helper is shared: _reprint_reject / _digital_reject /
       _trading_card_reject / _foreign_edition_reject all route through it into
       should_reject and identify_comic, and comic_identity_year's
       _classify_edition_kind calls it directly.  Changing the boundary changes
       when every one of those fires, and a false reject there drops a book you
       wanted to buy.  Only _FMV_FOREIGN_MARKET_MARKERS and
       _FMV_COLLECTIBLE_MARKERS are comp-only; the lookbehind is not.

    2. THE COMP-PATH VALUE IS ~ZERO AND POINTS THE WRONG WAY.  Over the
       926-pool offline corpus the loosened boundary newly excludes 2 distinct
       titles of 18,628 kept comps, and fmv_high moves in 0 of 926 pools at
       each pool's median comp grade.  The class sits at 0.12x its pools'
       median (0 of 4 members above it) — the "correct on identity, depressing
       not inflating" shape BUI-667 measured and declined.  The only ladder
       moves are 3 grade-points on one "X-Men 101" pool, and they are a
       widening artifact rather than the comp's own weight: removing the $7.49
       facsimile takes n from 4 to 8 at grade 8.0, which is what carries
       fmv_high 625 -> 575.

    Pinned by test_digit_glued_marker_is_deliberately_not_matched.
    """
    t = (title or "").lower()
    return any(
        re.search(r"(?<!\w)" + re.escape(m) + r"(?!\w)", t) for m in markers
    )


# ─── Issue-number extraction ──────────────────────────────────────────────

# The primary, high-confidence issue signal: an explicit "#N" (optionally with
# a trailing letter/suffix, e.g. "#1A") — same shape as _parse_wish_name's
# issue group so the two conventions line up.
#
# BUI-253 PR-review nit (N1): also captures a decimal POINT-ISSUE ("#700.1",
# a real Marvel numbering convention for interstitial issues) instead of
# silently truncating to "700". Safe to add: the "#" anchor means this can
# never collide with a grade decimal ("VF 9.4") — no seller ever hash-prefixes
# a raw grade — and no existing test title contains a "#N.N" shape.
#
# Deliberately did NOT extend this to also capture a HALF-issue slash
# ("#1/2") — "Batman #1/2" is a locked-in BUI-261 PR-review test case
# (test_half_issue_slash_not_misread_as_lot) asserting issue=="1" (matching
# convention: a half-issue scores against the WHOLE-number wish item), and
# capturing "1/2" instead would break that existing, deliberate behavior.
_ISSUE_HASH_RE = re.compile(r"#\s*(\d+(?:\.\d+)?\w*)")

# A parenthetical group that is PURELY a year or year range — "(2022)",
# "(1963 - 1998)", "(2022 - Present)" — stripped out of the extracted series
# text (the year itself is reported separately via ComicIdentity.year/
# _all_title_years). Reuses _ERA_DASH_CLASS (the same dash-variant class
# series_year_range uses) so en/em-dash decorated ranges are handled too.
_PAREN_YEAR_ONLY_RE = re.compile(
    rf"\(\s*\d{{4}}\s*(?:{_ERA_DASH_CLASS}\s*(?:\d{{4}}|Present)\s*)?\)",
    re.IGNORECASE,
)

# A "Vol N"/"Volume N" mention must be masked out before the bare-digit
# fallback scans for a plausible issue number, or the volume number gets
# mistaken for the issue (e.g. "Amazing Spider-Man Vol 3 175" bare-issue
# fallback must find "175", not the "3" from "Vol 3").
_VOLUME_MASK_RE = re.compile(r"\bvol(?:ume)?\.?\s*\d+\b", re.IGNORECASE)

# BUI-460: BUI-456 broadened the separator _ANNUAL_EDITION_RE accepts between
# "annual" and its issue number to ":", "-", "#", and "No."/"No" (e.g. "X-Men
# Annual: 1", "Avengers Annual-#5", "Annual No. 1" all now correctly classify
# edition="annual"). But the old word-only strip (`_ANNUAL_RE.sub("", ...)`)
# only deleted the word "annual" itself, leaving that separator orphaned at
# the end of the series text — "X-Men Annual: 1" -> series "X-Men :" instead
# of "X-Men".
#
# This regex removes "annual" TOGETHER WITH the separator that immediately
# FOLLOWS it, reusing the identical separator character class
# _ANNUAL_EDITION_RE already validated (as a classification precondition)
# sits between "annual" and the issue digit. It is anchored to the WORD
# "annual" itself (\bannual\b) and only ever extends FORWARD from there to
# the end of the already issue-number-truncated string — never backward past
# "annual".
#
# That directionality is load-bearing, not cosmetic: an earlier draft of this
# fix instead stripped separator-looking characters from wherever the string
# happened to END, with no anchor to "annual" at all. That silently ate a
# real trailing word out of a series name whenever it happened to be "No" —
# e.g. "Just Say No Annual #1" -> "Just Say" — because after the word
# "annual" is deleted, "No" that legitimately PRECEDES "annual" in the title
# and "No." that is genuine separator residue AFTER "annual" (as in "Annual
# No. 1") become indistinguishable from the end of the string alone. Anchoring
# to "\bannual\b" and only matching forward removes that ambiguity: only text
# actually adjacent to (i.e. after) the word being deleted is ever touched.
_ANNUAL_WORD_AND_SEP_RE = re.compile(r"\bannual\b[\s#:.no-]*$", re.IGNORECASE)


def _bare_issue_match(stripped_title: str) -> "tuple[re.Match | None, str]":
    """Best-effort issue-number fallback when no explicit "#N" is present.

    Returns (match, masked_text) where match is the FIRST standalone 1-3
    digit token in the (grade-stripped, volume-masked) title, or (None,
    masked_text) if nothing plausible is found. A 4-digit token is never
    returned — the codebase convention throughout (_LOT_MEMBER, the BUI-243
    year-span guards) treats any 4-digit run as a year/noise signal, never a
    plausible issue number. This is a LOW-CONFIDENCE guess (see
    ComicIdentity.confidence); callers should never treat it with the same
    certainty as an explicit "#N" match.

    The masked text is also returned (not just the match) so the caller can
    slice out the series text preceding match.start() from the SAME string
    the match was found in — the volume-masking replaces "Vol N" with a
    single space, which shifts positions relative to the original title, so
    slicing the original stripped_title at match.start() would be wrong
    (e.g. "Amazing Spider-Man Vol 3 175" — the series text must exclude
    "Vol 3" entirely, not just stop before wherever "175" landed pre-mask).
    """
    masked = _VOLUME_MASK_RE.sub(" ", stripped_title)
    for m in re.finditer(r"\b\d{1,4}\b", masked):
        if len(m.group(0)) == 4:
            continue
        return m, masked
    return None, masked


# BUI-327: _BARE_YEAR_RE and _all_title_years now live in
# comic_identity_year.py (imported and re-exported above).


# ─── Lot expansion (BUI-261 formats → constituent issue numbers) ──────────

# Explicit RANGES — a start/end pair meant to be expanded INCLUSIVELY into
# every issue number in between. Order matters: whichever pattern matches
# EARLIEST in the title wins (see _expand_lot_issues / _lot_series_text).
_LOT_RANGE_PATTERNS = [
    # "#1-#10" / "#1-10" (hash-anchored — mirrors _LOT_RE's own range branch)
    re.compile(r"#\s*(\d{1,3})\s*-\s*#?\s*(\d{1,3})\b"),
    # "Books 1-4" / "issues 2-4" / "issue 1-6" (quantity-word-prefixed range)
    re.compile(r"\b(?:books?|issues?)\s*(\d{1,3})\s*-\s*#?\s*(\d{1,3})\b", re.IGNORECASE),
    # "#1 through 10" / "1 through 10" (spelled-out range, hash optional)
    re.compile(r"(?:#\s*)?(\d{1,3})\s+through\s+(\d{1,3})\b", re.IGNORECASE),
    # BUI-253 PR-review fix (B1, blocking): a BARE 2-member dash range with no
    # '#'/quantity-word/'through' anchor at all — "ASM 48-50 lot", "Amazing
    # Spider-Man 48-50 comic lot". Without this, such a title fell through to
    # _LOT_LIST_RE (which also accepts '-' as a separator, for the 3+-member
    # chain case) and got parsed as the literal LIST ["48","50"] — silently
    # DROPPING #49 (a real data-loss bug: collection-add records one entry
    # per constituent, so the missing issue never gets recorded as owned).
    #
    # Must be tried LAST (after the more specific anchored patterns above)
    # and must NEVER fire on a 3+-member dash CHAIN ("92-93-94-95-96") — that
    # is a literal LIST (a real title can skip numbers within a chain), not a
    # range, and naively range-computing any adjacent pair out of a longer
    # chain would silently invent numbers that were never in the title —
    # e.g. for "92-94-96", a naive 2-number match on "94-96" would wrongly
    # imply a "95". The lookbehind/lookahead pair below reject any pair that has
    # ANOTHER dash-number directly attached on either side, so only a truly
    # ISOLATED "A-B" pair (no third chain member touching it) can match —
    # _LOT_LIST_RE remains the sole path for anything longer. Reuses the same
    # decimal-grade guard _LOT_MEMBER uses (a CGC-style "9.4-9.6" grade span
    # must never be misread as an issue range) and the same \d{1,3} bound
    # (4-digit year spans like "1962-1963" can never match — same BUI-243
    # guard as everywhere else in this module).
    re.compile(
        r"(?<!\d-)(?<!\.)\b(\d{1,3})\b(?!\.\d)\s*-\s*"
        r"(?<!\.)\b(\d{1,3})\b(?!\.\d)(?!\s*-\s*#?\d)"
    ),
]

# Explicit LISTS — separator-delimited individual members that must NOT be
# range-expanded: a real title can skip numbers ("164/165/166/168" omits
# 167), so the literal listed members are returned as-is. Reuses _LOT_MEMBER
# (the same bounded digit-token building block _LOT_RE uses) so this can
# never misread a 4-digit year or a SKU-adjacent digit as a lot member.
_LOT_LIST_RE = re.compile(
    rf"{_LOT_MEMBER}(?:\s*[,/&-]\s*{_LOT_MEMBER})+", re.IGNORECASE
)
_LOT_LIST_MEMBER_RE = re.compile(r"\d{1,3}")

# Boilerplate that surrounds the real series name in a "Lot of N ..." title —
# stripped from the extracted series text wherever it appears (leading, e.g.
# "Lot of 11 Comics Amazing Spider-Man #1-10", OR mid-string, e.g. "Avengers
# Lot of 11 Comics #1-10") so either shape yields a clean series name instead
# of one contaminated with the lot-count phrase. NOT anchored to the start —
# a real series name is never going to coincidentally contain "lot of N
# comics", so matching anywhere in the (already-sliced) candidate text is
# safe.
_LOT_BOILERPLATE_RE = re.compile(
    r"\s*(?:huge\s+)?lot\s+of\s+\d+\s*(?:comics?|books?|issues?)?\s*[:\-]?\s*",
    re.IGNORECASE,
)


def _expand_lot_issues(title: str) -> "list[str]":
    """Best-effort parse of the individual issue numbers a lot title bundles.

    Tries, in order:
      1. An explicit range ("#1-#10", "Books 1-4", "#1 through 10") —
         expanded to every issue number in [start, end] inclusive. A sanity
         bound (span <= 500) guards against a garbage/inverted range.
      2. An explicit separator-delimited list ("164/165/166/168",
         "33,45,50,53,63,81,86", "#64, #65 & #66") — the literal listed
         members, NOT range-expanded (see _LOT_LIST_RE docstring above).

    Returns [] when nothing parseable is found (is_lot may still be True —
    the title matched _LOT_RE on a signal word like "lot"/"collection" with
    no extractable numbers, e.g. "Huge Spider-Man Comic Lot!!"). Callers must
    treat an empty list as "known bundle, unknown contents", never as "not a
    lot".
    """
    for pat in _LOT_RANGE_PATTERNS:
        m = pat.search(title)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            if 0 <= end - start <= 500:
                return [str(n) for n in range(start, end + 1)]
    m = _LOT_LIST_RE.search(title)
    if m:
        return [d.group(0) for d in _LOT_LIST_MEMBER_RE.finditer(m.group(0))]
    return []


def _lot_series_text(stripped_title: str) -> str:
    """Best-effort series text for a lot title: everything before the
    earliest numeric range/list signal, with "Lot of N ..." boilerplate
    stripped wherever it falls (leading, e.g. "Lot of 11 Comics Amazing
    Spider-Man #1-10", or mid-string, e.g. "Avengers Lot of 11 Comics
    #1-10"). Falls back to the whole (stripped) title if no range/list
    pattern is found at all (the bare-"lot"-word-only case)."""
    earliest = None
    for pat in (*_LOT_RANGE_PATTERNS, _LOT_LIST_RE):
        m = pat.search(stripped_title)
        if m and (earliest is None or m.start() < earliest):
            earliest = m.start()
    text = stripped_title[:earliest].strip() if earliest is not None else stripped_title.strip()
    return _LOT_BOILERPLATE_RE.sub("", text).strip()


# ─── Bare-range lot detection (BUI-1389) ──────────────────────────────────

# A BARE "N-M" issue range with no '#' ("Power Fantasy 1-16", "Godzilla
# Half-Century War 1-5") is not in _LOT_RE: _LOT_RE also feeds
# should_reject/hard_reject on the purchase-decision path (BUI-239), where a
# false lot-reject drops a book you want.  So the bare-range signal lives HERE
# and is consulted ONLY by identify_comic's is_lot decision.  _LOT_RE and
# should_reject/hard_reject are untouched.  identify_comic consumers
# (record-win-prep via comic-identify --batch, autosnipe, ebay_fetch's identify
# table) now treat a bare range as a lot, which is intended: they previously
# priced/sniped "1-16" as issue #1.  _expand_lot_issues already range-expands a bare pair (BUI-253 B1).
#
# Deliberately conservative (a false lot on a single-issue title makes
# record-win-prep record N books for a one-book win): span >= 2 (adjacent
# pairs are grade/box notation, "VG-FN 4-5"), no hash-issue anywhere in the
# title (a '#300 ... 9-10' title is a single issue with a grade), both ends
# 1-3 digits and not part of a longer chain/date/decimal, not apostrophe-year
# shorthand, and not label-prefixed ("Vol 1-2", "Part 1-3") or unit-suffixed
# ("1-3 weeks", "2-5 pack") — those are not issue runs.
_BARE_RANGE_LOT_RE = re.compile(
    r"(?<![\d.:/'\u2019#-])(?<!(?<!\d)\d\s)\b(\d{1,3})\s*[" + _FMV_RANGE_DASHES + r"]\s*(\d{1,3})\b"
    r"(?![.:/]?\d)(?!\s*[" + _FMV_RANGE_DASHES + r"/:]\s*\d)",
)
_BARE_RANGE_PREFIX_RE = re.compile(
    r"\b(?:vol(?:ume)?s?|v|part|pt|phase|season|book|no|issue|printing|print|"
    r"edition|ed|page|pg|chapter|ch|grade|cgc|cbcs|pgx|"
    # grade abbreviations: "VF 8-10", "NM- 9-10", "VG/FN 4-6"
    r"(?:vf|nm|fn|vg|gd|fr|pr|fine|good|mint|near\s+mint|very\s+fine)[+/-]?)\.?\s*$",
    re.IGNORECASE,
)
_BARE_RANGE_SUFFIX_RE = re.compile(
    r"^\s*(?:%|x\b|in\b|inch|pack|pk|weeks?|days?|hours?|yrs?|years?|mm|cm|oz|"
    r"th\b|st\b|nd\b|rd\b|pages?|pgs?|stars?|copies|copy|grade)",
    re.IGNORECASE,
)


# A standalone 1-3 digit number before the range is an issue number ("Batman
# Adventures 12 1st Harley 7-9" is issue 12, the 7-9 is a grade/appearance
# note).  4-digit tokens are deliberately ignored: they are years or titles
# like "2099", so "Spider-Man 2099 1-10" stays a lot.
_EARLIER_ISSUE_NUM_RE = re.compile(r"(?<![\d.:/'\u2019#-])\b\d{1,3}\b(?![.:/'\u2019-]?\d)(?!-)")


def _bare_range_lot(title: str) -> bool:
    """True if *title* carries a bare, hash-less issue range that is safely a
    run ("Power Fantasy 1-16"), never a single issue (BUI-1389)."""
    if re.search(r"#\s*\d", title):
        return False
    for m in _BARE_RANGE_LOT_RE.finditer(title):
        low, high = int(m.group(1)), int(m.group(2))
        if high - low < _FMV_MIN_RANGE_SPAN or high - low > 500:
            continue
        if _BARE_RANGE_PREFIX_RE.search(title[: m.start()]):
            continue
        if _EARLIER_ISSUE_NUM_RE.search(title[: m.start()]):
            continue
        if _BARE_RANGE_SUFFIX_RE.match(title[m.end():]):
            continue
        return True
    return False


# BUI-1695: sellers often lead with the year ("1970 Batman #227"). Real series
# whose name starts with a plausible year, keyed by that year; each value matches
# what follows it. Not listed on purpose: "2020 Wolverine", which is the ongoing
# Wolverine (2020), not Marvel's "2020 iWolverine".
_REAL_YEAR_SERIES = {
    year: re.compile(rf"(?:the\s+)?(?:{rest})(?!\w)", re.IGNORECASE)
    for year, rest in {
        "1941": r"illustrated\s+story",
        # Image's 1963 one-shots.
        "1963": r"book|mystery\s+inc(?:orporated)?|no\s+one\s+escapes|fury|"
                r"tales\s+(?:of\s+the\s+uncanny|from\s+beyond)|horus|tomorrow\s+syndicate",
        # Warren's magazines 1984 and 1994.
        "1984": r"warren",
        "1994": r"warren",
        "2000": r"a\.?\s?d",
        "2001": r"(?:a\s+)?space\s+odyssey|nights",
        "2020": r"visions|force\s+works|iron\s?man|iron\s+age|ironheart|iwolverine|"
                r"machine\s+man|rescue",
    }.items()
}
# A year, then either a spaced separator or plain space, then a word.
_LEADING_YEAR_RE = re.compile(r"(\d{4})(\s*[:,|\-\u2013\u2014]\s+|\s+)(?=\w)")
# "1963 1964", "1963 to 1964", "1963 to 64": a span, not one book's year.
_YEAR_SPAN_REST_RE = re.compile(r"(?:(?:and|or|to|thru|through)\s+)?(\d{4})(?!\w)|"
                                r"(?:and|or|to|thru|through)\s+\d", re.IGNORECASE)
# Words that name no series. "1985 Marvel Comics #1" is the series 1985, and must
# not become Marvel Comics #1 (1939).
_NO_SERIES_WORDS = frozenset(
    "the a marvel dc image warren dark horse comic comics magazine mag book books "
    "issue no number vol volume".split())


def _drop_leading_year(series: str) -> str:
    """*series* without a seller's leading cover year ("1970 Batman" → "Batman").

    Leaves the text alone whenever the year may be part of the name, or part of
    a span: a lost match is safer than a match to the wrong book (BUI-1695).
    """
    m = _LEADING_YEAR_RE.match(series)
    if not m or not _is_plausible_year(int(m.group(1))):
        return series
    rest = series[m.end():]
    real = _REAL_YEAR_SERIES.get(m.group(1))
    if real and real.match(rest):
        return series
    span = _YEAR_SPAN_REST_RE.match(rest)
    if span and (not span.group(1) or _is_plausible_year(int(span.group(1)))):
        return series
    if m.group(2).strip() and rest[0].isdigit():  # "1963 - 64 Batman"
        return series
    words = re.findall(r"[^\W\d_]+", rest.lower())
    if all(w in _NO_SERIES_WORDS for w in words):
        return series
    return rest


# ─── identify_comic() ──────────────────────────────────────────────────────


def identify_comic(title: "str | None", include_graded: bool = False) -> ComicIdentity:
    """Extract a best-effort ComicIdentity from a freeform eBay listing title.

    This is the "title alone in, structured guess out" direction — the
    opposite of hard_reject/should_reject/score_against_wish, which all
    require a KNOWN candidate wish item to compare a title against. Be
    conservative: populate confidence/reject_reasons rather than guessing
    wildly (BUI-253). See ComicIdentity's docstring for the field semantics
    and the confidence tier table.

    *include_graded* (BUI-932, default False) suppresses the "CGC slab"
    reject reason below so a caller that has opted into surfacing slabs
    (seller-scan / wishlist-sellers with --include-graded) doesn't carry a
    stale reject note for a listing it deliberately chose to keep. BUI-934:
    the reject signal itself fires for any certifier token grade_tokens
    knows (CGC/CBCS/PGX) — the "CGC slab" reason text is kept as-is (other
    tests assert on it) even though it now also covers CBCS/PGX titles.
    """
    raw_title = title or ""
    identity = ComicIdentity(title=raw_title)

    if not raw_title.strip():
        identity.reject_reasons.append("empty title")
        return identity

    stripped = _strip_grades(raw_title)
    identity._title_norm = _normalize(stripped)

    # --- deterministic reject signals (independent of series/issue) -------
    # BUI-934: any known certifier token (CGC/CBCS/PGX), not just literal "cgc".
    if not include_graded and resolve_certifier_token(raw_title) is not None:
        identity.reject_reasons.append("CGC slab")
    if _digital_reject(raw_title):
        identity.reject_reasons.append("digital-only listing")
    if _trading_card_reject(raw_title):
        identity.reject_reasons.append("trading card / TCG product")
    if _foreign_edition_reject(raw_title):
        identity.reject_reasons.append("foreign-language/-market edition")

    # --- edition classification ---------------------------------------------
    # BUI-253 PR-review fix (S2): classified BEFORE lot detection now (used
    # to run after) so the lot check below can consult it — see the S2 note
    # there for why the ordering matters.
    identity.edition = _classify_edition_kind(raw_title)
    if identity.edition == "facsimile":
        identity.reject_reasons.append("facsimile reprint, not an original")
    elif identity.edition == "collected":
        identity.reject_reasons.append(
            "collected edition (HC/TPB/Omnibus), not a single floppy issue"
        )
    elif identity.edition == "reprint":
        identity.reject_reasons.append(
            "later printing / promotional reprint, not an original first print"
        )
    # annual/giant-size/king-size/treasury/single-issue are classification
    # only, not inherently a reject signal (hard_reject already handles the
    # "mismatches the WISHED series' own edition" case; identify_comic has no
    # wish item to compare against here).

    # --- lot detection + expansion (BUI-243/BUI-261) -----------------------
    # BUI-253 PR-review fix (S2, should-fix): a collected/facsimile/reprint
    # edition is always a single purchasable SKU, never a multi-issue bundle
    # — but _LOT_RE's bare \bcollection\b branch (from "complete collection"/
    # "run collection") also fires on "Epic Collection" (a _COLLECTED_EDITION
    # _MARKERS entry), so "X-Men Epic Collection Vol 3" was getting
    # is_lot=True AND edition="collected" simultaneously — a contradictory
    # identity (a lot with no constituent_issues but ALSO the wrong 0.3/0.5
    # confidence tier instead of the "collected" 0.6 tier). Force is_lot=
    # False for these three edition kinds regardless of what _LOT_RE finds;
    # none of them should ever expand into constituent_issues.
    identity.is_lot = (
        identity.edition not in ("collected", "facsimile", "reprint")
        and (bool(_LOT_RE.search(raw_title)) or _bare_range_lot(raw_title))
    )
    count_mismatch = False
    if identity.is_lot:
        identity.constituent_issues = _expand_lot_issues(raw_title)
        count_mismatch = lot_count_mismatch(raw_title)
        if count_mismatch:
            identity.reject_reasons.append(
                "lot count/range mismatch: stated count disagrees with parsed range"
            )
        if not identity.constituent_issues:
            identity.reject_reasons.append(
                "lot detected but constituent issues could not be parsed"
            )

    # --- series + issue extraction ------------------------------------------
    hash_m = _ISSUE_HASH_RE.search(stripped)
    bare_m = None
    if not identity.is_lot and not hash_m:
        bare_m, masked_for_bare = _bare_issue_match(stripped)

    if identity.is_lot:
        pre_issue_text = _lot_series_text(stripped)
    elif hash_m:
        pre_issue_text = stripped[: hash_m.start()]
    elif bare_m:
        pre_issue_text = masked_for_bare[: bare_m.start()]
    else:
        pre_issue_text = stripped

    if identity.edition == "annual":
        # BUI-460: first, strip "annual" together with its trailing separator
        # residue in one anchored pass (see _ANNUAL_WORD_AND_SEP_RE).
        pre_issue_text = _ANNUAL_WORD_AND_SEP_RE.sub("", pre_issue_text)
        # Then always also run the original global bare-word strip. This is a
        # no-op in the common single-"annual" case (already removed above),
        # but it's still needed for two shapes the anchored pass alone can't
        # reach: (1) the accepted BUI-129/BUI-456 bare-number-before-annual
        # non-goal, e.g. "ASM 252 annual 2024", where the issue digit — and
        # so pre_issue_text's truncation point — comes BEFORE "annual" even
        # appears, so the anchored pass above is a no-op and this is the only
        # thing that removes the word; and (2) a pathological double mention
        # ("X-Men Annual Annual #1"), where the anchored pass only reaches
        # the trailing occurrence and this catches the other one — matching
        # the original global-strip behavior, which this fix must not narrow.
        pre_issue_text = _ANNUAL_RE.sub("", pre_issue_text)
    elif identity.edition == "treasury":
        pre_issue_text = _TREASURY_RE.sub("", pre_issue_text)
    # Strip a purely-parenthetical year or year-range from the series text —
    # "Amazing Spider-Man (2022) #7" must yield series="Amazing Spider-Man"
    # with year=2022 reported separately (below), not folded into the series
    # string. A paren group with OTHER content (e.g. "(CGC 2024)") is left
    # alone — it isn't unambiguously just an era marker.
    pre_issue_text = _PAREN_YEAR_ONLY_RE.sub(" ", pre_issue_text)
    series_text = re.sub(r"\s+", " ", pre_issue_text).strip()
    if not identity.is_lot:
        # Lots keep the year: its digits make the sniper's LOT_SERIES_NOISE
        # refuse the lot, and this must not widen what it bids on.
        without_year = _drop_leading_year(series_text)
        identity._leading_year_dropped = without_year != series_text
        series_text = without_year
    identity.series = series_text or None

    if not identity.is_lot:
        if hash_m:
            identity.issue = hash_m.group(1)
        elif bare_m:
            identity.issue = bare_m.group(0)

    # --- year / volume --------------------------------------------------------
    identity.volume = _title_volume(raw_title)
    years = _all_title_years(raw_title)
    identity.year = years[0] if years else None
    ambiguous_year = len(set(years)) > 1

    # --- confidence -------------------------------------------------------
    if identity.is_lot:
        if not identity.constituent_issues:
            identity.confidence = 0.3
        elif count_mismatch:
            identity.confidence = 0.35
        else:
            identity.confidence = 0.5
    elif identity.issue is not None and identity.series:
        if hash_m:
            identity.confidence = 0.8 if ambiguous_year else 1.0
        else:
            identity.confidence = 0.5  # bare-digit fallback, no explicit "#"
    elif identity.issue is not None:
        # Issue found but series text was empty (e.g. title == "#5 NM").
        identity.confidence = 0.5
        identity.reject_reasons.append("no series text before issue number")
    elif identity.edition == "collected":
        # Expected shape for a HC/TPB/Omnibus — not an extraction failure.
        identity.confidence = 0.6
    else:
        identity.confidence = 0.3
        identity.reject_reasons.append("no issue number found")

    return identity


# BUI-327: the confidence-gated per-issue cover year cluster
# (_coerce_publication_year, confident_cover_year — BUI-316) now lives in
# comic_identity_year.py (imported and re-exported above).


# ─── score_against_wish() ──────────────────────────────────────────────────


def score_against_wish(identity: "ComicIdentity", wish_item: dict) -> float:
    """Return the fuzzy match score of *identity* against a single wish item.

    Extracted out of seller_scan.match_listing's inner loop (BUI-253 Step 2)
    so the scoring math lives next to the identity it scores — match_listing
    now reads as identify_comic(title) -> score_against_wish(identity, wish)
    per wish item. The math itself is UNCHANGED from the pre-Step-2
    match_listing: same issue_pattern regex, same token-overlap ratio, same
    0.0 return for a non-match (the 0.65 floor and best-of-all-wishes
    selection stay in match_listing, same as before).

    Uses identity._title_norm (computed once by identify_comic) rather than
    recomputing _normalize(_strip_grades(...)) per call — match_listing calls
    this once per wish item, so recomputing per call would be O(len(wish_items))
    redundant string processing for what used to be O(1) shared work.
    """
    issue = wish_item["issue"]
    issue_pattern = re.compile(
        r"(?:#\s*" + re.escape(issue) + r"\b|\b" + re.escape(issue) + r"\b)"
    )
    if not issue_pattern.search(identity._title_norm):
        return 0.0

    tokens = wish_item["_tokens"]
    if not tokens:
        return 0.0
    title_words = set(identity._title_norm.split())
    matched = sum(1 for t in tokens if t in title_words)
    return matched / len(tokens)


# ═══════════════════════════════════════════════════════════════════════════
# BUI-253 Step 5: Haiku verify-prompt bullet rendering.
#
# seller_scan.verify_with_claude's reject-list previously hand-typed example
# markers ("Mexican La Prensa", "2nd print") that already exist verbatim in
# the deterministic lexicons above (_FOREIGN_EDITION_MARKERS, _REPRINT_MARKERS)
# — two independent copies of the same words that could silently drift apart.
# These helpers render the ACTUAL lexicon contents into prompt-ready text so
# there is one source of truth; verify_with_claude just consumes the strings.
# ═══════════════════════════════════════════════════════════════════════════


def _joined_markers(markers: "frozenset[str]") -> str:
    """Sorted, comma-joined marker list for embedding in an LLM prompt."""
    return ", ".join(sorted(markers))


# _EDITION_PATTERNS (Step 1, untouched — hard_reject rule 2) is a list of
# compiled regexes, not a flat lexicon, so its words can't be safely
# recovered by introspecting regex source. This tuple supplies the
# human-readable labels for the SAME edition words and must be kept in sync
# with _EDITION_PATTERNS by hand — the same convention series_year_range's
# "ported from locg-cli, keep in sync" comment already uses elsewhere in this
# file. A smaller, honest solution given _EDITION_PATTERNS itself can't move
# or change (Step 1 byte-identity guarantee).
EDITION_LABELS: "tuple[str, ...]" = ("Annual", "Giant-Size", "King-Size", "Treasury")


def foreign_edition_examples() -> str:
    """Comma-joined _FOREIGN_EDITION_MARKERS (BUI-239), for the Haiku prompt's
    foreign-edition reject bullet. Deliberately narrower than the bullet's
    full semantic scope — bare nationality adjectives like "Spanish"/
    "French"/"German"/"Italian" are intentionally excluded from the
    deterministic lexicon (BUI-239 design: too ambiguous to hard-reject) and
    left to Haiku's judgment, so the caller should still name those broader
    cases explicitly alongside these concrete markers.
    """
    return _joined_markers(_FOREIGN_EDITION_MARKERS)


def later_printing_examples() -> str:
    """The subset of _REPRINT_MARKERS (BUI-227) that describes a LATER
    PRINTING specifically (not a facsimile/collected-edition format change,
    which should_reject already gates deterministically pre-Haiku) — for the
    Haiku prompt's "later printing / reprint" bullet.
    """
    later_printing = {m for m in _REPRINT_MARKERS if "printing" in m}
    return _joined_markers(later_printing)


# ═══════════════════════════════════════════════════════════════════════════
# BUI-1436: shared slab edition checker.
#
# Ported verbatim from the frozen reference rules
# (comic-slab-fixtures/edition-rules-2026-11-20/rules_final.py) so every slab
# caller drops the same wrong-edition listings with the same reason strings.
# _SLAB_ED_EXTRA (BUI-1564) is the one addition on top of the frozen rules.
# Self-contained on purpose: every private name carries the _SLAB_ED_ /
# _slab_ed_ prefix and nothing here reuses _LOT_RE, lot_count_mismatch, or the
# edition / foreign-edition helpers above.
# ═══════════════════════════════════════════════════════════════════════════

_SLAB_ED_ALIASES = {
    "x men": ["uncanny x men"],
    "iron man": ["invincible iron man"],
    "amazing spider man": ["amazing spiderman"],
    "green lantern": ["green lantern green arrow"],
    "detective comics": ["detective comics batman and robin", "detective comics batman"],
}
_SLAB_ED_PREFIX_DENY = {
    "ultimate", "invincible", "uncanny", "new", "all", "spectacular", "superior",
    "sensational", "giant", "size", "tales", "featuring", "untold", "web", "astonishing",
    "young", "mighty", "savage", "marvels", "what", "if", "edition", "milestone",
    "annual", "king", "silver", "age", "adventures", "pre",
}
_SLAB_ED_NOISE_AFTER = re.compile(r"""^(?:\s*(?:\([^)]*\)|\b(?:19|20)\d\d\b|\bv(?:ol)?\.?\s*1\b|\b1st\s+series\b
   |\bseries\b|\bno\.?|\bissue\b|\bcomics?\b|\bmarvel\b|\bdc\b|\bimage\b|\bcomic\s+book\b|\bbook\b
   |[,:\-|]))*\s*\#?\s*""", re.X)

_SLAB_ED_MARKERS = re.compile(r"""comic\s*fest|\bhcf\b|convention|\bcon\s+ed|\bnycc\b|\bsdcc\b|heroes\s*con
  |shattered|exclusive|reprint|facsimile|\b(?:2nd|3rd|second|third)\s+print|marmara|cizgi
  |\bsig(?:ned)?\b|\bss\b|\bs\.s\.|\bvirgin\b|\bvariants?\b|\bvar\b
  |milestone\s+edition|edition\s+[a-e]\b|\b[a-e]\s+cover\b|original\s+art|whatnot|\bdisney\b|\balpha\b
  |\b(?:second|2nd)\s+series\b
  |\b(?:russian|turkish|korean|japanese|chinese|polish|portuguese|indian|greek|german|italian|spanish|french|mexican|brazilian|foreign)\b
  |\b(?:russian|foreign|italian|spanish|german)\s+ed\b
  |(?<!newsstand\s)(?<!direct\s)(?<!first\s)(?<!1st\s)(?<!special\s)\bedition\b""", re.I | re.X)
# BUI-1564: later printings the frozen markers miss ("SECOND (2ND) PRINT",
# "2nd ptg") and custom-label slabs. A bare "2nd" is not enough: it usually
# names a second appearance, so a printing word must follow the ordinal.
_SLAB_ED_ORDINAL = r"(?:2nd|3rd|[4-9]th|second|third|fourth|fifth|later)"
_SLAB_ED_EXTRA = re.compile(rf"""
    \b{_SLAB_ED_ORDINAL}(?:[\s\-()\[\]]+{_SLAB_ED_ORDINAL})?[\s\-()\[\]]*(?:print(?:ing)?s?|ptg|prtg)\b
  | \bcustom[\s\-]+(?:(?:cgc|cbcs)[\s\-]+)?label(?:ed)?\b
  | \blabel[\s\-:]+custom\b
  | \bcustom(?=[\W_]*$)""", re.I | re.X)
# words that may precede "cover" without meaning a variant cover
_SLAB_ED_COVER_OK = {
    "double", "wrap", "wraparound", "classic", "iconic", "kirby", "black", "white", "first",
    "1st", "key", "famous", "the", "on", "original", "newsstand", "front", "back",
}
_SLAB_ED_MMYY = re.compile(r"(?<![\d/])(0?[1-9]|1[0-2])/(\d{2})(?![\d/])")

# Rule 8 (opt-in): vintage books graded this high sell for far more than the
# price floor when they are the genuine edition.
_SLAB_ED_VINTAGE_BEFORE_YEAR = 1975
_SLAB_ED_VINTAGE_MIN_GRADE = 9.6


def _slab_ed_toks(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9#()\s,:|-]+", " ", s.lower().replace("-", " ")))


def _slab_ed_adjacent(title, series, issue):
    text = _slab_ed_toks(title)
    base = _slab_ed_toks(series).strip()
    names = sorted([base] + _SLAB_ED_ALIASES.get(base, []), key=len, reverse=True)
    hits = []
    for nm in names:
        for m in re.finditer(rf"(?<![a-z0-9]){re.escape(nm)}(?![a-z0-9])", text):
            if not any(a <= m.start() < b for a, b in hits):
                hits.append((m.start(), m.end()))
    if not hits:
        return "series absent"
    first = min(a for a, _ in hits)
    # another issue number (#N) before the series name: the title leads with another book
    if re.search(r"#\s*\d+", text[:first]):
        return "another #N before series"
    for a, b in sorted(hits):
        before = text[:a].split()
        if before and before[-1] in _SLAB_ED_PREFIX_DENY:
            continue
        rest = text[b:]
        n = _SLAB_ED_NOISE_AFTER.match(rest)
        m = re.match(r"(\d+)(?![\d.])", rest[n.end():])
        if m and m.group(1).lstrip("0") == str(issue).lstrip("0"):
            return None
    return "no adjacent series+issue"


def _slab_ed_marker(title):
    for m in _SLAB_ED_MARKERS.finditer(title):
        s = m.group(0).lower()
        if s.endswith("cover") and not re.match(r"[a-e]\s+cover", s):
            if s.split()[0] in _SLAB_ED_COVER_OK:
                continue
        return ("signature:" if re.match(r"(?i)sig|ss|s\.s\.", m.group(0)) else "marker:") + m.group(0)
    extra = _SLAB_ED_EXTRA.search(title)
    return "marker:" + extra.group(0) if extra else None


def _slab_ed_lot(title):
    t = title.lower()
    if len(re.findall(r"\bcgc\s*(?:10|\d\.\d|\d)(?![\d.])", t)) > 1 or re.search(r"\b\d+x\b", t):
        return True
    # a run of consecutive issue numbers: "655 656 657" (consecutive = a lot)
    for m in re.finditer(r"#?\s*(\d{1,4})[\s,&/]+#?\s*(\d{1,4})\b", t):
        a = int(m.group(1))
        if int(m.group(2)) == a + 1 and 9 < a and not 1930 <= a <= 2039:
            return True
    return False


def _slab_ed_mmyy(title, year):
    if not year:
        return None
    for m in _SLAB_ED_MMYY.finditer(title):
        yy = int(m.group(2))
        y = (1900 if yy >= 30 else 2000) + yy
        if abs(y - year) > 1:
            return "mmyy " + m.group(0)
    return None


def _slab_ed_pubyear(sp, year):
    sp = sp or {}
    y = str(sp.get("Publication Year") or "")
    if year and y.isdigit() and int(y) > year + 1:
        return "pubyear " + y
    return None


def _slab_ed_vintage_price(year, grade, price, price_floor):
    if price_floor is None or year is None or grade is None or price is None:
        return None
    if year < _SLAB_ED_VINTAGE_BEFORE_YEAR and grade >= _SLAB_ED_VINTAGE_MIN_GRADE and price < price_floor:
        return f"vintage_price: {grade:g} at ${price:g} under ${price_floor:g} floor"
    return None


_SLAB_ED_PRINTING_NUMBERS = {
    "1st": 1, "first": 1, "2nd": 2, "second": 2, "3rd": 3, "third": 3,
    "4th": 4, "fourth": 4, "5th": 5, "fifth": 5, "6th": 6, "7th": 7, "8th": 8, "9th": 9,
}
_SLAB_ED_PRINTING_NUMBER = "|".join(_SLAB_ED_PRINTING_NUMBERS)
_SLAB_ED_PRINTING = re.compile(  # the first group reads "1st or 2nd Printing"
    rf"\b(?:({_SLAB_ED_PRINTING_NUMBER})\s*(?:or|and|/|&|,)\s*)?"
    rf"({_SLAB_ED_PRINTING_NUMBER})[\s\-()]*(?:print(?:ing)?s?|ptg|prtg)\b", re.I)


def stated_printing(text):
    """The one printing number *text* names ("2nd Printing Variant Cover" is
    2), or None when it names none or more than one."""
    found = {_SLAB_ED_PRINTING_NUMBERS[g.lower()]
             for m in _SLAB_ED_PRINTING.finditer(str(text or "")) for g in m.groups() if g}
    return found.pop() if len(found) == 1 else None


def slab_printing_reason(title, specifics, variant=None):
    """Why eBay's "Variant Type" field names another printing than the target
    book, else None. *variant* is the target's own; unmarked means 1st. A field
    that names no printing, or that the listing title contradicts, is unclear
    and drops nothing."""
    listed = stated_printing((specifics or {}).get("Variant Type"))
    if listed is None or stated_printing(title) not in (None, listed):
        return None
    return None if listed == (stated_printing(variant) or 1) else f"printing: {listed}"


def slab_edition_reason(title, target, specifics=None, *, grade=None, price=None, price_floor=None):
    """Return why a slab listing is not the target's original edition, else None.

    target = {"title", "issue", "year"} (year may be None); specifics is the
    eBay item-specifics dict (only "Publication Year" is read). Rules run in
    order: adjacency, lot, markers (a signature hit returns "signature:..."),
    MM/YY cover date, Publication Year, then the opt-in vintage-price rule,
    which is active only when price_floor is not None.
    """
    year = target.get("year")
    return (
        _slab_ed_adjacent(title, target["title"], target["issue"])
        or ("lot" if _slab_ed_lot(title) else None)
        or _slab_ed_marker(title)
        or _slab_ed_mmyy(title, year)
        or _slab_ed_pubyear(specifics, year)
        or _slab_ed_vintage_price(year, grade, price, price_floor)
    )
