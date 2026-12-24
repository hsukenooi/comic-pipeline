"""BUI-1607: the orphan sweep never merges a comic into a different variant."""

import sqlite3

import pytest

from gixen_overlay import db as overlay_db
from gixen_overlay.db import create_tables, sweep_orphan_yearless_comics, upsert_fmv


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "CREATE TABLE bids ("
        "id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, max_bid REAL NOT NULL, "
        "fmv_id INTEGER REFERENCES fmv(id) ON DELETE SET NULL)"
    )
    return conn


def _fresh_db() -> sqlite3.Connection:
    conn = _connect()
    create_tables(conn)
    return conn


def _comic(conn, year, variant=None, title="Iron Man"):
    return conn.execute(
        "INSERT INTO comics (title, issue, year, variant) VALUES (?, '150', ?, ?)",
        (title, year, variant),
    ).lastrowid


def _ids(conn):
    return {r["id"] for r in conn.execute("SELECT id FROM comics")}


def _run_migration(conn):
    conn.execute("DELETE FROM migration_state WHERE migration='sweep_allcaps_orphans'")
    overlay_db._migrate_sweep_allcaps_orphans(conn)


@pytest.mark.parametrize("sweep", [sweep_orphan_yearless_comics, _run_migration])
@pytest.mark.parametrize("yeared_variant, yearless_variant", [
    (None, "Newsstand"),
    ("Newsstand", None),
    ("Direct", "Newsstand"),
])
def test_yearless_row_is_not_merged_into_another_variant(
    sweep, yeared_variant, yearless_variant
):
    conn = _fresh_db()
    yeared = _comic(conn, 1981, yeared_variant)
    yearless = _comic(conn, None, yearless_variant)
    prices = {
        yeared: upsert_fmv(conn, yeared, 9.2, low=20, high=30),
        yearless: upsert_fmv(conn, yearless, 9.2, low=50, high=70),
    }

    assert sweep_orphan_yearless_comics(conn, dry_run=True)["details"] == []
    sweep(conn)

    assert _ids(conn) == {yeared, yearless}
    assert {r["comic_id"]: r["id"] for r in conn.execute("SELECT * FROM fmv")} == prices


def test_yearless_variant_merges_into_its_own_variant_not_the_base():
    conn = _fresh_db()
    base = _comic(conn, 1981)
    newsstand = _comic(conn, 1981, "Newsstand")
    yearless = _comic(conn, None, "Newsstand")
    fmv_id = upsert_fmv(conn, yearless, 9.2, low=50, high=70)

    assert sweep_orphan_yearless_comics(conn, dry_run=False)["merged"] == 1

    assert _ids(conn) == {base, newsstand}
    row = conn.execute("SELECT comic_id FROM fmv WHERE id=?", (fmv_id,)).fetchone()
    assert row["comic_id"] == newsstand


def test_blank_variant_counts_as_the_base_edition():
    conn = _fresh_db()
    yeared = _comic(conn, 1981)
    _comic(conn, None, "")

    assert sweep_orphan_yearless_comics(conn, dry_run=False)["merged"] == 1
    assert _ids(conn) == {yeared}


def test_startup_sweep_runs_on_a_db_without_the_variant_column():
    conn = _connect()
    conn.execute("""
        CREATE TABLE comics (
            id INTEGER PRIMARY KEY, title TEXT NOT NULL, issue TEXT NOT NULL,
            year INTEGER, locg_id INTEGER, locg_variant_id INTEGER, created_at TEXT
        )
    """)
    conn.execute(
        "INSERT INTO comics (id, title, issue, year) VALUES "
        "(1, 'Iron Man', '150', 1981), (2, 'IRON MAN', '150', NULL)"
    )

    create_tables(conn)

    assert _ids(conn) == {1}
    assert conn.execute("SELECT variant FROM comics").fetchone()["variant"] is None
