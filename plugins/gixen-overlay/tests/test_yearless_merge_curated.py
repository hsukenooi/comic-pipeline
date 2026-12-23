"""BUI-1572: merging a yearless comics row never changes or loses a curated number."""

import logging
import sqlite3

import pytest

from gixen_overlay import db as overlay_db
from gixen_overlay.db import (
    create_tables,
    record_fmv_decisions,
    sweep_orphan_yearless_comics,
    upsert_comic,
    upsert_fmv,
)

def _fresh_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "CREATE TABLE bids ("
        "id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, max_bid REAL NOT NULL, "
        "fmv_id INTEGER REFERENCES fmv(id) ON DELETE SET NULL)"
    )
    create_tables(conn)
    return conn


def _pair(conn):
    """A yeared row and its legacy yearless twin: (yeared_id, yearless_id)."""
    ids = [conn.execute(
        "INSERT INTO comics (title, issue, year) VALUES ('X', '1', ?)", (year,)
    ).lastrowid for year in (1963, None)]
    return ids[0], ids[1]


def _cap(conn, comic_id, cap, **kw):
    return upsert_fmv(conn, comic_id, 9.2, flag_reason="too_wide",
                      pricing_basis="ceiling", ceiling_cap=cap, **kw)


def _price(conn, comic_id, low, high, **kw):
    return upsert_fmv(conn, comic_id, 9.2, low=low, high=high, **kw)


def _state(conn, fmv_id):
    row = dict(conn.execute("SELECT * FROM fmv WHERE id=?", (fmv_id,)).fetchone())
    for key in ("id", "comic_id"):
        del row[key]
    return row


def _merge(conn, path):
    if path == "sweep":
        sweep_orphan_yearless_comics(conn)
    else:
        upsert_comic(conn, title="X", issue="1",
                     year=1963 if path == "yeared_upsert" else None)


PATHS = ("sweep", "yeared_upsert", "yearless_upsert")


def _yearless_count(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM comics WHERE year IS NULL").fetchone()[0]


@pytest.mark.parametrize("path", PATHS)
def test_lost_cap_survives_a_machine_row(path):
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    kept = _price(conn, yeared, 90, 110, comps=4, provenance="machine")
    gone = _cap(conn, yearless, 400, provenance="hand", notes="hand: mine")
    before = _state(conn, gone)

    _merge(conn, path)

    assert _state(conn, kept) == before
    assert _yearless_count(conn) == 0


@pytest.mark.parametrize("path", PATHS)
def test_curated_refusal_takes_no_machine_number(path):
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    kept = _cap(conn, yeared, 400, provenance="hand")
    _price(conn, yearless, 90, 110, comps=4, confidence="low", notes="pool")
    before = _state(conn, kept)

    _merge(conn, path)

    assert _state(conn, kept) == before
    assert _yearless_count(conn) == 0


@pytest.mark.parametrize("path", PATHS)
def test_two_different_curated_numbers_refuse_the_whole_book(path, caplog):
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    a = _cap(conn, yeared, 400, provenance="hand")
    b = _cap(conn, yearless, 250, provenance="hand")
    # A second grade with no twin must not move either: no half-merge.
    other = upsert_fmv(conn, yearless, 7.0, low=10, high=20)
    before = [tuple(r) for r in conn.execute("SELECT * FROM fmv ORDER BY id")]

    with caplog.at_level(logging.WARNING):
        _merge(conn, path)

    assert [tuple(r) for r in conn.execute("SELECT * FROM fmv ORDER BY id")] == before
    assert _yearless_count(conn) == 1
    assert {a, b, other} == {r[0] for r in conn.execute("SELECT id FROM fmv")}
    assert "X #1" in caplog.text and "400" in caplog.text and "250" in caplog.text


def test_upsert_still_returns_the_yeared_id_on_a_conflict():
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    _cap(conn, yeared, 400, provenance="hand")
    _cap(conn, yearless, 250, provenance="hand")

    assert upsert_comic(conn, title="X", issue="1", year=1963) == yeared
    assert upsert_comic(conn, title="X", issue="1") == yeared
    assert _yearless_count(conn) == 1


@pytest.mark.parametrize("dry_run", [True, False])
def test_sweep_reports_a_conflict_and_does_not_count_it(dry_run):
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    _price(conn, yeared, 100, 200, provenance="hand")
    _price(conn, yearless, 100, 250, provenance="hand")

    result = sweep_orphan_yearless_comics(conn, dry_run=dry_run)

    assert result["would_merge" if dry_run else "merged"] == 0
    assert result["details"] == []
    assert result["conflict_count"] == 1
    (conflict,) = result["conflicts"]
    assert conflict["yearless_id"] == yearless
    assert conflict["rows"][0]["yeared"]["high"] == 200
    assert conflict["rows"][0]["yearless"]["high"] == 250
    assert _yearless_count(conn) == 1


def test_one_time_migration_leaves_a_conflict_in_place():
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    _cap(conn, yeared, 400, provenance="hand")
    _cap(conn, yearless, 250, provenance="hand")
    conn.execute("DELETE FROM migration_state WHERE migration='sweep_allcaps_orphans'")

    overlay_db._migrate_sweep_allcaps_orphans(conn)

    assert _yearless_count(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM fmv").fetchone()[0] == 2


def test_equal_curated_numbers_keep_the_yeared_row():
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    kept = _cap(conn, yeared, 400, provenance="hand", notes="hand: yeared")
    _cap(conn, yearless, 400, provenance="hand", notes="hand: yearless")
    before = _state(conn, kept)

    _merge(conn, "sweep")

    assert _state(conn, kept) == before
    assert _yearless_count(conn) == 0


def test_saved_curation_follows_the_cap_so_its_year_and_undo_resolve():
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    kept = _price(conn, yeared, 90, 110)
    gone = upsert_fmv(conn, yearless, 9.2, flag_reason="too_wide")
    seen = dict(conn.execute("SELECT * FROM fmv WHERE id=?", (gone,)).fetchone())
    save = {"fmv_id": gone, "cap": 400, "year": 1963, "note": "hand: mine",
            "seen": seen}
    record_fmv_decisions(conn, proposals=[], run_id="r1", saves=[save])

    _merge(conn, "sweep")

    year = conn.execute(
        f"SELECT {overlay_db._CURATED_YEAR_SQL} FROM fmv f WHERE f.id=?",
        (kept,)).fetchone()[0]
    assert year == 1963
    undo = record_fmv_decisions(
        conn, proposals=[], run_id="r1",
        saves=[{**save, "fmv_id": kept, "cap": None}])
    assert undo["restored"] == [kept]
    assert _state(conn, kept)["flag_reason"] == "too_wide"
    assert _state(conn, kept)["ceiling_cap"] is None


@pytest.mark.parametrize("yeared_refused", [True, False])
def test_machine_rows_never_mix_a_price_with_a_refusal(yeared_refused):
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    if yeared_refused:
        kept = _cap(conn, yeared, 400)
        _price(conn, yearless, 90, 110, median=100, bid_tier=overlay_db.FMV_BID_TIERS[0])
    else:
        kept = _price(conn, yeared, 90, 110)
        # A row written before the column: nothing may fill it with 'ceiling'.
        conn.execute("UPDATE fmv SET pricing_basis=NULL WHERE id=?", (kept,))
        _cap(conn, yearless, 400)
    before = _state(conn, kept)

    _merge(conn, "sweep")

    assert _state(conn, kept) == before


def test_a_stub_takes_every_price_column_of_the_other_row():
    """Read from the table, so a column added later is covered or fails here."""
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    kept = upsert_fmv(conn, yeared, 9.2, comps=0, confidence="low")
    gone = _price(conn, yearless, 90, 110, comps=4, provenance="machine",
                  median=100, bid_tier=overlay_db.FMV_BID_TIERS[0],
                  ungraded_anchor=50, ungraded_anchor_n=3)
    before = _state(conn, gone)

    _merge(conn, "sweep")

    assert _state(conn, kept) == before


def test_undo_of_a_moved_cap_is_refused_not_silently_dropped():
    conn = _fresh_db()
    yeared, yearless = _pair(conn)
    kept = _price(conn, yeared, 90, 110)
    gone = upsert_fmv(conn, yearless, 9.2, flag_reason="too_wide")
    seen = dict(conn.execute("SELECT * FROM fmv WHERE id=?", (gone,)).fetchone())
    save = {"fmv_id": gone, "cap": 400, "year": 1963, "note": "hand: mine",
            "seen": seen}
    record_fmv_decisions(conn, proposals=[], run_id="r1", saves=[save])
    _merge(conn, "sweep")

    with pytest.raises(overlay_db.FmvCurationConflict, match="re-run comic-fmv"):
        record_fmv_decisions(conn, proposals=[], run_id="r1",
                             saves=[{**save, "cap": None}])
    assert _state(conn, kept)["ceiling_cap"] == 400


def test_skip_of_a_gone_row_stays_quiet_when_the_run_saved_no_cap():
    conn = _fresh_db()
    save = {"fmv_id": 999, "cap": None, "year": None, "note": "", "seen": {}}

    answer = record_fmv_decisions(conn, proposals=[], run_id="r1", saves=[save])

    assert answer["saved"] == answer["restored"] == []
