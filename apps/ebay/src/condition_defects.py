"""Seller-disclosed condition defects that disqualify a book outright (BUI-919).

Hsu Ken's standing buy rule (2026-09-16): never carry a comic to purchase when
the seller's own condition text names **moisture damage**, **rust**, or a
**loose / detached / missing staple**. Price and stated grade do not matter —
he has cut $0.99 books under it. All three get worse in storage rather than
merely looking bad: moisture keeps spreading and reaches neighbouring books,
staple rust stains the paper around it and transfers, and a book whose staple
no longer holds will not hold its grade either.

BUI-1496 (2026-12-10) extends the rule: he does not want books with **tape**
or **missing pieces** either, and adds a **grade floor** — any book graded
3.5 or lower is cut. A grade alone cannot enforce the first two (the 4.0 VG
definition still allows minor tape and a 1/4" missing piece), so they are
codes here, and the floor is :func:`below_grade_floor`.

2026-12-30 adds a **serious spine roll**. A slight or moderate one stays in.

The codes this module emits:

- ``moisture`` — water/moisture damage ("water damage", "water stain", "water
  ring", "moisture", "mildew", "tide line", ...).
- ``rust`` — any rust ("rusty staple", "rust migration", "rust stains").
- ``loose_staple`` — a staple that is loose, detached, missing or pulling.
- ``tape`` — tape on the book ("spine tape", "taped tear", "tape residue").
  Tape on a bag, board or shipping package does not count.
- ``missing_piece`` — a named missing piece or chunk, a cut coupon or value
  stamp, a missing page, centerfold or cover. **Edge chipping does not
  count** ("minor spine chipping", "chipped edges"): Hsu Ken's call,
  2026-12-10. Bare "missing" never fires ("The Missing Link").
- ``spine_roll`` — a spine roll the seller calls serious ("heavy spine roll",
  "wrecked by a serious roll at the spine side", "badly rolled spine"). A roll
  with no severity word, or a slight, minor, or moderate one, is graded by eye.

Plus ``grade_floor``, which no text pattern emits: callers add it with
:func:`grade_floor_finding` when the seller's stated grade is 3.5 or lower.

**Out of scope, deliberately.** Plain "staining", "foxing" and "tanning" are
*not* triggers. The seller whose listings motivated this rule writes "moisture
damage" / "moisture stains" when they mean water and plain "staining"
otherwise, so the separate vocabulary *is* the signal — collapsing them would
drop every mildly-stained vintage book in the wish list. So is a spine split:
that is graded by eye, not by this gate.

Precision (BUI-668 is this exact class one path over: a bare ``restored``
token matched inside ``unrestored`` and dropped the comps it most wanted to
keep). Three traps are closed here and pinned by tests:

1. **Substring hits.** Every pattern is word-boundary anchored at both ends,
   so ``rust`` does not fire inside "trust", "crust", "encrusted" or
   "frustrating", and ``pop`` does not fire inside "popular".
2. **Negation.** "no rust", "free of rust", "rust-free", "no moisture damage"
   and "no loose staples" are not hits. The negation lookback is cut at the
   nearest clause boundary, so "no tape, rusty staples" still fires — that
   "no" belongs to a different clause.
3. **Positive assertions.** "staples tight", "staples secure" and "staples
   intact" carry no defect term at all, so the staple rule never fires on
   them; and the defect term has to sit in the *same clause* as the staple
   word, so "pieces missing back cover, staples intact" stays clean too.
4. **Store templates (BUI-1496).** The full description is scanned, and a
   store repeats its template on every listing. ``tape`` and
   ``missing_piece`` also skip a negated "or" list ("No restoration, tape or
   missing pieces"), policy text ("will be noted", "never"), and a
   structured "none" ("Tape: none"), so one sentence cannot drop a store.

The asymmetry that sets the dial: a defective listing kept wrongly costs real
money, a clean listing dropped wrongly costs one book — and every drop is
printed with its matched phrase, so a wrong drop is one the user can override
on sight rather than one that disappears.
"""

import html
import re

from grade_tokens import _LETTER_PATTERNS, _NUMERIC_GRADE_RE

__all__ = [
    "html_to_text",
    "DEFECT_CODES",
    "DEFECT_LABELS",
    "detect_condition_defects",
    "listing_defect_findings",
    "format_defect_cell",
    "GRADE_FLOOR",
    "grade_value",
    "below_grade_floor",
    "grade_floor_finding",
]

MOISTURE = "moisture"
RUST = "rust"
LOOSE_STAPLE = "loose_staple"
TAPE = "tape"
MISSING_PIECE = "missing_piece"
SPINE_ROLL = "spine_roll"
#: Not a text code: a finding a caller adds when the stated grade is at or
#: below :data:`GRADE_FLOOR` (BUI-1496). See :func:`grade_floor_finding`.
GRADE_FLOOR_CODE = "grade_floor"

#: Emission order for codes, so a caller's output is stable regardless of
#: where in the text each hit happened to appear.
DEFECT_CODES = (MOISTURE, RUST, LOOSE_STAPLE, TAPE, MISSING_PIECE, SPINE_ROLL)

#: Short human phrases for printing a drop reason.
DEFECT_LABELS = {
    MOISTURE: "moisture damage",
    RUST: "rust",
    LOOSE_STAPLE: "loose/detached staple",
    TAPE: "tape",
    MISSING_PIECE: "missing piece",
    SPINE_ROLL: "serious spine roll",
    GRADE_FLOOR_CODE: "graded 3.5 or lower",
}

#: BUI-1496: any book graded at or below this is cut, raw or slabbed. A
#: listing with no grade is NOT cut by the floor; it goes to the grader.
GRADE_FLOOR = 3.5

#: The CGC numeric scale. A number off it is not a grade.
_CGC_SCALE = frozenset((
    0.5, 1.0, 1.5, 1.8, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0, 6.5,
    7.0, 7.5, 8.0, 8.5, 9.0, 9.2, 9.4, 9.6, 9.8, 9.9, 10.0,
))

# --- moisture -------------------------------------------------------------
# Bare "water" never fires on its own ("Waterworld", "water colour cover"); it
# only counts compounded with a damage noun. Bare "stain" never fires at all —
# see the out-of-scope note in the module docstring. "watermark" written solid
# is excluded (a seller saying their photos are watermarked would otherwise
# lose their whole inventory); "water mark" / "water-mark" still fires.
_MOISTURE_RE = re.compile(
    r"""
    \b(?:
        water[\s-]*(?:damag\w*|stain\w*|ring\w*|spot\w*)
      | water[\s-]+mark\w*
      | waterlogg\w*
      | moisture\w*
      | mildew\w*
      | mould\w* | moldy | mold
      | tide[\s-]*(?:line|mark)\w*
      | damp(?:ness)?
      | humidity[\s-]*damag\w*
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# --- rust -----------------------------------------------------------------
# The leading \b is what keeps "trust", "crust", "encrusted" and "frustrating"
# out — the BUI-668 substring trap, which is why this is one anchored
# alternation rather than a bare `rust` token.
_RUST_RE = re.compile(r"\brust(?:y|ed|ing|s|iness)?\b", re.IGNORECASE)

#: "rust colored logo" / "rust-coloured cover" names a colour, not corrosion.
_RUST_COLOUR_RE = re.compile(r"^[\s-]*colou?r\w*", re.IGNORECASE)

# --- loose / detached / missing staple -------------------------------------
# Anchor token. The rule is staple-scoped on purpose: "pieces missing back
# cover" is a hand-grading call, not a standing-rule drop, and broadening the
# anchor to `cover` would fire on it.
_STAPLE_RE = re.compile(r"\bstaples?\b", re.IGNORECASE)

# The defect term that has to share a clause with the staple word. "attached"
# is unreachable from `detach\w*` (different letters), so a reassuring "cover
# attached at both staples" stays clean. Only a negated "attached" fires.
_STAPLE_DEFECT_RE = re.compile(
    r"""
    \b(?:
        loose | loosen\w* | loosely
      | detach\w*
      | missing | absent | gone
      | pop | popped | popping
      | pull | pulls | pulled | pulling     # "staple pull", "pulling away"
      | separat\w*
      | broken | broke
      | torn[\s-]*(?:out|away|through|from|free|loose)
      | fallen | falling | fell[\s-]+(?:out|off)
      | (?:come|came)[\s-]*(?:out|away|off)
      # "staple is not attached" / "not attached at the staple" (BUI-1382).
      # The negator is part of the defect, so it sits inside the match and
      # `_is_negated` only looks before it. Bare "attached" stays clean.
      | (?:not | no[\s-]+longer | (?:is|are|was|were)n['’]t)
        \s+ (?:(?:fully|properly|securely|firmly)\s+)? attached
      | un-?attached
    )\b
    # NOTE: a bare `off` is deliberately absent — "off center staple" /
    # "off-centre staples" is a manufacturing note on a perfectly sound book,
    # and it is common enough in vintage listings to matter.
    """,
    re.IGNORECASE | re.VERBOSE,
)

# --- detached / re-attached cover (BUI-1471) --------------------------------
# A cover that has come off the staples is the same defect as a loose staple,
# but sellers write it without the word "staple" ("Covers detached from
# interior", "Covers re-attached to interior with two extra, tiny staples",
# "Heavy tape inside full spine to re-attach detached covers"), so the
# staple-scoped rule above never sees it. Needs the cover word itself next to
# the defect verb: a bare "attached" ("cover attached at both staples") stays
# clean, as do spine tape, a spine split and stress tears at the staples.
# Plural "covers" only: the pair of covers coming off the interior. A lone
# "front cover detached" stays a hand-grading call (pinned by
# test_a_defect_without_a_staple_word_is_out_of_scope).
_COVER_DETACHED_RE = re.compile(
    r"""
    \b(?:
        covers \s+ (?: detached | re-?attached | only\s+attached )
      | (?:detached | re-?attach\w*) \s+ (?:the\s+|both\s+)? (?:(?:front|back|outer)\s+)? covers
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# --- tape (BUI-1496) --------------------------------------------------------
# Word-boundary anchored so "tapestry", "tapered" and "videotape" stay out.
_TAPE_RE = re.compile(r"\b(?:re-?)?tap(?:e|ed|es|ing)\b", re.IGNORECASE)

#: A clause that names a holder or media is about the bag, board, mailer or a
#: VHS tape, not the book: "bag taped shut", "taped between cardboard".
#: "Packing tape" / "shipping tape" are kinds of tape, so they are not here.
_TAPE_NOT_BOOK_RE = re.compile(
    r"""
    \b(?:
        bag | bags | bagged | board | boards | boarded | cardboard
      | sleeve\w* | mylar\w* | top[\s-]*loader\w* | toploader\w*
      | box | boxes | boxed | envelope\w* | mailer\w* | parcel\w*
      | vhs | video\w* | cassette\w* | audio\w* | measur\w*
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: ...unless the clause also names a part of the book: "tape residue on back
#: cover from old bag" is tape on the book.
_BOOK_PART_RE = re.compile(
    r"\b(?:covers?|spine|pages?|interior|centerfold|centrefold|corners?|edges?|staples?)\b",
    re.IGNORECASE,
)

#: Store policy and conditional text, not a report of this copy: "any tape or
#: missing pieces will be noted", "tape is never used on our books". Judged on
#: the whole sentence, since "or" splits clauses.
_HEDGE_RE = re.compile(
    r"\b(?:if\s+any|unless|never|will\s+be|would\s+be|noted|disclosed|described)\b",
    re.IGNORECASE,
)

#: A store's grading policy, listing defects in general and not on this copy
#: (BUI-1621): "Assigned grades take into account defects such as chips, tears,
#: water damage" and "Significant defects such as missing staples, detached
#: covers ... will be noted in the listing". Both halves are required, so
#: "has defects such as water damage" still fires. A defect is skipped only
#: when it sits inside the listed part, so one stated before it still counts.
_POLICY_LIST_RES = (
    re.compile(
        r"\binto\s+(?:account|consideration)\s+(?:\w+\s+){0,3}?"
        r"(?:defects|flaws|issues)\s+(?:such\s+as|like|including)\b(?P<list>[^.;!?\n]*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:defects|flaws|issues)\s+(?:such\s+as|like|including)\b(?P<list>[^.;!?\n]*?)"
        r"\bwill\s+(?:always\s+)?be\s+(?:noted|described|disclosed|mentioned|listed)\b",
        re.IGNORECASE,
    ),
)
_THIS_COPY_RE = re.compile(
    r"\b(?:this|the)\s+(?:book|copy|comic|issue|one)\b", re.IGNORECASE)

#: A negated list that runs past a comma: "No restoration, tape or missing
#: pieces". The sentence opens with a negator and lists with "or".
_SENTENCE_RE = re.compile(r"[^.;!?\n]+")
_NEG_LIST_HEAD_RE = re.compile(
    r"^\W*(?:no|not|never|without|free\s+(?:of|from))\b", re.IGNORECASE)
_REVERSAL_RE = re.compile(r"\b(?:but|though|however|yet|except)\b", re.IGNORECASE)

# --- missing piece (BUI-1496) -----------------------------------------------
# A named part has to sit next to the defect word. Bare "missing" never fires
# ("The Missing Link"), and neither does chipping in any form: "minor spine
# chipping" and "chipped edges" are graded by eye (Hsu Ken, 2026-12-10).
_PART = r"""
    (?: pieces? | chunks? | corners?
      | pages? | interior\s+pages? | centerfold | centrefold | center\s+fold
      | coupons? | (?:marvel\s+)?value\s+stamps? | mvs
      | (?:front\s+|back\s+|outer\s+)?covers?
    )
"""
_STAMP = r"(?:coupons? | (?:marvel\s+)?value\s+stamps? | mvs)"
_MISSING_PIECE_RE = re.compile(
    r"""
    \b(?:
        # "missing a small piece", "missing back cover", "missing centerfold"
        missing \s+ (?:(?:a|an|the|its|one|two|three|some|several|small|tiny
                        |large|big|little|\d+)\s+){0,3}
        """ + _PART + r"""
        # "piece missing", "pages are missing", "chunk gone", "coupon removed"
      | """ + _PART + r""" \s+
        (?:(?:is|are|was|were|has\s+been|have\s+been)\s+)?
        (?:missing | gone | absent
          | removed(?!\s+from\s+(?:the\s+|its\s+)?(?:bag|sleeve|mylar|slab|case|board))
          | torn\s+(?:out|off|away) | ripped\s+(?:out|off) | cut\s+out | clipped\s+out)
        # "piece out of back cover", "small piece torn from cover"
      | (?:pieces? | chunks?) \s+
        (?: out\s+of(?!\s+(?:print|stock))
          | (?:torn|ripped|cut|taken|missing)\s+(?:out\s+of|from|off) )
        # "coupon cut" / "value stamp clipped": cut alone only for these,
        # so a miscut "cover cut crooked" stays clean.
      | """ + _STAMP + r""" \s+
        (?:(?:is|are|was|were|has\s+been|have\s+been)\s+)? (?:cut | clipped)
      | (?:cut | clipped) \s+ (?:out\s+)? """ + _STAMP + r"""
      | chunk \s+ (?:out|torn|taken|cut)
      | coverless
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# --- serious spine roll -----------------------------------------------------
# The severity word has to describe the roll itself, so only the words in
# _ROLL_FILL may sit between them: "heavy wear with spine roll" stays clean.
_SEVERE = r"""
    (?: serious | severe | heavy | bad | major | extreme | significant | pronounced
      | substantial | considerable | excessive | massive | huge | big | large | strong
      | terrible | horrible | awful | nasty | ugly | (?:lots?|tons)\s+of )
"""
_SEVERELY = r"(?: seriously | severely | heavily | badly | extremely | significantly | terribly )"
_ROLL_FILL = r"(?:(?:and|to|the|left|right|reverse|visible|noticeable|obvious|overall)[\s-]+){0,2}"
_SPINE_ROLL = r"spin(?:e|al)[\s-]*roll(?:s|ing|ed)?"
_SPINE_ROLL_RE = re.compile(
    r"""
    \b(?:
        # "heavy spine roll", "severe left spine roll"
        """ + _SEVERE + r"[\s-]+" + _ROLL_FILL + _SPINE_ROLL + r"""
        # "a serious roll at the spine side", "heavy roll to spine"
      | """ + _SEVERE + r"[\s-]+" + _ROLL_FILL + r"""roll(?:ing)? \s+
        (?:at|on|along|to|in|of|down|near) \s+ (?:the\s+|its\s+)? spine
        # "spine has a serious roll", "spine is badly rolled"
      | spine \s+ (?:(?:has|have|had|with|shows?|is|was|a|an|some|very|quite|really)\s+){0,3}
        (?: """ + _SEVERE + r"[\s-]+" + _ROLL_FILL + r"roll(?:ing)? | " + _SEVERELY + r"""\s+rolled )
        # "badly rolled spine", "heavily spine rolled"
      | """ + _SEVERELY + r"\s+ (?: rolled\s+spine | " + _SPINE_ROLL + r""" )
        # "spine roll is severe", "spine rolled badly"
      | """ + _SPINE_ROLL + r""" \s+
        (?: """ + _SEVERELY + r" | (?:is|was|looks)\s+ (?:(?:very|quite|really|pretty)\s+)?"
    + _SEVERE + " | " + _SEVERE + r""" (?!\s+\w) )
        # "wrecked by spine roll"
      | (?:wrecked|ruined|spoiled|destroyed|marred) \s+ by \s+ (?:a\s+|the\s+)? """ + _SPINE_ROLL + r"""
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: A negator before one of these is about the grade, not the roll: "would be
#: a VF if not for the heavy spine roll", "not higher due to a bad spine roll".
_ROLL_CAUSE_RE = re.compile(r"\b(?:for|because|due\s+to|given)\b", re.IGNORECASE)


# --- negation --------------------------------------------------------------
_NEGATOR_RE = re.compile(
    r"""
    \b(?:
        no | not | none | never | nothing | without | zero
      | free\s+(?:of|from)
      | devoid\s+of | lack(?:s|ing)?
      | cannot | can't | couldn't
      | isn't | aren't | doesn't | don't | didn't
      | wasn't | weren't | hasn't | haven't
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: A trailing "-free" / " free" negates the token it follows ("rust-free"),
#: and so does a structured "none" ("Tape: none", "missing piece \u2013 none").
_TRAILING_FREE_RE = re.compile(
    r"^(?:[\s-]*free\b|\s*[:\u2013\u2014-]+\s*(?:none|no|n/?a|not\s+(?:seen|visible|observed))\b)",
    re.IGNORECASE,
)

#: Where a negation stops reaching. Punctuation ends it, and so does a
#: polarity-reversing conjunction ("no water damage BUT rust present" is a
#: rust hit). "and"/"or" deliberately do NOT end it, because a negator
#: distributes across them ("free of rust and mildew" negates both) — that
#: asymmetry is the whole reason this is a separate pattern from the clause
#: splitter below.
_NEGATION_BOUNDARY_RE = re.compile(
    r"[,;:.!?()\[\]{}\n\r|/]|\s[-–—]\s|\b(?:but|though|however|yet|except)\b",
    re.IGNORECASE,
)

#: Where a clause ends, for the staple/defect co-occurrence rule. Same as
#: above plus "and"/"or", which keeps "pieces missing back cover, staples
#: intact" and "spine split and staples tight" non-hits while "cover and 1st
#: wrap detached top staple" still fires (the defect term and the staple word
#: share the post-"and" clause).
_CLAUSE_BOUNDARY_RE = re.compile(
    _NEGATION_BOUNDARY_RE.pattern + r"|\band\b|\bor\b",
    re.IGNORECASE,
)

#: How far back a negator may sit and still bind to the defect term.
_NEGATION_LOOKBACK = 36


def _is_negated(text, start, end):
    """True when the match at ``text[start:end]`` is negated by its context.

    Looks back at most ``_NEGATION_LOOKBACK`` characters, cut at the nearest
    clause boundary, so a negator in a *previous* clause ("no tape, rusty
    staples") cannot reach across. Also treats a trailing "-free" as a
    negation ("rust-free", "moisture free").
    """
    window = text[max(0, start - _NEGATION_LOOKBACK):start]
    last_boundary = -1
    for match in _NEGATION_BOUNDARY_RE.finditer(window):
        last_boundary = match.end()
    if last_boundary >= 0:
        window = window[last_boundary:]
    if _NEGATOR_RE.search(window):
        return True
    return bool(_TRAILING_FREE_RE.match(text[end:end + 24]))


def _in_negated_list(text, start):
    """True when ``start`` sits in a sentence like "No restoration, tape or
    missing pieces": opened by a negator, listing with "or", no reversal.

    Store boilerplate in the full description reads this way on every
    listing, so without it one template sentence drops a whole store.
    """
    for m in _SENTENCE_RE.finditer(text):
        if m.start() <= start < m.end():
            sentence = m.group(0)
            return bool(_NEG_LIST_HEAD_RE.match(sentence)
                        and re.search(r"\bor\b", sentence, re.IGNORECASE)
                        and not _REVERSAL_RE.search(sentence))
    return False


def _in_policy_list(text, start):
    """True when ``start`` is inside a grading policy's list of defects."""
    return any(
        m.start("list") <= start < m.end("list")
        and not _THIS_COPY_RE.search(m.group("list"))
        for pattern in _POLICY_LIST_RES
        for m in pattern.finditer(text)
    )


def _new_code_skipped(text, clause, start, end):
    """The extra BUI-1496 precision guards for ``tape`` and ``missing_piece``."""
    sentence = next((m.group(0) for m in _SENTENCE_RE.finditer(text)
                     if m.start() <= start < m.end()), clause)
    return (_is_negated(text, start, end) or _in_policy_list(text, start)
            or _in_negated_list(text, start)
            or bool(_HEDGE_RE.search(sentence)))


def _clause_spans(text):
    """Split ``text`` into ``(start, end)`` spans at clause boundaries."""
    spans = []
    cursor = 0
    for match in _CLAUSE_BOUNDARY_RE.finditer(text):
        if match.start() > cursor:
            spans.append((cursor, match.start()))
        cursor = match.end()
    if cursor < len(text):
        spans.append((cursor, len(text)))
    return spans


#: Longest phrase reported back. A seller note is normally one short clause;
#: a title can be a whole line, and an unbounded phrase would blow out the
#: identify table's Defects column.
_MAX_PHRASE = 90


def _phrase(clause, match_start, match_end):
    """The seller's own words to quote back, taken from the whole clause.

    The clause, not the bare token, is what makes a printed drop reason
    readable: ``rust: "rusty staple"`` instead of ``rust: "rusty"``. A clause
    too long to quote (usually a title) is trimmed to a window around the
    match, marked with ellipses so nobody reads it as the full text.
    """
    clause = clause.rstrip()
    lead = len(clause) - len(clause.lstrip())
    clause = clause[lead:]
    match_start -= lead
    match_end -= lead
    if len(clause) <= _MAX_PHRASE:
        return clause
    slack = (_MAX_PHRASE - (match_end - match_start)) // 2
    start = max(0, match_start - slack)
    end = min(len(clause), start + _MAX_PHRASE)
    snippet = clause[start:end].strip()
    return ("…" if start > 0 else "") + snippet + ("…" if end < len(clause) else "")


def _findings(text):
    """Every (code, phrase) hit in ``text``, in ``DEFECT_CODES`` order.

    Everything is scanned clause by clause. For moisture and rust that only
    shapes the reported phrase; for the staple rule it IS the rule (a defect
    term and a staple word have to share a clause), and it is the precision
    lever there: "GD+ condition, cover detached both staples" is one clause and
    fires, while '2" spine split, pieces missing back cover, staples intact'
    splits into three and no clause holds both a staple word and a live defect
    term. Negation is still judged against the full text, so a trailing
    "-free" is seen even when it lands past a boundary.
    """
    if not text or not isinstance(text, str):
        return []

    hits = {code: [] for code in DEFECT_CODES}

    for span_start, span_end in _clause_spans(text):
        clause = text[span_start:span_end]

        for code, pattern in ((MOISTURE, _MOISTURE_RE), (RUST, _RUST_RE)):
            for match in pattern.finditer(clause):
                start, end = span_start + match.start(), span_start + match.end()
                if _is_negated(text, start, end) or _in_policy_list(text, start):
                    continue
                if code is RUST and _RUST_COLOUR_RE.match(text[end:end + 12]):
                    continue
                hits[code].append(_phrase(clause, match.start(), match.end()))

        if not _TAPE_NOT_BOOK_RE.search(clause) or _BOOK_PART_RE.search(clause):
            for match in _TAPE_RE.finditer(clause):
                if _new_code_skipped(text, clause, span_start + match.start(),
                                     span_start + match.end()):
                    continue
                hits[TAPE].append(_phrase(clause, match.start(), match.end()))
                break

        for match in _MISSING_PIECE_RE.finditer(clause):
            if _new_code_skipped(text, clause, span_start + match.start(),
                                 span_start + match.end()):
                continue
            hits[MISSING_PIECE].append(_phrase(clause, match.start(), match.end()))
            break

        for match in _SPINE_ROLL_RE.finditer(clause):
            start, end = span_start + match.start(), span_start + match.end()
            cut = max((m.end() for m in _ROLL_CAUSE_RE.finditer(text, span_start, start)),
                      default=0)
            if (_is_negated(text[cut:], start - cut, end - cut)
                    or _in_policy_list(text, start) or _in_negated_list(text, start)):
                continue
            hits[SPINE_ROLL].append(_phrase(clause, match.start(), match.end()))
            break

        for match in _COVER_DETACHED_RE.finditer(clause):
            if (_is_negated(text, span_start + match.start(), span_start + match.end())
                    or _in_policy_list(text, span_start + match.start())):
                continue
            hits[LOOSE_STAPLE].append(_phrase(clause, match.start(), match.end()))
            break

        if not _STAPLE_RE.search(clause):
            continue
        for match in _STAPLE_DEFECT_RE.finditer(clause):
            if (_is_negated(text, span_start + match.start(), span_start + match.end())
                    or _in_policy_list(text, span_start + match.start())):
                continue
            hits[LOOSE_STAPLE].append(_phrase(clause, match.start(), match.end()))
            break

    ordered = []
    seen = set()
    for code in DEFECT_CODES:
        for phrase in hits[code]:
            key = (code, phrase.lower())
            if not phrase or key in seen:
                continue
            seen.add(key)
            ordered.append((code, phrase))
    return ordered


def detect_condition_defects(text):
    """Classify one blob of condition text.

    Returns ``(defect_codes, matched_phrases)`` — both tuples, both empty when
    the text is clean. ``defect_codes`` is ordered by :data:`DEFECT_CODES`;
    ``matched_phrases`` holds the literal text that fired, deduplicated, in
    the same order, so a printed drop reason can quote the seller back to the
    user instead of asserting a verdict.
    """
    ordered = _findings(text)
    codes = []
    phrases = []
    for code, phrase in ordered:
        if code not in codes:
            codes.append(code)
        if phrase not in phrases:
            phrases.append(phrase)
    return tuple(codes), tuple(phrases)


def html_to_text(raw):
    """Plain text of an HTML listing description: scripts/styles and tags
    dropped, entities unescaped, whitespace collapsed. None for empty input.

    The one HTML stripper shared by the defect gate and the grader's
    description excerpt (grade_seats), so both read the same words.
    """
    if not raw or not isinstance(raw, str):
        return None
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]*>", " ", text)
    text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    return text or None


def listing_defect_findings(condition_description=None, title=None, description=None):
    """Per-listing findings, as a JSON-ready list of dicts.

    Scans the seller's free-text condition note first, then the title, then
    the full item description (BUI-1471, HTML stripped) — a
    seller who hides the grade behind "see condition description" still
    sometimes names the defect in the title, and vice versa. Each entry is
    ``{"code", "phrase", "source"}``; ``source`` is ``"condition_description"``,
    ``"title"`` or ``"description"``, so a drop can say where the evidence came from and the
    user can judge an override on sight (a title hit on "Rusty" the New
    Mutants character reads very differently from a condition note reading
    "rusty staple").

    The ``description`` is the full listing body, not ``shortDescription``.
    ``shortDescription`` is deliberately NOT scanned: on the listings that
    motivated this rule it returns the store's return-policy boilerplate,
    identical across every listing, so one template sentence mentioning water
    damage would drop that seller's whole inventory at once.
    """
    findings = []
    seen = set()
    for source, text in (
        ("condition_description", condition_description),
        ("title", title),
        ("description", html_to_text(description)),
    ):
        for code, phrase in _findings(text):
            key = (code, phrase.lower())
            if key in seen:
                continue
            seen.add(key)
            findings.append({"code": code, "phrase": phrase, "source": source})
    return findings


def format_defect_cell(findings):
    """One compact cell/line for a table: ``rust: "rusty staple"``.

    Returns None when there is nothing to show, so a caller renders its own
    blank marker.
    """
    if not findings:
        return None
    parts = []
    for finding in findings:
        label = DEFECT_LABELS.get(finding["code"], finding["code"])
        phrase = (finding.get("phrase") or "").strip()
        part = f'{label}: "{phrase}"' if phrase else label
        if part not in parts:
            parts.append(part)
    return "; ".join(parts)


def grade_value(grade):
    """A CGC-scale number for a stated grade, or None when there is none.

    Takes a number (a photo or slab grade) or a seller's grade text ("VG-",
    "GD/VG", "Very Good 4.0", "3.5"). Unparseable text is None, never a
    guess, so a listing whose grade cannot be read goes to the grader rather
    than being cut by the floor.
    """
    if grade is None or isinstance(grade, bool):
        return None
    if isinstance(grade, (int, float)):
        value = float(grade)
        return value if 0.5 <= value <= 10.0 else None
    if not isinstance(grade, str) or not grade.strip():
        return None
    try:
        value = float(grade.strip())
    except ValueError:
        value = None
    if value is not None:
        return value if value in _CGC_SCALE else None
    m = _NUMERIC_GRADE_RE.search(grade)
    if m:
        value = float(m.group(1))
        # Off-scale numbers ("1.1", a point-one issue) are not grades.
        return value if value in _CGC_SCALE else None
    for pattern, value in _LETTER_PATTERNS:
        if pattern.search(grade):
            return value
    return None


def below_grade_floor(grade):
    """True when ``grade`` is at or below :data:`GRADE_FLOOR` (BUI-1496).

    None or unparseable is False: a listing with no grade is not cut here.
    """
    value = grade_value(grade)
    return value is not None and value <= GRADE_FLOOR


def grade_floor_finding(grade, source="grade"):
    """A ``{"code", "phrase", "source"}`` finding for a grade at or below the
    floor, shaped like :func:`listing_defect_findings` entries so every
    caller prints and drops it the same way. None when the grade passes.
    """
    if not below_grade_floor(grade):
        return None
    return {"code": GRADE_FLOOR_CODE, "phrase": str(grade).strip(), "source": source}
