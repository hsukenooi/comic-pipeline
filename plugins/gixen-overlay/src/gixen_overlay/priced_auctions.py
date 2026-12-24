"""BUI-1638: every auction `comic-fmv` priced, bid on or not, and what it sold for.

`/api/comics/accuracy` scored only auctions with a bid. Two additive tables
cover the rest:

* `priced_auctions`: one row per range `comic-fmv` showed for one listing.
  Append-only, except that a row equal to the item's latest is not repeated.
* `priced_auction_items`: one row per listing, with its seller, end time, and
  final price. The `ebay-slab-alerts` scan fills it from free eBay lookups
  (apps/ebay `priced_finals`).

DIAGNOSTIC ONLY. Nothing here prices a book or feeds a bid.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

TARGET = {"in_band_pct": 50.0, "in_band_pct_min": 45.0, "in_band_pct_max": 55.0,
          "max_median_band_width_pct": 30.0}
# sold: `final_price` is set. The others are settled without a price.
FINAL_STATUSES = ("sold", "unsold", "not_auction", "unknown")
# An auction runs at most 10 days, so by then one with no known end is over.
LONGEST_AUCTION = timedelta(days=11)
# eBay's end time is settled, and the free lookup reads the final bid, by then.
SETTLE = timedelta(hours=1)
OVERDUE = timedelta(days=3)

_PRICE_FIELDS = ("item_id", "run_id", "comic_id", "fmv_id", "grade", "certifier", "label",
                 "low", "high", "median", "comps", "confidence", "flag_reason", "source")
_SAME_FIELDS = tuple(f for f in _PRICE_FIELDS if f != "run_id")
_ITEM_FIELDS = ("seller", "listing_type", "end_date", "final_price", "final_status",
                "final_checked_at")


def create_priced_auction_tables(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS priced_auctions (
            id          INTEGER PRIMARY KEY,
            item_id     TEXT NOT NULL,
            -- one comic-fmv run; two rows of one run for an item mean a lot
            run_id      TEXT NOT NULL,
            comic_id    INTEGER,
            fmv_id      INTEGER,
            grade       REAL,
            certifier   TEXT NOT NULL,
            label       TEXT NOT NULL,
            low         REAL,
            high        REAL,
            median      REAL,
            comps       INTEGER,
            confidence  TEXT,
            flag_reason TEXT,
            source      TEXT,
            priced_at   TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_priced_auctions_item "
                 "ON priced_auctions(item_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS priced_auction_items (
            item_id          TEXT PRIMARY KEY,
            seller           TEXT,
            listing_type     TEXT,
            end_date         TEXT,
            final_price      REAL,
            final_status     TEXT,
            final_checked_at TEXT,
            first_priced_at  TEXT NOT NULL
        )
    """)


def _when(raw: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def record_priced_auctions(conn: sqlite3.Connection, rows: list[dict],
                           now: datetime | None = None) -> dict[str, int]:
    """Append ranges and create their listings. Safe to repeat."""
    at = (now or datetime.now(timezone.utc)).isoformat()
    logged = duplicates = 0
    for r in rows:
        conn.execute(
            "INSERT INTO priced_auction_items (item_id, seller, listing_type, end_date, "
            "first_priced_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(item_id) DO UPDATE SET "
            "seller=COALESCE(excluded.seller, seller), "
            "listing_type=COALESCE(excluded.listing_type, listing_type), "
            "end_date=COALESCE(excluded.end_date, end_date)",
            (r["item_id"], r.get("seller"), r.get("listing_type"), r.get("end_date"), at))
        latest = conn.execute(
            f"SELECT {', '.join(_SAME_FIELDS)} FROM priced_auctions "
            "WHERE item_id=? AND comic_id IS ? ORDER BY id DESC LIMIT 1",
            (r["item_id"], r.get("comic_id"))).fetchone()
        if latest is not None and tuple(latest) == tuple(r.get(f) for f in _SAME_FIELDS):
            duplicates += 1
            continue
        conn.execute(
            f"INSERT INTO priced_auctions ({', '.join(_PRICE_FIELDS)}, priced_at) "
            f"VALUES ({', '.join('?' * len(_PRICE_FIELDS))}, ?)",
            (*(r.get(f) for f in _PRICE_FIELDS), at))
        logged += 1
    return {"logged": logged, "duplicates": duplicates}


def update_priced_items(conn: sqlite3.Connection, rows: list[dict]) -> dict[str, int]:
    """Set only the fields sent. An unknown item, or one already settled, is
    left alone: a final price never changes once stored."""
    updated = 0
    for r in rows:
        fields = [f for f in _ITEM_FIELDS if f in r]
        if fields:
            updated += conn.execute(
                f"UPDATE priced_auction_items SET {', '.join(f + '=?' for f in fields)} "
                "WHERE item_id=? AND final_status IS NULL",
                (*(r[f] for f in fields), r["item_id"])).rowcount
    return {"updated": updated, "ignored": len(rows) - updated}


def _over(item: dict, now: datetime) -> bool:
    end = _when(item["end_date"])
    if end is not None:
        return end + SETTLE <= now
    first = _when(item["first_priced_at"])
    return first is not None and first + LONGEST_AUCTION <= now


def pending_priced_items(conn: sqlite3.Connection, now: datetime | None = None,
                         running: bool = False) -> list[dict]:
    """Unsettled listings the collector can act on, oldest first: those whose
    auction is over (`over`), and those whose end time is unknown. `running`
    adds auctions still open, whose current bid is worth saving (BUI-1646)."""
    now = now or datetime.now(timezone.utc)
    out = []
    for row in conn.execute("SELECT * FROM priced_auction_items WHERE final_status IS NULL "
                            "ORDER BY COALESCE(end_date, first_priced_at)"):
        item = {**dict(row), "over": _over(dict(row), now)}
        if running or item["over"] or item["end_date"] is None:
            out.append(item)
    return out


def scored_rows(conn: sqlite3.Connection) -> tuple[list[dict], int]:
    """(one row per listing, lots left out). A listing's range is the last one
    shown before its auction ended. Two books priced on one listing in one run
    is a lot, whose price belongs to no single book."""
    items = {r["item_id"]: dict(r) for r in conn.execute("SELECT * FROM priced_auction_items")}
    shown: dict[str, list[dict]] = {}
    for r in conn.execute(
            "SELECT p.*, c.title, c.issue FROM priced_auctions p "
            "LEFT JOIN comics c ON c.id = p.comic_id ORDER BY p.id"):
        end = _when(items[r["item_id"]]["end_date"])
        at = _when(r["priced_at"])
        if end is None or at is None or at < end:
            shown.setdefault(r["item_id"], []).append(dict(r))
    out, lots = [], 0
    for item_id, rows in shown.items():
        last = rows[-1]
        if len({(r["comic_id"], r["grade"]) for r in rows if r["run_id"] == last["run_id"]}) > 1:
            lots += 1
            continue
        item = items[item_id]
        out.append({**last, "seller": item["seller"], "listing_type": item["listing_type"],
                    "end_date": item["end_date"], "price": item["final_price"],
                    "final_status": item["final_status"],
                    "first_priced_at": item["first_priced_at"]})
    return out, lots


def _has_range(r: dict) -> bool:
    # A cheap book's range can start at $0, so only `high` must be positive.
    return bool(not r["flag_reason"] and r["low"] is not None and r["high"]
                and r["source"] != "ledger-advisory")


def _meets_target(m: dict) -> bool | None:
    if not m["n"]:
        return None
    return (TARGET["in_band_pct_min"] <= m["in_band_pct"] <= TARGET["in_band_pct_max"]
            and m["median_band_width_pct"] <= TARGET["max_median_band_width_pct"])


def priced_auction_report(conn: sqlite3.Connection, metrics, *, days: float | None = None,
                          include_rows: bool = False, now: datetime | None = None) -> dict:
    """The live test: raw auctions only, scored with the accuracy report's own
    `metrics`. `refused_pct` is the share of priced auctions given no range, so
    a better score cannot hide more refusals."""
    now = now or datetime.now(timezone.utc)
    rows, lots = scored_rows(conn)
    if days is not None:
        since = now - timedelta(days=days)
        rows = [r for r in rows if (_when(r["priced_at"]) or now) >= since]
    rows = [r for r in rows if r["certifier"] == "none" and r["listing_type"] != "BIN"
            and r["final_status"] != "not_auction" and r["source"] != "skipped_hand_priced"]
    scored = [r for r in rows if r["final_status"] == "sold" and _has_range(r)]
    overall = metrics(scored)
    waiting = [r for r in rows if r["final_status"] is None]
    report: dict[str, Any] = {
        "tracked": len(rows),
        "waiting": len(waiting),
        # Not zero for long means the collector is not running.
        "overdue": sum(_over({**r}, now - OVERDUE) for r in waiting),
        "lots_left_out": lots,
        "refused_pct": (100 * sum(not _has_range(r) for r in rows) / len(rows)
                        if rows else None),
        "scored": {**overall, "meets_target": _meets_target(overall)},
    }
    if include_rows:
        report["rows"] = rows
    return report
