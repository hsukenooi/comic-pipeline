"""BUI-1436: comic_identity.slab_edition_reason parity, rate, and rule 8 tests.

The fixture (fixtures/slab_edition_rows.json) is a trimmed copy of the
2026-11-20 edition-rules tune and test sets. `expected` is the output of the
frozen reference classifier (rules_final.classify); absent keys mean None.
"""

import json
from pathlib import Path

import pytest

import comic_identity as ci

_FIXTURE = Path(__file__).parent / "fixtures" / "slab_edition_rows.json"
ROWS = json.loads(_FIXTURE.read_text())


def _specifics(row):
    py = row.get("publication_year")
    return {"Publication Year": py} if py else None


def _reason(row, **kw):
    return ci.slab_edition_reason(row["title"], row["target"], _specifics(row), **kw)


def _custom_label(reason):
    """BUI-1564 policy drop: the labellers counted custom-label slabs as the
    right book, so the frozen reference rules keep them."""
    return bool(reason) and reason.startswith("marker:") and "custom" in reason.lower()


def _score(rows):
    """Scored like the reference score.py: skip unsure/missing labels and
    signature reasons (correct by the labelling rule) in both counts. A
    custom-label drop on a "book" row is skipped too (BUI-1564)."""
    caught = missed = false_drop = book = 0
    for r in rows:
        lab = r.get("label")
        if lab not in ("book", "not"):
            continue
        v = _reason(r)
        if v and (v.startswith("signature:") or (lab == "book" and _custom_label(v))):
            continue
        if lab == "book":
            book += 1
            false_drop += bool(v)
        else:
            caught += bool(v)
            missed += not v
    return caught, caught + missed, false_drop, book


def test_fixture_size():
    assert len(ROWS) == 2291


def test_parity_with_reference_rules():
    changed = [(r["item_id"], r.get("expected"), _reason(r)) for r in ROWS if _reason(r) != r.get("expected")]
    assert [c for c in changed if not _custom_label(c[2])] == []
    # BUI-1564: 46 newly dropped copies, plus 2 that pubyear already dropped.
    assert len(changed) == 48


def test_tune_rates():
    caught, nots, false_drop, books = _score([r for r in ROWS if r["set"] == "tune"])
    assert (caught, nots) == (45, 47)
    # 1006 labelled books in the set; 3 signature and 20 custom-label drops are
    # excluded from both counts.
    assert (false_drop, books) == (4, 983)
    assert caught / nots >= 0.955
    assert false_drop / books <= 0.005


def test_test_set_scores_are_stable():
    caught, nots, false_drop, books = _score([r for r in ROWS if r["set"] == "test"])
    assert nots > 0 and books > 0
    assert caught <= nots and false_drop <= books


# ─── Rule order and reason strings ─────────────────────────────────────────

T = {"title": "Amazing Spider-Man", "issue": "300", "year": 1988}


def test_clean_listing_passes():
    assert ci.slab_edition_reason("Amazing Spider-Man #300 CGC 9.8", T) is None


def test_adjacency_first():
    assert ci.slab_edition_reason("Hulk #300 CGC 9.8 variant", T) == "series absent"


def test_signature_reason_prefix():
    r = ci.slab_edition_reason("Amazing Spider-Man #300 CGC 9.8 signed", T)
    assert r.startswith("signature:")


def test_marker_reason_prefix():
    r = ci.slab_edition_reason("Amazing Spider-Man #300 CGC 9.8 reprint", T)
    assert r == "marker:reprint"


def test_mmyy_and_pubyear():
    assert ci.slab_edition_reason("Amazing Spider-Man #300 CGC 9.8 05/95", T) == "mmyy 05/95"
    assert (
        ci.slab_edition_reason("Amazing Spider-Man #300 CGC 9.8", T, {"Publication Year": "2019"})
        == "pubyear 2019"
    )


# ─── Rule 8: vintage price floor ───────────────────────────────────────────

V = {"title": "Amazing Spider-Man", "issue": "129", "year": 1974}
VT = "Amazing Spider-Man #129 CGC 9.8"


def _v(**kw):
    base = {"grade": 9.8, "price": 120, "price_floor": 900}
    base.update(kw)
    return ci.slab_edition_reason(VT, V, **base)


def test_rule8_fires_with_reason():
    assert _v() == "vintage_price: 9.8 at $120 under $900 floor"


def test_rule8_off_without_floor():
    assert _v(price_floor=None) is None


@pytest.mark.parametrize("missing", ["grade", "price"])
def test_rule8_off_when_grade_or_price_missing(missing):
    assert _v(**{missing: None}) is None


def test_rule8_off_when_year_missing():
    assert ci.slab_edition_reason(VT, {**V, "year": None}, grade=9.8, price=120, price_floor=900) is None


def test_rule8_price_boundary():
    assert _v(price=900) is None
    assert _v(price=899.99) is not None


def test_rule8_grade_boundary():
    assert _v(grade=9.6) == "vintage_price: 9.6 at $120 under $900 floor"
    assert _v(grade=9.4) is None


def test_rule8_year_boundary():
    assert ci.slab_edition_reason(VT, {**V, "year": 1974}, grade=9.8, price=120, price_floor=900) is not None
    assert ci.slab_edition_reason(VT, {**V, "year": 1975}, grade=9.8, price=120, price_floor=900) is None


def test_rule8_runs_last():
    r = ci.slab_edition_reason("Amazing Spider-Man #129 CGC 9.8 reprint", V, grade=9.8, price=120, price_floor=900)
    assert r == "marker:reprint"


# ─── BUI-1564: later printings and custom labels ───────────────────────────

U = {"title": "Ultimate Fallout", "issue": "4", "year": 2011}
UT = "Ultimate Fallout #4 CGC 9.6"


@pytest.mark.parametrize("title", [
    "ULTIMATE FALLOUT #4 SECOND (2ND) PRINT CGC 9.6",
    "Ultimate Fallout #4 CGC 9.6 1st App of Miles Morales Custom",
    f"{UT} Custom!!",
    f"{UT} Custom 🔥",
    f"{UT} Custom Label Miles Morales",
    f"{UT} Custom CGC Label Miles Morales",
    f"{UT} Label: Custom Miles Morales",
    f"{UT} 2nd Ptg",
    f"{UT} (2nd) Printing",
    f"{UT} 2nd-print",
    f"{UT} Second Printing",
    f"{UT} 3rd Print",
    f"{UT} 4th printing",
    f"{UT} later printing",
])
def test_later_printing_and_custom_label_drop(title):
    assert ci.slab_edition_reason(title, U).startswith("marker:")


@pytest.mark.parametrize("title", [
    UT,
    f"{UT} 1st Print",
    f"{UT} First Printing",
    f"{UT} 2nd App Miles Morales",
    f"{UT} 2nd Appearance",
    f"{UT} second appearance of Miles Morales",
    f"{UT} 2nd Venom",
    f"{UT} 3rd app",
    f"{UT} 2nd highest graded",
    f"{UT} ships 2nd day",
    f"{UT} 2nd app 1st print",
    f"{UT} Custom Comic Shop copy",
])
def test_first_print_and_ordinal_traps_pass(title):
    assert ci.slab_edition_reason(title, U) is None
