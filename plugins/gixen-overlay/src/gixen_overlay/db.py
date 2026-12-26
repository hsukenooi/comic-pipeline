"""Comic-specific database functions for the gixen-overlay plugin."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

logger = logging.getLogger(__name__)

# BUI-656: the comps ledger's closed vocabularies (KTD3). Single-sourced here
# — `models.CompItem` imports both so its pydantic validation and this
# module's CHECK constraints can never drift apart (the cross-layer drift
# BUI-588 warns about for FMV_FLAG_REASONS, avoided here because db.py and
# models.py share one package and an import edge is available).
COMPS_POOLS = ("raw", "slab")
COMPS_PROVENANCES = ("live", "backfill-cache", "backfill-capture")
_comps_pools_sql = ", ".join(f"'{p}'" for p in COMPS_POOLS)
_comps_provenances_sql = ", ".join(f"'{p}'" for p in COMPS_PROVENANCES)

# BUI-947/962: why a stored comp is barred from re-entering a slab pool. The
# first five are `ebay-sold-comps`' own graded-guard codes, spelled exactly as
# `fetch_book_comps` emits them in `graded_identity_dropped_ids` (BUI-946) —
# `multibook_lot` (BUI-922's ampersand lot), `cross_title` / `store_variant`
# (`graded_identity_exclude`, BUI-922/938), `hard_exclude` (BUI-962: the
# rest of `hard_exclude`'s own bare-bool verdict — previously an un-coded,
# un-stampable drop the BUI-947 sweep could only report as
# `uncoded_hard_exclude`), `printing` (BUI-929) and `title_year` (BUI-1240:
# a vintage target's comp whose title names only years more than one away
# from the target's). `manual` is the operator's own stamp, for a row no
# automated guard names. Adding a code here needs no migration (no CHECK, see
# below), but the server must deploy before a client that emits it, or the
# client's stamp 422s (fail-soft: the in-memory merge filter still applies).
#
# Deliberately NOT a DDL CHECK, unlike `pool`/`provenance` above and exactly
# like `fmv.flag_reason`: BUI-947's premise is that EVERY future guard grows
# this list (BUI-941's autograph guard is the next one), and a CHECK on the
# column would make each of those a table REBUILD of the largest table in the
# schema. The enforcement point is `models.CompsExcludeRequest`, which imports
# this tuple, plus `stamp_comps_excluded` below, which re-checks it so a
# direct-Python caller cannot write a code the API would refuse.
# Pools `stamp_comps_excluded` may stamp (BUI-1018). 'slab' first = the default.
COMPS_EXCLUSION_POOLS = ("slab", "raw")

COMPS_EXCLUSION_CODES = (
    "multibook_lot", "cross_title", "store_variant", "hard_exclude",
    "printing", "title_year", "manual",
)
COMPS_EXCLUSION_CODE_MANUAL = "manual"

# BUI-998/BUI-1008: the columns a compare-and-set restamp
# (`POST /api/comics/comps/restamp`) may touch. Deliberately NOT `certifier`
# — BUI-997 already restamped every `certifier='none'` slab row via its own
# one-line-regex migration, so there is nothing left in that column for this
# generic endpoint to fix. `grade` carries no CHECK (any REAL is legal), so
# it is validated only for type, not vocabulary; `label`/`page_quality` are
# additionally checked against `FMV_LABELS`/`COMP_PAGE_QUALITIES` — the same
# tuples the table's own CHECK constraints enforce — both here (defense in
# depth behind `models.CompsRestampItem`, the same belt-and-suspenders
# posture `stamp_comps_excluded` takes on `COMPS_EXCLUSION_CODES`) and there.
COMPS_RESTAMP_FIELDS = ("grade", "label", "page_quality", "best_offer")

# BUI-659: the fmv_history closed vocabulary. 'upsert' marks a row appended
# by the live POST /api/comics path (api_upsert_comic); 'backfill' marks a
# row seeded once by the one-time migration from pre-existing `fmv` rows.
# Single-sourced here for the same cross-layer-drift reason as COMPS_POOLS.
FMV_HISTORY_SOURCES = ("upsert", "backfill")
_fmv_history_sources_sql = ", ".join(f"'{s}'" for s in FMV_HISTORY_SOURCES)

# BUI-769: how the number on an `fmv` row was arrived at. 'hand' is an
# operator's own priced band (a judgment the pipeline cannot recompute);
# 'machine' is `comic-fmv`'s pooled answer. NULL means "never claimed" — a row
# written before this column existed, or by a writer that does not set it.
#
# This replaces reading provenance out of the `fmv.notes` PREFIX (BUI-533,
# widened BUI-759, finally reached by BUI-775). A prefix in a freetext field
# fails OPEN to any reword — `OVERRIDE:`, `priced by hand`, a translated
# phrase — and the failure direction is the expensive one: a hand-priced
# number silently replaced by the pooled answer the operator already rejected.
# A column cannot be lost to a reword.
#
# Same closed-vocabulary + single-source treatment as COMPS_POOLS above:
# `models.UpsertComicRequest` imports this tuple so the pydantic validator and
# the CHECK constraint here cannot drift.
FMV_PROVENANCES = ("machine", "hand")
FMV_PROVENANCE_HAND = "hand"
_fmv_provenances_sql = ", ".join(f"'{p}'" for p in FMV_PROVENANCES)

# BUI-924: the PRICE IDENTITY vocabularies. `fmv` was unique on
# `(comic_id, grade)`, so a CGC 9.6 slab and a raw 9.6 copy of one book
# collided on a single row and the second write silently overwrote the first's
# price. They are two different markets; the key widens to
# `(comic_id, grade, certifier, label)`.
#
# RAW IS AN EXPLICIT SENTINEL, never NULL, for two independent reasons:
# SQLite treats NULLs as DISTINCT in a unique index (the same trap
# `idx_comics_tiyv`'s `COALESCE(variant,'')` already works around), so a NULL
# certifier would let unlimited duplicate raw rows accumulate at one grade;
# and the BUI-777 lesson is that an absent query parameter cannot express
# NULL, so a NULL sentinel would be unaddressable from the API anyway. Hence
# `certifier NOT NULL DEFAULT 'none'` and `label NOT NULL DEFAULT 'universal'`
# — the defaults are what keeps every pre-migration row inside the raw
# filters instead of silently emptying them.
#
# Same closed-vocabulary + single-source treatment as COMPS_POOLS above:
# `models.py` imports these tuples so the pydantic validators and the CHECK
# constraints here cannot drift apart.
FMV_CERTIFIERS = ("none", "cgc", "cbcs", "other")
FMV_CERTIFIER_NONE = "none"
FMV_LABELS = (
    "universal", "signature_series", "qualified", "restored", "conserved",
    "other",
)
FMV_LABEL_UNIVERSAL = "universal"
COMP_PAGE_QUALITIES = ("white", "ow_w", "ow", "c_ow", "cream", "unknown")
COMP_PAGE_QUALITY_UNKNOWN = "unknown"

# BUI-924: HOW the number on an `fmv` row was arrived at — the fourth instance
# of this module's promote-a-notes-token-to-a-column move (`flag_reason`
# BUI-132, `ungraded_anchor` BUI-712, `provenance` BUI-769).
#
# It cannot ride on `confidence`: the stored-label collapse trap means LOW
# stores as 'low', which `recomputed_cap` reads back as the 0.70 bid factor,
# so the 0.60 an interpolated/ladder price needs has nowhere to live there.
# And it cannot stay a notes token: BUI-769 is the standing evidence that a
# prefix in a freetext field fails OPEN on a reword, in the expensive
# direction (a haircut silently not applied).
# BUI-952 added 'lone_sale' (the slab tier that prices a single fresh
# exact-grade sale its neighbouring rungs bracket, at 0.70). Adding a value
# here is NOT enough on its own: the CHECK below is baked into the stored
# schema of every DB that already ran, so `_migrate_fmv_pricing_basis_check`
# has to widen it or the first `lone_sale` upsert dies on an IntegrityError
# five frames down and the whole row is discarded (the BUI-593 class).
#
# BUI-1028 added 'ceiling' (a raw one_sided/too_wide refusal given a
# conservative cap instead of a punt; `low == high == the cap`, factor 1.0).
# Same trap, same remedy: the migration below widens the stored CHECK.
FMV_PRICING_BASES = ("direct", "interpolated", "ladder", "proxy", "lone_sale",
                     "ceiling")
FMV_PRICING_BASIS_DIRECT = "direct"

# BUI-1219: the five display/bid tiers comic-fmv derives from its internal
# rubric label (fmv_math.BID_TIERS — the two are pinned equal by
# tests/test_fmv_rung_parity.py). Stored in `fmv.bid_tier` beside `fmv.median`
# on a raw direct row only.
FMV_BID_TIERS = ("VERY HIGH", "HIGH", "MEDIUM", "LOW", "VERY LOW")

_fmv_certifiers_sql = ", ".join(f"'{c}'" for c in FMV_CERTIFIERS)
_fmv_labels_sql = ", ".join(f"'{lbl}'" for lbl in FMV_LABELS)
_comp_page_qualities_sql = ", ".join(f"'{q}'" for q in COMP_PAGE_QUALITIES)
_fmv_pricing_bases_sql = ", ".join(f"'{b}'" for b in FMV_PRICING_BASES)

# The two notes tokens `pricing_basis` is derived from when a writer omits it.
# Verbatim twins of `fmv_runner._interpolated_from_notes` /
# `_CGC_PROXY_NOTE_TOKEN` (apps/fmv is not a workspace member, so there is no
# import edge to share them across — the same deliberate duplication
# HAND_PRICE_NOTES_MARKERS above carries).
#
# Both the one-shot backfill AND every omitting upsert go through
# `derive_pricing_basis` below, deliberately: the server-first deploy window
# means a raw row written by an OLDER `comic-fmv` during it would otherwise
# land with no basis and lose its haircut on the next cache read. A rule
# applied only in a migration protects only the rows that already existed.
_INTERPOLATED_NOTE_TOKEN = "interpolated="
_CGC_PROXY_NOTE_TOKEN = "CGC proxy"

# BUI-924: certifier parsed out of an existing `pool='slab'` comps title.
# Word-bounded so "CGCS", "cgc-ready" (already excluded from the slab pool by
# `pool`) or a product id containing the letters cannot match. A slab comp
# whose title names neither grader is `other`, never `none` — `none` means
# "this is a raw copy", which a slab row is by definition not.
_COMPS_SLAB_CERTIFIER_RE = re.compile(r"\b(cgc|cbcs)\b", re.IGNORECASE)


def certifier_from_title(title: str | None) -> str:
    r"""BUI-925: the certifier an eBay listing TITLE claims, or 'none'.

    The one place the `\b(cgc|cbcs)\b` token is turned into a price-identity
    certifier for a *listing*, so the title auto-link (`_link_issue_to_bid`,
    fired on every bid write) and any later caller cannot drift apart on what
    counts as a slab title.

    Deliberately NOT the same rule as the `pool='slab'` comps backfill above,
    which falls back to 'other': there, the row is already known to be a slab,
    so a title naming neither grader means "some third-party grader". Here
    nothing is known in advance, and the overwhelming majority of listings are
    raw — so an unmatched title is 'none', and the auto-link stays on the raw
    row. That is also the fail-closed direction: the failure this exists to
    stop is a raw-titled bid auto-linking to a slab price several times its
    book's value, and 'none' can only ever match a raw row.

    A title token alone never proves certification ("CGC ready", "would grade
    9.8 CGC"), which is why `ebay-fetch --identify` (U1) prefers the eBay
    `Certification` item specific. This function is the title-only fallback
    the auto-link has to live with, because all it ever has is `bids.ebay_title`.
    """
    if not title:
        return FMV_CERTIFIER_NONE
    m = _COMPS_SLAB_CERTIFIER_RE.search(title)
    return m.group(1).lower() if m is not None else FMV_CERTIFIER_NONE

# The BUI-533/759 notes-prefix matcher, kept as a FALLBACK for one release
# (BUI-769) so a row whose `provenance` is NULL because it predates the column
# is still protected. A deliberate verbatim twin of
# `apps/fmv/src/fmv_runner.py`'s `_HAND_PRICE_MARKERS` /
# `_HAND_PRICE_PREFIX_RE`: apps/fmv is not a workspace member, so there is no
# import edge to share it across. `test_fmv_provenance.py` pins both copies
# against the same 12-row live-operator census that
# `apps/fmv/tests/test_fmv_runner.py` uses, so a widening on one side that
# never lands on the other fails loudly here.
#
# Used ONLY by the one-time backfill below — never at read time on this side.
# The markers must stay BARE WORDS for the same `\b` reason documented on the
# apps/fmv copy.
HAND_PRICE_NOTES_MARKERS = ("hand", "manual", "manually")
HAND_PRICE_NOTES_PREFIX_RE = re.compile(
    r"\s*(?:" + "|".join(re.escape(m) for m in HAND_PRICE_NOTES_MARKERS) + r")\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Table creation (called from register_db_tables hookimpl)
# ---------------------------------------------------------------------------


def create_tables(conn: sqlite3.Connection) -> None:
    """Create comics, fmv, and bid_fmvs tables. Idempotent (IF NOT EXISTS).

    `comics.year` is nullable. Uniqueness is enforced by two partial indexes
    so a comic exists at most once per (title, issue): either yeared or
    yearless, never both at the same time after reconciliation in
    upsert_comic.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS comics (
            id              INTEGER PRIMARY KEY,
            title           TEXT NOT NULL,
            issue           TEXT NOT NULL,
            year            INTEGER,
            variant         TEXT,
            locg_id         INTEGER,
            locg_variant_id INTEGER,
            created_at      TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS fmv (
            id                 INTEGER PRIMARY KEY,
            comic_id           INTEGER NOT NULL REFERENCES comics(id) ON DELETE CASCADE,
            grade              REAL NOT NULL,
            low                REAL,
            high               REAL,
            comps              INTEGER,
            confidence         TEXT CHECK(confidence IN ('high', 'medium', 'low') OR confidence IS NULL),
            notes              TEXT,
            flag_reason        TEXT,
            -- BUI-712: the BUI-522 ungraded-market anchor (median price + raw
            -- copy count off the grade-less comps build_pool drops) as REAL
            -- COLUMNS, not notes parsing — the ticket's own contract, since the
            -- `ungraded_anchor=$X (nN raw)` fmv_notes token was never meant to
            -- be a machine-readable format. Display-only (BUI-522/BUI-713): the
            -- anchor enters no pool, moves no guard, sets no bid cap — see
            -- upsert_fmv's docstring for why the flag_reason CASE that NULLs
            -- low/high must NOT NULL these two.
            ungraded_anchor    REAL,
            ungraded_anchor_n  INTEGER,
            -- BUI-769: how this row's number was arrived at ('hand' | 'machine'
            -- | NULL = never claimed). The durable replacement for reading an
            -- operator's provenance out of the `notes` PREFIX — see
            -- FMV_PROVENANCES at the top of this module for why a prefix in a
            -- freetext field is the wrong place to keep a money-relevant claim.
            provenance         TEXT CHECK(provenance IN ({_fmv_provenances_sql}) OR provenance IS NULL),
            -- BUI-924: the price IDENTITY beyond (comic, grade). A CGC 9.6
            -- slab and a raw 9.6 copy of one book are two different markets
            -- and must be two rows; before this they were one, and whichever
            -- was written second silently replaced the other's price. NOT
            -- NULL with a raw sentinel default — see FMV_CERTIFIERS at the
            -- top of this module for why NULL is the wrong "raw".
            certifier          TEXT NOT NULL DEFAULT 'none' CHECK(certifier IN ({_fmv_certifiers_sql})),
            label              TEXT NOT NULL DEFAULT 'universal' CHECK(label IN ({_fmv_labels_sql})),
            -- BUI-924: how this row's number was arrived at. Nullable (a row
            -- written before the column existed never claimed one), and the
            -- one-shot backfill plus every omitting upsert derive it from the
            -- notes tokens — see FMV_PRICING_BASES.
            pricing_basis      TEXT CHECK(pricing_basis IN ({_fmv_pricing_bases_sql}) OR pricing_basis IS NULL),
            -- BUI-1028: the bid CAP of a refused raw row (pricing_basis
            -- 'ceiling'). Deliberately its own column and NOT low/high: a
            -- flagged row keeps low/high NULL, so every reader that treats
            -- low/high as a fair value (calibration, accuracy, unrealized
            -- gain, slab watch, the dashboard) ignores it by construction,
            -- where a cap stored in `high` would be read as an FMV by all of
            -- them. Only the two consumers that mean "cap" read this.
            ceiling_cap        REAL CHECK(ceiling_cap IS NULL OR ceiling_cap > 0),
            -- BUI-1219: the raw direct pool's median and five-tier bid tier,
            -- which comic-fmv's cache hit and the recomputed_cap policy check
            -- re-derive the median-anchored bid cap from. NULL on every other
            -- row and on every row priced before BUI-1219, which keeps the
            -- factor x high rule. No CHECKs: both are validated in Python
            -- (`upsert_fmv`), so the tier vocabulary can change without a
            -- table rebuild (the BUI-952 trap), and a clean-rounded $0
            -- median on a penny book cannot IntegrityError the whole row.
            median             REAL,
            bid_tier           TEXT,
            -- BUI-1242: a SLAB row's pre-widening band top, the number its
            -- max_bid rides. `high` is the published band, widened +/-15%,
            -- so it must not be the bid basis. NULL on raw rows and on slab
            -- rows priced before BUI-1242 (whose `high` is unwidened).
            bid_high           REAL,
            updated_at         TEXT,
            UNIQUE(comic_id, grade, certifier, label)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bid_fmvs (
            bid_id      INTEGER NOT NULL REFERENCES bids(id) ON DELETE CASCADE,
            fmv_id      INTEGER NOT NULL REFERENCES fmv(id) ON DELETE CASCADE,
            is_primary  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (bid_id, fmv_id)
        )
    """)
    # BUI-924: `fmv`'s per-book index is created AFTER the migrations (see the
    # index block below the `_migrate_*` calls), because its definition now
    # names `certifier`, which does not exist on a legacy DB until the rebuild
    # has run. Creating the superseded `idx_fmv_comic` here too would mean
    # building and then dropping an index on every single startup.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bid_fmvs_bid ON bid_fmvs(bid_id)")
    # BUI-113: remember which seller-scan wish-list matches have already been
    # surfaced, so repeat scans default to showing only new ones. Standalone —
    # no FK or JOIN to comics/bids — so it's a plain additive table that needs
    # none of the Python-memory rebuild machinery the comic tables require.
    # Only matches get recorded (a handful of item_ids per scan, not every
    # listing), so the table stays small and means exactly "matches I've shown".
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seller_scan_seen (
            item_id       TEXT PRIMARY KEY,
            seller        TEXT,
            first_seen_at TEXT DEFAULT (datetime('now'))
        )
    """)
    # BUI-121: remember which WON snipes have already been recorded into the
    # collection, so a second run of /comic:collection-add skips them instead of
    # re-POSTing everything and relying on the server's already-owned dedup.
    # Standalone — no FK to bids/comics — same additive pattern as seller_scan_seen.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS collection_wins_seen (
            item_id        TEXT PRIMARY KEY,
            first_seen_at  TEXT DEFAULT (datetime('now'))
        )
    """)
    # BUI-1355: reversed wins a human has reviewed and handled, so the BUI-1348
    # review list can empty. Standalone (no FK), additive like collection_wins_seen.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reversed_wins_dismissed (
            item_id       TEXT PRIMARY KEY,
            dismissed_at  TEXT DEFAULT (datetime('now')),
            note          TEXT
        )
    """)
    # BUI-601: the rejected-writes ledger. Every 4xx/5xx on an overlay
    # request lands here (see ledger.LedgerRoute) — mutations from BUI-601,
    # and GETs too since BUI-707 — so a write (or now, a read) that the
    # server refused is recorded somewhere instead of vanishing into the
    # caller's stderr. BUI-593 is the motivating incident: an FMV fetch
    # succeeded, the write 422'd, and the book was stored NOWHERE — BUI-585
    # then sat blocked for days on the wrong theory because nothing had
    # persisted the refusal. BUI-707's own motivation: ~65 advisory-read 400s
    # left no trace, forcing a session-transcript reconstruction during the
    # BUI-698 investigation. Standalone (no FK, no JOIN to comics/bids) — the
    # same plain-additive pattern as seller_scan_seen / collection_wins_seen,
    # so it needs none of the Python-memory rebuild machinery the comic tables
    # require.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rejected_writes (
            id          INTEGER PRIMARY KEY,
            created_at  TEXT NOT NULL,
            method      TEXT NOT NULL,
            path        TEXT NOT NULL,
            query       TEXT,
            status      INTEGER NOT NULL,
            detail      TEXT,
            payload     TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rejected_writes_created "
        "ON rejected_writes(created_at)"
    )
    # BUI-602: job heartbeats. One row per job, overwritten on each successful
    # run — this is a "when did this last WORK" table, not an event log, so it
    # stays at exactly len(JOB_CONTRACTS) rows and never needs pruning. The
    # cadence contract lives in JOB_CONTRACTS below; `heartbeat_report` joins
    # the two into the watchdog verdict.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS heartbeats (
            job              TEXT PRIMARY KEY,
            last_success_at  TEXT NOT NULL,
            detail           TEXT,
            success_count    INTEGER NOT NULL DEFAULT 1
        )
    """)
    # BUI-1082: "ran and FAILED", kept apart from "didn't run". A separate
    # table (not columns on `heartbeats`) because `heartbeats.last_success_at`
    # is NOT NULL: a job whose very first run fails has no success row to hang
    # the failure on, and loosening that NOT NULL would need a table rebuild on
    # the production DB. CREATE TABLE IF NOT EXISTS is the idempotent migration;
    # old servers simply never have the table, old clients never touch it.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS heartbeat_failures (
            job              TEXT PRIMARY KEY,
            last_failure_at  TEXT NOT NULL,
            detail           TEXT,
            failure_count    INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS migration_state (
            migration TEXT PRIMARY KEY
        )
    """)
    # BUI-656: the comps ledger. Durable, identity-scoped storage for every
    # comp the pipeline treats as a comp (tier 1 — see the comps-data-flywheel
    # plan's KTD1), so a `comic-fmv` recompute no longer destroys the comps
    # behind the price it replaces (`fmv.comps` is a bare INTEGER count under
    # UNIQUE(comic_id, grade) — a recompute overwrites it with no history).
    # comic_id is nullable (KTD3) and never inferred: a backfilled response
    # whose book could not be resolved lands with comic_id NULL rather than
    # attached to a guess. ON DELETE SET NULL (not CASCADE): deleting a bad
    # comics row must not delete market facts, only orphan them.
    #
    # Uniqueness is (provider, product_id, COALESCE(comic_id, -1), pool) — the
    # COALESCE is load-bearing for the same reason idx_comics_tiyv's
    # COALESCE(variant,'') is above: SQLite treats bare NULLs as distinct in a
    # unique index, so without it every re-observation of an identity-free
    # (comic_id IS NULL) comp would insert a new duplicate row instead of
    # updating the one already on file.
    #
    # Both `pool` and `provenance` are closed vocabularies, CHECK-enforced here
    # as defense-in-depth alongside the route's pydantic validation (the same
    # belt-and-suspenders pattern `fmv.confidence`'s CHECK already applies) —
    # `models.CompItem` validates the identical two vocabularies against these
    # same constants, imported from here so the two enforcement points can
    # never drift apart.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS comps (
            id             INTEGER PRIMARY KEY,
            comic_id       INTEGER REFERENCES comics(id) ON DELETE SET NULL,
            pool           TEXT NOT NULL CHECK(pool IN ({_comps_pools_sql})),
            provider       TEXT NOT NULL,
            product_id     TEXT NOT NULL,
            title          TEXT,
            price          REAL,
            sold_date      TEXT,
            grade          REAL,
            buying_format  TEXT,
            link           TEXT,
            query          TEXT,
            tier           TEXT,
            from_cache     INTEGER,
            observed_at    TEXT,
            provenance     TEXT NOT NULL CHECK(provenance IN ({_comps_provenances_sql})),
            -- BUI-924: the slab comp's own identity. `idx_comps_identity` is
            -- deliberately UNCHANGED — `pool` already separates raw from slab,
            -- and a provider's product_id is unique within a pool — so these
            -- three are descriptive, not part of the key. Same explicit-
            -- sentinel rule as `fmv`: a raw comp is 'none'/'universal', and a
            -- comp whose page quality was never read is 'unknown', never NULL.
            certifier      TEXT NOT NULL DEFAULT 'none' CHECK(certifier IN ({_fmv_certifiers_sql})),
            label          TEXT NOT NULL DEFAULT 'universal' CHECK(label IN ({_fmv_labels_sql})),
            page_quality   TEXT NOT NULL DEFAULT 'unknown' CHECK(page_quality IN ({_comp_page_qualities_sql})),
            -- BUI-947: the EXCLUSION STAMP. A `pool='slab'` row the graded
            -- guards would drop is stamped here rather than DELETEd: the row
            -- is still a true market fact and still wanted for audit, it just
            -- must never enter a pool again. NULL (the default, and the state
            -- of every row that has never been stamped) means "in play";
            -- `get_comps` skips a stamped row unless a caller asks for it.
            --
            -- Why a stamp and not a delete: the listing this row describes
            -- has usually aged past the provider's ~90-day sold window, so
            -- NO future fetch will ever report it again (that is BUI-947's
            -- whole premise). Deleting it would destroy the only surviving
            -- record that the listing existed and was judged; stamping keeps
            -- it, with the reason and the moment attached.
            --
            -- Declared mid-table, not appended: SQLite's `DROP COLUMN` edits
            -- this literal as TEXT, and a comment block immediately before
            -- the FINAL column leaves `-- ...` fused to the closing paren, so
            -- every later DROP on this table fails with "incomplete input".
            -- Keeping a comment-free column last costs nothing and keeps that
            -- door open. (Column ORDER already differs between a fresh
            -- install and a migrated one, since ALTER always appends — see
            -- `certifier` above — so nothing reads position here.)
            excluded_code  TEXT,
            excluded_at    TEXT,
            best_offer     INTEGER,
            seller         TEXT,
            shipping       REAL,
            first_seen_at  TEXT NOT NULL,
            last_seen_at   TEXT NOT NULL,
            seen_count     INTEGER NOT NULL DEFAULT 1,
            conflict_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comps_identity "
        "ON comps(provider, product_id, COALESCE(comic_id, -1), pool)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_comps_comic ON comps(comic_id)")
    # BUI-1569: the proposal log, one row per decision on a refused book, so
    # the proposals can later be scored against what the auctions sold for.
    # Append-only: nothing in this module updates or deletes a row. The ids are
    # deliberately not foreign keys, so deleting a book keeps its log. The
    # vocabularies are checked in `models.FmvProposalItem` only, because a
    # CHECK here would need a table rebuild to widen.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fmv_proposals (
            id               INTEGER PRIMARY KEY,
            item_id          TEXT NOT NULL,
            comic_id         INTEGER,
            fmv_id           INTEGER,
            grade            REAL,
            certifier        TEXT NOT NULL,
            label            TEXT NOT NULL,
            flag_reason      TEXT NOT NULL,
            path             TEXT NOT NULL,
            -- 'curated' when the number was a saved curated cap, else 'tool',
            -- so scoring can tell the user's numbers from the tool's.
            source           TEXT NOT NULL,
            proposed_max_bid REAL,
            final_max_bid    REAL,
            decision         TEXT NOT NULL,
            evidence         TEXT,
            created_at       TEXT NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fmv_proposals_item "
        "ON fmv_proposals(item_id)"
    )
    # BUI-1569: each curated cap saved from a pricing run, with the price
    # state it replaced, so a retracted number can be undone. `run_id` names
    # the results file; `before` is JSON of `_FMV_PRICE_STATE`. `year` is the
    # auction's year when the cap was saved, NULL when it had none. It is kept
    # here because `comics.year` can be stamped on a yearless row later.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fmv_curations (
            id       INTEGER PRIMARY KEY,
            fmv_id   INTEGER NOT NULL,
            run_id   TEXT NOT NULL,
            cap      REAL NOT NULL,
            year     INTEGER,
            saved_at TEXT NOT NULL,
            before   TEXT NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fmv_curations_fmv "
        "ON fmv_curations(fmv_id, run_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_comps_observed ON comps(observed_at)"
    )
    _migrate_fmv_split(conn)
    _migrate_year_nullable(conn)
    # variant column must exist before the orphan sweep and the unique-index
    # migration reference it, and after the `comics` rebuilds above, which
    # recreate the table without it.
    _migrate_add_variant_column(conn)
    _migrate_sweep_allcaps_orphans(conn)
    # BUI-950: purely additive, touches `comics` only, and has no ordering
    # dependency on anything else here (unlike `variant`, no later migration
    # reads or rebuilds around it).
    _migrate_add_comics_slab_watch_column(conn)
    _migrate_add_comics_slab_target_columns(conn)
    # flag_reason column must be added AFTER the fmv-split / year-nullable rebuilds
    # above (those recreate `fmv` from the pre-BUI-132 schema), so it survives them.
    _migrate_add_fmv_flag_reason_column(conn)
    # Same ordering requirement as flag_reason above: must run after the
    # fmv-split / year-nullable rebuilds so it survives them on an existing DB.
    _migrate_add_fmv_ungraded_anchor_columns(conn)
    # BUI-769: same ordering requirement again, plus one of its own — the
    # backfill reads and writes the column the line above it adds, so the two
    # are ordered, not merely adjacent.
    _migrate_add_fmv_provenance_column(conn)
    _migrate_backfill_fmv_provenance(conn)
    # BUI-924: the fmv REBUILD runs LAST of the fmv migrations, and that
    # ordering is load-bearing in both directions. It must come after every
    # additive column above, because it saves the row set by reading
    # `PRAGMA table_info(fmv)` — a column added after it would be saved but
    # have nowhere to land in the new literal, and a column added before it
    # but not yet ALTERed in would simply be absent from the save. It must
    # also come after `_migrate_backfill_fmv_provenance`, which reads and
    # writes `fmv` rows: doing that work before the rebuild means the rebuild
    # carries the backfilled values, rather than the backfill having to be
    # re-run against a table that changed underneath it.
    _migrate_fmv_certifier_rebuild(conn)
    # Belt-and-braces for version skew: the rebuild's literal already carries
    # `pricing_basis`, so on any DB the rebuild touched this is a no-op. It
    # exists for the DB that somehow has `certifier` (rebuild done) but not
    # `pricing_basis` — an ALTER is additive and cannot hurt.
    _migrate_add_fmv_pricing_basis_column(conn)
    _migrate_backfill_fmv_pricing_basis(conn)
    # BUI-1028: the additive `ceiling_cap` column. An ALTER, so it needs none
    # of the rebuild machinery; ordered BEFORE the CHECK widen below because
    # that rebuild reads its column list off the live table, and a column the
    # table already has is carried across it.
    _migrate_add_fmv_ceiling_cap_column(conn)
    # BUI-1219: the additive `median` + `bid_tier` columns. Same reasoning
    # and same ordering constraint as `ceiling_cap` directly above: an ALTER,
    # placed before the CHECK widen so that rebuild carries them across.
    _migrate_add_fmv_median_bid_tier_columns(conn)
    # BUI-1242: the additive `bid_high` column. Same ordering constraint as
    # the two ALTERs above: before the CHECK widen, so its rebuild carries it.
    _migrate_add_fmv_bid_high_column(conn)
    # BUI-952: widen the `pricing_basis` CHECK to today's vocabulary. Ordered
    # after the two above for both of their reasons — it needs the column to
    # exist to have a CHECK to inspect, and it rebuilds the table, so running
    # it before the backfill would mean backfilling a table that had just been
    # replaced underneath. Gated on the STORED constraint, so it is a no-op on
    # every DB whose CHECK already lists every basis (including a fresh one).
    _migrate_fmv_pricing_basis_check(conn)
    # BUI-924: comps' columns are purely additive (its unique index is
    # unchanged), so they need none of the rebuild machinery — the same
    # PRAGMA-guarded ALTER pattern as `flag_reason`/`provenance` above.
    _migrate_add_comps_certifier_columns(conn)
    _migrate_backfill_comps_certifier(conn)
    # BUI-997: v1 above already ran on the Mac Mini (its marker is set, so it
    # never fires again) BEFORE BUI-993 fixed the writer that let
    # `include_graded` slab comps reach the ledger with no certifier key —
    # those rows landed as `certifier='none'` afterward, invisible to v1's
    # one-time pass. A second, independently-marked one-time pass catches
    # what v1 could not have seen.
    _migrate_restamp_comps_certifier_bui997(conn)
    # BUI-947: additive for the same reason, and with no backfill of its own —
    # NULL already means "never stamped", which is the truth for every row
    # that existed before this column did. Ordered after the certifier pair
    # only for readability; the two touch disjoint columns.
    _migrate_add_comps_exclusion_columns(conn)
    # BUI-1234: additive, nullable, no backfill (NULL = "never reported").
    _migrate_add_comps_best_offer_column(conn)
    # BUI-1480: additive, nullable, no backfill (NULL = "never reported").
    _migrate_add_comps_seller_shipping_columns(conn)
    _migrate_lowercase_title_indexes(conn)
    # Partial unique indexes go AFTER migrations so the legacy duplicate-row
    # cleanup (fmv-split collapses (title, issue, year, grade) duplicates into
    # one comic) has run before we try to enforce uniqueness on the cleaned set.
    # LOWER(title) expression indexes enforce uniqueness case-insensitively so
    # direct SQL writes also can't create case-variant duplicates.
    # BUI-28: variant is part of the identity, so a base cover and its Newsstand
    # (etc.) variant are distinct rows. COALESCE(variant,'') folds NULL→'' so two
    # base rows still collide (SQLite treats bare NULLs as distinct in indexes).
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comics_tiyv "
        "ON comics(LOWER(title), issue, year, COALESCE(variant,'')) WHERE year IS NOT NULL"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comics_tiv_nullyear "
        "ON comics(LOWER(title), issue, COALESCE(variant,'')) WHERE year IS NULL"
    )
    # Drop the pre-variant indexes (they'd wrongly reject a second variant row).
    conn.execute("DROP INDEX IF EXISTS idx_comics_tiy")
    conn.execute("DROP INDEX IF EXISTS idx_comics_ti_nullyear")
    # BUI-924: same drop-and-create-under-a-new-name move for `fmv`'s
    # per-book index, and for the same reason the two lines above exist — its
    # definition widened to (comic_id, certifier, label) so a per-book lookup
    # can narrow to one market, and `CREATE INDEX IF NOT EXISTS` under the old
    # name would be a silent no-op on an old-shaped index. Lives HERE, after
    # the migrations, because `certifier` does not exist until the rebuild has
    # run. The two legacy rebuilds (`_migrate_fmv_split`,
    # `_migrate_year_nullable`) still create the old `idx_fmv_comic` on their
    # own old-shaped tables; the DROP on the next line retires it once, here.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fmv_comic_cert "
        "ON fmv(comic_id, certifier, label)"
    )
    conn.execute("DROP INDEX IF EXISTS idx_fmv_comic")
    # BUI-659: fmv_history — an append-only ledger of every fmv snapshot,
    # keyed by comic_id (not comic_id+grade), so a book's price at grade 9.4
    # today doesn't erase what it was worth last month. `fmv` itself stays a
    # bare UNIQUE(comic_id, grade) upsert target (unchanged) — this table is
    # purely additive alongside it.
    #
    # Created HERE — after _migrate_fmv_split/_migrate_year_nullable, not up
    # in the initial DDL block above — on purpose: both of those migrations
    # `ALTER TABLE comics RENAME TO comics_old` on a legacy DB, and SQLite
    # 3.26+ rewrites any FK in another table that pointed at `comics` to
    # follow the rename. A `fmv_history` created earlier would have its
    # `REFERENCES comics(id)` silently rewritten to `REFERENCES
    # comics_old(id)`, then left dangling once `comics_old` is dropped —
    # exactly the documented failure in
    # docs/solutions/database-issues/sqlite-fk-rename-savepoint-pragma-2026-05-19.md.
    # `fmv`/`bid_fmvs` avoid this by being dropped and rebuilt AROUND the
    # rename inside those migrations; `fmv_history` avoids it more simply by
    # not existing yet when the rename happens — comics is in its final,
    # stable shape (fresh or migrated) by this point in create_tables.
    #
    # comic_id is NOT NULL with ON DELETE CASCADE (unlike comps' nullable,
    # ON DELETE SET NULL comic_id): a comps row is a market fact about a
    # listing that outlives any one comics identity guess, but an fmv_history
    # row is *about* the comics row itself — deleting the book deletes its
    # price history with it, same as `fmv` already does.
    #
    # `source` is a closed vocabulary (defense-in-depth CHECK, mirroring
    # comps' pool/provenance pattern) — 'upsert' for a live append from
    # api_upsert_comic, 'backfill' for the one-time seeding migration below.
    # There is deliberately no UPDATE or DELETE statement anywhere in this
    # module that targets fmv_history — every row, once written, is
    # permanent for the life of its comic_id.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS fmv_history (
            id          INTEGER PRIMARY KEY,
            comic_id    INTEGER NOT NULL REFERENCES comics(id) ON DELETE CASCADE,
            grade       REAL NOT NULL,
            low         REAL,
            high        REAL,
            comps       INTEGER,
            confidence  TEXT,
            flag_reason TEXT,
            notes       TEXT,
            recorded_at TEXT,
            source      TEXT NOT NULL CHECK(source IN ({_fmv_history_sources_sql})),
            -- BUI-924: the same price identity `fmv` now carries. Without it
            -- a book's raw and slab histories at one grade interleave into a
            -- single unreadable series. Copied from the `fmv` row by
            -- `append_fmv_history`, never passed in separately, so the
            -- snapshot cannot claim an identity the row does not have.
            certifier   TEXT NOT NULL DEFAULT 'none' CHECK(certifier IN ({_fmv_certifiers_sql})),
            label       TEXT NOT NULL DEFAULT 'universal' CHECK(label IN ({_fmv_labels_sql}))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fmv_history_comic ON fmv_history(comic_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fmv_history_recorded "
        "ON fmv_history(recorded_at)"
    )
    # BUI-924: additive certifier/label on fmv_history. Must run here — after
    # the CREATE TABLE above and before the seeding migration below, which
    # reads the columns it adds on an already-seeded DB's next restart.
    _migrate_add_fmv_history_certifier_columns(conn)
    # Seed fmv_history from whatever `fmv` rows already exist. Also runs LAST
    # for the same reason the table creation just above does — `fmv` is in
    # its final, stable shape here on both a fresh DB (the legacy migrations
    # above are no-ops) and an existing one (they've already run).
    _migrate_seed_fmv_history(conn)
    # BUI-1415: the purchase record and the offer log. Two standalone tables
    # (no FK, CREATE IF NOT EXISTS), so they have no ordering dependency.
    from gixen_overlay.purchases import create_purchase_tables
    create_purchase_tables(conn)
    # BUI-1419: the slab-alert seen-set and Act/Pass ratings. Standalone.
    _migrate_add_slab_alerts_table(conn)
    # BUI-1638: additive, CREATE IF NOT EXISTS only.
    from gixen_overlay.priced_auctions import create_priced_auction_tables
    create_priced_auction_tables(conn)


def _migrate_add_slab_alerts_table(conn: sqlite3.Connection) -> None:
    """BUI-1419: additive `slab_alerts` table. CREATE IF NOT EXISTS only, so
    it is a no-op on a DB that already has it and never touches other rows."""
    from gixen_overlay.slab_alerts import create_slab_alert_tables
    create_slab_alert_tables(conn)


# ---------------------------------------------------------------------------
# Migration crash-guard helpers
# ---------------------------------------------------------------------------


def _assert_no_migration_marker(conn: sqlite3.Connection, name: str) -> None:
    """Raise RuntimeError if a crash marker for `name` is present in migration_state.

    Called before each migration's gate so a crash in the post-DROP window
    (where the schema looks already-migrated and the gate would return early)
    still surfaces instead of silently leaving fmv/bid_fmvs empty.
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state WHERE migration=?", (name,)
    ).fetchone()
    if row is not None:
        raise RuntimeError(
            f"DB in crashed mid-migration state: '{name}' marker present — "
            "restore from pre-migration snapshot before restarting"
        )


def _set_migration_marker(conn: sqlite3.Connection, name: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO migration_state (migration) VALUES (?)", (name,)
    )


def _clear_migration_marker(conn: sqlite3.Connection, name: str) -> None:
    conn.execute("DELETE FROM migration_state WHERE migration=?", (name,))


def _migrate_add_variant_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `variant` column to comics if absent (BUI-28).

    Additive and idempotent. Existing rows keep variant=NULL (treated as the
    base edition); variants split off only on the next encounter — no bulk
    backfill of historically conflated rows.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(comics)")}
    if "variant" not in cols:
        conn.execute("ALTER TABLE comics ADD COLUMN variant TEXT")


def _migrate_add_comics_slab_watch_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `slab_watch` column to comics if absent (BUI-950).

    Additive and idempotent, mirroring `_migrate_add_variant_column` just
    above (both touch `comics`). Three states, not two: `1` is a hand
    INCLUDE (always in the slab watch set regardless of raw FMV), `0` is a
    hand EXCLUDE (always out, regardless of raw FMV), and `NULL` — the state
    of every existing row, since nothing could write this column before now
    — means "let `SLAB_WATCH_MIN_FMV` decide" (see
    `list_comics_for_slab_watch` and `GET /api/comics/slab-watch`). No
    backfill: a hand override is only ever set by an explicit
    `POST /api/comics/{id}/slab-watch` call.

    The CHECK constraint is safe to add via ALTER TABLE ADD COLUMN because
    every pre-existing row lands on NULL, which the constraint always
    admits — unlike the `fmv`/`comps` certifier columns elsewhere in this
    file, this one has no default and needs none.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(comics)")}
    if "slab_watch" not in cols:
        conn.execute(
            "ALTER TABLE comics ADD COLUMN slab_watch INTEGER "
            "CHECK(slab_watch IN (0, 1) OR slab_watch IS NULL)"
        )


def _migrate_add_comics_slab_target_columns(conn: sqlite3.Connection) -> None:
    """Add nullable `slab_min_grade` and `slab_ceiling` to comics (BUI-1416).

    The hunt list needs a per-book minimum CGC grade (REAL, 0.5-10.0) and a
    ceiling price in USD (REAL, > 0). Additive and idempotent (PRAGMA guard
    per column, so a DB with only one of the two still converges). Existing
    rows land on NULL, which both CHECKs admit; no backfill. NULL means "no
    target set".
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(comics)")}
    if "slab_min_grade" not in cols:
        conn.execute(
            "ALTER TABLE comics ADD COLUMN slab_min_grade REAL "
            "CHECK(slab_min_grade IS NULL OR "
            "(slab_min_grade >= 0.5 AND slab_min_grade <= 10.0))"
        )
    if "slab_ceiling" not in cols:
        conn.execute(
            "ALTER TABLE comics ADD COLUMN slab_ceiling REAL "
            "CHECK(slab_ceiling IS NULL OR slab_ceiling > 0)"
        )


def _migrate_add_fmv_flag_reason_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `flag_reason` column to fmv if absent (BUI-132).

    Promotes the BUI-86 needs_manual state from an in-process field + an
    `fmv_notes` `manual_review=<reason>` token to a first-class DB column, so
    `/comic:verify` can emit a distinct `needs_manual` verdict and the upsert can
    clear a now-stale price on a newly-flagged book (without weakening the n=0
    stub guard — see upsert_fmv).

    Additive and idempotent, mirroring _migrate_add_variant_column. A NULL
    flag_reason means "not flagged" (priced or a plain n=0 stub); a non-NULL
    value is one of one_sided / too_wide / too_sparse. Version-skew tolerant: a
    DB written by older overlay code simply lacks the column until this runs.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv)")}
    if "flag_reason" not in cols:
        conn.execute("ALTER TABLE fmv ADD COLUMN flag_reason TEXT")


def _migrate_add_fmv_ungraded_anchor_columns(conn: sqlite3.Connection) -> None:
    """Add the nullable `ungraded_anchor`/`ungraded_anchor_n` columns to fmv (BUI-712).

    Promotes the BUI-522 ungraded-market anchor — previously visible only as an
    `ungraded_anchor=$X (nN raw)` token buried in `fmv_notes` — to real columns
    so the /comics dashboard can render it for unpriced-but-linked rows without
    parsing notes text (never a contract; see fmv_runner._build_notes).

    Additive and idempotent, mirroring _migrate_add_fmv_flag_reason_column. Both
    columns are nullable: a row priced before this migration simply has NULL
    here (display degrades to the pre-existing `—`), and a row whose upstream
    raw comps produced no anchor also stores NULL (not a sentinel like 0 —
    `ungraded_anchor=0` would be indistinguishable from "unpriced at $0").
    Checked and added independently of `ALTER TABLE ... ADD COLUMN` running
    twice (SQLite errors on a duplicate column add), same PRAGMA table_info
    guard as every other additive migration in this module — safe to run on
    every startup, including against a live WAL-mode DB with concurrent
    readers, since ADD COLUMN here never rewrites existing rows.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv)")}
    if "ungraded_anchor" not in cols:
        conn.execute("ALTER TABLE fmv ADD COLUMN ungraded_anchor REAL")
    if "ungraded_anchor_n" not in cols:
        conn.execute("ALTER TABLE fmv ADD COLUMN ungraded_anchor_n INTEGER")


def _migrate_add_fmv_provenance_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `provenance` column to fmv if absent (BUI-769).

    Promotes how a row was PRICED — by an operator's hand, or by the pooled
    machine answer — from a hand-typed prefix in `fmv.notes` to a first-class
    column with a closed vocabulary. Third instance of the same move in this
    module (`flag_reason` BUI-132, `ungraded_anchor` BUI-712), and the first
    where the token being promoted guards money rather than describing it: the
    prefix is what `comic-fmv` reads to decide whether a default run may
    overwrite a human's priced band.

    Additive and idempotent, same PRAGMA table_info guard as the two
    migrations above — safe on every startup, including against a live
    WAL-mode DB with concurrent readers, since ADD COLUMN never rewrites
    existing rows.

    The CHECK travels with the ADD COLUMN (SQLite permits a column-level CHECK
    here; only PRIMARY KEY/UNIQUE are refused). Existing rows land NULL, which
    the constraint admits explicitly — NULL means "provenance never claimed",
    not "machine", and the reader must treat the two differently: an unclaimed
    row still falls back to the BUI-533/759 notes matcher.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv)")}
    if "provenance" not in cols:
        conn.execute(
            "ALTER TABLE fmv ADD COLUMN provenance TEXT "
            f"CHECK(provenance IN ({_fmv_provenances_sql}) "
            "OR provenance IS NULL)"
        )


def _migrate_backfill_fmv_provenance(conn: sqlite3.Connection) -> None:
    """One-time backfill of `fmv.provenance='hand'` from the notes prefix (BUI-769).

    The 12 operator-priced rows measured on the live Mini 2026-08-12 (fmv 767,
    the ASM #50 1st-Kraven row at $600-680, among them) claim their provenance
    only in their notes prefix. Without this they would carry NULL provenance
    and depend entirely on the fallback matcher — i.e. the column would protect
    nothing that exists today, and the reword this ticket exists to survive
    would still lose them.

    Gated by a `migration_state` marker (mirroring `_migrate_seed_fmv_history`)
    rather than by `WHERE provenance IS NULL` alone, deliberately: a marker
    makes this a ONE-TIME translation of the old convention, so the notes
    matcher can actually be retired after its one-release grace period instead
    of being quietly re-armed by every server restart.

    Direction of error, both cheap by construction:
      - over-match → a machine row is claimed 'hand' and stops auto-refreshing,
        which the run summary reports as a hand-priced skip (visible, and
        clearable by `--force` + a re-post).
      - under-match → nothing is lost at all; the row is exactly as protected
        as it was yesterday, by the notes matcher that remains the fallback.

    Matched in PYTHON against `HAND_PRICE_NOTES_PREFIX_RE`, not in SQL: the
    guard's own predicate is a regex, and a SQL LIKE/GLOB approximation of it
    is precisely the "an approximation of a predicate shares none of the
    predicate's bugs" trap documented in
    docs/solutions/best-practices/a-shipped-guard-is-not-a-running-guard.md.
    999 rows and a compiled regex is microseconds, once.

    IMPORTANT: raw conn.execute() only — no conn.commit(). Runs inside the
    host's per-plugin SAVEPOINT (same constraint as every _migrate_* above).
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state WHERE migration='backfill_fmv_provenance'"
    ).fetchone()
    if row is not None:
        return

    claimed = 0
    for r in conn.execute(
        "SELECT id, notes FROM fmv WHERE provenance IS NULL AND notes IS NOT NULL"
    ).fetchall():
        if HAND_PRICE_NOTES_PREFIX_RE.match(r["notes"]) is None:
            continue
        conn.execute(
            "UPDATE fmv SET provenance=? WHERE id=?",
            (FMV_PROVENANCE_HAND, r["id"]),
        )
        claimed += 1
    logger.info(
        "_migrate_backfill_fmv_provenance: claimed %d hand-priced row(s) "
        "from their notes prefix", claimed
    )
    _set_migration_marker(conn, "backfill_fmv_provenance")


# ---------------------------------------------------------------------------
# BUI-924: the price-identity migration (plan unit U2)
# ---------------------------------------------------------------------------


def derive_pricing_basis(notes: str | None) -> str:
    """Derive `fmv.pricing_basis` from the notes tokens (BUI-924).

    ONE function, used by both the one-shot backfill and every upsert that
    omits the field. That is the whole point: a rule applied only in a
    migration protects only the rows that already existed, and the
    server-first deploy window guarantees an older `comic-fmv` will keep
    posting priced rows with no basis for a while. Sharing the function is
    also what stops a "SQL LIKE approximation of a Python predicate" from
    appearing — the trap
    docs/solutions/best-practices/a-shipped-guard-is-not-a-running-guard.md
    names, and the reason `_migrate_backfill_fmv_provenance` matches in Python
    too.

    `interpolated` is checked before `CGC proxy` because a proxy price that is
    ALSO interpolated is, first and foremost, interpolated between rungs — and
    the plan fixes that order. Everything unmatched is `direct`: a row whose
    notes claim no derivation was priced straight off its own pool.
    """
    if notes:
        if _INTERPOLATED_NOTE_TOKEN in notes:
            return "interpolated"
        if _CGC_PROXY_NOTE_TOKEN in notes:
            return "proxy"
    return FMV_PRICING_BASIS_DIRECT


def _migrate_fmv_certifier_rebuild(conn: sqlite3.Connection) -> None:
    """Widen `fmv`'s unique key to (comic_id, grade, certifier, label) (BUI-924).

    A REBUILD, not an index swap: the constraint is inline in the
    `CREATE TABLE fmv` literal, so there is no index to drop. Same
    Python-memory pattern as `_migrate_year_nullable`, and the same three
    things have to survive it:

    1. `bid_fmvs` rows — plain FK children of `fmv`, wiped by the DROP.
    2. `bids.fmv_id` — declared `REFERENCES fmv(id) ON DELETE SET NULL` on the
       host side, so `DROP TABLE fmv` NULLS every bid's primary price link.
       There is no FK the other way, so a lost link is invisible to
       `PRAGMA foreign_key_check` (BUI-626) — it has to be saved and restored
       explicitly or it is simply gone.
    3. Every `fmv.id` — the value both of the above point AT. A rebuild that
       renumbered would keep every count and break every link.

    The saved column list is built from `PRAGMA table_info(fmv)`, never a
    literal, so `flag_reason`, `ungraded_anchor`, `ungraded_anchor_n` and
    `provenance` ride along without being named here, and a column added by a
    future additive migration cannot be silently dropped by this one. (It
    would instead fail loudly on the restore INSERT, which is the correct
    direction: the fix is to add it to the literal in `create_tables`, not to
    lose the data.)

    Gate: `PRAGMA table_info(fmv)` already lists `certifier` → done. A crash
    marker is checked BEFORE the gate, because a crash in the post-DROP window
    leaves the schema looking migrated and the gate would return early over a
    half-restored `fmv`.

    IMPORTANT: raw conn.execute() only — no conn.commit(). Runs inside the
    host's per-plugin SAVEPOINT (same constraint as every _migrate_* above).
    """
    _assert_no_migration_marker(conn, "fmv_certifier_rebuild")

    cols = [row[1] for row in conn.execute("PRAGMA table_info(fmv)")]
    if not cols:
        # No fmv table yet — create_tables just made it from scratch with the
        # new shape. Nothing to migrate.
        return
    if "certifier" in cols:
        return

    _rebuild_fmv_table(conn, marker="fmv_certifier_rebuild",
                       what="fmv-certifier rebuild")


def _rebuild_fmv_table(conn: sqlite3.Connection, *, marker: str,
                       what: str) -> None:
    """Recreate `fmv` + `bid_fmvs` from the CURRENT DDL literal, losing nothing.

    The dangerous half of every `fmv` schema change, in ONE place. SQLite can
    neither drop a CHECK constraint nor widen a UNIQUE key in place, so both
    reasons this repo has had to reshape `fmv` — BUI-924's unique key, BUI-952's
    `pricing_basis` CHECK — end in the same save/DROP/recreate/restore, and a
    second hand-rolled copy of it is exactly how one of the three things below
    gets forgotten on the third occasion.

    `marker` is the caller's OWN crash-marker name (it is set before the first
    DROP and cleared after the last restore, so a crash in that window is
    detectable by the caller's `_assert_no_migration_marker`); `what` names the
    migration in the log line. The GATE stays with the caller — only the caller
    knows what "already done" looks like for its own change.

    IMPORTANT: raw conn.execute() only — no conn.commit(). Runs inside the
    host's per-plugin SAVEPOINT (same constraint as every _migrate_* here).
    """
    logger.info("%s: starting", what)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(fmv)")]

    # Only carry rows that survive a JOIN against the live parent, exactly as
    # _migrate_year_nullable does: a sqlite3 CLI session that never opted into
    # `PRAGMA foreign_keys=ON` can leave orphans behind that would fail FK
    # enforcement on re-insert.
    # The column names go into SQL unquoted (they have to — they are
    # identifiers, not bindable values), so assert they are plain identifiers
    # first. They can only have come from this module's own DDL, so this can
    # never fire in practice; it is here so that "is this string-built SQL
    # safe?" is answerable by reading the four lines above it rather than by
    # auditing every migration that ever touched the table.
    bad = [c for c in cols if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c)]
    if bad:
        raise RuntimeError(f"fmv has non-identifier column name(s): {bad}")

    col_sql = ", ".join(f"f.{c}" for c in cols)
    saved_fmv = conn.execute(
        f"SELECT {col_sql} FROM fmv f JOIN comics c ON c.id = f.comic_id"
    ).fetchall()
    saved_bid_fmvs = conn.execute(
        """
        SELECT bf.bid_id, bf.fmv_id, bf.is_primary
        FROM bid_fmvs bf
        JOIN fmv f ON f.id = bf.fmv_id
        JOIN bids b ON b.id = bf.bid_id
        """
    ).fetchall()
    saved_bid_fmv_id = conn.execute(
        "SELECT b.id, b.fmv_id FROM bids b "
        "JOIN fmv f ON f.id = b.fmv_id WHERE b.fmv_id IS NOT NULL"
    ).fetchall()

    # Marker before the first DROP: from here on the schema alone can no
    # longer tell a finished migration from a crashed one.
    _set_migration_marker(conn, marker)

    conn.execute("DROP TABLE bid_fmvs")
    conn.execute("DROP TABLE fmv")
    conn.execute(f"""
        CREATE TABLE fmv (
            id                 INTEGER PRIMARY KEY,
            comic_id           INTEGER NOT NULL REFERENCES comics(id) ON DELETE CASCADE,
            grade              REAL NOT NULL,
            low                REAL,
            high               REAL,
            comps              INTEGER,
            confidence         TEXT CHECK(confidence IN ('high', 'medium', 'low') OR confidence IS NULL),
            notes              TEXT,
            flag_reason        TEXT,
            ungraded_anchor    REAL,
            ungraded_anchor_n  INTEGER,
            provenance         TEXT CHECK(provenance IN ({_fmv_provenances_sql}) OR provenance IS NULL),
            certifier          TEXT NOT NULL DEFAULT 'none' CHECK(certifier IN ({_fmv_certifiers_sql})),
            label              TEXT NOT NULL DEFAULT 'universal' CHECK(label IN ({_fmv_labels_sql})),
            pricing_basis      TEXT CHECK(pricing_basis IN ({_fmv_pricing_bases_sql}) OR pricing_basis IS NULL),
            -- BUI-1028: the bid CAP of a refused raw row (pricing_basis
            -- 'ceiling'). Deliberately its own column and NOT low/high: a
            -- flagged row keeps low/high NULL, so every reader that treats
            -- low/high as a fair value (calibration, accuracy, unrealized
            -- gain, slab watch, the dashboard) ignores it by construction,
            -- where a cap stored in `high` would be read as an FMV by all of
            -- them. Only the two consumers that mean "cap" read this.
            ceiling_cap        REAL CHECK(ceiling_cap IS NULL OR ceiling_cap > 0),
            -- BUI-1219: the raw direct pool's median and five-tier bid tier,
            -- which comic-fmv's cache hit and the recomputed_cap policy check
            -- re-derive the median-anchored bid cap from. NULL on every other
            -- row and on every row priced before BUI-1219, which keeps the
            -- factor x high rule. No CHECKs: both are validated in Python
            -- (`upsert_fmv`), so the tier vocabulary can change without a
            -- table rebuild (the BUI-952 trap), and a clean-rounded $0
            -- median on a penny book cannot IntegrityError the whole row.
            median             REAL,
            bid_tier           TEXT,
            -- BUI-1242: a SLAB row's pre-widening band top, the number its
            -- max_bid rides. `high` is the published band, widened +/-15%,
            -- so it must not be the bid basis. NULL on raw rows and on slab
            -- rows priced before BUI-1242 (whose `high` is unwidened).
            bid_high           REAL,
            updated_at         TEXT,
            UNIQUE(comic_id, grade, certifier, label)
        )
    """)
    conn.execute("""
        CREATE TABLE bid_fmvs (
            bid_id      INTEGER NOT NULL REFERENCES bids(id) ON DELETE CASCADE,
            fmv_id      INTEGER NOT NULL REFERENCES fmv(id) ON DELETE CASCADE,
            is_primary  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (bid_id, fmv_id)
        )
    """)

    insert_cols = ", ".join(cols)
    placeholders = ", ".join("?" for _ in cols)
    for f in saved_fmv:
        conn.execute(
            f"INSERT INTO fmv ({insert_cols}) VALUES ({placeholders})",
            tuple(f[c] for c in cols),
        )
    for bf in saved_bid_fmvs:
        conn.execute(
            "INSERT OR IGNORE INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, ?)",
            (bf["bid_id"], bf["fmv_id"], bf["is_primary"]),
        )
    # Restore the bids.fmv_id values the SET NULL cascade wiped on DROP.
    for b in saved_bid_fmv_id:
        conn.execute("UPDATE bids SET fmv_id = ? WHERE id = ?", (b["fmv_id"], b["id"]))

    # The DROP took both tables' indexes with them, and `create_tables`'
    # own index block for them already ran (it sits above the migration
    # calls), so they are recreated here or not at all.
    #
    # `idx_fmv_comic` is replaced by a NEW name, per the
    # `_migrate_lowercase_title_indexes` rule: its DEFINITION changes
    # (`fmv(comic_id)` → `fmv(comic_id, certifier, label)`, so a per-book
    # lookup can narrow to one market), and `CREATE INDEX IF NOT EXISTS`
    # under the old name would be a silent no-op on a DB that still has the
    # old shape. `idx_bid_fmvs_bid` keeps its name because its definition is
    # unchanged — there is nothing for the old name to shadow.
    conn.execute("DROP INDEX IF EXISTS idx_fmv_comic")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fmv_comic_cert "
        "ON fmv(comic_id, certifier, label)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bid_fmvs_bid ON bid_fmvs(bid_id)")

    _clear_migration_marker(conn, marker)

    logger.info(
        "%s complete: %d fmv, %d bid_fmvs, %d bids.fmv_id restored",
        what, len(saved_fmv), len(saved_bid_fmvs), len(saved_bid_fmv_id),
    )


def _migrate_add_fmv_pricing_basis_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `pricing_basis` column to fmv if absent (BUI-924).

    Additive and idempotent, same PRAGMA guard as every other additive
    migration here. The rebuild above already creates the column, so this is
    a no-op on any DB it touched; it exists for the version-skew case where
    `certifier` is present but `pricing_basis` somehow is not.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv)")}
    if cols and "pricing_basis" not in cols:
        conn.execute(
            "ALTER TABLE fmv ADD COLUMN pricing_basis TEXT "
            f"CHECK(pricing_basis IN ({_fmv_pricing_bases_sql}) "
            "OR pricing_basis IS NULL)"
        )


def _migrate_add_fmv_ceiling_cap_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `ceiling_cap` column to fmv if absent (BUI-1028).

    Additive and idempotent, same PRAGMA guard as every other additive
    migration here. Existing rows get NULL, which is exactly "no cap".
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv)")}
    if cols and "ceiling_cap" not in cols:
        conn.execute(
            "ALTER TABLE fmv ADD COLUMN ceiling_cap REAL "
            "CHECK(ceiling_cap IS NULL OR ceiling_cap > 0)"
        )


def _migrate_add_fmv_median_bid_tier_columns(conn: sqlite3.Connection) -> None:
    """Add the nullable `median` and `bid_tier` columns to fmv if absent
    (BUI-1219).

    Additive and idempotent, same PRAGMA guard as every other additive
    migration here. Existing rows get NULL in both, which is exactly "price
    this row's cap the pre-BUI-1219 way (factor x high)" until it is
    re-priced. No backfill: the notes tokens carry no median.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv)")}
    if cols and "median" not in cols:
        conn.execute("ALTER TABLE fmv ADD COLUMN median REAL")
    if cols and "bid_tier" not in cols:
        conn.execute("ALTER TABLE fmv ADD COLUMN bid_tier TEXT")


def _migrate_add_fmv_bid_high_column(conn: sqlite3.Connection) -> None:
    """Add the nullable `bid_high` column to fmv if absent (BUI-1242).

    Additive and idempotent, same PRAGMA guard as every other additive
    migration here. Existing rows get NULL, which every reader takes as "bid
    off `high`" — correct for them, since nothing before BUI-1242 widened it.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv)")}
    if cols and "bid_high" not in cols:
        conn.execute("ALTER TABLE fmv ADD COLUMN bid_high REAL")


def _migrate_backfill_fmv_pricing_basis(conn: sqlite3.Connection) -> None:
    """One-time backfill of `fmv.pricing_basis` from the notes tokens (BUI-924).

    Marker-gated rather than `WHERE pricing_basis IS NULL` alone, for the same
    reason `_migrate_backfill_fmv_provenance` is: this is a ONE-TIME
    translation of the old convention, so an operator who corrects a row by
    hand afterwards does not have the correction silently re-derived away on
    the next server restart.

    Matched in Python via the shared `derive_pricing_basis`, never a SQL LIKE
    approximation of it, so the backfill and the live upsert path cannot
    disagree about what a token means.

    IMPORTANT: raw conn.execute() only — no conn.commit(). Runs inside the
    host's per-plugin SAVEPOINT.
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state WHERE migration='backfill_fmv_pricing_basis'"
    ).fetchone()
    if row is not None:
        return

    counts: dict[str, int] = {}
    for r in conn.execute(
        "SELECT id, notes FROM fmv WHERE pricing_basis IS NULL"
    ).fetchall():
        basis = derive_pricing_basis(r["notes"])
        conn.execute(
            "UPDATE fmv SET pricing_basis=? WHERE id=?", (basis, r["id"])
        )
        counts[basis] = counts.get(basis, 0) + 1
    if counts:
        logger.info("_migrate_backfill_fmv_pricing_basis: %s", counts)
    _set_migration_marker(conn, "backfill_fmv_pricing_basis")


_FMV_PRICING_BASIS_CHECK_RE = re.compile(
    r"CHECK\s*\(\s*pricing_basis\s+IN\s*\(([^)]*)\)", re.IGNORECASE)


def _migrate_fmv_pricing_basis_check(conn: sqlite3.Connection) -> None:
    """Widen `fmv.pricing_basis`'s CHECK to the current vocabulary (BUI-952).

    A CHECK constraint is frozen into the stored schema at CREATE time, and
    SQLite cannot alter one in place. So adding a value to FMV_PRICING_BASES
    changes what `create_tables` writes on a FRESH database and changes nothing
    at all on the Mac Mini's — where the constraint still reads the four values
    it was created with. The first `lone_sale` upsert against that DB raises
    IntegrityError several frames below `upsert_fmv`'s own vocabulary check,
    and the server discards the whole row: a priced four-figure slab stored
    nowhere, which is the BUI-593 failure mode (the fetch succeeded and the
    WRITE failed) with a schema constraint in place of a validator.

    The gate reads the CONSTRAINT, not a migration marker or a column list,
    because the constraint is the thing that has to be true. A DB whose CHECK
    already names every current basis — a fresh one, or one this has already
    run on — is left alone, so this stays idempotent across restarts without
    needing a "done" marker of its own.

    IMPORTANT: raw conn.execute() only — no conn.commit(). Runs inside the
    host's per-plugin SAVEPOINT.
    """
    _assert_no_migration_marker(conn, "fmv_pricing_basis_check")

    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='fmv'"
    ).fetchone()
    if row is None or not row["sql"]:
        return
    m = _FMV_PRICING_BASIS_CHECK_RE.search(row["sql"])
    if m is None:
        # No column, or a column carrying no CHECK at all. Either way there is
        # no constraint to widen and nothing can reject a new basis value, so
        # a rebuild would buy nothing and cost a DROP of the money table.
        return
    stored = {v.strip().strip("'\"") for v in m.group(1).split(",") if v.strip()}
    if stored == set(FMV_PRICING_BASES):
        return

    logger.info(
        "fmv pricing_basis CHECK widen: stored=%s current=%s",
        sorted(stored), sorted(FMV_PRICING_BASES),
    )
    _rebuild_fmv_table(conn, marker="fmv_pricing_basis_check",
                       what="fmv pricing_basis CHECK widen")


def _migrate_add_comps_certifier_columns(conn: sqlite3.Connection) -> None:
    """Add certifier/label/page_quality to comps if absent (BUI-924).

    Purely additive — `idx_comps_identity` is unchanged, since `pool` already
    separates raw from slab — so this needs none of the rebuild machinery
    `fmv` required. Each column is checked independently (SQLite errors on a
    duplicate ADD COLUMN), and each carries the NOT NULL default that makes
    every pre-existing row an explicit raw/unknown rather than a NULL.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(comps)")}
    if not cols:
        return
    if "certifier" not in cols:
        conn.execute(
            "ALTER TABLE comps ADD COLUMN certifier TEXT NOT NULL DEFAULT 'none' "
            f"CHECK(certifier IN ({_fmv_certifiers_sql}))"
        )
    if "label" not in cols:
        conn.execute(
            "ALTER TABLE comps ADD COLUMN label TEXT NOT NULL DEFAULT 'universal' "
            f"CHECK(label IN ({_fmv_labels_sql}))"
        )
    if "page_quality" not in cols:
        conn.execute(
            "ALTER TABLE comps ADD COLUMN page_quality TEXT NOT NULL "
            "DEFAULT 'unknown' "
            f"CHECK(page_quality IN ({_comp_page_qualities_sql}))"
        )


def _migrate_add_comps_exclusion_columns(conn: sqlite3.Connection) -> None:
    """Add excluded_code/excluded_at to comps if absent (BUI-947).

    The same PRAGMA-guarded, purely additive ALTER as
    `_migrate_add_comps_certifier_columns` above, and idempotent for the same
    reason: SQLite errors on a duplicate ADD COLUMN, so each column is checked
    independently rather than the pair being checked as a unit (a DB that
    somehow has one and not the other still converges).

    NULLABLE and with no DEFAULT, which is the opposite choice from the
    certifier trio's explicit sentinels — and deliberately so. There, NULL and
    'none' were two different facts that had to be told apart. Here there is
    exactly one pre-existing state: no row has ever been stamped, because
    nothing could stamp one. NULL says that, and no backfill is needed or
    wanted.

    A DB whose `comps` table does not exist yet (`cols` empty) is left alone —
    `create_tables`' own CREATE literal already carries both columns, so a
    fresh install never reaches this.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(comps)")}
    if not cols:
        return
    if "excluded_code" not in cols:
        conn.execute("ALTER TABLE comps ADD COLUMN excluded_code TEXT")
    if "excluded_at" not in cols:
        conn.execute("ALTER TABLE comps ADD COLUMN excluded_at TEXT")


def _migrate_add_comps_best_offer_column(conn: sqlite3.Connection) -> None:
    """Add comps.best_offer if absent (BUI-1234).

    The provider's best-offer badge: 1, 0, or NULL when no provider reported
    it (SerpApi rows and every row stored before this column). Nullable with
    no backfill, the same reasoning as `excluded_code`: NULL states the truth
    for every pre-existing row. `upsert_comps` fills a NULL on the next
    sighting of the same listing. `fmv_math.graded_pool` reads a 1 as "this
    price is the asking price" and scales it to the accepted basis.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(comps)")}
    if cols and "best_offer" not in cols:
        conn.execute("ALTER TABLE comps ADD COLUMN best_offer INTEGER")


def _migrate_add_comps_seller_shipping_columns(conn: sqlite3.Connection) -> None:
    """Add comps.seller and comps.shipping if absent (BUI-1480).

    The seller's eBay username and the buyer-paid shipping cost (USD, 0.0 for
    free shipping) from the sold-comps response. Nullable with no backfill:
    NULL means "never reported", the truth for every older row and every
    provider that does not send them. `upsert_comps` fills a NULL on the next
    sighting of the same listing. Stored for the seller-trust study only;
    nothing in pricing reads either column.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(comps)")}
    if cols and "seller" not in cols:
        conn.execute("ALTER TABLE comps ADD COLUMN seller TEXT")
    if cols and "shipping" not in cols:
        conn.execute("ALTER TABLE comps ADD COLUMN shipping REAL")


def _migrate_backfill_comps_certifier(conn: sqlite3.Connection) -> None:
    """One-time backfill of `comps.certifier` on existing slab rows (BUI-924).

    Every pre-existing comp lands on the 'none' (raw) default from the ALTER,
    which is correct for `pool='raw'` and wrong for `pool='slab'` — a slab
    comp is certified by definition. The grader is recoverable from the
    listing title, which is the only place it was ever recorded.

    Unparseable slab rows become `other`, NOT `none`: "we could not read which
    grader" and "this is a raw copy" are different facts, and collapsing them
    would silently feed slab prices into a raw pool later.

    Marker-gated (one-time) and matched in Python against the shared regex,
    for the same two reasons `_migrate_backfill_fmv_pricing_basis` above is.
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state WHERE migration='backfill_comps_certifier'"
    ).fetchone()
    if row is not None:
        return

    counts: dict[str, int] = {}
    for r in conn.execute(
        "SELECT id, title FROM comps WHERE pool='slab' AND certifier='none'"
    ).fetchall():
        match = _COMPS_SLAB_CERTIFIER_RE.search(r["title"] or "")
        certifier = match.group(1).lower() if match else "other"
        conn.execute(
            "UPDATE comps SET certifier=? WHERE id=?", (certifier, r["id"])
        )
        counts[certifier] = counts.get(certifier, 0) + 1
    if counts:
        logger.info("_migrate_backfill_comps_certifier: %s", counts)
    _set_migration_marker(conn, "backfill_comps_certifier")


def _migrate_restamp_comps_certifier_bui997(conn: sqlite3.Connection) -> None:
    """One-time restamp of `comps.certifier` for slab rows v1 never saw (BUI-997).

    BUI-993 (PR #595) fixed the writer: an `include_graded` slab comp reached
    `upsert_comps` with no certifier key and was stored as `certifier='none'`
    — wrong for a `pool='slab'` row by definition (see `_COMPS_SLAB_CERTIFIER_RE`
    above). `upsert_comps` keeps the FIRST answer on a re-observe (KTD4), and
    no endpoint ever rewrites `certifier`, so those rows stay wrong forever
    without a migration. `_migrate_backfill_comps_certifier` (BUI-924, just
    above) already ran its one-time pass on the Mac Mini before the BUI-993
    bug started writing `none` rows, so its marker is set and it will never
    fire again on the very rows this ticket is about — hence a second,
    independently-marked one-time pass rather than clearing v1's marker
    (which would also re-run v1's own `other` fallback over anything a human
    has since touched).

    Deliberately narrower than v1: a row whose title names neither grader is
    left at `certifier='none'` rather than stamped `other`. v1's `other`
    fallback was correct for its own scope (every `pool='slab'` row existed
    only because the writer had already classified it as a slab), but here
    the input set is differently contaminated — BUI-997's done-when is only
    "every slab comp whose title names CGC or CBCS carries that certifier";
    inventing `other` for the rest would overreach past what evidence
    actually supports for this batch, and a fresh `none` slab row remains
    visibly wrong (rather than silently plausible) for a future pass to find.

    Not a collision risk: `idx_comps_identity` is
    `(provider, product_id, COALESCE(comic_id, -1), pool)` — `certifier` is
    not part of the key (see the comment on that index), so restamping one
    row's certifier can never collide with another row already stamped the
    same way.
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state "
        "WHERE migration='restamp_comps_certifier_bui997'"
    ).fetchone()
    if row is not None:
        return

    counts: dict[str, int] = {}
    unmatched = 0
    for r in conn.execute(
        "SELECT id, title FROM comps WHERE pool='slab' AND certifier='none'"
    ).fetchall():
        match = _COMPS_SLAB_CERTIFIER_RE.search(r["title"] or "")
        if match is None:
            unmatched += 1
            continue
        certifier = match.group(1).lower()
        conn.execute(
            "UPDATE comps SET certifier=? WHERE id=?", (certifier, r["id"])
        )
        counts[certifier] = counts.get(certifier, 0) + 1
    if counts or unmatched:
        logger.info(
            "_migrate_restamp_comps_certifier_bui997: restamped=%s "
            "left_unmatched_as_none=%d", counts, unmatched
        )
    _set_migration_marker(conn, "restamp_comps_certifier_bui997")


def _migrate_add_fmv_history_certifier_columns(conn: sqlite3.Connection) -> None:
    """Add certifier/label to fmv_history if absent (BUI-924).

    Additive, same guard as the comps columns above. Existing history rows all
    predate slab support, so the raw sentinel defaults are the true answer for
    every one of them — no backfill is needed or wanted.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(fmv_history)")}
    if not cols:
        return
    if "certifier" not in cols:
        conn.execute(
            "ALTER TABLE fmv_history ADD COLUMN certifier TEXT NOT NULL "
            f"DEFAULT 'none' CHECK(certifier IN ({_fmv_certifiers_sql}))"
        )
    if "label" not in cols:
        conn.execute(
            "ALTER TABLE fmv_history ADD COLUMN label TEXT NOT NULL "
            f"DEFAULT 'universal' CHECK(label IN ({_fmv_labels_sql}))"
        )


# ---------------------------------------------------------------------------
# One-time data migration: collapse legacy comics table into comics+fmv+bid_fmvs
# ---------------------------------------------------------------------------


def _migrate_fmv_split(conn: sqlite3.Connection) -> None:
    """Idempotent migration from the legacy monolithic comics schema.

    Gate: if comics.grade column is absent (already migrated or fresh DB),
    return immediately — with one exception: if comics_old also exists, that
    indicates a crash mid-rebuild and we raise to prevent silent data loss.

    IMPORTANT: Uses raw conn.execute() SQL only. Never calls CRUD helpers
    (upsert_fmv, upsert_comic, link_fmv_to_bid) — those call conn.commit()
    which would destroy the host's SAVEPOINT and make rollback impossible.
    """
    # Check marker before the gate: a crash after DROP TABLE comics_old leaves
    # the schema looking already-migrated (no grade col, no comics_old), so the
    # gate would return early and hide the incomplete fmv/bid_fmvs restore.
    _assert_no_migration_marker(conn, "fmv_split")

    cols = {row[1] for row in conn.execute("PRAGMA table_info(comics)")}
    if "grade" not in cols:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "comics_old" in tables:
            raise RuntimeError(
                "DB in crashed mid-migration state: comics_old exists but comics "
                "has no grade column — manual recovery required before server start"
            )
        return

    logger.info("fmv-split migration: starting")

    # Step 1: Select survivor comics per (title, issue, year) group.
    # Priority: locg_id NOT NULL > fmv_low NOT NULL > newest fmv_updated_at > lowest id.
    survivors = conn.execute("""
        SELECT c.id, c.title, c.issue, c.year, c.locg_id, c.locg_variant_id, c.created_at
        FROM comics c
        INNER JOIN (
            SELECT
                title, issue, year,
                COALESCE(
                    MIN(CASE WHEN locg_id IS NOT NULL THEN id END),
                    MIN(CASE WHEN fmv_low IS NOT NULL THEN id END),
                    MIN(CASE WHEN fmv_updated_at IS NOT NULL THEN id END),
                    MIN(id)
                ) AS survivor_id
            FROM comics
            GROUP BY title, issue, year
        ) grp ON c.id = grp.survivor_id
    """).fetchall()

    survivor_ids = [r["id"] for r in survivors]
    # Build O(n) mapping from legacy comic_id to survivor_id for the same (title, issue, year)
    survivor_key_map = {(s["title"], s["issue"], s["year"]): s["id"] for s in survivors}
    id_to_survivor: dict[int, int] = {s["id"]: s["id"] for s in survivors}

    all_comics = conn.execute(
        "SELECT id, title, issue, year FROM comics"
    ).fetchall()
    for c in all_comics:
        if c["id"] not in id_to_survivor:
            id_to_survivor[c["id"]] = survivor_key_map[(c["title"], c["issue"], c["year"])]

    # Step 2: Manufacture fmv rows for each legacy (survivor_id, grade) pair.
    legacy_rows = conn.execute(
        "SELECT id, grade, fmv_low, fmv_high, fmv_comps, fmv_confidence, fmv_notes "
        "FROM comics WHERE grade IS NOT NULL"
    ).fetchall()

    fmv_inserted = 0
    # (survivor_id, grade) -> fmv_id lookup built as we insert
    fmv_lookup: dict[tuple[int, float], int] = {}

    for row in legacy_rows:
        survivor_id = id_to_survivor.get(row["id"], row["id"])
        grade = row["grade"]
        key = (survivor_id, grade)

        # Check if fmv row already exists (shouldn't on first run, but be safe)
        existing = conn.execute(
            "SELECT id, low FROM fmv WHERE comic_id=? AND grade=?",
            (survivor_id, grade),
        ).fetchone()

        if existing is None:
            now = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                """
                INSERT INTO fmv (comic_id, grade, low, high, comps, confidence, notes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (survivor_id, grade, row["fmv_low"], row["fmv_high"],
                 row["fmv_comps"], row["fmv_confidence"], row["fmv_notes"],
                 now if row["fmv_low"] is not None else None),
            )
            fmv_lookup[key] = cur.lastrowid  # type: ignore[assignment]  # INSERT always yields int lastrowid
            fmv_inserted += 1
        else:
            fmv_id = existing["id"]
            if existing["low"] is None and row["fmv_low"] is not None:
                # Losing row has FMV data; take it and merge notes
                existing_notes = conn.execute(
                    "SELECT notes FROM fmv WHERE id=?", (fmv_id,)
                ).fetchone()["notes"]
                merged_notes = (
                    f"[merged from legacy comic_id={row['id']}] "
                    + (existing_notes or "")
                ).strip()
                conn.execute(
                    """
                    UPDATE fmv SET low=?, high=?, comps=?, confidence=?, notes=?
                    WHERE id=?
                    """,
                    (row["fmv_low"], row["fmv_high"], row["fmv_comps"],
                     row["fmv_confidence"], merged_notes, fmv_id),
                )
            fmv_lookup[key] = fmv_id

    # Step 3: Repoint bids.fmv_id from comic_id+grade to fmv_id.
    bids_linked = 0
    bid_rows = conn.execute(
        "SELECT b.id AS bid_id, b.comic_id, c.grade "
        "FROM bids b "
        "JOIN comics c ON c.id = b.comic_id "
        "WHERE b.comic_id IS NOT NULL"
    ).fetchall()

    for b in bid_rows:
        survivor_id = id_to_survivor.get(b["comic_id"], b["comic_id"])
        grade = b["grade"]
        if grade is None:
            continue
        fmv_id = fmv_lookup.get((survivor_id, grade))
        if fmv_id is not None:
            conn.execute("UPDATE bids SET fmv_id=? WHERE id=?", (fmv_id, b["bid_id"]))
            bids_linked += 1

    # Step 4: Migrate bid_comics -> bid_fmvs (only if bid_comics exists).
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    junction_inserted = 0
    junction_skipped = 0

    if "bid_comics" in tables:
        bc_rows = conn.execute(
            "SELECT bc.bid_id, bc.comic_id, bc.is_primary, c.grade "
            "FROM bid_comics bc "
            "JOIN comics c ON c.id = bc.comic_id"
        ).fetchall()

        for bc in bc_rows:
            survivor_id = id_to_survivor.get(bc["comic_id"], bc["comic_id"])
            grade = bc["grade"]
            if grade is None:
                junction_skipped += 1
                continue
            fmv_id = fmv_lookup.get((survivor_id, grade))
            if fmv_id is None:
                junction_skipped += 1
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, ?)",
                (bc["bid_id"], fmv_id, bc["is_primary"]),
            )
            junction_inserted += cur.rowcount

        # Step 5: Drop bid_comics (removes FK blocking non-survivor delete).
        conn.execute("DROP TABLE bid_comics")

    # Step 6: Delete non-survivor comics rows.
    if any(sid is None for sid in survivor_ids):
        raise RuntimeError(
            "survivor_ids contains None — sqlite3.Row row_factory misconfiguration"
        )
    if survivor_ids:
        placeholders = ",".join("?" * len(survivor_ids))
        conn.execute(
            f"DELETE FROM comics WHERE id NOT IN ({placeholders})", survivor_ids
        )

    # Step 7: Rebuild comics table via Python-memory approach.
    # SQLite 3.26+ updates FK references on RENAME, so DROP TABLE comics_old
    # would fail if fmv rows exist (FK follows the rename). Solution: save
    # fmv and bid_fmvs to Python memory, drop them, rebuild comics, restore.
    # Write crash marker before first DROP so a crash mid-restore is detectable
    # on next startup (the gate would otherwise return early on the clean schema).
    _set_migration_marker(conn, "fmv_split")
    saved_fmv = conn.execute(
        "SELECT id, comic_id, grade, low, high, comps, confidence, notes, updated_at FROM fmv"
    ).fetchall()
    saved_bid_fmvs = conn.execute(
        "SELECT bid_id, fmv_id, is_primary FROM bid_fmvs"
    ).fetchall()

    conn.execute("DROP TABLE bid_fmvs")
    conn.execute("DROP TABLE fmv")
    conn.execute("ALTER TABLE comics RENAME TO comics_old")
    conn.execute("""
        CREATE TABLE comics (
            id              INTEGER PRIMARY KEY,
            title           TEXT NOT NULL,
            issue           TEXT NOT NULL,
            year            INTEGER NOT NULL,
            locg_id         INTEGER,
            locg_variant_id INTEGER,
            created_at      TEXT DEFAULT (datetime('now')),
            UNIQUE(title, issue, year)
        )
    """)
    conn.execute("""
        INSERT INTO comics (id, title, issue, year, locg_id, locg_variant_id, created_at)
        SELECT id, title, issue, year, locg_id, locg_variant_id, created_at
        FROM comics_old
    """)
    conn.execute("DROP TABLE comics_old")

    # Recreate fmv and bid_fmvs with full FK constraints.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fmv (
            id          INTEGER PRIMARY KEY,
            comic_id    INTEGER NOT NULL REFERENCES comics(id) ON DELETE CASCADE,
            grade       REAL NOT NULL,
            low         REAL,
            high        REAL,
            comps       INTEGER,
            confidence  TEXT CHECK(confidence IN ('high', 'medium', 'low') OR confidence IS NULL),
            notes       TEXT,
            updated_at  TEXT,
            UNIQUE(comic_id, grade)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bid_fmvs (
            bid_id      INTEGER NOT NULL REFERENCES bids(id) ON DELETE CASCADE,
            fmv_id      INTEGER NOT NULL REFERENCES fmv(id) ON DELETE CASCADE,
            is_primary  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (bid_id, fmv_id)
        )
    """)

    # Restore fmv rows preserving original ids.
    for f in saved_fmv:
        conn.execute(
            """
            INSERT INTO fmv (id, comic_id, grade, low, high, comps, confidence, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (f["id"], f["comic_id"], f["grade"], f["low"], f["high"],
             f["comps"], f["confidence"], f["notes"], f["updated_at"]),
        )

    # Restore bid_fmvs rows.
    for bf in saved_bid_fmvs:
        conn.execute(
            "INSERT OR IGNORE INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, ?)",
            (bf["bid_id"], bf["fmv_id"], bf["is_primary"]),
        )

    conn.execute("CREATE INDEX IF NOT EXISTS idx_fmv_comic ON fmv(comic_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bid_fmvs_bid ON bid_fmvs(bid_id)")

    _clear_migration_marker(conn, "fmv_split")

    logger.info(
        "fmv-split migration complete: survivors=%d fmv_inserted=%d "
        "bids_linked=%d junction_inserted=%d junction_skipped=%d",
        len(survivor_ids), fmv_inserted, bids_linked, junction_inserted, junction_skipped,
    )


# ---------------------------------------------------------------------------
# One-time migration: drop comics.year NOT NULL (PER-98)
# ---------------------------------------------------------------------------


def _migrate_year_nullable(conn: sqlite3.Connection) -> None:
    """Make comics.year nullable + swap the UNIQUE(title, issue, year) constraint
    for two partial unique indexes (see create_tables).

    Gate: if comics.year is already nullable, return immediately. Detected via
    PRAGMA table_info — when notnull=0 on the year column.

    IMPORTANT: Uses raw conn.execute() SQL only. Never calls CRUD helpers
    (upsert_fmv, upsert_comic, link_fmv_to_bid) — those call conn.commit()
    which would destroy the host's SAVEPOINT and make rollback impossible.

    Pattern: Python-memory rebuild (per docs/solutions/database-issues/
    sqlite-fk-rename-savepoint-pragma-2026-05-19.md). SQLite 3.26+ rewrites
    FK references on RENAME, so fmv rows would block DROP TABLE comics_old.
    Save FK children to Python memory first, drop them, rebuild, restore.
    """
    # Check marker before the gate: a crash after DROP TABLE comics_old leaves
    # year already nullable, so the gate would return early and hide the
    # incomplete fmv/bid_fmvs restore.
    _assert_no_migration_marker(conn, "year_nullable")

    year_col = next(
        (row for row in conn.execute("PRAGMA table_info(comics)") if row[1] == "year"),
        None,
    )
    if year_col is None:
        # No comics table yet — create_tables made it from scratch with the
        # nullable schema. Nothing to migrate.
        return
    if year_col[3] == 0:
        # year is already nullable. Migration done (or fresh install). Bail.
        return

    logger.info("year-nullable migration: starting")

    # Only carry rows that survive a JOIN against the live parents. CASCADE
    # deletes can be bypassed by sqlite3 CLI sessions that didn't opt into
    # PRAGMA foreign_keys=ON (default OFF), leaving orphan junction rows that
    # would fail FK enforcement when re-inserted.
    saved_fmv = conn.execute(
        """
        SELECT f.id, f.comic_id, f.grade, f.low, f.high, f.comps, f.confidence, f.notes, f.updated_at
        FROM fmv f
        JOIN comics c ON c.id = f.comic_id
        """
    ).fetchall()
    saved_bid_fmvs = conn.execute(
        """
        SELECT bf.bid_id, bf.fmv_id, bf.is_primary
        FROM bid_fmvs bf
        JOIN fmv f ON f.id = bf.fmv_id
        JOIN bids b ON b.id = bf.bid_id
        """
    ).fetchall()
    # bids.fmv_id is declared REFERENCES fmv(id) ON DELETE SET NULL. Dropping
    # the fmv table fires that cascade and nulls every bid's primary fmv link.
    # Save current values so we can restore the column after the rebuild.
    saved_bid_fmv_id = conn.execute(
        "SELECT b.id, b.fmv_id FROM bids b "
        "JOIN fmv f ON f.id = b.fmv_id WHERE b.fmv_id IS NOT NULL"
    ).fetchall()

    # Write crash marker before first DROP so a crash mid-restore is detectable
    # on next startup (the gate would otherwise return early on the nullable schema).
    _set_migration_marker(conn, "year_nullable")

    conn.execute("DROP TABLE bid_fmvs")
    conn.execute("DROP TABLE fmv")
    conn.execute("ALTER TABLE comics RENAME TO comics_old")
    conn.execute("""
        CREATE TABLE comics (
            id              INTEGER PRIMARY KEY,
            title           TEXT NOT NULL,
            issue           TEXT NOT NULL,
            year            INTEGER,
            locg_id         INTEGER,
            locg_variant_id INTEGER,
            created_at      TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute("""
        INSERT INTO comics (id, title, issue, year, locg_id, locg_variant_id, created_at)
        SELECT id, title, issue, year, locg_id, locg_variant_id, created_at
        FROM comics_old
    """)
    conn.execute("DROP TABLE comics_old")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comics_tiy "
        "ON comics(title, issue, year) WHERE year IS NOT NULL"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comics_ti_nullyear "
        "ON comics(title, issue) WHERE year IS NULL"
    )

    # Recreate FK children with full constraints, restore from memory.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fmv (
            id          INTEGER PRIMARY KEY,
            comic_id    INTEGER NOT NULL REFERENCES comics(id) ON DELETE CASCADE,
            grade       REAL NOT NULL,
            low         REAL,
            high        REAL,
            comps       INTEGER,
            confidence  TEXT CHECK(confidence IN ('high', 'medium', 'low') OR confidence IS NULL),
            notes       TEXT,
            updated_at  TEXT,
            UNIQUE(comic_id, grade)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bid_fmvs (
            bid_id      INTEGER NOT NULL REFERENCES bids(id) ON DELETE CASCADE,
            fmv_id      INTEGER NOT NULL REFERENCES fmv(id) ON DELETE CASCADE,
            is_primary  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (bid_id, fmv_id)
        )
    """)
    for f in saved_fmv:
        conn.execute(
            """
            INSERT INTO fmv (id, comic_id, grade, low, high, comps, confidence, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (f["id"], f["comic_id"], f["grade"], f["low"], f["high"],
             f["comps"], f["confidence"], f["notes"], f["updated_at"]),
        )
    for bf in saved_bid_fmvs:
        conn.execute(
            "INSERT OR IGNORE INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, ?)",
            (bf["bid_id"], bf["fmv_id"], bf["is_primary"]),
        )
    # Restore bids.fmv_id values that the SET NULL cascade wiped when fmv dropped.
    for b in saved_bid_fmv_id:
        conn.execute("UPDATE bids SET fmv_id = ? WHERE id = ?", (b["fmv_id"], b["id"]))

    conn.execute("CREATE INDEX IF NOT EXISTS idx_fmv_comic ON fmv(comic_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bid_fmvs_bid ON bid_fmvs(bid_id)")

    _clear_migration_marker(conn, "year_nullable")

    logger.info(
        "year-nullable migration complete: %d fmv, %d bid_fmvs, %d bids.fmv_id restored",
        len(saved_fmv), len(saved_bid_fmvs), len(saved_bid_fmv_id),
    )


# ---------------------------------------------------------------------------
# One-time data migration: sweep ALL-CAPS yearless orphans created pre-PER-123
# ---------------------------------------------------------------------------


def _find_yearless_orphans(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Yearless comics rows that have a yeared sibling (same title/issue/variant).

    `variant` is row identity (BUI-28): a yearless Newsstand copy is not an
    orphan of the base edition (BUI-1607). Blank and NULL both mean the base
    edition, as in the unique indexes.

    Shared SELECT for the one-time ALL-CAPS migration and the on-demand
    orphan sweep; both merge these rows into their yeared sibling and delete
    the yearless stub, but differ in dry-run/commit handling.
    """
    return conn.execute(
        """
        SELECT
            c.id   AS yearless_id,
            c.title,
            c.issue,
            (SELECT id FROM comics
             WHERE LOWER(title)=LOWER(c.title) AND issue=c.issue AND year IS NOT NULL
               AND COALESCE(variant,'')=COALESCE(c.variant,'')
             ORDER BY (locg_id IS NULL), id LIMIT 1) AS yeared_id
        FROM comics c
        WHERE c.year IS NULL
          AND EXISTS (
              SELECT 1 FROM comics
              WHERE LOWER(title)=LOWER(c.title) AND issue=c.issue AND year IS NOT NULL
                AND COALESCE(variant,'')=COALESCE(c.variant,'')
          )
        """
    ).fetchall()


def _migrate_sweep_allcaps_orphans(conn: sqlite3.Connection) -> None:
    """Merge ALL-CAPS yearless orphan comics into their yeared siblings exactly once.

    Cleans up stubs created before PER-123 added case-insensitive title matching.
    Gate: migration_state row 'sweep_allcaps_orphans' present → already ran.

    IMPORTANT: Uses raw conn.execute() only — no conn.commit(). Called from
    create_tables() which runs inside the host's per-plugin SAVEPOINT; calling
    conn.commit() here would destroy it (same constraint as _migrate_fmv_split
    and _migrate_year_nullable).
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state WHERE migration='sweep_allcaps_orphans'"
    ).fetchone()
    if row is not None:
        return

    orphans = _find_yearless_orphans(conn)

    merged = []
    for orphan in orphans:
        if _merge_yearless_into_yeared(
                conn, orphan["yearless_id"], orphan["yeared_id"]):
            continue
        conn.execute("DELETE FROM comics WHERE id=?", (orphan["yearless_id"],))
        merged.append((orphan["title"], orphan["issue"]))

    if merged:
        logger.info(
            "_migrate_sweep_allcaps_orphans: merged %d orphan(s): %s",
            len(merged), merged,
        )
    _set_migration_marker(conn, "sweep_allcaps_orphans")


# ---------------------------------------------------------------------------
# One-time schema migration: LOWER(title) expression unique indexes (PER-120)
# ---------------------------------------------------------------------------


def _migrate_lowercase_title_indexes(conn: sqlite3.Connection) -> None:
    """Replace case-sensitive partial unique indexes with LOWER(title), variant-aware ones.

    Old: ON comics(title, issue, year) / ON comics(title, issue)
    New: ON comics(LOWER(title), issue, year, COALESCE(variant,'')) /
         ON comics(LOWER(title), issue, COALESCE(variant,''))   (BUI-28)

    Gate: migration_state row 'lowercase_title_indexes' present → already ran.
    (DBs that ran the pre-variant version of this migration are upgraded to the
    variant-aware indexes by the unconditional create/drop in create_tables.)

    IMPORTANT: Uses raw conn.execute() only — no conn.commit(). Called from
    create_tables() which runs inside the host's per-plugin SAVEPOINT. The index
    creation here happens in create_tables' autocommit window (before any
    migration marker INSERT opens a transaction) so the indexes survive a caller
    rollback.
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state WHERE migration='lowercase_title_indexes'"
    ).fetchone()
    if row is not None:
        return

    conn.execute("DROP INDEX IF EXISTS idx_comics_tiy")
    conn.execute("DROP INDEX IF EXISTS idx_comics_ti_nullyear")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comics_tiyv "
        "ON comics(LOWER(title), issue, year, COALESCE(variant,'')) WHERE year IS NOT NULL"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_comics_tiv_nullyear "
        "ON comics(LOWER(title), issue, COALESCE(variant,'')) WHERE year IS NULL"
    )
    _set_migration_marker(conn, "lowercase_title_indexes")


# ---------------------------------------------------------------------------
# Comic CRUD (identity-only)
# ---------------------------------------------------------------------------


def _strip_embedded_issue(title: str, issue: str) -> str:
    """Strip an embedded ``#<issue>`` (or a bare trailing issue token) from
    *title* when it duplicates the separate `issue` field.

    Server-side twin of `_strip_embedded_issue` in
    `apps/fmv/src/fmv_runner.py` (BUI-346/BUI-591) — kept duplicated rather
    than shared, same rationale as fmv_runner's own duplication note:
    apps/fmv is not a workspace member and does not import this plugin. The
    `(?<!\\d)` guard on the trailing-token strip prevents chewing into an
    unrelated longer number (e.g. issue="99" must not touch the "2099" in
    "X-Men 2099")."""
    issue_str = str(issue).strip() if issue else ""
    if not title or not issue_str:
        return title
    cleaned = re.sub(rf'#\s*{re.escape(issue_str)}\b', '', title, flags=re.IGNORECASE)
    cleaned = re.sub(rf'(?<!\d){re.escape(issue_str)}\s*$', '', cleaned.strip())
    return re.sub(r'\s+', ' ', cleaned).strip()


# --- BUI-599: signals that make the class-B truncation below DECLINE. -------
#
# Every one of these is matched ONLY against the text that follows a confirmed
# `#<own issue>` token — never against the series name that precedes it. That
# anchoring is what makes a vocabulary test safe here: BUI-596's rule.md warns
# that a whole-title vocabulary scan false-positives on genuine series names
# (its scan flags `DC Comics Presents` purely for containing "DC Comics"), and
# no series name can reach these patterns, because the series name is exactly
# the part that is kept and never examined.

# A multi-issue lot: `18,19,20,21,22 ...` or `... lot of 5 ...` (class D).
#
# BUI-625 widened both tests from "the text after a `#<issue>` token" to the
# WHOLE title, because the `#` is not part of the shape. The same lot listings
# appear hashless in `bids.ebay_title` on the live Mac Mini
# (`"Uncanny X-men  5,6,7,8,9  Bronze age lot of 5 Fine to VF"`), and a
# hashless lot tells exactly the same lie as a hashed one.
#
# Measured before widening (live DB, 2026-08-03, read-only): across the 666
# `comics` rows BOTH tests match ZERO rows, so no legitimate stored identity is
# affected; across the 641 raw listing titles in `bids.ebay_title` the pair
# matches 7, and all 7 are genuine multi-issue lots (`Full Run`,
# `1,2,3 Limited Series`, `Akira 1,2,3,4,5,6,7,8,9`). Precision 7/7, and 3 of
# those 7 are reachable only by the run test — `lot of N` alone misses a
# "Full Run" listing.
#
# The run test is keyed on the row's OWN issue number followed by a separator
# and another digit, so it inherits the same "the caller's own `issue` is
# duplicated into the title" signal the rest of this module trusts rather than
# scanning for any comma-digit anywhere. `(?<!\d)` is BUI-591's guard, for the
# same reason it exists there: issue="99" must not match inside "2099".
# `-` IS DELIBERATELY NOT A SEPARATOR HERE, and the reason is counter-intuitive
# enough to be worth freezing: a dash range (`#18-22`) really is a lot shape,
# and `apps/ebay/src/comic_identity.py`'s `_LOT_RE` — the older, incident-driven
# lot detector for this same input class (BUI-135/221/226-245/261) — does match
# it. Measuring the widening against `comics` alone says it is free: adding `-`
# flags 0 additional rows of 666, and 0 additional rows of BUI-596's frozen 173.
# Measuring it against the INPUT corpus says the opposite. `bids.ebay_title`
# holds ~100 single-issue listings in one seller's house format —
# `"X-Men   96 - 1st Moira MacTaggert VG/Fine Cond"` — where the issue is
# followed by a dash and the digit of a "1st appearance" note. Every one of
# those would be refused as a lot. The `comics` table looked safe only because
# its rows are already-normalized series names with no tail left to match.
#
# So the separator set stays punctuation that enumerates rather than separates
# prose. `apps/ebay` is not a workspace member (same barrier documented on
# `_strip_embedded_issue` above), so `_LOT_RE` cannot be imported; the dash
# range is a known, accepted gap rather than an oversight.
_LOT_SEPARATORS = r'[,/&+]'
_LOT_PHRASE_RE = re.compile(r'\blot\s+of\s+\d', re.IGNORECASE)

# An edition designation that belongs in the `variant` COLUMN (class C). The
# printing/facsimile members are not present in BUI-596's measured 60 class-B
# rows — they are here because a printing marker is a documented data-loss
# class in this repo (BUI-364/372/373), and the cost of listing one that never
# fires is zero while the cost of omitting one is a silent merge.
#
# THREE RELATED VOCABULARIES EXIST. None is reusable here, but a spelling added
# to one is usually worth adding to the others, and BUI-373 exists precisely
# because two printing-marker lists drifted and silently missed "2nd Ptg":
#
#   - `locg.commands._PRINTING_MARKER_RE` (packages/locg-cli) — the ONE
#     printing-marker detector for that package, and ordinal-aware where this
#     list is not. Importable (locg is a workspace dep) but scoped to LOCG
#     collection names, not eBay listing tails.
#   - `title_parser._EDITION_TAGS` (same package, next door) — deliberately NOT
#     reused: it is a listing-NOISE vocabulary for cleaning a series name, so
#     it also matches `wow`, `gem`, `beauty`, `rare` and every grade token.
#     Feeding it to the extractor below would make `Gem` an edition designation.
#   - `comic_identity.py` (apps/ebay) — freeform-title parsing, not importable.
_EDITION_WORDS = (
    r'variants?', r'virgin', r'newsstand', r'foil', r'incentive', r'cover',
    r'facsimile', r'reprint', r'printing', r'ptg',
)
_EDITION_WORDS_ALT = '|'.join(_EDITION_WORDS)
_VARIANT_DESIGNATION_RE = re.compile(
    rf'\b(?:{_EDITION_WORDS_ALT}|1:\d+)\b', re.IGNORECASE
)

# --- BUI-625: the class-C EXTRACTION rule. ---------------------------------
#
# `_VARIANT_DESIGNATION_RE` above answers "is there an edition designation in
# this tail?" — which is all a DECLINE needs. Moving the designation into the
# `variant` column needs a strictly harder answer: "where does the designation
# start and end?" On BUI-596's measured corpus that second question is only
# reliably answerable for one shape — a tail that is NOTHING BUT the
# designation, ending in the designation word:
#
#     "Absolute Flash #10 Nick Robles Cover"   -> variant "Nick Robles Cover"
#
# That is exactly the 8 rows rows.tsv classifies `C-variant-designation`. The
# other 21 tails that reach the class-C decline are class-B listing titles with
# a designation word buried mid-prose, and their span is NOT decidable:
#
#   - `"... McFarlane Newsstand X-men Spider-man FVF Beauty Wow"` — is the
#     designation `Newsstand` or `McFarlane Newsstand`? McFarlane is the
#     interior artist, a selling point, not part of the edition.
#   - `"WORLD'S FINEST # 200 - (VG+) -SUPERMAN/ROBIN-NEAL ADAMS COVER-..."` —
#     a 1971 book with exactly ONE cover. `NEAL ADAMS COVER` is a cover-artist
#     CREDIT, not a variant; extracting it would mint a phantom variant beside
#     the real base edition.
#   - `"Iron Man #125 Newsstand Variant (Marvel Comics August 1979) ..."` —
#     would yield `Newsstand Variant`, while the live table already stores that
#     designation as `Newsstand` (comics id 578 is `Iron Man` #124 1979
#     `Newsstand`). Same book, two spellings, two rows.
#
# So the rule below is SYNTACTIC, not a vocabulary judgement, and every clause
# exists to keep it on the safe side of the BUI-28 identity asymmetry:
#
#   * merging two distinct books into one row is UNRECOVERABLE — the row no
#     longer records which book it was;
#   * minting an extra variant row is recoverable — the base row is untouched
#     and still reachable.
#
# Therefore the extracted value is taken VERBATIM and never canonicalized.
# Canonicalizing (folding `Kirkham virgin variant` -> `Kirkham variant`, say)
# is the one transformation that could merge, and BUI-596's corpus holds that
# exact pair at the same (series, issue): rows 444 and 460 are
# `Amazing Spider-man` #25 `Rare Kirkham virgin variant` and
# `Rare Kirkham variant` — two genuinely different books one token apart.

# One name token: letters, with internal punctuation a person's or masthead's
# name can carry. No digits — that alone excludes every grade token (`NM-`,
# `FN/VF`), every `1:100` ratio, every `2nd Ptg`, every parenthesised
# publisher/date, and every enumerated lot run.
_EDITION_NAME_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z.'\-]*")
_EDITION_TERMINAL_RE = re.compile(_EDITION_WORDS_ALT, re.IGNORECASE)
# Separators left dangling on the kept prefix once the tail is cut, e.g.
# `FANTASTIC FOUR # 31 - (VG-) ...` would otherwise keep a trailing hyphen.
# Also stripped off the FRONT of a tail before it is tokenized.
_TRAILING_SEPARATORS = " \t-–—:,;|"
# Total tokens allowed in an extractable designation, INCLUDING the terminal
# word. All 8 measured class-C rows are 3 (`<First> <Last> Cover`); 4 leaves
# room for a middle name without letting listing prose be swallowed whole —
# `"Silver age Neal Adams Cover"` (a credit on a single-cover book, 5 tokens)
# stays declined. `variant` is row identity, so an unbounded swallow is an
# unbounded number of ways to mint a distinct row for one book.
_EDITION_MAX_TOKENS = 4


def _find_issue_token(title: str, issue: str) -> re.Match[str] | None:
    """Locate *title*'s own ``#<issue>`` token — the signal every rule here is
    keyed on, and the one BUI-596 measured at zero false positives across the
    table (the `#<own issue>` rule and a loose `title LIKE '%#%'` select the
    same 173 rows of 808, so there are no legitimate `#`-in-title rows).

    Shared by `_extract_edition_designation` and `_strip_listing_tail` so the
    two cannot drift on what counts as the token; they run back to back on the
    same (title, issue) inside a single `upsert_comic` call.
    """
    if not title or not issue:
        return None
    return re.search(rf'#\s*{re.escape(issue)}\b', title, flags=re.IGNORECASE)


def multi_issue_lot_reason(title: str, issue: str) -> str | None:
    """Return why *title* reads as a multi-issue lot, or None if it does not.

    BUI-596 class D: one listing, several books, and `issue` holding only the
    first. No title rule repairs this — truncating
    `"Amazing Spider-man #18,19,20,21,22 lot of 5"` mints a clean-looking
    `Amazing Spider-man` #18 that silently asserts the lot IS issue 18, and
    then merges it with the real single issue. `POST /api/comics` refuses these
    outright (BUI-625); `_strip_listing_tail` declines to truncate them.

    Fails OPEN on a blank title/issue, matching every other rule in this module:
    a shape that cannot be evaluated is not a lot.
    """
    issue_str = str(issue).strip() if issue else ""
    if not title or not issue_str:
        return None
    run = rf'(?<!\d){re.escape(issue_str)}\s*{_LOT_SEPARATORS}\s*\d'
    if re.search(run, title):
        return (
            f"issue {issue_str} is followed by a separator and another issue "
            "number, which reads as an enumerated multi-issue run"
        )
    if _LOT_PHRASE_RE.search(title):
        return "the title says 'lot of N', which names several books"
    return None


def _extract_edition_designation(title: str, issue: str) -> str | None:
    """Pull an edition designation out of *title* into a `variant` value.

    Returns the designation verbatim (`"Nick Robles Cover"`), or None when the
    title carries none this rule can attribute unambiguously. See the block
    comment above for why "unambiguous" is defined so narrowly, and why the
    result is never canonicalized.

    Fires only when ALL of these hold, so that two distinct designations can
    never produce one string:

    1. The title duplicates its own `#<issue>` token — the same signal
       `_strip_listing_tail` is keyed on, whose false-positive rate BUI-596
       measured at zero across the table.
    2. Everything after that token is 2..4 whitespace-separated name tokens of
       letters only (no digits, parentheses, slashes or plus/minus).
    3. The LAST of those tokens is an edition word. Ending on it is what makes
       the span decidable: the designation runs to the end of the title, so
       there is no listing prose left over to guess about.
    4. At least one token precedes it. A bare `"#20 Variant"` names no
       distinguishing feature, so two different variants of one issue would
       both extract `"Variant"` and MERGE — the one outcome this must not have.

    Never fires on a lot: clause 2 forbids digits, and a lot tail is an
    enumerated run of them.

    Known, accepted over-split: `variant` is compared case-SENSITIVELY (the
    column has no `COLLATE NOCASE`, and both unique indexes key on
    `COALESCE(variant,'')` with no `LOWER` — unlike `title`, which they do
    lower). So `"Nick Robles Cover"` and `"Nick Robles cover"` would be two
    rows for one book. That asymmetry predates this rule (BUI-28), and folding
    case here would not fix it — only the index would. Splitting is the
    recoverable direction, so it is left alone rather than half-fixed.
    """
    issue_str = str(issue).strip() if issue else ""
    match = _find_issue_token(title, issue_str)
    if match is None:
        return None

    tail = title[match.end():].strip().lstrip(_TRAILING_SEPARATORS).strip()
    tokens = tail.split()
    if not 2 <= len(tokens) <= _EDITION_MAX_TOKENS:
        return None
    if not all(_EDITION_NAME_TOKEN_RE.fullmatch(t) for t in tokens):
        return None
    if not _EDITION_TERMINAL_RE.fullmatch(tokens[-1]):
        return None
    # Rejoin from the split rather than returning the raw slice so that the
    # value is whitespace-normalized — `"Nick  Robles Cover"` and
    # `"Nick Robles Cover"` are one book, and `variant` is matched exactly
    # (the identity index keys on `COALESCE(variant,'')`, with no LOWER and no
    # collation), so an unsquashed double space would be a second row.
    return " ".join(tokens)


def _strip_listing_tail(
    title: str, issue: str, variant: str | None = None
) -> str | None:
    """Truncate *title* at its own ``#<issue>`` token, keeping only the series
    text before it (BUI-599, the class-B "full listing title" shape).

    Returns the truncated title, or ``None`` when the rule declines to fire —
    the caller then falls back to BUI-591's issue-token strip.

    Keyed on exactly the signal BUI-591 already trusts (the row's own issue
    number, duplicated into its own title), so it inherits BUI-596's proof
    that the signal has zero false positives on the live table: the `#<own
    issue>` rule and the loose `title LIKE '%#%'` heuristic select the same
    173 rows out of 808, i.e. there are no legitimate `#`-in-title rows to
    damage. What changes is only what happens *after* the token is located:
    BUI-591 deleted the token and kept the rest, which left
    `"Iron Man #126 (Marvel Comics September 1979) VF Condition!"` as
    `"Iron Man (Marvel Comics September 1979) VF Condition!"` — still
    malformed, still unreachable. Truncating instead yields `"Iron Man"`,
    which is also exactly the `proposed_new_title` BUI-596's own remediation
    plan derives for these rows.

    Declines in three cases, each a fail-open:

    - **Nothing usable before the token** (``"#126 VF"``): there is no series
      name to keep, so the title is left for BUI-591's strip.
    - **A multi-issue lot** (class D, ``"Amazing Spider-man #18,19,20,21,22
      lot of 5"``): truncating would produce a clean-looking `Amazing
      Spider-man` #18 that silently asserts the lot *is* issue 18. Since
      BUI-625 `POST /api/comics` refuses these with a 422 before they ever
      reach here; this decline still covers the in-process callers, which pass
      an already-parsed series rather than a raw listing title.
    - **A variant designation with no `variant` supplied** (class C,
      ``"Iron Man #125 Newsstand Variant (Marvel Comics August 1979) ..."``):
      `variant` is part of row identity (BUI-28), so cutting a cover
      designation out of the title without moving it into that column would
      merge a variant into its base edition — and merge distinct variant
      siblings (`#20 Bermejo Variant` / `#20 Crain Variant`) into one row.
      That is precisely the "silently collide two distinct books" failure this
      write boundary must not have.

      BUI-625 narrowed this decline rather than removing it. `upsert_comic`
      now runs `_extract_edition_designation` FIRST, which moves the
      designation into `variant` for the one tail shape whose span is
      decidable (``"Absolute Flash #10 Nick Robles Cover"``) — and having
      supplied `variant`, truncation here is safe and fires normally. What
      still reaches this decline is the residue: a designation word buried in
      listing prose, where no rule can say which words belong to the edition.
      Those keep today's behaviour (BUI-591's strip, a malformed but
      recoverable title) instead of guessing.

      Note the asymmetry that decides class C vs class D: a lot has NO correct
      row, so refusing the write loses nothing; an unattributable designation
      HAS a correct row that simply cannot be named, so degrading beats
      refusing — hard-failing it would store the book nowhere (the BUI-593
      class), and the caller has no `variant` to supply on a retry.
    """
    issue_str = str(issue).strip() if issue else ""
    match = _find_issue_token(title, issue_str)
    if match is None:
        return None

    tail = title[match.end():]
    lot_reason = multi_issue_lot_reason(title, issue_str)
    if lot_reason is not None:
        logger.warning(
            "upsert_comic: declining listing-title truncation — %s, and one "
            "comics row cannot stand for several books (BUI-596 class D). "
            "title=%r",
            lot_reason,
            title,
        )
        return None
    # `not variant`, not `variant is None`: `upsert_comic` already folds a
    # blank variant to None before calling, but the helper must reach the same
    # verdict when called directly with "" — a blank variant means the
    # designation was NOT recorded, whichever spelling of blank arrives.
    if not variant and _VARIANT_DESIGNATION_RE.search(tail):
        logger.warning(
            "upsert_comic: declining listing-title truncation — text after '#%s' "
            "carries an edition designation that could not be attributed to a "
            "`variant` value, and truncating would merge this into the base "
            "edition (BUI-596 class C residue; variant is row identity per "
            "BUI-28). Pass `variant` explicitly to record it. title=%r",
            issue_str,
            title,
        )
        return None

    prefix = title[: match.start()].strip().rstrip(_TRAILING_SEPARATORS).strip()
    # Compose with BUI-591's strip so a prefix that itself ends in the bare
    # issue token lands on its final form in ONE pass — without this, a second
    # call would keep normalizing and the function would not be idempotent.
    return _strip_embedded_issue(prefix, issue_str) or None


def _normalize_comic_title(title: str, issue: str, variant: str | None = None) -> str:
    """Strip a duplicated issue number out of *title* before it becomes row
    identity (BUI-591), and — since BUI-599 — the listing junk that followed it.

    `POST /api/comics` used to store `title` verbatim, so any writer that
    isn't `comic-fmv` (which normalizes client-side per BUI-346) could persist
    a title with the issue number doubled into it, e.g. `"X-Men #123"` —
    unreachable by any later (title, issue) lookup, including comic-fmv's own.
    Moving the fix here — the single choke point every `upsert_comic` caller
    goes through (`POST /api/comics`, the extract-comics auto-link path in
    `_link_issue_to_bid`, and link-locg's auto-create) — means the server no
    longer depends on a client having normalized first.

    Fails OPEN: a title/issue that can't be normalized (blank/None) is
    returned unchanged, never dropped — matching `fmv_runner.py`'s
    `_normalize_book_title` behavior.

    Deliberately does **not** mirror the leading-article half of BUI-346's
    client-side normalizer (`_strip_leading_article`): many legitimate titles
    intentionally keep "The" (e.g. "The Amazing Spider-Man"), and folding that
    in here would change the identity key for a much wider, unmeasured set of
    existing rows than BUI-591's blast-radius measurement (`title LIKE
    '%#%'`) covered.

    Two rules, tried in order:

    1. **BUI-599** — `_strip_listing_tail` truncates at the `#<issue>` token,
       so a whole eBay listing title collapses to its series name
       (`"Iron Man #126 (Marvel Comics September 1979) VF Condition!"` ->
       `"Iron Man"`). It declines on the two shapes where truncation would
       destroy meaning rather than junk — a multi-issue lot and an unrecorded
       variant designation; see its docstring.
    2. **BUI-591** — otherwise, `_strip_embedded_issue` removes just the
       duplicated issue token, which also covers the bare-trailing-token form
       (`"Amazing Spider-Man 300"`) that carries no `#` for rule 1 to cut at.

    Idempotent: rule 1 keeps only text preceding the *first* `#<issue>` and
    composes BUI-591's strip into that prefix, so re-normalizing an
    already-normalized title is a no-op — which matters because this runs on
    every write to a durable identity column, not once at migration time.

    Note the *result* of normalizing can equal an existing row's title. That
    is the intended effect, not a collision: `upsert_comic`'s reconciliation
    then resolves the write onto that existing row instead of inserting a
    second, unreachable placeholder beside it. The unique indexes are never
    reached with a duplicate key."""
    truncated = _strip_listing_tail(title, issue, variant)
    if truncated is not None:
        return truncated
    # `or title` completes the fail-open contract above. A title that is
    # NOTHING but its own issue token ("#126") strips to the empty string, and
    # BUI-591 stored that — `comics.title` is NOT NULL but '' satisfies NOT
    # NULL, so a blank identity would have been written. Keep the original: a
    # malformed title is recoverable, an empty one is not.
    return _strip_embedded_issue(title, issue) or title


def upsert_comic(
    conn: sqlite3.Connection,
    title: str,
    issue: str,
    year: int | None = None,
    locg_id: int | None = None,
    locg_variant_id: int | None = None,
    variant: str | None = None,
    skip_reason: dict[str, str] | None = None,
) -> int:
    """Upsert a comic identity row. Returns the comic id.

    `skip_reason` (optional, BUI-721): pass an empty dict and this function
    sets `skip_reason["code"]` whenever a guard declines to perform the write
    the caller asked for and returns a row unchanged instead — today that is
    only the PER-104 yeared-sibling-conflict guard below, which sets
    `"yeared_sibling_conflict"`. The return value alone cannot signal this: on
    that path the id returned is identical to the id a genuine in-place
    promotion would have returned, so a caller that needs to tell "wrote it"
    from "guard refused" apart (e.g. a backfill endpoint reporting counts —
    see docs/solutions/conventions/an-endpoint-success-report-is-not-a-write.md)
    must pass this out-param rather than trust the return value. Left `None`
    (the default), behavior is unchanged for every existing caller. The codes
    are `yeared_sibling_conflict` and `curated_price_conflict` (BUI-1572: the
    yeared id is returned, but the yearless row was left unmerged because two
    curated prices differ).

    BUI-591/BUI-599: `title` is normalized before it becomes row identity — the
    duplicated issue number and any listing junk trailing it are removed; see
    `_normalize_comic_title`. A caller that posts a full eBay listing title
    therefore resolves onto the clean row for that book (creating it if it does
    not exist) rather than depositing a second, unreachable one beside it.

    `variant` (BUI-28) is part of the row identity: a base cover and its
    Newsstand/Direct/etc. variant of the same (title, issue, year) get distinct
    comic ids. An empty/blank variant normalizes to NULL (the base edition). All
    the reconciliation below is scoped to a single variant.

    BUI-625: when the caller supplies no `variant` and the title ends in an
    edition designation, `_extract_edition_designation` recovers it into that
    column, so `"Absolute Flash #10 Nick Robles Cover"` lands as
    `("Absolute Flash", "10", variant="Nick Robles Cover")` — distinct from the
    base edition rather than either merged into it or left malformed.

    Year is optional. Reconciliation rules keep at most one row per
    (title, issue, variant) logical comic:

    - Yeared insert finds an existing yeared row at the same year → updates
      locg metadata, returns it. BUI-715: also absorbs (merges fmv/bid_fmvs
      from, then deletes) an orphan yearless sibling for the same identity if
      one exists — mirrors the yearless-insert branch's PER-103 cleanup below
      so an orphan can't survive no matter which insert direction discovers
      the pairing first.
    - Yeared insert finds an existing yearless row for the same (title, issue)
      → promotes it (UPDATE comics SET year=?), returns it. Avoids creating a
      duplicate alongside the yearless placeholder. Exception: if a yeared row
      at a *different* year already exists, promotion is skipped (warning logged,
      yearless row returned unchanged) to prevent two yeared siblings (PER-104).
    - Yeared insert finds neither a same-year row nor a yearless placeholder
      → inserts fresh. BUI-964: if a yeared row at a *different* year already
      exists for the same (title, issue, variant), the insert still proceeds
      (this key cannot tell a duplicate apart from a genuine different
      volume/reboot — see the guard's comment), but the conflict is logged to
      `rejected_writes` (warning also logged) for manual review. Unlike the
      PER-104 promotion guard, this one is silent-but-logged rather than
      surfaced through `skip_reason` — the write is never declined, so there
      is nothing for a caller to distinguish via that out-param.
    - Yearless insert finds an existing yeared row for the same (title, issue)
      → prefers the yeared one (returns its id without creating a yearless
      duplicate). Locg metadata still gets merged in.
    - Yearless insert finds an existing yearless row → updates locg, returns.

    When multiple yeared rows exist for the same (title, issue) — pre-PER-98
    historical data — the one with locg_id set wins; ties broken by lowest id.
    """
    # BUI-28: normalize blank variant to NULL (base edition) and scope every
    # identity query to this variant so reconciliation never crosses variants.
    # BUI-599 moved this ABOVE the title normalization, which now needs to know
    # whether a variant was supplied before it will cut a cover designation out
    # of the title.
    variant = (variant or "").strip() or None

    # BUI-625: when the caller named no variant but the title ends in an
    # edition designation, move it into the column it belongs in. This runs
    # BEFORE the title normalization on purpose — having recovered the
    # designation, `_strip_listing_tail` will now truncate the title instead of
    # declining, and the variant stays distinct from the base edition. A
    # caller-supplied `variant` always wins; nothing is overwritten.
    if variant is None:
        variant = _extract_edition_designation(title, issue)

    # BUI-591/BUI-599: normalize before any identity query runs, so
    # reconciliation below (and the yearless-promotion logic) all operate on
    # the same cleaned title every caller would have seen.
    title = _normalize_comic_title(title, issue, variant)

    v_sql = "variant=?" if variant is not None else "variant IS NULL"
    v_param: tuple = (variant,) if variant is not None else ()

    if year is not None:
        # Yeared insert.
        existing_yeared = conn.execute(
            f"SELECT id FROM comics WHERE LOWER(title)=LOWER(?) AND issue=? AND year=? AND {v_sql}",
            (title, issue, year, *v_param),
        ).fetchone()
        if existing_yeared is not None:
            # BUI-715: absorb any orphan yearless sibling for this identity
            # right here, symmetric with the yearless-insert branch's PER-103
            # cleanup below. Without this, a caller that now supplies the year
            # for a book that already has a canonical yeared row (e.g. a
            # second, later-informed write) would leave an older yearless
            # placeholder — created back when the year wasn't known yet, such
            # as an FMV run priced before identify resolved it — permanently
            # coexisting beside it: the exact BUI-579/581 duplicate-identity
            # hazard this ticket closes. Reuses the same
            # _merge_yearless_into_yeared helper `sweep_orphan_yearless_comics`
            # already uses for its periodic broom, just applied eagerly at
            # write time instead of waiting for a manual sweep.
            orphan = conn.execute(
                f"SELECT id FROM comics WHERE LOWER(title)=LOWER(?) AND issue=? AND year IS NULL AND {v_sql}",
                (title, issue, *v_param),
            ).fetchone()
            if orphan is not None:
                if not _merge_yearless_into_yeared(conn, orphan["id"], existing_yeared["id"]):
                    conn.execute("DELETE FROM comics WHERE id=?", (orphan["id"],))
                elif skip_reason is not None:
                    skip_reason["code"] = "curated_price_conflict"
            conn.execute(
                "UPDATE comics SET locg_id=COALESCE(?, locg_id), "
                "locg_variant_id=COALESCE(?, locg_variant_id) WHERE id=?",
                (locg_id, locg_variant_id, existing_yeared["id"]),
            )
            conn.commit()
            return existing_yeared["id"]
        # Look for a yearless placeholder to promote.
        existing_yearless = conn.execute(
            f"SELECT id FROM comics WHERE LOWER(title)=LOWER(?) AND issue=? AND year IS NULL AND {v_sql}",
            (title, issue, *v_param),
        ).fetchone()
        if existing_yearless is not None:
            # Guard (PER-104): if a yeared row at a *different* year already
            # exists, promoting would create two yeared siblings. Skip and warn.
            conflicting_yeared = conn.execute(
                "SELECT id FROM comics "
                f"WHERE LOWER(title)=LOWER(?) AND issue=? AND year IS NOT NULL AND year!=? AND {v_sql}",
                (title, issue, year, *v_param),
            ).fetchone()
            if conflicting_yeared is not None:
                logger.warning(
                    "upsert_comic: skipping yearless promotion — yeared sibling "
                    "conflict (title=%r issue=%r incoming_year=%r variant=%r); keeping "
                    "yearless row",
                    title,
                    issue,
                    year,
                    variant,
                )
                if skip_reason is not None:
                    skip_reason["code"] = "yeared_sibling_conflict"
                return existing_yearless["id"]
            conn.execute(
                "UPDATE comics SET year=?, "
                "locg_id=COALESCE(?, locg_id), "
                "locg_variant_id=COALESCE(?, locg_variant_id) WHERE id=?",
                (year, locg_id, locg_variant_id, existing_yearless["id"]),
            )
            conn.commit()
            return existing_yearless["id"]
        # No existing row — insert fresh.
        #
        # Guard (BUI-964): a fresh yeared INSERT can still land beside an
        # existing yeared sibling at a *different* year for the same
        # (title, issue, variant) — the branch the PER-104 guard above never
        # covered (that one only fires when a yearless row exists to promote;
        # this is the "neither SELECT above matched" case). This is exactly
        # how the 2026-06-10 batch (BUI-915) planted 5 duplicate identities:
        # a wrong-year row — often the series *start* year rather than the
        # issue year — inserted right beside the pre-existing correct one,
        # and nothing surfaced it.
        #
        # UNLIKE the promotion guard, this one must NOT refuse the write.
        # `title` here is a bare series name — BUI-591/599's
        # `_normalize_comic_title` strips a duplicated issue number and
        # listing junk, but never encodes a volume or start year — so
        # (title, issue, variant) alone cannot distinguish a genuine
        # duplicate from a genuine *different* volume/reboot sharing the same
        # title and issue number. PER-104's own writeup names that exact
        # case as legitimate ("a deliberate reboot listing on a series
        # that's already been year-tagged"). Refusing here would risk
        # silently discarding — or worse, misfiling onto the wrong sibling —
        # a genuinely distinct comic's data, which is worse than the
        # duplicate-row bug this guard exists to catch. So the insert
        # proceeds unchanged, and the conflict is recorded to the
        # `rejected_writes` ledger (BUI-601) for a human to review — the
        # observability BUI-915's incident needed and didn't have.
        conflicting_siblings = conn.execute(
            "SELECT id, year FROM comics "
            f"WHERE LOWER(title)=LOWER(?) AND issue=? AND year IS NOT NULL AND year!=? AND {v_sql}",
            (title, issue, year, *v_param),
        ).fetchall()
        cur = conn.execute(
            "INSERT INTO comics (title, issue, year, variant, locg_id, locg_variant_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (title, issue, year, variant, locg_id, locg_variant_id),
        )
        new_id = cur.lastrowid
        if conflicting_siblings:
            sibling_pairs = [(row["id"], row["year"]) for row in conflicting_siblings]
            logger.warning(
                "upsert_comic: fresh yeared insert id=%s year=%r beside yeared "
                "sibling(s) %r (title=%r issue=%r variant=%r) — logged to "
                "rejected_writes for review; write NOT refused (could be a "
                "genuine different volume/reboot)",
                new_id,
                year,
                sibling_pairs,
                title,
                issue,
                variant,
            )
            record_rejected_write(
                conn,
                method="INTERNAL",
                path="/internal/upsert_comic",
                status=409,
                detail=(
                    "yeared_sibling_conflict (BUI-964): fresh yeared INSERT "
                    f"id={new_id} year={year!r} created beside existing yeared "
                    f"sibling(s) {sibling_pairs!r} for the same "
                    f"(title={title!r}, issue={issue!r}, variant={variant!r}). "
                    "Not refused — (title, issue, variant) cannot tell a "
                    "duplicate identity apart from a genuine different "
                    "volume/reboot. Review manually."
                ),
            )
        conn.commit()
        return cur.lastrowid  # type: ignore[return-value]  # INSERT always yields int lastrowid

    # Yearless insert. Prefer an existing yeared row if one exists — never
    # create a yearless duplicate next to a yeared canonical row.
    canonical_yeared = conn.execute(
        f"SELECT id FROM comics WHERE LOWER(title)=LOWER(?) AND issue=? AND year IS NOT NULL AND {v_sql} "
        "ORDER BY (locg_id IS NULL), id LIMIT 1",
        (title, issue, *v_param),
    ).fetchone()
    if canonical_yeared is not None:
        # PER-103: clean up any pre-existing yearless orphan alongside the
        # canonical yeared row before returning.
        orphan = conn.execute(
            f"SELECT id FROM comics WHERE LOWER(title)=LOWER(?) AND issue=? AND year IS NULL AND {v_sql}",
            (title, issue, *v_param),
        ).fetchone()
        if orphan is not None:
            if not _merge_yearless_into_yeared(conn, orphan["id"], canonical_yeared["id"]):
                conn.execute("DELETE FROM comics WHERE id=?", (orphan["id"],))
            elif skip_reason is not None:
                skip_reason["code"] = "curated_price_conflict"
        conn.execute(
            "UPDATE comics SET locg_id=COALESCE(?, locg_id), "
            "locg_variant_id=COALESCE(?, locg_variant_id) WHERE id=?",
            (locg_id, locg_variant_id, canonical_yeared["id"]),
        )
        conn.commit()
        return canonical_yeared["id"]
    existing_yearless = conn.execute(
        f"SELECT id FROM comics WHERE LOWER(title)=LOWER(?) AND issue=? AND year IS NULL AND {v_sql}",
        (title, issue, *v_param),
    ).fetchone()
    if existing_yearless is not None:
        conn.execute(
            "UPDATE comics SET locg_id=COALESCE(?, locg_id), "
            "locg_variant_id=COALESCE(?, locg_variant_id) WHERE id=?",
            (locg_id, locg_variant_id, existing_yearless["id"]),
        )
        conn.commit()
        return existing_yearless["id"]
    cur = conn.execute(
        "INSERT INTO comics (title, issue, year, variant, locg_id, locg_variant_id) "
        "VALUES (?, ?, NULL, ?, ?, ?)",
        (title, issue, variant, locg_id, locg_variant_id),
    )
    conn.commit()
    return cur.lastrowid  # type: ignore[return-value]  # INSERT always yields int lastrowid


# ---------------------------------------------------------------------------
# Orphan yearless cleanup (PER-103)
# ---------------------------------------------------------------------------


# The columns that say WHICH price an `fmv` row is. Every other column is the
# row's price state, read from the table so a later column is merged too.
_FMV_IDENTITY_COLUMNS = ("id", "comic_id", "grade", "certifier", "label")

# What sets the bid on a row. Two curated rows must agree on all of these.
_FMV_BID_NUMBERS = ("low", "high", "bid_high", "ceiling_cap", "median",
                    "bid_tier", "pricing_basis")


def _yearless_fmv_pairs(
    conn: sqlite3.Connection, yearless_id: int, yeared_id: int
) -> list[tuple[dict, dict | None]]:
    """Each yearless `fmv` row beside the yeared row of the same identity.

    The identity is (grade, certifier, label), not grade alone (BUI-924): a
    CGC 9.6 slab row is not a duplicate of the raw 9.6 row.
    """
    pairs = []
    for row in conn.execute(
            "SELECT * FROM fmv WHERE comic_id=?", (yearless_id,)).fetchall():
        match = conn.execute(
            "SELECT * FROM fmv WHERE comic_id=? AND grade=? AND certifier=? "
            "AND label=?",
            (yeared_id, row["grade"], row["certifier"], row["label"]),
        ).fetchone()
        pairs.append((dict(row), None if match is None else dict(match)))
    return pairs


def _is_curated(row: dict) -> bool:
    return row.get("provenance") == FMV_PROVENANCE_HAND


def _bid_numbers(row: dict) -> tuple:
    basis = row.get("pricing_basis") or FMV_PRICING_BASIS_DIRECT
    return tuple(basis if k == "pricing_basis" else row.get(k)
                 for k in _FMV_BID_NUMBERS)


def _curated_conflicts(pairs: list[tuple[dict, dict | None]]) -> list[dict]:
    """The pairs where both rows are curated and their numbers differ."""
    return [
        {
            "grade": yearless["grade"],
            "certifier": yearless["certifier"],
            "label": yearless["label"],
            **{side: {k: row.get(k) for k in _FMV_BID_NUMBERS}
               for side, row in (("yearless", yearless), ("yeared", yeared))},
        }
        for yearless, yeared in pairs
        if yeared is not None
        and _is_curated(yearless) and _is_curated(yeared)
        and _bid_numbers(yearless) != _bid_numbers(yeared)
    ]


def _merged_price_state(
    keep: dict, drop: dict, columns: list[str]
) -> tuple[dict, bool]:
    """What the surviving row `keep` takes from the deleted row `drop`.

    Returns `(updates, whole)`; `whole` means `drop`'s price state replaces
    `keep`'s outright. Price states are not mixed column by column, because
    that can put a price beside a flag, or a cap beside a price.

    A curated row wins whole. Otherwise a row holding a price or a flag keeps
    its state, and a bare stub takes the other row's. The one exception is a
    band with a single end, which takes the missing end from another price.
    """
    take_all = {k: drop[k] for k in columns}

    def fill(skip: tuple[str, ...] = ()) -> dict:
        return {k: drop[k] for k in columns
                if k not in skip and keep[k] is None and drop[k] is not None}

    def decided(row: dict) -> bool:
        return any(row.get(k) is not None
                   for k in ("low", "high", "flag_reason"))

    if _is_curated(keep):
        return {}, False
    if _is_curated(drop):
        return take_all, True
    if not decided(keep):
        return (take_all, True) if decided(drop) else (fill(), False)
    if keep.get("flag_reason") or drop.get("flag_reason"):
        return {}, False
    low = keep["low"] if keep["low"] is not None else drop["low"]
    high = keep["high"] if keep["high"] is not None else drop["high"]
    one_ended = (keep["low"] is None) != (keep["high"] is None)
    if not one_ended or low is None or high is None or low > high:
        return {}, False
    updates = fill(("median", "bid_tier", "ceiling_cap", "bid_high"))
    # BUI-1242: the bid basis belongs to the `high` it came with.
    if keep["high"] is None:
        updates["bid_high"] = drop.get("bid_high")
    return updates, False


def _merge_yearless_into_yeared(
    conn: sqlite3.Connection, yearless_id: int, yeared_id: int
) -> list[dict]:
    """Reparent all fmv children from a yearless orphan onto a yeared row.

    For each fmv identity on yearless_id (see `_yearless_fmv_pairs`):
    - No conflict (yeared has no fmv at that identity): reassign comic_id
      in-place.
    - Conflict (yeared already has fmv at that identity): move the price state
      onto the yeared fmv per `_merged_price_state`, reparent bid_fmvs and
      bids.fmv_id, then delete the duplicate yearless fmv row.

    BUI-1572: when two curated rows at one identity hold different numbers,
    nothing about this book is changed, a warning names both, and the
    conflicts are returned. An empty list means the merge ran.

    Does NOT delete the yearless comics row. The caller does, and ONLY on an
    empty return: deleting it cascades to the `fmv` rows left behind.
    """
    pairs = _yearless_fmv_pairs(conn, yearless_id, yeared_id)
    conflicts = _curated_conflicts(pairs)
    if conflicts:
        book = conn.execute(
            "SELECT title, issue, year FROM comics WHERE id=?", (yeared_id,)
        ).fetchone()
        logger.warning(
            "_merge_yearless_into_yeared: NOT merging %s #%s (%s), comics %s "
            "into %s: two curated prices differ: %s",
            book["title"], book["issue"], book["year"], yearless_id,
            yeared_id, conflicts)
        return conflicts

    columns = [
        r["name"] for r in conn.execute("PRAGMA table_info(fmv)")
        if r["name"] not in _FMV_IDENTITY_COLUMNS
    ]
    for yfmv, yeared_fmv in pairs:
        if yeared_fmv is None:
            conn.execute("UPDATE fmv SET comic_id=? WHERE id=?", (yeared_id, yfmv["id"]))
        else:
            updates, whole = _merged_price_state(yeared_fmv, yfmv, columns)
            if updates:
                marks = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(f"UPDATE fmv SET {marks} WHERE id = ?",
                             (*updates.values(), yeared_fmv["id"]))
            if whole:
                # A curation resolves by fmv_id, so it follows its price. The
                # replaced state's own records must not shadow it.
                conn.execute("DELETE FROM fmv_curations WHERE fmv_id=?",
                             (yeared_fmv["id"],))
                conn.execute("UPDATE fmv_curations SET fmv_id=? WHERE fmv_id=?",
                             (yeared_fmv["id"], yfmv["id"]))
            # Reparent bid_fmvs; preserve the higher is_primary if both exist.
            for bf in conn.execute(
                "SELECT bid_id, is_primary FROM bid_fmvs WHERE fmv_id=?",
                (yfmv["id"],),
            ).fetchall():
                conn.execute(
                    """
                    INSERT INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, ?)
                    ON CONFLICT(bid_id, fmv_id) DO UPDATE
                        SET is_primary = MAX(is_primary, excluded.is_primary)
                    """,
                    (bf["bid_id"], yeared_fmv["id"], bf["is_primary"]),
                )
            # Reparent bids.fmv_id.
            conn.execute(
                "UPDATE bids SET fmv_id=? WHERE fmv_id=?",
                (yeared_fmv["id"], yfmv["id"]),
            )
            # Delete the now-redundant yearless fmv (cascade cleans its bid_fmvs).
            conn.execute("DELETE FROM fmv WHERE id=?", (yfmv["id"],))
    return []


def sweep_orphan_yearless_comics(
    conn: sqlite3.Connection, dry_run: bool = False
) -> dict:
    """Find yearless rows that have a yeared sibling and merge them in.

    When dry_run=True reports what would change without touching the DB.
    Returns a summary dict with 'merged' (or 'would_merge') count and details,
    plus 'conflict_count' and 'conflicts' for the books left unmerged because
    two curated prices differ (BUI-1572).
    """
    details: list[dict] = []
    conflicts: list[dict] = []
    for row in _find_yearless_orphans(conn):
        ids = (row["yearless_id"], row["yeared_id"])
        found = (_curated_conflicts(_yearless_fmv_pairs(conn, *ids)) if dry_run
                 else _merge_yearless_into_yeared(conn, *ids))
        book = {
            "title": row["title"],
            "issue": row["issue"],
            "yearless_id": row["yearless_id"],
            "yeared_id": row["yeared_id"],
        }
        if found:
            conflicts.append({**book, "rows": found})
            continue
        details.append(book)
        if not dry_run:
            conn.execute("DELETE FROM comics WHERE id=?", (row["yearless_id"],))

    summary = {"details": details, "conflict_count": len(conflicts),
               "conflicts": conflicts}
    if dry_run:
        return {"dry_run": True, "would_merge": len(details), **summary}
    if details:
        conn.commit()

    logger.info("sweep_orphan_yearless_comics: merged %d orphan(s), refused %d",
                len(details), len(conflicts))
    return {"dry_run": False, "merged": len(details), **summary}


# ---------------------------------------------------------------------------
# FMV CRUD
# ---------------------------------------------------------------------------


def upsert_fmv(
    conn: sqlite3.Connection,
    comic_id: int,
    grade: float | None,
    low: float | None = None,
    high: float | None = None,
    comps: int | None = None,
    confidence: str | None = None,
    notes: str | None = None,
    flag_reason: str | None = None,
    ungraded_anchor: float | None = None,
    ungraded_anchor_n: int | None = None,
    provenance: str | None = None,
    certifier: str | None = None,
    label: str | None = None,
    pricing_basis: str | None = None,
    ceiling_cap: float | None = None,
    median: float | None = None,
    bid_tier: str | None = None,
    bid_high: float | None = None,
) -> int:
    """Upsert a per-identity FMV row. Returns the fmv id.

    `bid_high` (BUI-1242) is a SLAB row's pre-widening band top, the basis
    its max_bid rides while `high` carries the widened published band. It
    belongs only on a priced, unflagged, certified row, at or below `high`.
    Same ON CONFLICT treatment as `median`: a priced upsert takes it outright
    (so a re-price that omits it clears a stale one), a flagged upsert clears
    it, and a bare n=0 stub leaves it.

    `median`/`bid_tier` (BUI-1219) are the raw direct pool's median and
    five-tier bid tier, the inputs to the median-anchored bid cap. They are
    a pair (both or neither) and belong only on a PRICED row. Their ON
    CONFLICT treatment is deliberately NOT COALESCE: a priced upsert takes
    the incoming values outright, so a re-price that omits them (an older
    comic-fmv, or a row that is now interpolated/proxy) CLEARS them rather
    than leaving a stale median beside a new fmv_high. A flagged upsert
    clears them, and a bare n=0 stub leaves them, like `ceiling_cap`.

    `ceiling_cap` (BUI-1028) is the bid cap of a refused raw row. It is only
    meaningful ON a flagged row with `pricing_basis='ceiling'` and low/high
    NULL — a cap beside a price, or without a refusal to stand in for, is a
    contradiction and raises. A flagged upsert overwrites it (so a re-run
    without the cap clears a stale one), a priced upsert clears it, and a bare
    n=0 stub leaves it, exactly like `flag_reason` beside it.

    `flag_reason` (BUI-132) carries the BUI-86 needs_manual state as a structured
    column (one_sided / too_wide / too_sparse, or NULL for not-flagged). The
    discriminator that lets the upsert distinguish three cases is whether the
    incoming row is a real FMV *decision* (it carries a price or a flag) vs. a
    bare n=0 stub (no price, no flag):

    - A newly-FLAGGED book (incoming flag_reason set) clears its stale
      auto-priced low/high/comps AND overwrites confidence/notes with the
      incoming (typically NULL) values, then stores the flag — a book that now
      needs manual pricing must not keep a stale number or stale auto-price
      metadata (confidence='high', notes) (BUI-86 residual #2). The automated
      fmv_runner path overwrites notes/forces confidence=low anyway, but a
      direct flag-only POST ({grade, fmv_flag_reason}) relies on this.
    - A freshly-PRICED book (incoming low/high set, no flag) stores the new price
      and CLEARS any prior flag — a book that used to be unpriceable but now
      prices cleanly is no longer needs_manual.
    - A bare n=0 STUB (no price, no flag) preserves the existing row — this is
      the n=0 stub guard, and it is NOT weakened here: the stub path is reached
      only when excluded.flag_reason IS NULL AND excluded.low IS NULL, so it can
      never wipe a real price. BUI-599 widened it from the price to the
      metadata beside it (comps/confidence/notes), which a stub used to
      overwrite because it carries them non-NULL (`fmv_comps: 0`, a confidence
      label, notes) — leaving the contradictory `low=15 high=20 comps=0`.

    `ungraded_anchor`/`ungraded_anchor_n` (BUI-712) carry the BUI-522
    ungraded-market anchor as structured columns. They follow the SAME
    treatment as `comps`/`confidence`/`notes` above — NOT the flag-nulls-price
    treatment `low`/`high` get. That's deliberate: a flagged (needs_manual) row
    is exactly the row the dashboard wants the anchor visible on (it's the
    context standing in for the missing price), so the flagged branch takes
    `excluded.ungraded_anchor(_n)` outright rather than forcing NULL. The n=0
    stub guard still applies (second WHEN): a bare stub must not blank out a
    previously-stored anchor on a priced row.

    `provenance` (BUI-769) records HOW this row's number was arrived at
    ('hand' | 'machine'), and is the durable replacement for the `fmv.notes`
    prefix `comic-fmv`'s hand-priced guard used to read. Its ON CONFLICT
    treatment is the only one in this statement that is deliberately
    ASYMMETRIC, because the two error directions cost wildly different
    amounts (the same asymmetry CONCEPTS.md states for the guard itself):

    - An OMITTED provenance (None) NEVER demotes a stored claim. Every caller
      written before this column existed — and any future one that doesn't
      know about it — posts NULL here, and a routine write must not silently
      strip the one durable record that a human priced this row. This is the
      fail-closed core: forgetting the field is safe, in the protecting
      direction.
    - A bare n=0 STUB does not rewrite it either, for the BUI-599 reason: a
      failed re-lookup posts `fmv_comps: 0` with real-looking metadata, and it
      must not degrade a priced row. Note the deliberate boundary this shares
      verbatim with `notes`/`comps`/`confidence`: the stub guard is scoped to
      a row that currently HOLDS a price (`low IS NOT NULL`), so a stub CAN
      still overwrite the claim on an unpriced row. That is the chosen
      trade: scoping it wider would silently swallow an operator's
      `{grade, fmv_provenance: "hand"}` post on an unpriced (n=0) book — a
      claim that vanishes without a word, which is the very failure class
      this column exists to end. The narrow scope costs only this: a machine
      stub landing on an unpriced row that a human had claimed, which a
      default run cannot reach at all (the guard buckets such a row into
      `skipped_hand` — `_db_lookup_by_identity` deliberately does not filter
      on `fmv_low`), and which under `--force` is licensed anyway.
    - An EXPLICIT value otherwise wins, including 'machine'. That is what
      keeps `--force` honest and idempotent: `--force` is licensed to replace
      a hand-priced band (it echoes the old notes first, BUI-533), and after
      it does, the number on the row genuinely IS the machine's — leaving it
      claiming 'hand' would make every later default run skip a machine row
      forever. Nothing is weakened by allowing this: `comic-fmv`'s reader ORs
      the column with the notes-prefix fallback, so a row whose notes still
      carry the marker stays protected either way.

    `certifier`/`label` (BUI-924) are the rest of the row's IDENTITY, not
    metadata about it: together with `comic_id` and `grade` they are the
    conflict key. Omitted, they fall back to the raw sentinels
    ('none'/'universal') — which is what makes a write from a client that
    predates this column land on the RAW row and leave any slab row beside it
    untouched, in both directions. They are never NULL (see FMV_CERTIFIERS),
    and the `ON CONFLICT` clause plus the trailing id lookup both name the
    full four-part key. That lookup matters as much as the conflict clause: a
    `WHERE comic_id=? AND grade=?` lookup returns EITHER row once two coexist,
    and the id it returns is what the API echoes and what `bids.fmv_id` ends
    up pointing at.

    `pricing_basis` (BUI-924) records HOW the number was arrived at. When the
    caller omits it, it is DERIVED from the notes tokens on every upsert (see
    `derive_pricing_basis`), not only by the one-shot backfill — during the
    server-first deploy window an older `comic-fmv` keeps posting priced rows
    with no basis, and each must still carry its haircut. Its ON CONFLICT
    treatment deliberately mirrors `notes`, the field it is derived from, so
    the two can never disagree: a flagged row takes the incoming value (its
    price is nulled anyway), a bare n=0 stub cannot overwrite a priced row's
    basis (the BUI-599 guard), and otherwise the incoming value wins.
    """
    if grade is None:
        raise ValueError("grade is required for upsert_fmv")
    flag_reason = flag_reason or None
    provenance = provenance or None
    certifier = certifier or FMV_CERTIFIER_NONE
    label = label or FMV_LABEL_UNIVERSAL
    # Validated in Python as well as by the CHECK constraints, so a bad value
    # is a named error at the call site rather than a bare IntegrityError from
    # four frames down — the same house style as the `grade is required` guard
    # above and `upsert_comps`' missing-field guard.
    if certifier not in FMV_CERTIFIERS:
        raise ValueError(
            f"unknown certifier {certifier!r} (expected one of {FMV_CERTIFIERS})"
        )
    if label not in FMV_LABELS:
        raise ValueError(f"unknown label {label!r} (expected one of {FMV_LABELS})")
    if pricing_basis is not None and pricing_basis not in FMV_PRICING_BASES:
        raise ValueError(
            f"unknown pricing_basis {pricing_basis!r} "
            f"(expected one of {FMV_PRICING_BASES})"
        )
    if ceiling_cap is not None:
        if isinstance(ceiling_cap, bool) or not ceiling_cap > 0:
            raise ValueError(f"ceiling_cap must be positive, got {ceiling_cap!r}")
        if flag_reason is None or low is not None or high is not None:
            raise ValueError(
                "ceiling_cap belongs on a flagged row with no low/high "
                "(a cap beside a price is read as two different numbers)")
        if pricing_basis != "ceiling":
            raise ValueError("ceiling_cap requires pricing_basis='ceiling'")
    elif pricing_basis == "ceiling":
        raise ValueError("pricing_basis='ceiling' requires a ceiling_cap")
    bid_tier = bid_tier or None
    if (median is None) != (bid_tier is None):
        raise ValueError("median and bid_tier must be sent together")
    if median is not None:
        if isinstance(median, bool) or not median >= 0:
            raise ValueError(f"median must be >= 0, got {median!r}")
        if bid_tier not in FMV_BID_TIERS:
            raise ValueError(
                f"unknown bid_tier {bid_tier!r} (expected one of {FMV_BID_TIERS})"
            )
        if low is None or high is None or flag_reason is not None:
            raise ValueError("median/bid_tier belong on a priced, unflagged row")
    pricing_basis = pricing_basis or derive_pricing_basis(notes)
    if median is not None and (certifier != FMV_CERTIFIER_NONE
                               or pricing_basis != FMV_PRICING_BASIS_DIRECT):
        # Dropped, not raised: the basis may have been DERIVED from the notes
        # just above, and a mismatch there should not fail the whole write.
        # NULL is the safe direction (the row keeps factor x high).
        logger.warning(
            "upsert_fmv: dropping median/bid_tier on a non-raw-direct row "
            "(comic_id=%s grade=%s certifier=%s pricing_basis=%s)",
            comic_id, grade, certifier, pricing_basis)
        median = bid_tier = None
    if bid_high is not None:
        if isinstance(bid_high, bool) or not bid_high >= 0:
            raise ValueError(f"bid_high must be >= 0, got {bid_high!r}")
        if low is None or high is None or flag_reason is not None:
            raise ValueError("bid_high belongs on a priced, unflagged row")
        if certifier == FMV_CERTIFIER_NONE:
            raise ValueError("bid_high is slab-row only (certifier != 'none')")
        if bid_high > high:
            raise ValueError(
                f"bid_high {bid_high!r} above high {high!r}: the bid basis "
                "can never exceed the published band")
    has_value = any(
        v is not None for v in (low, high, comps, confidence, notes, flag_reason)
    )
    now = datetime.now(timezone.utc).isoformat() if has_value else None
    conn.execute(
        """
        INSERT INTO fmv (comic_id, grade, low, high, comps, confidence, notes,
                          flag_reason, ungraded_anchor, ungraded_anchor_n,
                          provenance, certifier, label, pricing_basis,
                          ceiling_cap, median, bid_tier, bid_high, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(comic_id, grade, certifier, label) DO UPDATE SET
            -- A flagged incoming row clears the stale auto-priced number; an
            -- unflagged incoming row (a fresh price OR a bare n=0 stub)
            -- COALESCE-preserves it. The n=0 stub guard lives in the COALESCE:
            -- a stub's NULL low can't overwrite a real price.
            low         = CASE WHEN excluded.flag_reason IS NOT NULL THEN NULL
                               ELSE COALESCE(excluded.low,   low) END,
            high        = CASE WHEN excluded.flag_reason IS NOT NULL THEN NULL
                               ELSE COALESCE(excluded.high,  high) END,
            -- BUI-599: extend the stub guard from the price to the metadata
            -- beside it. A bare stub is not "empty" on the wire — fmv_runner
            -- posts n=0 as `fmv_comps: 0` (not NULL) with a confidence label
            -- and notes, so COALESCE alone let a failed lookup overwrite a
            -- priced row's comps/confidence/notes and leave `low=15 high=20
            -- comps=0` behind. When the incoming row is a stub (no flag, no
            -- price) AND the stored row holds a real price, keep the stored
            -- metadata: a failed lookup must not degrade a good answer.
            comps       = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.comps
                               WHEN excluded.low IS NULL AND low IS NOT NULL THEN comps
                               ELSE COALESCE(excluded.comps, comps) END,
            -- A flagged incoming row also drops stale auto-price metadata: a
            -- flag-only POST ({grade, fmv_flag_reason}) carries NULL confidence
            -- and notes, so it must overwrite (not COALESCE-keep) the prior
            -- priced row's confidence/notes — else a needs_manual book would
            -- surface the old auto-price's confidence='high'/notes on /comics.
            confidence  = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.confidence
                               WHEN excluded.low IS NULL AND low IS NOT NULL THEN confidence
                               ELSE COALESCE(excluded.confidence, confidence) END,
            notes       = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.notes
                               WHEN excluded.low IS NULL AND low IS NOT NULL THEN notes
                               ELSE COALESCE(excluded.notes,      notes) END,
            -- BUI-712: the anchor is precisely the context a flagged row wants
            -- visible, so — unlike low/high above — a flagged incoming row does
            -- NOT get its anchor forced to NULL; it takes whatever the caller
            -- posted (mirrors the comps/confidence/notes treatment). The n=0
            -- stub guard (second WHEN) still protects a priced row's anchor
            -- from being blanked by a failed re-lookup.
            ungraded_anchor   = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.ungraded_anchor
                               WHEN excluded.low IS NULL AND low IS NOT NULL THEN ungraded_anchor
                               ELSE COALESCE(excluded.ungraded_anchor, ungraded_anchor) END,
            ungraded_anchor_n = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.ungraded_anchor_n
                               WHEN excluded.low IS NULL AND low IS NOT NULL THEN ungraded_anchor_n
                               ELSE COALESCE(excluded.ungraded_anchor_n, ungraded_anchor_n) END,
            -- A flagged row stores its flag; a freshly-priced row clears any
            -- prior flag (incoming low set ⇒ no longer needs_manual); a bare
            -- n=0 stub leaves the flag untouched.
            flag_reason = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.flag_reason
                               WHEN excluded.low IS NOT NULL THEN NULL
                               ELSE flag_reason END,
            -- BUI-769: omission never demotes a stored provenance claim, and a
            -- bare n=0 stub never rewrites one (the BUI-599 guard, applied
            -- here too). An explicit value otherwise wins. See the docstring
            -- for why this one column's treatment is deliberately asymmetric.
            provenance  = CASE WHEN excluded.provenance IS NULL THEN provenance
                               WHEN excluded.low IS NULL AND excluded.flag_reason IS NULL
                                    AND low IS NOT NULL THEN provenance
                               ELSE excluded.provenance END,
            -- BUI-924: `pricing_basis` is derived from `notes`, so it takes
            -- exactly the `notes` treatment three lines up — a flagged row
            -- overwrites, a bare n=0 stub cannot degrade a priced row, and
            -- otherwise the incoming (possibly derived) value wins. Nothing
            -- here can conflict on certifier/label: they ARE the key.
            pricing_basis = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.pricing_basis
                               -- BUI-1028: a bare stub leaves a stored cap's
                               -- basis alone, or the row would read 'direct'
                               -- beside a live ceiling_cap.
                               WHEN excluded.low IS NULL AND ceiling_cap IS NOT NULL THEN pricing_basis
                               WHEN excluded.low IS NULL AND low IS NOT NULL THEN pricing_basis
                               ELSE COALESCE(excluded.pricing_basis, pricing_basis) END,
            -- BUI-1028: rides `flag_reason`'s treatment — a flagged row takes
            -- whatever cap it posted (NULL when it posted none, which is how a
            -- stale cap is cleared), a priced row has no refusal left to cap,
            -- and a bare stub leaves both alone.
            ceiling_cap = CASE WHEN excluded.flag_reason IS NOT NULL THEN excluded.ceiling_cap
                               WHEN excluded.low IS NOT NULL THEN NULL
                               ELSE ceiling_cap END,
            -- BUI-1219: a priced row takes the incoming pair OUTRIGHT (no
            -- COALESCE), so a re-price that omits them clears a stale median
            -- that would otherwise sit beside a new high. A flagged row has
            -- no cap to anchor, and a bare n=0 stub leaves both alone.
            median      = CASE WHEN excluded.flag_reason IS NOT NULL THEN NULL
                               WHEN excluded.low IS NOT NULL THEN excluded.median
                               ELSE median END,
            bid_tier    = CASE WHEN excluded.flag_reason IS NOT NULL THEN NULL
                               WHEN excluded.low IS NOT NULL THEN excluded.bid_tier
                               ELSE bid_tier END,
            -- BUI-1242: `median`'s treatment, so a re-priced row never keeps
            -- a stale bid basis beside a new published high.
            bid_high    = CASE WHEN excluded.flag_reason IS NOT NULL THEN NULL
                               WHEN excluded.low IS NOT NULL THEN excluded.bid_high
                               ELSE bid_high END,
            updated_at  = CASE WHEN excluded.low IS NOT NULL OR excluded.flag_reason IS NOT NULL
                               THEN excluded.updated_at
                               ELSE updated_at END
        """,
        (comic_id, grade, low, high, comps, confidence, notes, flag_reason,
         ungraded_anchor, ungraded_anchor_n, provenance, certifier, label,
         pricing_basis, ceiling_cap, median, bid_tier, bid_high, now),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM fmv WHERE comic_id=? AND grade=? AND certifier=? AND label=?",
        (comic_id, grade, certifier, label),
    ).fetchone()
    return row["id"]


# ---------------------------------------------------------------------------
# fmv_history (BUI-659)
# ---------------------------------------------------------------------------


FMV_PROPOSAL_PATHS = ("ceiling_cap", "skip")
FMV_PROPOSAL_SOURCES = ("tool", "curated")
FMV_PROPOSAL_DECISIONS = ("approve", "change", "skip")
_FMV_PROPOSAL_FIELDS = (
    "item_id", "comic_id", "fmv_id", "grade", "certifier", "label",
    "flag_reason", "path", "source", "proposed_max_bid", "final_max_bid", "decision",
    "evidence",
)


# What a curated cap replaces on an `fmv` row, and what undoing one puts back.
_FMV_PRICE_STATE = ("provenance", "ceiling_cap", "pricing_basis", "notes",
                    "updated_at")


# What the user was shown, besides the price (checked apart) and `updated_at`.
_FMV_SEEN_STATE = ("provenance", "ceiling_cap", "flag_reason", "notes", "comps")

# The year the row's CURRENT curated cap was saved for. NULL when the auction
# had no year, and when no save is on record; both mean "volume not confirmed".
_CURATED_YEAR_SQL = """(
    SELECT k.year FROM fmv_curations k
    WHERE k.fmv_id = f.id AND f.provenance = 'hand'
      AND k.saved_at = f.updated_at AND k.cap = f.ceiling_cap
    ORDER BY k.id DESC LIMIT 1)"""


class FmvCurationConflict(Exception):
    """The stored row is not the one the results file was made from."""


def _apply_curated_cap(conn: sqlite3.Connection, run_id: str,
                       save: dict) -> tuple[str, int] | None:
    """Make one refused row match the user's last decision (BUI-1569).

    `save` is `{fmv_id, cap, year, note, seen}`. Writes by `fmv_id`, never by title
    and year, so it cannot land on another volume. Does not commit. Returns
    `("saved" | "restored", fmv_id)`, or None when nothing had to change.

    The stored cap is OURS when the newest save from this `run_id` is still
    exactly what the row holds. Then a new number replaces it, and a skip
    (`cap` null) puts back the state it replaced. When it is not ours, a skip
    changes nothing (unless the row is gone and this run saved a cap, which
    raises), and a number is accepted only if the row still holds what
    the results file saw (`seen`). `updated_at` is part of both comparisons,
    except that a machine row priced again with an identical result still
    counts as what the results file saw.

    Repeating a stored curated cap changes nothing, unless this auction's year
    is known and is not the one the cap was saved for: then the user has just
    confirmed the number for that volume, and it is saved with that year.
    """
    fmv_id, cap = save["fmv_id"], save["cap"]
    row = conn.execute(
        f"SELECT f.*, c.title, c.issue, c.year, {_CURATED_YEAR_SQL} "
        "AS curated_year FROM fmv f "
        "LEFT JOIN comics c ON c.id = f.comic_id WHERE f.id = ?",
        (fmv_id,)).fetchone()
    last = conn.execute(
        "SELECT cap, year, saved_at, before FROM fmv_curations "
        "WHERE fmv_id = ? AND run_id = ? ORDER BY id DESC LIMIT 1",
        (fmv_id, run_id)).fetchone()
    ours = (row is not None and last is not None
            and (row["provenance"], row["ceiling_cap"], row["updated_at"])
            == ("hand", last["cap"], last["saved_at"]))
    if not ours:
        if cap is None:
            # BUI-1572: a merge can move this run's cap to another fmv id. A
            # quiet no-op here would leave the retracted cap live.
            if row is None and conn.execute(
                    "SELECT 1 FROM fmv_curations WHERE run_id = ?",
                    (run_id,)).fetchone() is not None:
                raise FmvCurationConflict(
                    f"the stored row fmv_id {fmv_id} is gone; re-run comic-fmv")
            return None
        if row is None:
            raise FmvCurationConflict(
                f"the stored row fmv_id {fmv_id} is gone; re-run comic-fmv")
        name = f"{row['title']} #{row['issue']} ({row['year'] or 'no year'})"
        if (row["flag_reason"] is None or row["low"] is not None
                or row["high"] is not None):
            raise FmvCurationConflict(
                f"{name}: the comics server now holds a price for this book, "
                "so the results file is out of date; re-run comic-fmv")
        seen = save["seen"]
        if (any(row[k] != seen[k] for k in _FMV_SEEN_STATE)
                or (row["updated_at"] != seen["updated_at"]
                    and row["provenance"] != "machine")):
            raise FmvCurationConflict(
                f"{name}: the stored price changed since this results file "
                "was made; re-run comic-fmv")
    before = (json.loads(last["before"]) if ours
              else {**{k: row[k] for k in _FMV_PRICE_STATE},
                    "curated_year": row["curated_year"]})
    marks = ", ".join(f"{k} = ?" for k in _FMV_PRICE_STATE)
    repeats = ((before["provenance"], before["ceiling_cap"]) == ("hand", cap)
               and save["year"] in (None, before["curated_year"]))
    if cap is None or repeats:
        if not ours:
            return None
        conn.execute(f"UPDATE fmv SET {marks} WHERE id = ?",
                     (*(before[k] for k in _FMV_PRICE_STATE), fmv_id))
        return "restored", fmv_id
    if ours and (last["cap"], last["year"]) == (cap, save["year"]):
        return None
    now = datetime.now(timezone.utc).isoformat()
    note = save["note"] + (f" | {before['notes']}" if before["notes"] else "")
    # The book stays REFUSED: low/high stay null and the number goes in
    # `ceiling_cap`, so no report reads a deliberately low cap as fair value.
    conn.execute(f"UPDATE fmv SET {marks} WHERE id = ?",
                 ("hand", cap, "ceiling", note, now, fmv_id))
    conn.execute(
        "INSERT INTO fmv_curations (fmv_id, run_id, cap, year, saved_at, "
        "before) VALUES (?, ?, ?, ?, ?, ?)",
        (fmv_id, run_id, cap, save["year"], now, json.dumps(before)))
    return "saved", fmv_id


def record_fmv_decisions(conn: sqlite3.Connection, *, proposals: list[dict],
                         run_id: str | None = None,
                         saves: list[dict] | None = None) -> dict:
    """Save curated caps (`_apply_curated_cap`) and append the decisions to
    `fmv_proposals`, in ONE transaction: a conflict on any book saves and logs
    nothing (BUI-1569).

    A log row identical to the LATEST one for its item is a retry
    and is counted, not appended. Comparing with the latest only means a
    decision changed and then changed back is still recorded.
    Returns `{logged, duplicates, saved, restored}`; the last two are lists of
    fmv ids.
    """
    done: dict[str, list[int]] = {"saved": [], "restored": []}
    now = datetime.now(timezone.utc).isoformat()
    columns = ", ".join(_FMV_PROPOSAL_FIELDS)
    marks = ", ".join("?" for _ in _FMV_PROPOSAL_FIELDS)
    logged = duplicates = 0
    try:
        for save in saves or []:
            assert run_id is not None  # the model requires it with `saves`
            change = _apply_curated_cap(conn, run_id, save)
            if change is not None:
                done[change[0]].append(change[1])
        for p in proposals:
            values = tuple(p[f] for f in _FMV_PROPOSAL_FIELDS)
            latest = conn.execute(
                f"SELECT {columns} FROM fmv_proposals WHERE item_id = ? "
                "ORDER BY id DESC LIMIT 1", (p["item_id"],)).fetchone()
            if latest is not None and tuple(latest) == values:
                duplicates += 1
                continue
            conn.execute(
                f"INSERT INTO fmv_proposals ({columns}, created_at) "
                f"VALUES ({marks}, ?)", (*values, now))
            logged += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"logged": logged, "duplicates": duplicates, **done}


def list_fmv_proposals(conn: sqlite3.Connection, *, item_id: str | None = None,
                       limit: int = 500) -> list[dict]:
    """Newest-first proposals, each beside its auction's final price.

    The price comes from our own bid when it resolved WON or LOST, including
    one later swept to the tombstone (`_RESOLVED_STATUS_CLAUSE`), else from the comps
    ledger, whose `product_id` is the eBay item id; that is what covers a
    book we skipped. A best-offer comp is not used: its price is the list
    price. `final_price_source` is 'bids', 'comps', or null, and
    `final_price_tried` names the sources looked at.
    """
    where, params = ("WHERE item_id = ?", [item_id]) if item_id else ("", [])
    rows = [dict(r) for r in conn.execute(
        f"SELECT * FROM fmv_proposals {where} ORDER BY id DESC LIMIT ?",
        (*params, limit)).fetchall()]
    ids = sorted({r["item_id"] for r in rows})
    from_bids: dict[str, float] = {}
    from_comps: dict[str, float] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ", ".join("?" for _ in chunk)
        # Ascending id, so the newest bid row for an item wins the dict slot.
        for b in conn.execute(
            "SELECT b.item_id, b.winning_bid FROM bids b "
            f"WHERE b.item_id IN ({marks}) AND {_RESOLVED_STATUS_CLAUSE} "
            f"AND {_WINNING_BID_NOT_NULL_CLAUSE} ORDER BY b.id", chunk):
            from_bids[b["item_id"]] = b["winning_bid"]
        for c in conn.execute(
            f"SELECT product_id, price FROM comps WHERE product_id IN ({marks}) "
            "AND price IS NOT NULL AND COALESCE(best_offer, 0) = 0 "
            "ORDER BY id DESC", chunk):
            from_comps[c["product_id"]] = c["price"]
    for r in rows:
        iid = r["item_id"]
        if iid in from_bids:
            r["final_price"] = from_bids[iid]
            r["final_price_source"] = "bids"
            r["final_price_tried"] = ["bids"]
        else:
            r["final_price"] = from_comps.get(iid)
            r["final_price_source"] = "comps" if iid in from_comps else None
            r["final_price_tried"] = ["bids", "comps"]
    return rows


def append_fmv_history(
    conn: sqlite3.Connection, fmv_id: int, source: str = "upsert"
) -> None:
    """Append an immutable snapshot of `fmv_id`'s CURRENT row to fmv_history.

    Re-SELECTs the fmv row by id rather than accepting the caller's posted
    values directly — `upsert_fmv`'s CASE/COALESCE logic can leave the stored
    row different from what was posted (an n=0 stub preserves the existing
    price; a flagged row clears it), so the row actually on file after the
    upsert is the only thing worth snapshotting. `recorded_at` is copied from
    the row's own `updated_at`, matching the seeding migration below (which
    uses `fmv.updated_at`, never its own clock) — both paths agree that
    `recorded_at` means "when this reading was established," not "when we
    happened to log it."

    Commits independently (its own transaction) so the caller can wrap this
    in a try/except without the fmv upsert's own commit (already durable by
    the time this runs) being affected either way.

    Raises `ValueError` if `fmv_id` doesn't exist — callers (api_upsert_comic)
    are expected to call this immediately after `upsert_fmv` returns a fresh
    id, so a missing row here means something upstream is already broken and
    should not be swallowed silently by this function itself; the caller's
    own try/except is where "never block the write" is enforced.

    BUI-924: `certifier`/`label` are read off the `fmv` row here for the same
    reason every other field is, and are deliberately NOT parameters. A raw
    and a slab reading at one grade are two series; a snapshot that could
    claim an identity its own row does not have would interleave them.
    """
    row = conn.execute(
        "SELECT comic_id, grade, low, high, comps, confidence, flag_reason, "
        "notes, updated_at, certifier, label FROM fmv WHERE id=?",
        (fmv_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"append_fmv_history: no fmv row with id={fmv_id}")
    conn.execute(
        """
        INSERT INTO fmv_history (
            comic_id, grade, low, high, comps, confidence, flag_reason, notes,
            recorded_at, source, certifier, label
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["comic_id"], row["grade"], row["low"], row["high"],
            row["comps"], row["confidence"], row["flag_reason"], row["notes"],
            row["updated_at"], source, row["certifier"], row["label"],
        ),
    )
    conn.commit()


def _migrate_seed_fmv_history(conn: sqlite3.Connection) -> None:
    """One-time seed: one fmv_history row per existing `fmv` row (BUI-659).

    Gate: migration_state row 'seed_fmv_history' present → already ran, so a
    restart cannot double-seed. Each seeded row carries `source='backfill'`
    and `recorded_at = fmv.updated_at` (the row's own historical timestamp,
    NOT this migration's clock — a row seeded today must not claim its price
    was set today).

    IMPORTANT: Uses raw conn.execute() only — no conn.commit(). Called from
    create_tables(), which runs inside the host's per-plugin SAVEPOINT;
    committing here would destroy it (same constraint as the older
    _migrate_* functions above).
    """
    row = conn.execute(
        "SELECT 1 FROM migration_state WHERE migration='seed_fmv_history'"
    ).fetchone()
    if row is not None:
        return

    fmv_rows = conn.execute(
        "SELECT comic_id, grade, low, high, comps, confidence, flag_reason, "
        "notes, updated_at, certifier, label FROM fmv"
    ).fetchall()
    for r in fmv_rows:
        conn.execute(
            """
            INSERT INTO fmv_history (
                comic_id, grade, low, high, comps, confidence, flag_reason,
                notes, recorded_at, source, certifier, label
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'backfill', ?, ?)
            """,
            (
                r["comic_id"], r["grade"], r["low"], r["high"], r["comps"],
                r["confidence"], r["flag_reason"], r["notes"], r["updated_at"],
                r["certifier"], r["label"],
            ),
        )
    if fmv_rows:
        logger.info(
            "_migrate_seed_fmv_history: seeded %d row(s)", len(fmv_rows)
        )
    _set_migration_marker(conn, "seed_fmv_history")


# ---------------------------------------------------------------------------
# Comps ledger (BUI-656)
# ---------------------------------------------------------------------------


def upsert_comps(
    conn: sqlite3.Connection,
    comic_id: int | None,
    comps: list[dict[str, Any]],
) -> dict[str, int]:
    """Upsert a batch of comps for one book (or an identity-free backfill
    response, `comic_id=None`). One `INSERT ... ON CONFLICT DO UPDATE` per
    comp, all inside the caller's transaction (a single commit at the end).

    KTD4: a sold listing is immutable — item X cleared at $Y on date D — so
    the conflict rule is *keep the first answer*. Re-observing an already-
    known comp only ever bumps bookkeeping (`last_seen_at`, `seen_count`);
    `price`/`sold_date`/`title`/`link` are never rewritten by any branch of
    this function. When the incoming `price` or `sold_date` disagrees with
    what's on file, `conflict_count` increments and one warning names both
    the stored and incoming values — silently overwriting would let a
    provider bug rewrite history with no trace, and silently ignoring would
    make the disagreement invisible.

    Each `comp` dict is expected to carry `provider`, `product_id`, `pool`,
    and `provenance` (all required — the route's pydantic model enforces the
    closed vocabularies before this ever runs); every other key is optional
    and defaults to NULL when absent.

    BUI-924 adds three more optional keys — `certifier`, `label`, and
    `page_quality` — which default to the explicit sentinels
    'none'/'universal'/'unknown' rather than NULL, so a raw comp and a comp
    whose page quality was never read are both statable facts instead of
    absences. They are descriptive here, NOT part of the identity:
    `idx_comps_identity` is unchanged because `pool` already separates raw
    from slab and a provider's `product_id` is unique within a pool.

    Returns `{"inserted": n, "updated": n, "conflicts": n}` — a running
    total across the batch, so the caller (the ingest endpoint) can report
    exactly what happened rather than a bare 200.
    """
    now = datetime.now(timezone.utc).isoformat()
    identity_comic_id = comic_id if comic_id is not None else -1
    inserted = updated = conflicts = 0
    for comp in comps:
        # A direct caller (bypassing the route's pydantic model — e.g. a
        # future backfill script calling this function in-process) gets a
        # named error instead of a bare KeyError, matching upsert_fmv's
        # house style for its own required-field guard (`grade is required
        # for upsert_fmv`).
        missing = [k for k in ("provider", "product_id", "pool", "provenance")
                   if k not in comp]
        if missing:
            raise ValueError(
                f"comp is missing required field(s): {', '.join(missing)}"
            )
        provider = comp["provider"]
        product_id = comp["product_id"]
        pool = comp["pool"]
        price = comp.get("price")
        sold_date = comp.get("sold_date")

        # Pre-check (rather than inferring insert-vs-update from rowcount,
        # which INSERT...ON CONFLICT DO UPDATE reports identically either
        # way) both decides the counters below AND drives the conflict
        # comparison — the same comparison the persisted conflict_count
        # increment uses, so the two can't disagree. Safe without extra
        # locking: this function runs synchronously with no `await` between
        # the SELECT and the INSERT, same as every other read-then-write
        # helper in this module (upsert_fmv, upsert_comic).
        existing = conn.execute(
            "SELECT price, sold_date FROM comps "
            "WHERE provider=? AND product_id=? AND COALESCE(comic_id,-1)=? AND pool=?",
            (provider, product_id, identity_comic_id, pool),
        ).fetchone()

        conflict = False
        if existing is not None:
            if (
                price is not None
                and existing["price"] is not None
                and price != existing["price"]
            ) or (
                sold_date is not None
                and existing["sold_date"] is not None
                and sold_date != existing["sold_date"]
            ):
                conflict = True
                logger.warning(
                    "comps conflict: provider=%s product_id=%s pool=%s "
                    "comic_id=%s stored(price=%s, sold_date=%s) "
                    "incoming(price=%s, sold_date=%s)",
                    provider, product_id, pool, comic_id,
                    existing["price"], existing["sold_date"], price, sold_date,
                )

        conn.execute(
            """
            INSERT INTO comps (
                comic_id, pool, provider, product_id, title, price, sold_date,
                grade, buying_format, link, query, tier, from_cache,
                observed_at, provenance, certifier, label, page_quality,
                best_offer, seller, shipping,
                first_seen_at, last_seen_at, seen_count, conflict_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0)
            ON CONFLICT(provider, product_id, COALESCE(comic_id, -1), pool)
            DO UPDATE SET
                last_seen_at   = excluded.last_seen_at,
                seen_count     = seen_count + 1,
                conflict_count = conflict_count + ?,
                -- BUI-1234: fill a never-reported flag on a later sighting,
                -- never overwrite a stored one (KTD4: stored facts stand).
                best_offer     = COALESCE(comps.best_offer, excluded.best_offer),
                -- BUI-1480: same fill-only rule for the seller and shipping.
                seller         = COALESCE(comps.seller, excluded.seller),
                shipping       = COALESCE(comps.shipping, excluded.shipping)
            """,
            (
                comic_id, pool, provider, product_id,
                comp.get("title"), price, sold_date, comp.get("grade"),
                comp.get("buying_format"), comp.get("link"), comp.get("query"),
                comp.get("tier"), comp.get("from_cache"), comp.get("observed_at"),
                comp["provenance"],
                # BUI-924: `or <sentinel>` rather than `.get(k, <sentinel>)` —
                # an explicit `None` on the wire must land on the sentinel
                # too, not violate the NOT NULL. Same reason `upsert_fmv`
                # coalesces its own certifier/label.
                comp.get("certifier") or FMV_CERTIFIER_NONE,
                comp.get("label") or FMV_LABEL_UNIVERSAL,
                comp.get("page_quality") or COMP_PAGE_QUALITY_UNKNOWN,
                None if comp.get("best_offer") is None else int(bool(comp["best_offer"])),
                comp.get("seller"), comp.get("shipping"),
                now, now,
                1 if conflict else 0,
            ),
        )
        if existing is None:
            inserted += 1
        else:
            updated += 1
            if conflict:
                conflicts += 1

    conn.commit()
    return {"inserted": inserted, "updated": updated, "conflicts": conflicts}


def link_fmv_to_bid(
    conn: sqlite3.Connection,
    bid_id: int,
    fmv_id: int,
    is_primary: bool = False,
) -> None:
    """Insert into bid_fmvs and keep one junction per comic per bid.

    Primary links replace any prior junction pointing at the *same comic*
    (so a grade-only stub re-linked to a valued FMV collapses to one row
    rather than leaving a demoted null-valued duplicate — BUI-82) and demote
    other-comic junctions to lot members. A sole junction is always primary
    so the dashboard's grade/FMV aggregates (which key off is_primary=1)
    never blank.
    """
    if is_primary:
        # Drop prior junctions for the same comic as the new FMV; genuine
        # other-comic lot members survive and are demoted just below.
        conn.execute(
            """
            DELETE FROM bid_fmvs
            WHERE bid_id = ?
              AND fmv_id != ?
              AND fmv_id IN (
                  SELECT other.id FROM fmv other
                  JOIN fmv target ON target.comic_id = other.comic_id
                  WHERE target.id = ?
              )
            """,
            (bid_id, fmv_id, fmv_id),
        )
        conn.execute(
            "UPDATE bid_fmvs SET is_primary=0 WHERE bid_id=? AND fmv_id != ?",
            (bid_id, fmv_id),
        )
        conn.execute(
            """
            INSERT INTO bid_fmvs (bid_id, fmv_id, is_primary)
            VALUES (?, ?, 1)
            ON CONFLICT(bid_id, fmv_id) DO UPDATE SET is_primary = 1
            """,
            (bid_id, fmv_id),
        )
        conn.execute("UPDATE bids SET fmv_id=? WHERE id=?", (fmv_id, bid_id))
    else:
        conn.execute(
            "INSERT OR IGNORE INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, 0)",
            (bid_id, fmv_id),
        )
        # A sole junction must be primary, else cond_grade/fmv blank out.
        sole = conn.execute(
            "SELECT COUNT(*) FROM bid_fmvs WHERE bid_id=?", (bid_id,)
        ).fetchone()[0] == 1
        if sole:
            conn.execute(
                "UPDATE bid_fmvs SET is_primary=1 WHERE bid_id=? AND fmv_id=?",
                (bid_id, fmv_id),
            )
            conn.execute("UPDATE bids SET fmv_id=? WHERE id=?", (fmv_id, bid_id))
    conn.commit()


def get_primary_fmv_for_bid(conn: sqlite3.Connection, bid_id: int) -> sqlite3.Row | None:
    """Return the primary fmv row (with comic fields) for a bid."""
    return conn.execute(
        """
        SELECT f.*, c.title, c.issue, c.year, c.locg_id, c.locg_variant_id
        FROM bid_fmvs bf
        JOIN fmv f ON f.id = bf.fmv_id
        JOIN comics c ON c.id = f.comic_id
        WHERE bf.bid_id = ? AND bf.is_primary = 1
        LIMIT 1
        """,
        (bid_id,),
    ).fetchone()


# ---------------------------------------------------------------------------
# fmv remediation: unlink a bid's link, retire an orphaned stub (BUI-1023/1030)
# ---------------------------------------------------------------------------

FMV_FLAG_SUPERSEDED = "superseded"
"""`fmv.flag_reason` of a retired stub (BUI-1030). Written ONLY by
`retire_fmv_stub`; it is deliberately NOT in `models.FMV_FLAG_REASONS` (the
vocabulary `comic-fmv` may POST), so a producer can never emit it. `fmv.
flag_reason` has no CHECK constraint, and every reader treats any non-NULL
value as "flagged, not an FMV" (routes `_guidance_for` falls back to generic
needs_manual advice; the dashboard shows the flag marker with the raw value)."""


class FmvRemediationRefused(Exception):
    """A remediation precondition failed; the route maps it to a 4xx."""

    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


def _fmv_brief(conn: sqlite3.Connection, fmv_id: int) -> dict[str, Any] | None:
    """fmv row + its comic, read as two plain queries (never a JOIN, so a row
    whose comic vanished still reports)."""
    f = conn.execute(
        "SELECT id, comic_id, grade, certifier, label, low, high, comps, "
        "flag_reason, notes FROM fmv WHERE id = ?",
        (fmv_id,),
    ).fetchone()
    if f is None:
        return None
    out = dict(f)
    c = conn.execute(
        "SELECT id, title, issue, year, variant FROM comics WHERE id = ?",
        (f["comic_id"],),
    ).fetchone()
    out["comic"] = dict(c) if c is not None else None
    return out


def unlink_fmv_from_bid(
    conn: sqlite3.Connection,
    item_id: str,
    fmv_id: int,
    *,
    bid_id: int | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Remove one `bid_fmvs` link (bid -> fmv) (BUI-1023).

    `link_fmv_to_bid` only adds or demotes; a wrong link could never be taken
    off without a DB write. `fmv_id` is an `fmv.id`, not a comic id.

    `item_id` is NOT unique across `bids` rows (re-adds, tombstones), so every
    row with that item_id is examined and the ones carrying the link are the
    candidates: exactly one -> act on it; several -> refuse 409 unless the
    caller names `bid_id`. A row "carries the link" when it has a `bid_fmvs`
    row for `fmv_id` OR its legacy `bids.fmv_id` equals `fmv_id` (the latter
    alone is a dangling pointer, still cleared). No candidate -> 404, whose
    detail lists each bid row's current links so a wrong-id mistake (a comic
    id passed as an fmv id) is visible.

    Legacy `bids.fmv_id` choice: if the removed link was the primary (or the
    legacy column equals `fmv_id`), the column is REPOINTED to the remaining
    primary; with no remaining primary the lowest-`fmv_id` remaining link is
    promoted to primary (a bid with links and no primary blanks the
    dashboard's grade/FMV aggregates, see `link_fmv_to_bid`); with nothing
    remaining it is set NULL. Otherwise the column is left alone.

    Does not commit; the caller owns the transaction.
    """
    bids = conn.execute(
        "SELECT id, item_id, status, fmv_id FROM bids WHERE item_id = ? "
        "ORDER BY id",
        (item_id,),
    ).fetchall()
    if not bids:
        raise FmvRemediationRefused(404, f"Item {item_id} not in DB")
    if bid_id is not None:
        bids = [b for b in bids if b["id"] == bid_id]
        if not bids:
            raise FmvRemediationRefused(
                404, f"bid row {bid_id} is not a row of item {item_id}"
            )

    def _links(b_id: int) -> list[dict[str, Any]]:
        return [
            dict(r) for r in conn.execute(
                "SELECT fmv_id, is_primary FROM bid_fmvs WHERE bid_id = ? "
                "ORDER BY fmv_id",
                (b_id,),
            ).fetchall()
        ]

    candidates = []
    for b in bids:
        links = _links(b["id"])
        if b["fmv_id"] == fmv_id or any(l["fmv_id"] == fmv_id for l in links):
            candidates.append((b, links))
    if not candidates:
        raise FmvRemediationRefused(404, {
            "message": f"no link from item {item_id} to fmv {fmv_id}",
            "bid_rows": [
                {"bid_id": b["id"], "status": b["status"],
                 "legacy_fmv_id": b["fmv_id"],
                 "links": [
                     {**l, "comic_id": (_fmv_brief(conn, l["fmv_id"]) or {}).get("comic_id")}
                     for l in _links(b["id"])
                 ]}
                for b in bids
            ],
        })
    if len(candidates) > 1:
        raise FmvRemediationRefused(409, {
            "message": "item_id matches several bid rows carrying this link; "
                       "pass bid_id to choose one",
            "candidate_bid_ids": [b["id"] for b, _ in candidates],
        })

    bid, links = candidates[0]
    removed = next((l for l in links if l["fmv_id"] == fmv_id), None)
    remaining = [l for l in links if l["fmv_id"] != fmv_id]
    was_primary = bool(removed and removed["is_primary"])
    legacy_before = bid["fmv_id"]
    legacy_after = legacy_before
    promoted: int | None = None
    if was_primary or legacy_before == fmv_id:
        primaries = [l["fmv_id"] for l in remaining if l["is_primary"]]
        if primaries:
            legacy_after = primaries[0]
        elif remaining:
            promoted = remaining[0]["fmv_id"]
            legacy_after = promoted
        else:
            legacy_after = None

    report = {
        "dry_run": dry_run,
        "item_id": item_id,
        "bid": {"bid_id": bid["id"], "status": bid["status"]},
        "removed_link": {
            "fmv_id": fmv_id,
            "was_primary": was_primary,
            "bid_fmvs_row_existed": removed is not None,
            "fmv": _fmv_brief(conn, fmv_id),
        },
        "legacy_fmv_id_before": legacy_before,
        "legacy_fmv_id_after": legacy_after,
        "promoted_fmv_id": promoted,
        "remaining_links": [
            {**l, "is_primary": 1 if l["fmv_id"] == promoted else l["is_primary"]}
            for l in remaining
        ],
    }
    if not dry_run:
        conn.execute(
            "DELETE FROM bid_fmvs WHERE bid_id = ? AND fmv_id = ?",
            (bid["id"], fmv_id),
        )
        if promoted is not None:
            conn.execute(
                "UPDATE bid_fmvs SET is_primary = 1 WHERE bid_id = ? AND fmv_id = ?",
                (bid["id"], promoted),
            )
        if legacy_after != legacy_before:
            conn.execute(
                "UPDATE bids SET fmv_id = ? WHERE id = ?", (legacy_after, bid["id"])
            )
        logger.info(
            "unlink_fmv_from_bid: item=%s bid=%s fmv=%s legacy %s->%s promoted=%s",
            item_id, bid["id"], fmv_id, legacy_before, legacy_after, promoted,
        )
    return report


# Columns known to hold an fmv id, and how `retire_fmv_stub` repoints them.
_KNOWN_FMV_REFS = {("bid_fmvs", "fmv_id"), ("bids", "fmv_id")}


def _fmv_referencing_columns(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Every (table, column) that stores an fmv id, discovered from the live
    schema: any column named `fmv_id`, or declared as a foreign key to
    `fmv`. Schema-driven so a future referencing column cannot be silently
    skipped by the retire route's inbound check."""
    found: set[tuple[str, str]] = set()
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'"
    ).fetchall()]
    for t in tables:
        for col in conn.execute(f'PRAGMA table_info("{t}")').fetchall():
            if col[1] == "fmv_id":
                found.add((t, "fmv_id"))
        for fk in conn.execute(f'PRAGMA foreign_key_list("{t}")').fetchall():
            if fk[2] == "fmv":
                found.add((t, fk[3]))
    return sorted(found)


_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)


def _identity_title(title: str | None, issue: str | None) -> str:
    """Same normalization as apps/fmv `_normalize_book_title` (strip a leading
    article, then an embedded `#<issue>`/trailing issue token), then casefolded
    with whitespace collapsed. Mirrored here because apps/fmv is not importable
    from the server."""
    t = _ARTICLE_RE.sub("", title or "").strip()
    issue_str = str(issue).strip() if issue else ""
    if t and issue_str:
        t = re.sub(rf"#\s*{re.escape(issue_str)}\b", "", t, flags=re.IGNORECASE)
        t = re.sub(rf"(?<!\d){re.escape(issue_str)}\s*$", "", t.strip())
    return re.sub(r"\s+", " ", t).strip().casefold()


def _retire_identity_check(stub: dict[str, Any], repl: dict[str, Any]) -> dict[str, Any]:
    """Compare two fmv briefs field by field; returns per-field results plus
    `ok`. Title/issue/variant/grade/certifier/label must match; year must
    match when BOTH are known (an X-Men #2 of 1963 and of 1991 are different
    books) and is reported `skipped_null` when either is NULL."""
    sc, rc = stub["comic"], repl["comic"]
    checks: dict[str, Any] = {}
    if sc is None or rc is None:
        return {"ok": False, "comic_missing": True, "checks": checks}
    checks["title"] = {
        "stub": sc["title"], "replacement": rc["title"],
        "match": _identity_title(sc["title"], sc["issue"])
        == _identity_title(rc["title"], rc["issue"]),
    }
    checks["issue"] = {
        "stub": sc["issue"], "replacement": rc["issue"],
        "match": str(sc["issue"]).strip() == str(rc["issue"]).strip(),
    }
    sv = (sc["variant"] or "").strip().casefold()
    rv = (rc["variant"] or "").strip().casefold()
    checks["variant"] = {"stub": sc["variant"], "replacement": rc["variant"],
                         "match": sv == rv}
    checks["grade"] = {"stub": stub["grade"], "replacement": repl["grade"],
                       "match": float(stub["grade"]) == float(repl["grade"])}
    for k in ("certifier", "label"):
        checks[k] = {"stub": stub[k], "replacement": repl[k],
                     "match": stub[k] == repl[k]}
    if sc["year"] is None or rc["year"] is None:
        checks["year"] = {"stub": sc["year"], "replacement": rc["year"],
                          "match": True, "skipped_null": True}
    else:
        checks["year"] = {"stub": sc["year"], "replacement": rc["year"],
                          "match": sc["year"] == rc["year"]}
    return {"ok": all(c["match"] for c in checks.values()), "checks": checks}


def retire_fmv_stub(
    conn: sqlite3.Connection,
    stub_id: int,
    replacement_id: int,
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Retire an orphaned, unpriced fmv stub onto its replacement (BUI-1030).

    Raises `FmvRemediationRefused` (404 missing row; 409 with a `reasons`
    list otherwise) when the stub is the replacement, is priced, carries a
    flag other than `superseded`, fails the identity check against the
    replacement, or is referenced from a column this function does not know
    how to repoint. All failing reasons are reported together.

    INBOUND paths are queried DIRECTLY, each a plain single-table SELECT,
    never through a JOIN (BUI-626: `bids.fmv_id` has no enforced FK, so a
    JOIN returns empty for exactly the dangling reference): `bid_fmvs.fmv_id`,
    `bids.fmv_id`, plus every other referencing column found in the live
    schema (`_fmv_referencing_columns`). A reference in an unknown column
    refuses the retire rather than being ignored.

    Apply (one transaction, caller-owned; verified by a post-check that
    raises, rolling back, if any inbound reference to the stub survives):
    each `bid_fmvs` row is repointed to the replacement (when the bid already
    links the replacement the stub row is dropped and the replacement takes
    over primary if the stub's row was primary); `bids.fmv_id` equal to the
    stub is repointed (a dangling pointer with no junction row is repointed,
    not turned into a new link); the stub is stamped
    `flag_reason='superseded'` with a `superseded_by=<id>` note token. The row
    is never DELETEd, so the audit trail stays and cascades cannot fire.
    """
    if stub_id == replacement_id:
        raise FmvRemediationRefused(409, "replacement_fmv_id equals the stub")
    stub = _fmv_brief(conn, stub_id)
    if stub is None:
        raise FmvRemediationRefused(404, f"stub fmv {stub_id} not in DB")
    repl = _fmv_brief(conn, replacement_id)
    if repl is None:
        raise FmvRemediationRefused(404, f"replacement fmv {replacement_id} not in DB")

    reasons: list[str] = []
    if stub["high"] is not None or stub["low"] is not None:
        reasons.append("stub is priced (low/high not NULL); only unpriced stubs retire")
    if stub["flag_reason"] not in (None, FMV_FLAG_SUPERSEDED):
        reasons.append(f"stub carries flag_reason {stub['flag_reason']!r}; not retired over a flag")
    identity = _retire_identity_check(stub, repl)
    if not identity["ok"]:
        failed = [k for k, v in identity["checks"].items() if not v["match"]]
        reasons.append("identity mismatch: " + (", ".join(failed) or "comic row missing"))
    if repl["flag_reason"] == FMV_FLAG_SUPERSEDED:
        # A retired row is not a home for links. (A replacement flagged for
        # another reason, e.g. too_sparse, is fine: it is the live row, and
        # its flag is visible in the report.)
        reasons.append("replacement is itself superseded")

    def _inbound() -> dict[str, Any]:
        bf = [dict(r) for r in conn.execute(
            "SELECT bid_id, fmv_id, is_primary FROM bid_fmvs WHERE fmv_id = ? "
            "ORDER BY bid_id", (stub_id,)).fetchall()]
        for row in bf:
            b = conn.execute(
                "SELECT id, item_id, status FROM bids WHERE id = ?",
                (row["bid_id"],)).fetchone()
            row["bid"] = dict(b) if b is not None else None
            row["bid_row_missing"] = b is None
            row["bid_already_links_replacement"] = conn.execute(
                "SELECT 1 FROM bid_fmvs WHERE bid_id = ? AND fmv_id = ?",
                (row["bid_id"], replacement_id)).fetchone() is not None
        bids_ptr = [dict(r) for r in conn.execute(
            "SELECT id, item_id, status, fmv_id FROM bids WHERE fmv_id = ? "
            "ORDER BY id", (stub_id,)).fetchall()]
        linked = {r["bid_id"] for r in bf}
        for row in bids_ptr:
            row["dangling"] = row["id"] not in linked
        other = []
        for t, c in _fmv_referencing_columns(conn):
            if (t, c) in _KNOWN_FMV_REFS:
                continue
            n = conn.execute(
                f'SELECT COUNT(*) FROM "{t}" WHERE "{c}" = ?', (stub_id,)
            ).fetchone()[0]
            other.append({"table": t, "column": c, "count": n})
        return {"bid_fmvs": bf, "bids_fmv_id": bids_ptr, "other": other}

    inbound = _inbound()
    unknown = [o for o in inbound["other"] if o["count"]]
    if unknown:
        reasons.append(f"references in columns this route cannot repoint: {unknown}")

    report: dict[str, Any] = {
        "dry_run": dry_run,
        "stub": stub,
        "replacement": repl,
        "identity_check": identity,
        "inbound": inbound,
        "scanned_reference_columns": [
            {"table": t, "column": c} for t, c in _fmv_referencing_columns(conn)
        ],
    }
    if reasons:
        raise FmvRemediationRefused(409, {"reasons": reasons, **report})

    report["retired"] = False
    if dry_run:
        return report

    for row in inbound["bid_fmvs"]:
        if row["bid_already_links_replacement"]:
            conn.execute(
                "DELETE FROM bid_fmvs WHERE bid_id = ? AND fmv_id = ?",
                (row["bid_id"], stub_id))
            if row["is_primary"]:
                conn.execute(
                    "UPDATE bid_fmvs SET is_primary = 1 "
                    "WHERE bid_id = ? AND fmv_id = ?",
                    (row["bid_id"], replacement_id))
        else:
            conn.execute(
                "UPDATE bid_fmvs SET fmv_id = ? WHERE bid_id = ? AND fmv_id = ?",
                (replacement_id, row["bid_id"], stub_id))
    conn.execute(
        "UPDATE bids SET fmv_id = ? WHERE fmv_id = ?", (replacement_id, stub_id))
    token = f"superseded_by={replacement_id}"
    note = stub["notes"]
    new_notes = token if not note else (note if token in note else f"{note} | {token}")
    conn.execute(
        "UPDATE fmv SET flag_reason = ?, notes = ? WHERE id = ?",
        (FMV_FLAG_SUPERSEDED, new_notes, stub_id))

    left = _inbound()
    if left["bid_fmvs"] or left["bids_fmv_id"]:
        raise RuntimeError(
            f"retire_fmv_stub post-check: references to fmv {stub_id} survived"
        )
    logger.info("retire_fmv_stub: stub=%s -> replacement=%s", stub_id, replacement_id)
    report["retired"] = True
    return report


# ---------------------------------------------------------------------------
# Read path
# ---------------------------------------------------------------------------


def list_comics(
    conn: sqlite3.Connection,
    title: str | None = None,
    issue: str | None = None,
    year: int | None = None,
    grade: float | None = None,
    locg_id: int | None = None,
    locg_variant_id: int | None = None,
    variant: str | None = None,
    max_age_days: float | None = None,
    certifier: str | None = None,
) -> list[sqlite3.Row]:
    """Return comics enriched with FMV data. One row per (comic, fmv) pair.

    locg_id: filter to one canonical issue (used by comic-fmv to look up a
        fresh FMV by LOCG ID + grade without juggling title spellings).
    locg_variant_id: BUI-139 — two variant rows of one issue share the same
        issue-level locg_id (only locg_variant_id differs), so a locg_id+grade
        lookup alone is variant-blind and can return a base cover's FMV for a
        Newsstand variant (a different price tier). When set, scope to that
        exact variant. (Base/NULL-variant disambiguation is done caller-side in
        comic-fmv's _db_lookup, since an absent query param can't express NULL.)
    variant: BUI-777 — `comics.variant` is the THIRD component of the identity
        `upsert_comic` keys a row on, alongside (title, issue). Until now this
        column was neither returned nor filterable, which made every consumer
        of this endpoint variant-blind about the one field that decides which
        row a write lands on. Matched case-SENSITIVELY and with no trimming,
        deliberately: the identity indexes key on `COALESCE(variant,'')` with
        no `LOWER` and no collation (see `_extract_edition_designation`), so
        matching any less strictly here would claim rows the write itself
        would not resolve onto. Like `locg_variant_id`, an absent query param
        cannot express "variant IS NULL" (the base edition) — only "no
        filter" — so a caller that must distinguish the base edition from its
        variant siblings has to narrow on the returned `variant` field
        client-side. `comic-fmv`'s hand-priced guard does exactly that and
        never sends this param; it exists for ad hoc and dashboard queries.
    max_age_days: if set, only return rows where the joined fmv.updated_at
        is within the last N days. Stale rows are excluded so callers can't
        accidentally reuse outdated FMVs.
    certifier: BUI-924 — scope to one price market. Unlike every other filter
        here, an ABSENT parameter is not "no filter": it means `'none'`, the
        raw market. That is the fail-closed direction and it is the whole
        point. Every caller that exists today (`comic-fmv`'s cache lookup, the
        dashboard, ad hoc queries) was written when `fmv` held raw prices
        only, and handing one of them a CGC slab's band because it did not
        know to ask would set a raw bid cap off a slab market — several times
        the right number. A caller that wants a slab row has to name it.

        The filter lives in the JOIN's ON clause, not the WHERE, so it
        narrows which fmv row joins rather than turning the LEFT JOIN into an
        inner one: a comic with no fmv rows at all still comes back (with
        NULL fmv fields), exactly as before, and so does one whose only rows
        are slabs — unpriced from a raw caller's point of view, which is the
        truth.
    """
    if certifier is not None and certifier not in FMV_CERTIFIERS:
        # Loud rather than silently empty: an unrecognized value (a 'CGC'
        # that should have been 'cgc') would otherwise read as "this book has
        # no price on file", which is indistinguishable from the truth and
        # sends the caller off to fetch one.
        raise ValueError(
            f"unknown certifier {certifier!r} (expected one of {FMV_CERTIFIERS})"
        )
    clauses: list[str] = []
    params: list[Any] = []
    if title is not None:
        clauses.append("LOWER(c.title) = LOWER(?)")
        params.append(title)
    if issue is not None:
        clauses.append("c.issue = ?")
        params.append(issue)
    if year is not None:
        clauses.append("c.year = ?")
        params.append(year)
    if grade is not None:
        clauses.append("f.grade = ?")
        params.append(grade)
    if locg_id is not None:
        clauses.append("c.locg_id = ?")
        params.append(locg_id)
    if locg_variant_id is not None:
        clauses.append("c.locg_variant_id = ?")
        params.append(locg_variant_id)
    if variant is not None:
        clauses.append("c.variant = ?")
        params.append(variant)
    if max_age_days is not None:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=max_age_days)).isoformat()
        clauses.append("f.updated_at IS NOT NULL AND f.updated_at >= ?")
        params.append(cutoff)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return conn.execute(
        f"""
        SELECT c.id, c.title, c.issue, c.year, c.locg_id, c.locg_variant_id,
               -- BUI-777: the third component of `upsert_comic`'s row identity
               -- (title, issue, variant). Serving it is what lets a caller key
               -- its lookup on exactly what the WRITE keys on; without it a
               -- (title, issue, grade) query can answer with a base cover AND
               -- its Newsstand sibling and no way to tell which row a write
               -- would land on. Like `fmv_provenance` below, it must be on
               -- EVERY row, not just the ones the dashboard renders.
               --
               -- The KEY's mere presence is load-bearing too: `comic-fmv`
               -- distinguishes "this server serves variant, and this row's is
               -- NULL" from "this server predates the column" by whether the
               -- key exists at all, and falls back to the old variant-blind
               -- fail-closed behavior for the latter. Removing it from this
               -- SELECT would therefore not un-protect anything — it would
               -- restore the older, lossier protection.
               c.variant,
               f.id AS fmv_id, f.grade,
               f.low AS fmv_low, f.high AS fmv_high, f.comps AS fmv_comps,
               f.confidence AS fmv_confidence, f.notes AS fmv_notes,
               f.flag_reason AS fmv_flag_reason,
               -- BUI-924: the rest of the price identity, and the basis the
               -- number was arrived at on. Served on EVERY row, unprefixed,
               -- for the same two reasons `variant` above is: a caller can
               -- only key its lookup on what the WRITE keys on, and the
               -- KEY'S MERE PRESENCE is the deploy-order probe — a graded
               -- client checks whether `certifier` comes back at all before
               -- it writes anything, because an old server would silently
               -- drop the field and upsert a slab price onto the raw row.
               f.certifier, f.label, f.pricing_basis,
               -- BUI-1028: the bid cap of a refused row (pricing_basis
               -- 'ceiling'); NULL on every other row.
               f.ceiling_cap AS fmv_ceiling_cap,
               -- BUI-1219: the median-anchored cap's inputs; NULL on every
               -- row that is not raw direct or was priced before BUI-1219.
               -- comic-fmv's cache hit reads them with .get, so an older
               -- server that never serves the keys keeps today's cap.
               f.median AS fmv_median, f.bid_tier AS fmv_bid_tier,
               -- BUI-1242: a slab row's bid basis (its `high` is the widened
               -- published band). The KEY's presence is part of comic-fmv's
               -- deploy-order probe, like `certifier` above.
               f.bid_high AS fmv_bid_high,
               -- BUI-769: `comic-fmv`'s hand-priced guard reads this to decide
               -- whether a default run may overwrite the row. It must be
               -- served on EVERY row this endpoint returns, not just the ones
               -- the dashboard renders — the guard's whole failure mode is a
               -- check that is correct but never reaches the data (BUI-775).
               f.provenance AS fmv_provenance,
               f.updated_at AS fmv_updated_at,
               -- BUI-1569: `comic-fmv` offers a curated cap only when this is
               -- the auction's own year. `c.year` cannot say that.
               {_CURATED_YEAR_SQL} AS fmv_curated_year
        FROM comics c
        LEFT JOIN fmv f ON f.comic_id = c.id AND f.certifier = ?
        {where}
        ORDER BY c.id, f.grade
        """,
        [certifier or FMV_CERTIFIER_NONE, *params],
    ).fetchall()


# ---------------------------------------------------------------------------
# Slab watch set (BUI-950)
# ---------------------------------------------------------------------------

# Default for SLAB_WATCH_MIN_FMV, read per request (see routes.py's
# `_read_slab_watch_min_fmv`) — the same non-disabling-default posture as
# `POLICY_FMV_MULTIPLE`/`POLICY_FMV_STALE_DAYS` in policy.py: leaving the env
# var unset does not turn threshold-based inclusion off, it falls back to
# this value. Chosen 2026-09-21 over a $50 line (~212 books) — see BUI-950.
SLAB_WATCH_DEFAULT_MIN_FMV = 100.0


def list_comics_for_slab_watch(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return every comic with its RAW high-water mark and hand override.

    One row per comic: `id`, `title`, `issue`, `year`, `variant`,
    `slab_watch` (1/0/NULL — see `_migrate_add_comics_slab_watch_column`),
    and `raw_high` — the MAX of `fmv.high` across every RAW
    (`certifier='none'`) row for that comic, at ANY grade. "Any grade" is
    deliberate: the watch-set question is "has this book EVER priced above
    the line raw", not "is its current/highest grade's price above it" — a
    book primarily priced at a lower grade can still have a high-grade `fmv`
    row from an earlier run that establishes it belongs on the slab watch
    list.

    Unlike `list_comics`, this is NOT scoped to the wish-list — it returns
    every comic in the DB. `GET /api/comics/slab-watch` does the wish-list
    intersection in Python (the wish list is a JSON store, not a SQL table),
    so this query hands it the FULL raw-high/override map to join against
    rather than being re-queried per wish item.

    A comic with no raw `fmv` row at all (LEFT JOIN, no match) gets
    `raw_high=NULL` — it can still enter the watch set by hand override
    (`slab_watch=1`), never by threshold.
    """
    return conn.execute(
        """
        SELECT c.id, c.title, c.issue, c.year, c.variant, c.slab_watch,
               c.slab_min_grade, c.slab_ceiling,
               MAX(f.high) AS raw_high
        FROM comics c
        LEFT JOIN fmv f ON f.comic_id = c.id AND f.certifier = ?
        GROUP BY c.id
        """,
        (FMV_CERTIFIER_NONE,),
    ).fetchall()


_UNSET: Any = object()


def set_comic_slab_watch(
    conn: sqlite3.Connection,
    comic_id: int,
    slab_watch: Any = _UNSET,
    *,
    min_grade: Any = _UNSET,
    ceiling: Any = _UNSET,
) -> dict[str, Any] | None:
    """Write path for `POST /api/comics/{comic_id}/slab-watch` (BUI-950,
    BUI-1416).

    Returns None when `comic_id` names no known book — the route 404s on
    that, mirroring `stamp_comps_excluded`'s contract. `slab_watch` must be
    `1` (hand include), `0` (hand exclude), or `None` (clear the override,
    fall back to `SLAB_WATCH_MIN_FMV`).

    `min_grade` (CGC 0.5-10.0) and `ceiling` (USD > 0) are the BUI-1416
    hunt-list targets. For all three arguments, leaving the argument at its
    default means "do not touch the stored value"; passing `None` clears it.
    The pydantic request model validates ranges before this is called, and
    the columns' CHECK constraints are defense in depth.

    Self-commits on the shared app singleton connection, same pattern as
    `stamp_comps_excluded` (a single-row, low-contention update) — not the
    `write_transaction`/`_write_locked()` machinery used by writes that touch
    multiple tables or gixen-cli lifecycle state.

    Returns `{comic_id, slab_watch, min_grade, ceiling}` with the stored
    values after the write.
    """
    row = conn.execute(
        "SELECT id FROM comics WHERE id = ?", (comic_id,)
    ).fetchone()
    if row is None:
        return None
    sets: list[str] = []
    params: list[Any] = []
    for col, val in (
        ("slab_watch", slab_watch),
        ("slab_min_grade", min_grade),
        ("slab_ceiling", ceiling),
    ):
        if val is not _UNSET:
            sets.append(f"{col} = ?")
            params.append(val)
    if sets:
        conn.execute(
            f"UPDATE comics SET {', '.join(sets)} WHERE id = ?",
            (*params, comic_id),
        )
        conn.commit()
    stored = conn.execute(
        "SELECT slab_watch, slab_min_grade, slab_ceiling FROM comics "
        "WHERE id = ?",
        (comic_id,),
    ).fetchone()
    logger.info(
        "set_comic_slab_watch: comic_id=%s slab_watch=%r min_grade=%r "
        "ceiling=%r", comic_id, stored[0], stored[1], stored[2],
    )
    return {
        "comic_id": comic_id,
        "slab_watch": stored[0],
        "min_grade": stored[1],
        "ceiling": stored[2],
    }


# ---------------------------------------------------------------------------
# First-party auction outcomes (BUI-286)
# ---------------------------------------------------------------------------

# Default grade-window scanned for candidate outcomes. Deliberately generous
# (matches apps/fmv's fmv_math.MAX_GRADE_WINDOW ceiling) — the caller merges
# these rows into the same comp pool build_pool() progressively narrows with
# its own ±0.5→±2.0 walk, so the *effective* grade window a first-party comp
# survives at is whatever build_pool lands on, not this default. Kept as an
# independent constant (not imported from apps/fmv) because gixen-overlay does
# not depend on apps/fmv — apps/* are uv-tool-installed, not workspace members.
DEFAULT_OUTCOME_GRADE_WINDOW = 2.0

# Default recency window (days) for "resolved recently enough to be a current
# comp". 180 days is a starting default (BUI-286); not yet tied to any decay
# curve — that is U2's job.
DEFAULT_OUTCOME_RECENCY_DAYS = 180

# R2/KTD-3 (structural invariant): WON and LOST together, in one clause, with
# no parameter to narrow it to wins alone. A caller wanting "wins only" would
# reintroduce the truncated-from-above deflation spiral (a proxy-auction win's
# winning_bid is the underbidder's max; the wins we see are the auctions we
# *didn't* lose to a higher bidder, so a wins-only sample biases low). See the
# Problem Frame in docs/plans/2026-07-04-001-feat-fmv-auction-outcome-feedback-plan.md.
_STATUS_WON = "WON"
_STATUS_LOST = "LOST"
# Single source of truth: the SQL IN-list is built from the same constants the
# Python-side bucketing in `calibration_report` compares against, so the two
# can't drift if the resolved-status set ever changes.
_OUTCOME_STATUSES_SQL = f"'{_STATUS_WON}', '{_STATUS_LOST}'"

# BUI-660: mark_bids_purged (the completed-bids sweep) and update_bid_status
# (the three BUI-371 classification sites) both tombstone a resolved bid to
# REMOVED, erasing whether it was WON or LOST — 89 first-party comps were
# already destroyed this way before `bids.prior_status` existed (see
# packages/gixen-cli/server/db.py). `prior_status` records the status a
# tombstone replaced, so a purge-swept row is still admissible: "resolved
# now, or resolved before the tombstone."
#
# The status a caller should treat as "what this bid resolved as": the live
# status normally, or the pre-tombstone status for a purge-swept REMOVED row.
# A REMOVED row whose prior_status is NULL — written before this fix, or
# tombstoned from PENDING by a BUI-371 classification site — evaluates to
# NULL here, same as any other never-resolved row; no history is fabricated
# for either.
_EFFECTIVE_STATUS_SQL = (
    "CASE WHEN b.status = 'REMOVED' THEN b.prior_status ELSE b.status END"
)
# Defined as a single IN-check against _EFFECTIVE_STATUS_SQL (not an OR of
# two separately-worded status checks) so the two constants can never drift
# apart — SQL's three-valued logic already does the right thing for a
# tombstone with no recoverable prior status: NULL IN (...) evaluates to
# NULL, which WHERE treats as "no match," excluding the row exactly as
# intended.
_RESOLVED_STATUS_CLAUSE = f"{_EFFECTIVE_STATUS_SQL} IN ({_OUTCOME_STATUSES_SQL})"

# Shared "a resolved auction" predicate fragments (BUI-286/BUI-288). Both
# `get_first_party_outcomes` (Issue A, the comp-pool feed) and
# `calibration_report` (Issue C, the loss-vs-FMV audit) build their WHERE
# clause out of exactly these fragments plus `_OUTCOME_STATUSES_SQL` above —
# there is deliberately no second, divergently-worded definition of "a
# resolved auction" anywhere in this module.

# A multi-comic lot's `winning_bid` prices the whole lot, not one book, so a
# secondary lot member (`is_primary = 0`) is not a valid per-book comp.
_PRIMARY_LINK_CLAUSE = "bf.is_primary = 1"

# NULL-price `ENDED` rows carry no trustworthy comp/signal (R3).
_WINNING_BID_NOT_NULL_CLAUSE = "b.winning_bid IS NOT NULL"

# Recency is judged the same way /api/comics/history judges "when did this
# resolve": COALESCE(auction_end_at, resolved_at), bounded to the last `days`.
# SQLite's own datetime() normalizes both sides rather than comparing against
# a Python-formatted ISO string — see the note on `get_first_party_outcomes`.
_RESOLVED_RECENCY_CLAUSE = (
    "datetime(COALESCE(b.auction_end_at, b.resolved_at)) >= datetime('now', ?)"
)


def get_first_party_outcomes(
    conn: sqlite3.Connection,
    *,
    grade: float,
    title: str | None = None,
    issue: str | None = None,
    year: int | None = None,
    locg_id: int | None = None,
    locg_variant_id: int | None = None,
    window: float = DEFAULT_OUTCOME_GRADE_WINDOW,
    days: float = DEFAULT_OUTCOME_RECENCY_DAYS,
    certifier: str = FMV_CERTIFIER_NONE,
) -> list[sqlite3.Row]:
    """Return the user's own resolved auctions for a (comic, grade) window.

    BUI-286 (Issue A in the auction-outcome-feedback plan): feeds apps/fmv's
    first-party-comp merge via GET /api/comics/outcomes, and is designed to be
    reused as-is (not forked) by the later loss-vs-FMV calibration report
    (Issue C) — both need the identical definition of "a resolved auction".

    Comic resolution mirrors `list_comics`: locg_id (+ optional
    locg_variant_id) when given, else (title, issue[, year]) case-insensitive
    on title. Returns [] (never raises) when neither identity is supplied, or
    when nothing matches — a book with no resolved auctions must fall through
    to pricing exactly as it does today, not error.

    Trustworthiness filter (R3): `b.winning_bid IS NOT NULL` AND
    `_RESOLVED_STATUS_CLAUSE` — NULL-price ENDED rows are excluded, and a
    REMOVED tombstone is admitted only when `prior_status` shows it was
    purge-swept from WON/LOST (BUI-660); a tombstone with no prior_status
    (written from PENDING, or before this column existed) stays excluded.
    `winning_bid IS NOT NULL` is kept as an explicit belt-and-suspenders check
    per R3's wording. The returned `status` column reflects this: a
    purge-swept row reports its pre-tombstone status (WON/LOST), never the
    literal `REMOVED` stored on the row — see `_EFFECTIVE_STATUS_SQL`.

    `bf.is_primary = 1` restricts to the bid's primary linked comic. A
    multi-comic lot's `winning_bid` prices the whole lot, not one book, so a
    secondary lot member (`is_primary = 0`) is not a valid per-book comp and
    is excluded — the same reasoning `get_primary_fmv_for_bid` and the
    dashboard aggregates already apply to represent "the" comic for a bid.

    Recency is judged the same way /api/comics/history judges "when did this
    resolve": `COALESCE(auction_end_at, resolved_at)`, bounded to the last
    `days`.

    `certifier` (BUI-925) scopes the outcomes to ONE market, via the joined
    `fmv` row — these rows are merged straight into `apps/fmv`'s comp pool, so
    a CGC 9.2 win at $900 landing in a raw 9.2 book's pool would drag its band
    up by the whole slab premium. Defaulted (not optional) to the raw sentinel
    for the same fail-closed reason `list_comics` uses: every caller that
    exists today was written when `fmv` held raw prices only.
    """
    if certifier not in FMV_CERTIFIERS:
        raise ValueError(
            f"unknown certifier {certifier!r} (expected one of {FMV_CERTIFIERS})"
        )
    if not locg_id and not (title and issue):
        return []

    clauses: list[str] = [_PRIMARY_LINK_CLAUSE]
    params: list[Any] = []
    if locg_id is not None:
        clauses.append("c.locg_id = ?")
        params.append(locg_id)
        if locg_variant_id is not None:
            clauses.append("c.locg_variant_id = ?")
            params.append(locg_variant_id)
    else:
        clauses.append("LOWER(c.title) = LOWER(?)")
        params.append(title)
        clauses.append("c.issue = ?")
        params.append(issue)
        if year is not None:
            clauses.append("c.year = ?")
            params.append(year)

    # BUI-925: the grade window and the certifier are ONE clause on purpose —
    # `tests/test_fmv_query_certifier_contract.py` reads each SQL string on its
    # own, so keeping them together is what makes "this fmv query is scoped to
    # one market" checkable here rather than inferred from another line.
    clauses.append("f.grade BETWEEN ? AND ? AND f.certifier = ?")
    params.extend([grade - window, grade + window, certifier])
    # BUI-660: admits a live WON/LOST row, or a REMOVED row purge-swept from
    # one (prior_status IN (WON, LOST)) — see _RESOLVED_STATUS_CLAUSE.
    clauses.append(_RESOLVED_STATUS_CLAUSE)
    clauses.append(_WINNING_BID_NOT_NULL_CLAUSE)
    # Normalize both sides through SQLite's own datetime() rather than
    # comparing against a Python-formatted ISO string: auction_end_at/
    # resolved_at are stored in SQLite's "YYYY-MM-DD HH:MM:SS" shape (space
    # separator, no offset), which does not compare correctly byte-for-byte
    # against `datetime.isoformat()`'s "T"-separated, offset-suffixed output
    # (same convention already used by /api/comics/history's own recency
    # filter, a few lines up the file in routes.py).
    clauses.append(_RESOLVED_RECENCY_CLAUSE)
    params.append(f"-{days} days")

    where = " AND ".join(clauses)
    return conn.execute(
        f"""
        SELECT b.winning_bid AS price,
               f.grade AS grade,
               COALESCE(b.auction_end_at, b.resolved_at) AS sold_date,
               {_EFFECTIVE_STATUS_SQL} AS status
        FROM bids b
        JOIN bid_fmvs bf ON bf.bid_id = b.id
        JOIN fmv f       ON f.id = bf.fmv_id
        JOIN comics c    ON c.id = f.comic_id
        WHERE {where}
        ORDER BY sold_date DESC
        """,
        params,
    ).fetchall()


# ---------------------------------------------------------------------------
# Loss-vs-FMV calibration report (BUI-288)
# ---------------------------------------------------------------------------


DEFAULT_CALIBRATION_MIN_LOSSES = 2


def calibration_report(
    conn: sqlite3.Connection,
    *,
    days: float = DEFAULT_OUTCOME_RECENCY_DAYS,
    min_losses: int = DEFAULT_CALIBRATION_MIN_LOSSES,
) -> list[dict[str, Any]]:
    """DIAGNOSTIC-ONLY audit: rank priced (comic, grade) books with evidence
    that `fmv.high` is set too low — the honest "learn from outcomes, without
    learning the wrong lesson" loop (Issue C in the auction-outcome-feedback
    plan; rebased BUI-532/BUI-543). Issues **zero writes** — this function
    contains no INSERT/UPDATE/upsert of any kind, only a single SELECT plus
    in-memory aggregation; it never touches the `fmv` table.

    **Two independent admit paths; either one surfaces a row (BUI-543):**

    1. **Win-based exceedance — the headline.** `contested_win_margin`
       (`median(winning_bid / fmv_high)` over WINS) is exact, uncensored
       evidence: a WON row's `winning_bid` is the literal price paid, no
       estimation or floor involved. `contested_win_margin > 1` admits a row
       **on its own, regardless of loss history — including a book with zero
       losses.** Before BUI-543, `contested_win_margin` was computed but
       never consulted for admission, so a book with strong confirmed
       win-based exceedance and fewer than `min_losses` losses (including
       none at all) never surfaced here no matter how strong its win
       evidence — that gap is what BUI-543 closes.
    2. **Loss-based overshoot — the labeled secondary, unchanged from
       pre-BUI-543.** See the `min_losses`/`overshoot` gates below.

    **`min_losses` governs only the loss-based signal — never a row's
    existence.** A row with a qualifying win margin surfaces however many
    losses it has, from zero up; the loss-based path still independently
    requires >= `min_losses` losses before *its own* signal counts. Raising
    or lowering `min_losses` only ever tightens or loosens the loss-based
    gate — it can never suppress a row a qualifying win margin already
    admitted, and it can never admit a row on loss count/rate alone.

    **The ranking key for the loss-based path is OVERSHOOT vs `fmv.high`,
    never raw win/loss rate.** Losing is the *intended* outcome of the 80%
    (or 60%, on low confidence) bid haircut — you are designed to lose most
    auctions by bargain-hunting below fair value, so a high loss *count* or
    *rate* is not a mispricing signal. A book that loses every auction it
    enters is working exactly as designed as long as those losses clear at or
    below `fmv.high`. The only sound loss-based signal is where the losing
    hammer price lands *relative to* `fmv.high`: persistently clearing above
    it means `fmv.high` itself is set too low. **Do not "also surface high
    loss-rate books" or add a win/loss RATE metric here** — that reintroduces
    the deflation/mispricing trap this report exists to avoid (R4 in the
    plan; see the Problem Frame in
    docs/plans/2026-07-04-001-feat-fmv-auction-outcome-feedback-plan.md). R4
    is about win/loss *rate*; it has never governed win-based *exceedance*
    (a `> 1` margin on an exact, uncensored price) — BUI-543 admits on the
    latter and still never ranks, filters, or promotes any row on a *low*
    margin, a loss count, or a loss rate.

    Reuses the exact same "a resolved auction" predicate as
    `get_first_party_outcomes` — `_RESOLVED_STATUS_CLAUSE`,
    `_PRIMARY_LINK_CLAUSE`, `_WINNING_BID_NOT_NULL_CLAUSE`, and
    `_RESOLVED_RECENCY_CLAUSE` — rather than forking a second definition
    (BUI-660 verified this report inherits the purge-durability fix rather
    than assuming it: `_RESOLVED_STATUS_CLAUSE` admits a purge-swept REMOVED
    row exactly as `get_first_party_outcomes` does, and the WON/LOST bucketing
    below reads `_EFFECTIVE_STATUS_SQL` — the pre-tombstone status — so a
    restored row still counts as its original win or loss rather than
    silently dropping out of both buckets). Unlike `get_first_party_outcomes`
    (which grade-windows around a *target* grade for a fresh pricing run),
    this report only considers a bid's own directly-linked `fmv` row
    (`bid_fmvs.fmv_id = fmv.id`, no window): calibration measures each priced
    (comic, grade) row against the auctions actually linked to it.

    Excludes: NULL `winning_bid`, `ENDED` bids and a REMOVED tombstone with no
    recoverable prior WON/LOST status (`_RESOLVED_STATUS_CLAUSE` excludes
    both), secondary lot members (`is_primary = 0`), and any `fmv` row with a
    NULL (or non-positive) `high` — an unpriced or flagged book has nothing to
    compare a hammer price against, so it is excluded rather than dividing by
    zero/NULL.

    A (comic, grade) with **fewer than `min_losses` losses** (default
    `DEFAULT_CALIBRATION_MIN_LOSSES` = 2) in-window does not get a loss-based
    admit. A single loss — however far above `fmv_high` it cleared — is
    indistinguishable from a one-off bidding war; the loss-based signal's
    "persistent" framing requires at least `min_losses` independent losses
    before the overshoot is trusted as a pattern rather than an outlier. A
    row like this can still surface via the win-based path above — the
    min_losses gate no longer decides whether the row exists at all (BUI-543).

    A (comic, grade) whose losses' median `winning_bid / fmv_high` is `<= 1`
    does not get a loss-based admit either — those losses cleared at or below
    `fmv_high`, which is the haircut doing its job, however many losses there
    are (R4: never surface on loss *count*). The gate drops the loss-based
    signal when the MEDIAN loss ratio is `<= 1`. For n >= 3 the median is
    outlier-robust — a single high-ratio loss (a bidding war) does not by
    itself drag it above 1 (e.g. ratios `[0.5, 0.6, 5.0]` have median `0.6`,
    not admitted, even though one ratio is `5.0`; note this is NOT the same
    as every individual ratio being `<= 1`). CAVEAT at the default
    `min_losses = 2`: median([a, b]) == (a + b) / 2, the mean — so a single
    blowout is only half-tempered. A pair like `[1.02, 8.0]` has median
    `4.51` and WILL admit at overshoot 4.51. The min_losses gate suppresses
    lone single-loss noise but is NOT fully outlier-robust at n = 2; the
    human reading the ranked list should weigh `loss_count` and the loss
    spread, not `overshoot` alone. The gate is written against the median
    `overshoot`, not the rate, on purpose — so a future change to the rate
    metric can't accidentally start surfacing sub-1 medians again.

    A (comic, grade) with **no wins and no losses in-window at all** has no
    calibration signal of any kind and is always omitted, regardless of
    `min_losses`.

    Returns one dict per (comic, grade) that clears either admit path above,
    each with:
      - `comic_id`, `title`, `issue`, `year`, `grade`, `certifier`, `label`,
        `fmv_high` — `certifier`/`label` (BUI-935) are the row's price
        identity beyond grade (BUI-924/925): the grouping key is still `f.id`
        (unchanged — a report row can never straddle two markets), but once a
        slab row exists two rows can share one `grade` with nothing else in
        the payload to tell them apart, so both ride along read-only, exactly
        as stored on the linked `fmv` row.
      - `loss_count`, `above_fmv_loss_count`, `above_fmv_loss_rate` (0-100,
        the % of losses where `winning_bid > fmv_high`; `above_fmv_loss_rate`
        is `None` when `loss_count` is 0)
      - `overshoot` — `median(winning_bid / fmv_high)` over losses, or `None`
        when there are no losses. A **censored, confounded upper bound** (see
        the `/comic:calibration-report` skill doc's "why it changed
        (BUI-532)" section) — reported as context on every row, and the
        ranking key only for rows whose `loss_backed` is `True`.
      - `win_count`, `contested_win_margin` — `median(winning_bid / fmv_high)`
        over wins, or `None` if there were no wins. Exact and uncensored —
        reported as context on every row, and the ranking key (and headline
        admit signal) for rows whose `win_backed` is `True`.
      - `win_backed` (bool) — `True` iff `contested_win_margin` is non-null
        and `> 1`: this row cleared the win-based admit gate by itself.
      - `loss_backed` (bool) — `True` iff `loss_count >= min_losses` and
        `overshoot` is non-null and `> 1`: this row independently clears the
        (unchanged) loss-based admit gate. At least one of `win_backed` /
        `loss_backed` is always `True` for a returned row; both can be `True`
        at once. These two booleans make a row self-describing on the
        payload alone — a caller never has to know the `min_losses` it
        requested to tell a win-backed row from a loss-backed one.

    Sorted with `win_backed` rows first (the headline — exact, uncensored
    evidence), each tier then ordered by its own metric descending
    (`contested_win_margin` within the win-backed tier, `overshoot` within
    the loss-only tier). A win-backed row always outranks a loss-only row,
    regardless of either metric's magnitude.
    """
    rows = conn.execute(
        f"""
        SELECT f.id AS fmv_id,
               c.id AS comic_id,
               c.title AS title,
               c.issue AS issue,
               c.year AS year,
               f.grade AS grade,
               f.certifier AS certifier,
               f.label AS label,
               f.high AS fmv_high,
               b.winning_bid AS winning_bid,
               {_EFFECTIVE_STATUS_SQL} AS status
        FROM bids b
        JOIN bid_fmvs bf ON bf.bid_id = b.id
        JOIN fmv f       ON f.id = bf.fmv_id
        JOIN comics c    ON c.id = f.comic_id
        WHERE {_PRIMARY_LINK_CLAUSE}
          AND {_RESOLVED_STATUS_CLAUSE}
          AND {_WINNING_BID_NOT_NULL_CLAUSE}
          AND f.high IS NOT NULL
          AND {_RESOLVED_RECENCY_CLAUSE}
        ORDER BY f.id
        """,
        (f"-{days} days",),
    ).fetchall()

    groups: dict[int, dict[str, Any]] = {}
    for row in rows:
        fmv_high = row["fmv_high"]
        if fmv_high is None or fmv_high <= 0:
            # Guard against divide-by-zero / a nonsensical zero-or-negative
            # fmv_high — belt-and-suspenders alongside the NOT NULL SQL filter.
            continue
        group = groups.setdefault(
            row["fmv_id"],
            {
                "comic_id": row["comic_id"],
                "title": row["title"],
                "issue": row["issue"],
                "year": row["year"],
                "grade": row["grade"],
                "certifier": row["certifier"],
                "label": row["label"],
                "fmv_high": fmv_high,
                "_losses": [],
                "_wins": [],
            },
        )
        ratio = row["winning_bid"] / fmv_high
        if row["status"] == _STATUS_LOST:
            group["_losses"].append(ratio)
        elif row["status"] == _STATUS_WON:
            group["_wins"].append(ratio)

    report: list[dict[str, Any]] = []
    for group in groups.values():
        losses = group.pop("_losses")
        wins = group.pop("_wins")

        loss_count = len(losses)
        overshoot = median(losses) if losses else None
        above_fmv_loss_count = sum(1 for ratio in losses if ratio > 1) if losses else 0
        above_fmv_loss_rate = (
            above_fmv_loss_count / loss_count * 100 if loss_count else None
        )

        win_count = len(wins)
        contested_win_margin = median(wins) if wins else None

        # BUI-543: two independent admit paths — either one surfaces the row.
        # Win-based: contested_win_margin is exact, uncensored evidence (a
        # WON row's winning_bid is the literal price paid) — admits on its
        # own, regardless of loss history, including a book with zero losses.
        win_backed = contested_win_margin is not None and contested_win_margin > 1
        # Loss-based: unchanged pre-BUI-543 gate (FIX 3 + R4) — requires
        # >= min_losses qualifying losses AND a median overshoot > 1.
        # min_losses governs ONLY this loss-based signal, never whether the
        # row exists at all — that governance leak onto row existence was
        # the BUI-543 bug (a zero-loss win-backed book never surfaced).
        loss_backed = (
            loss_count >= min_losses and overshoot is not None and overshoot > 1
        )
        if not (win_backed or loss_backed):
            continue  # neither admit signal clears its bar (R4)

        group["loss_count"] = loss_count
        group["above_fmv_loss_count"] = above_fmv_loss_count
        group["above_fmv_loss_rate"] = above_fmv_loss_rate
        group["overshoot"] = overshoot
        group["win_count"] = win_count
        group["contested_win_margin"] = contested_win_margin
        group["win_backed"] = win_backed
        group["loss_backed"] = loss_backed
        report.append(group)

    # BUI-543: win-backed rows headline (exact, uncensored evidence) — a
    # loss-only row never outranks one, however large its overshoot. Within
    # each tier, sort by that tier's own metric descending. Both branches of
    # the ternary are guaranteed non-None for the rows that reach them (a
    # win_backed row always has a numeric contested_win_margin; a row that
    # falls to the `else` is only here because loss_backed admitted it, which
    # requires a numeric overshoot).
    report.sort(
        key=lambda g: (
            g["win_backed"],
            g["contested_win_margin"] if g["win_backed"] else g["overshoot"],
        ),
        reverse=True,
    )
    return report


# ---------------------------------------------------------------------------
# FMV accuracy report (BUI-977)
# ---------------------------------------------------------------------------
#
# A real-estate-style fixed-window accuracy report, distinct from
# `calibration_report` above: that report ranks books whose `fmv.high` looks
# too low from win/loss evidence; this one scores every resolved auction's
# final price against the FMV band midpoint it was actually bid against, with
# no admit gate — every eligible row counts, whether the band called it well
# or badly. Diagnostic only; issues zero writes.
_STATUSES_FOR_ACCURACY_SPLIT = (_STATUS_WON, _STATUS_LOST)


def _fmv_accuracy_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate the fixed-window accuracy metrics over already-filtered
    *rows* (each a dict with numeric `price`, `low`, `high`).

    All percentages are 0-100. Every field is `None` on an empty `rows` (a
    month/status slice with no eligible auctions has no accuracy signal to
    report — this deliberately never renders as 0%, which would read as
    "perfect" rather than "no data").
    """
    n = len(rows)
    if n == 0:
        return {
            "n": 0,
            "share_within_10pct": None,
            "share_within_20pct": None,
            "mdape_pct": None,
            "mean_signed_error_pct": None,
            "in_band_pct": None,
            "above_band_pct": None,
            "below_band_pct": None,
            "median_band_width_pct": None,
        }

    abs_errors: list[float] = []
    signed_errors: list[float] = []
    widths: list[float] = []
    within_10 = within_20 = in_band = above_band = below_band = 0
    for row in rows:
        price = row["price"]
        low = row["low"]
        high = row["high"]
        mid = (low + high) / 2
        # Positive = the final price cleared above the band midpoint, i.e.
        # the band priced the book LOW relative to what it actually sold
        # for — matches the ticket's "positive = priced low" convention.
        signed = (price - mid) / mid
        abs_err = abs(signed)
        abs_errors.append(abs_err)
        signed_errors.append(signed)
        widths.append((high - low) / mid)
        if abs_err <= 0.10:
            within_10 += 1
        if abs_err <= 0.20:
            within_20 += 1
        if price > high:
            above_band += 1
        elif price < low:
            below_band += 1
        else:
            in_band += 1

    return {
        "n": n,
        "share_within_10pct": within_10 / n * 100,
        "share_within_20pct": within_20 / n * 100,
        "mdape_pct": median(abs_errors) * 100,
        "mean_signed_error_pct": sum(signed_errors) / n * 100,
        "in_band_pct": in_band / n * 100,
        "above_band_pct": above_band / n * 100,
        "below_band_pct": below_band / n * 100,
        "median_band_width_pct": median(widths) * 100,
    }


def _fmv_accuracy_split_by_status(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        status: _fmv_accuracy_metrics([r for r in rows if r["status"] == status])
        for status in _STATUSES_FOR_ACCURACY_SPLIT
    }


# ---------------------------------------------------------------------------
# Band-width slice (BUI-983)
# ---------------------------------------------------------------------------
#
# The 2026-09-24 audit (docs/audit/2026-09-24-above-band-misses.md) found that
# a quarter of the misses in the history cut sit on zero-width bands
# (`low == high`, a class BUI-528 stopped producing 2026-07-24) and another
# quarter sit on bands under 30% of the midpoint — both far worse-calibrated
# than the 50%+ bucket. These are the same four buckets that audit used, kept
# in the same order so a report reader can line the two up directly.
_WIDTH_BUCKETS = ("zero", "under_30pct", "30_50pct", "50pct_plus")


def _fmv_accuracy_width_bucket(row: dict[str, Any]) -> str:
    """Which width bucket *row* falls into, by `(high-low)/midpoint`.

    `low`/`high` are guaranteed non-None and > 0 by `_fmv_accuracy_rows`'s own
    filter, so `mid = (low+high)/2` is always > 0 here — no zero-midpoint
    guard needed. `low == high` (width exactly 0, the legacy pre-BUI-528
    shape) is checked directly rather than via the width ratio so it can
    never drift from "zero" due to float division.
    """
    low, high = row["low"], row["high"]
    if low == high:
        return "zero"
    mid = (low + high) / 2
    width = (high - low) / mid
    if width < 0.30:
        return "under_30pct"
    if width < 0.50:
        return "30_50pct"
    return "50pct_plus"


def _fmv_accuracy_split_by_width(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        bucket: _fmv_accuracy_metrics(
            [r for r in rows if _fmv_accuracy_width_bucket(r) == bucket]
        )
        for bucket in _WIDTH_BUCKETS
    }


# ---------------------------------------------------------------------------
# Pre/post BUI-528 split (BUI-983)
# ---------------------------------------------------------------------------
#
# BUI-528 (merged 2026-07-24T17:52+08:00 == 2026-07-24T09:52:00+00:00, commit
# 0e15cde) stopped writing zero-width bands. This cutoff keys on each row's
# OWN band-write timestamp (`row["band_written_at"]`: `fmv_history.recorded_at`
# for a 'history' row, `fmv.updated_at` for a 'current_fmv' fallback row — see
# the CASE in `_fmv_accuracy_rows`'s SQL) — never the auction's `ended` or
# `added_at`, either of which can land well after the band that priced it was
# actually written, misfiling an old, pre-fix band as "post". A half day of
# runway past the merge timestamp, rounded to the day boundary, matches the
# 2026-09-24 audit's "recorded on or after 2026-07-25" recent-cut definition.
_BUI_528_CUTOFF = "2026-07-25T00:00:00+00:00"

_PREPOST_BUI_528_BUCKETS = ("pre_bui_528", "post_bui_528", "unknown")


def _fmv_accuracy_prepost_bucket(row: dict[str, Any]) -> str:
    """'pre_bui_528' / 'post_bui_528' / 'unknown' for *row*, by comparing its
    `band_written_at` against `_BUI_528_CUTOFF`.

    Both sides are `datetime.now(timezone.utc).isoformat()`-shaped strings
    (fixed field widths, always a `+00:00` offset — never a bare 'Z' or a
    non-UTC offset), so plain string comparison orders them correctly even
    though `band_written_at` may carry microseconds the cutoff constant does
    not. A missing timestamp (`None` — no path is known to produce this for a
    row that reaches here, but nothing guarantees it can't) goes to the
    explicit 'unknown' bucket rather than being silently dropped or mis-sorted
    into one of the other two.
    """
    written_at = row.get("band_written_at")
    if not written_at:
        return "unknown"
    return "post_bui_528" if written_at >= _BUI_528_CUTOFF else "pre_bui_528"


def _fmv_accuracy_split_by_prepost_bui528(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        bucket: _fmv_accuracy_metrics(
            [r for r in rows if _fmv_accuracy_prepost_bucket(r) == bucket]
        )
        for bucket in _PREPOST_BUI_528_BUCKETS
    }


def _fmv_accuracy_rows(
    conn: sqlite3.Connection, *, days: float | None = None
) -> list[dict[str, Any]]:
    """The scored-auction row selection behind `fmv_accuracy_report` (BUI-977),
    factored out so `band_comparison` (BUI-979) reuses the exact same
    definition of "a resolved, per-book-scorable auction" instead of forking a
    second one. Every exclusion, the in-force-at-bid-time band lookup, and the
    leakage rationale are documented on `fmv_accuracy_report`. Each returned
    dict also carries `label` and `added_at` (internal: the report's
    `include_rows` output does not expose them).
    """
    clauses = [
        _PRIMARY_LINK_CLAUSE,
        _RESOLVED_STATUS_CLAUSE,
        _WINNING_BID_NOT_NULL_CLAUSE,
        # A lot's winning_bid prices every linked book at once, not one book
        # — excluded outright rather than picked-a-primary-and-scored, unlike
        # get_first_party_outcomes/calibration_report which only need "the"
        # representative comic for a bid.
        "(SELECT COUNT(*) FROM bid_fmvs bf2 WHERE bf2.bid_id = b.id) = 1",
    ]
    params: list[Any] = []
    if days is not None:
        clauses.append(_RESOLVED_RECENCY_CLAUSE)
        params.append(f"-{days} days")
    where = " AND ".join(clauses)

    sql_rows = conn.execute(
        f"""
        SELECT
            b.id                           AS bid_id,
            b.item_id                      AS item_id,
            c.id                           AS comic_id,
            c.title                        AS title,
            c.issue                        AS issue,
            f.grade                        AS grade,
            f.certifier                    AS certifier,
            f.label                        AS label,
            b.added_at                     AS added_at,
            {_EFFECTIVE_STATUS_SQL}        AS status,
            b.winning_bid                  AS price,
            b.notes                        AS notes,
            COALESCE(b.auction_end_at, b.resolved_at) AS ended,
            COALESCE(mh.id, mh2.id)        AS fmv_history_id,
            CASE WHEN mh.id IS NOT NULL THEN mh.low
                 WHEN mh2.id IS NOT NULL THEN mh2.low
                 ELSE f.low END AS low,
            CASE WHEN mh.id IS NOT NULL THEN mh.high
                 WHEN mh2.id IS NOT NULL THEN mh2.high
                 ELSE f.high END AS high,
            CASE WHEN mh.id IS NOT NULL THEN mh.confidence
                 WHEN mh2.id IS NOT NULL THEN mh2.confidence
                 ELSE f.confidence END AS confidence,
            CASE WHEN mh.id IS NOT NULL THEN mh.comps
                 WHEN mh2.id IS NOT NULL THEN mh2.comps
                 ELSE f.comps END AS comps,
            -- band_source keeps its pre-BUI-981 two-value contract ('history'
            -- | 'current_fmv') — both the at-added snapshot (mh) and the
            -- pre-end fallback snapshot (mh2) come from fmv_history, so both
            -- report 'history' here. `successive_snapshot_band_sets`
            -- (band_compare.py) filters on this value and then looks for a
            -- snapshot strictly before `added_at`; a mh2 row correctly finds
            -- none (by construction — mh2 only fires when mh found nothing at
            -- or before added_at) and is dropped there, so folding mh2 into
            -- 'history' cannot leak a pre_end row into that function's output.
            CASE WHEN mh.id IS NOT NULL OR mh2.id IS NOT NULL THEN 'history'
                 ELSE 'current_fmv' END AS band_source,
            -- BUI-981: finer-grained than band_source — which of the three
            -- tiers actually priced this row. 'at_added' (mh): the ideal,
            -- leakage-free case, a snapshot on file at-or-before the bid was
            -- placed. 'pre_end' (mh2): no at-added snapshot existed, but one
            -- was recorded between added_at and the auction's end — still
            -- leakage-free for THIS auction (it hadn't resolved yet when the
            -- snapshot was recorded) even though it postdates the bid.
            -- 'current': neither exists, so the live fmv row is used, which
            -- CAN already have been pulled toward this auction's own price
            -- (see the leakage note on fmv_accuracy_report). Reported so a
            -- reader can weigh/count how many rows lean on each tier.
            CASE WHEN mh.id IS NOT NULL THEN 'at_added'
                 WHEN mh2.id IS NOT NULL THEN 'pre_end'
                 ELSE 'current' END AS in_force_source,
            -- BUI-983: when THIS band was written, not when the auction
            -- ended/was added — `mh.recorded_at`/`mh2.recorded_at` for a
            -- 'history' row (the snapshot itself), else `f.updated_at` for a
            -- 'current_fmv' row (no snapshot exists, so the live row's own
            -- last write is the closest available signal). All three columns
            -- are always populated by `datetime.now(timezone.utc).isoformat()`
            -- (append_fmv_history copies recorded_at straight from
            -- fmv.updated_at — see that function's docstring), so they
            -- compare lexicographically as the same ISO-8601 UTC format; NULL
            -- (a row written by some path that never stamped a timestamp) is
            -- handled downstream as an explicit "unknown" bucket, never
            -- dropped.
            CASE WHEN mh.id IS NOT NULL THEN mh.recorded_at
                 WHEN mh2.id IS NOT NULL THEN mh2.recorded_at
                 ELSE f.updated_at END AS band_written_at
        FROM bids b
        JOIN bid_fmvs bf ON bf.bid_id = b.id
        JOIN fmv f       ON f.id = bf.fmv_id
        JOIN comics c    ON c.id = f.comic_id
        LEFT JOIN fmv_history mh ON mh.id = (
            SELECT fh.id
            FROM fmv_history fh
            WHERE fh.comic_id = f.comic_id
              AND fh.grade = f.grade
              AND fh.certifier = f.certifier
              AND fh.label = f.label
              AND fh.high IS NOT NULL AND fh.high > 0
              AND substr(fh.recorded_at, 1, 19) <= replace(b.added_at, ' ', 'T')
            ORDER BY fh.recorded_at DESC
            LIMIT 1
        )
        -- BUI-981: when no snapshot exists at-or-before added_at (mh is
        -- NULL), fall back to the EARLIEST snapshot recorded before the
        -- auction ended (i.e. between added_at, exclusive by construction —
        -- mh already ruled those out — and `ended`, inclusive) rather than
        -- jumping straight to the live, leakage-prone fmv row. Ordered ASC
        -- (oldest first) rather than DESC like mh's lookup: the earliest
        -- such snapshot sits closest to added_at, minimizing how much the
        -- band could have drifted from what was actually in force when the
        -- bid went out, while a later one in the same window risks having
        -- been nudged by other auctions' comps in the interim.
        LEFT JOIN fmv_history mh2 ON mh.id IS NULL AND mh2.id = (
            SELECT fh.id
            FROM fmv_history fh
            WHERE fh.comic_id = f.comic_id
              AND fh.grade = f.grade
              AND fh.certifier = f.certifier
              AND fh.label = f.label
              AND fh.high IS NOT NULL AND fh.high > 0
              AND substr(fh.recorded_at, 1, 19)
                  <= replace(COALESCE(b.auction_end_at, b.resolved_at), ' ', 'T')
            ORDER BY fh.recorded_at ASC
            LIMIT 1
        )
        WHERE {where}
        ORDER BY ended
        """,
        params,
    ).fetchall()

    all_rows: list[dict[str, Any]] = []
    for row in sql_rows:
        d = dict(row)
        low, high = d["low"], d["high"]
        if low is None or high is None or low <= 0 or high <= 0:
            continue
        all_rows.append(d)

    return all_rows


def fmv_accuracy_report(
    conn: sqlite3.Connection,
    *,
    days: float | None = None,
    include_rows: bool = False,
) -> dict[str, Any]:
    """DIAGNOSTIC-ONLY fixed-window FMV accuracy report (BUI-977). Read-only —
    issues zero writes.

    Scores each resolved auction's final price (`bids.winning_bid`) against
    the FMV band's midpoint `(low+high)/2`, reporting: `n`; the share within
    +/-10% and +/-20% of the midpoint; MdAPE (median absolute percentage
    error) vs the midpoint; mean signed error vs the midpoint (positive means
    the price cleared above the midpoint, i.e. the band priced the book low);
    stored-band coverage (in/above/below the `[low, high]` band); and median
    band width as a percentage of the midpoint. Reported overall, per
    calendar month of `COALESCE(auction_end_at, resolved_at)`, and split by
    WON/LOST at both the overall and per-month level (`by_status`) — see
    `_fmv_accuracy_metrics`/`_fmv_accuracy_split_by_status`.

    **The band scored is the one in force when the bid was added, not the
    current `fmv` row.** For each row this looks up the latest `fmv_history`
    snapshot for the same `(comic_id, grade, certifier, label)` with a
    positive `high` and `recorded_at <= bids.added_at`. `band_source`
    ('history' | 'current_fmv') is reported per row and tallied in
    `band_source_counts`.

    **Three-tier fallback (BUI-981) — `in_force_source`:** when no snapshot
    exists at-or-before `added_at`, this does NOT fall straight to the current
    `fmv` row. It first looks for the earliest `fmv_history` snapshot recorded
    between `added_at` and the auction's `ended` time — a snapshot the bid
    itself couldn't have influenced (it postdates the bid) but that also
    predates the auction's own resolution, so it carries none of that
    auction's own price either. Only when neither exists does the live `fmv`
    row get used. Each row's `in_force_source` says which tier fired:
    `'at_added'` (the ideal case), `'pre_end'` (BUI-981's addition), or
    `'current'` (the leakage-prone fallback) — tallied in
    `in_force_source_counts`. `band_source` keeps its original two-value
    shape: both `'at_added'` and `'pre_end'` rows report `band_source ==
    'history'` (both come from `fmv_history`), so existing consumers of
    `band_source`/`band_source_counts` are unaffected by this tier split.

    **Why the fallback matters (leakage):** `get_first_party_outcomes` feeds
    a user's own resolved auctions straight into the comp pool that prices
    later `fmv` rows, so a book's `fmv` row recorded *after* an auction ended
    can already have been pulled toward that very auction's own price. A
    fixed history snapshot recorded at any point before the auction ended —
    whether at-or-before the bid was added or only afterward but still
    pre-resolution — is free of that leakage; scoring against the live `fmv`
    row would flatter the report by partly grading the band against itself.
    The `current` fallback only fires when neither snapshot exists at all
    (e.g. a book added and priced once, never repriced since) — those rows
    are still scored (an accuracy report that silently drops them would
    undercount), but their `in_force_source` says so, so a reader can weigh
    the difference.

    **Timestamp trap:** `bids.added_at` is stored `'YYYY-MM-DD HH:MM:SS'`
    (space separator, no offset) while `fmv_history.recorded_at` is ISO
    `'YYYY-MM-DDTHH:MM:SS.ffffff+00:00'` ('T' separator, offset-suffixed) —
    comparing the two strings byte-for-byte is wrong (a `'T'` sorts after a
    space in ASCII, and the offset suffix would need stripping too). Both
    sides are normalized to a bare `'YYYY-MM-DDTHH:MM:SS'` prefix before
    comparing: `replace(b.added_at, ' ', 'T')` against
    `substr(fh.recorded_at, 1, 19)`.

    **Exclusions:** reuses the exact "a resolved auction" predicate
    `get_first_party_outcomes`/`calibration_report` use —
    `_RESOLVED_STATUS_CLAUSE` (WON or LOST, including a purge-swept REMOVED
    row via `prior_status`), `_PRIMARY_LINK_CLAUSE`, and
    `_WINNING_BID_NOT_NULL_CLAUSE` — plus `_RESOLVED_RECENCY_CLAUSE` only when
    `days` is given (unlike those two, this report defaults to no recency
    bound at all: `days=None` scores every resolved auction on file). Also
    excludes: a multi-comic lot (a bid with more than one `bid_fmvs` link —
    its `winning_bid` prices the whole lot, not one book, so no per-book
    price exists to score); and any row whose resolved band has a null or
    non-positive `low`/`high` (no midpoint to score against).

    With `include_rows=True`, also returns one row per scored auction: `bid_id`,
    `item_id`, `comic_id`, `title`, `issue`, `grade`, `certifier`, `status`,
    `price`, `low`, `high`, `band_source`, `in_force_source`, `fmv_history_id`,
    `confidence`, `comps`, `notes`, `ended` — so a later analysis ticket can
    consume the raw rows instead of only the aggregates.

    **`by_width_bucket` (BUI-983):** the same metric set as `overall`, sliced
    by band width `(high-low)/midpoint` into `zero` (`low == high` — the
    legacy shape BUI-528 stopped producing 2026-07-24), `under_30pct`,
    `30_50pct`, and `50pct_plus` — see `_fmv_accuracy_split_by_width`. The
    2026-09-24 audit found the zero-width class scores far worse than the
    rest of the baseline (docs/audit/2026-09-24-above-band-misses.md), so
    without this slice a shrinking share of legacy rows can make a later run
    look better on `overall` alone even though current pricing hasn't
    changed.

    **`by_prepost_bui528` (BUI-983):** the same metric set as `overall`,
    sliced by each row's own band-write time (`_fmv_accuracy_prepost_bucket`)
    against `_BUI_528_CUTOFF`, into `pre_bui_528`, `post_bui_528`, and
    `unknown` (no usable timestamp — reported explicitly, never dropped) —
    lets a reader compare only post-fix runs against each other instead of
    against a baseline still carrying pre-fix bands.

    **`target` and `priced_auctions` (BUI-1638):** the 50% in range at 30%
    width target, and the same metrics over every raw auction `comic-fmv`
    priced, bid on or not. See `priced_auctions.priced_auction_report`.
    """
    from gixen_overlay.priced_auctions import TARGET, priced_auction_report

    all_rows = _fmv_accuracy_rows(conn, days=days)

    band_source_counts: dict[str, int] = {}
    in_force_source_counts: dict[str, int] = {}
    for r in all_rows:
        band_source_counts[r["band_source"]] = band_source_counts.get(r["band_source"], 0) + 1
        in_force_source_counts[r["in_force_source"]] = (
            in_force_source_counts.get(r["in_force_source"], 0) + 1
        )

    by_month: dict[str, list[dict[str, Any]]] = {}
    for r in all_rows:
        ended = r["ended"]
        month = ended[:7] if ended else "unknown"
        by_month.setdefault(month, []).append(r)

    overall = _fmv_accuracy_metrics(all_rows)
    overall["by_status"] = _fmv_accuracy_split_by_status(all_rows)

    by_month_report: list[dict[str, Any]] = []
    for month in sorted(by_month):
        month_rows = by_month[month]
        month_metrics = _fmv_accuracy_metrics(month_rows)
        month_metrics["month"] = month
        month_metrics["by_status"] = _fmv_accuracy_split_by_status(month_rows)
        by_month_report.append(month_metrics)

    result: dict[str, Any] = {
        "days": days,
        "overall": overall,
        "by_month": by_month_report,
        "band_source_counts": band_source_counts,
        "in_force_source_counts": in_force_source_counts,
        "by_width_bucket": _fmv_accuracy_split_by_width(all_rows),
        "by_prepost_bui528": _fmv_accuracy_split_by_prepost_bui528(all_rows),
        "target": dict(TARGET),
        "priced_auctions": priced_auction_report(
            conn, _fmv_accuracy_metrics, days=days, include_rows=include_rows),
    }
    if include_rows:
        result["rows"] = [
            {
                "bid_id": r["bid_id"],
                "item_id": r["item_id"],
                "comic_id": r["comic_id"],
                "title": r["title"],
                "issue": r["issue"],
                "grade": r["grade"],
                "certifier": r["certifier"],
                "status": r["status"],
                "price": r["price"],
                "low": r["low"],
                "high": r["high"],
                "band_source": r["band_source"],
                "in_force_source": r["in_force_source"],
                "fmv_history_id": r["fmv_history_id"],
                "confidence": r["confidence"],
                "comps": r["comps"],
                "notes": r["notes"],
                "ended": r["ended"],
            }
            for r in all_rows
        ]
    return result


# ---------------------------------------------------------------------------
# Won-auctions cost basis (BUI-664)
# ---------------------------------------------------------------------------
#
# NOT a portfolio view. Measured on the live Mini 2026-08-03: 172 WON bids
# carry both a cost basis (bids.winning_bid) and a primary priced FMV link,
# against 2,191 owned collection rows — of which only 256 (11.7%) have
# price_paid and 71 have a gixen_item_id at all. A mark-to-market view over
# ~8% of the collection would mislead more than it informs (the deferred
# "real" portfolio view needs a cost-basis backfill across collection.json
# that is explicitly out of scope here — see BUI-664/BUI-611). So this
# function reports exactly the WON-and-FMV-linked rows and nothing else; the
# naming (`get_won_auctions_cost_basis`, not `get_portfolio`) and the
# response shape below are the deliverable as much as the query is.


def get_won_auctions_cost_basis(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Cost basis vs. current FMV for WON Gixen auctions with a linked,
    priced primary FMV. Feeds `GET /api/comics/won-auctions/value`.

    Deliberately WON-only — NOT R2/KTD-3's WON+LOST-together shape used by
    `get_first_party_outcomes`/`calibration_report` above. Those two exist to
    feed FMV pricing feedback, where a wins-only sample truncates from above
    (a proxy-auction win's winning_bid is the underbidder's max, so wins-only
    biases low) — R2 forbids narrowing THAT query to wins alone. This
    function answers a different question — "what did I pay for the ones I
    actually bought" — where a LOST auction has no purchase price by
    definition; there is no bias to introduce by excluding it, because there
    is nothing to include.

    Uses `_EFFECTIVE_STATUS_SQL` (BUI-660), not a bare `b.status = 'WON'`, so
    a WON bid later purge-swept to the REMOVED tombstone still counts via its
    `prior_status` — same tombstone-survival rule `get_first_party_outcomes`
    already applies. Reuses `_PRIMARY_LINK_CLAUSE` and
    `_WINNING_BID_NOT_NULL_CLAUSE` from that section verbatim: a secondary
    lot member isn't a valid per-book cost basis (the lot's winning_bid
    prices the whole lot), and a NULL winning_bid carries no trustworthy
    price. `f.high IS NOT NULL` additionally requires the linked FMV to
    actually be priced (not a bare grade-only stub) — otherwise there is no
    current value to compare against.

    Sorted by `unrealized_gain_loss` descending (biggest apparent winners
    first) — a fixed order, not a caller-configurable parameter; this is a
    diagnostic report, not a general-purpose query endpoint.
    """
    where = " AND ".join([
        f"{_EFFECTIVE_STATUS_SQL} = 'WON'",
        _WINNING_BID_NOT_NULL_CLAUSE,
        _PRIMARY_LINK_CLAUSE,
        "f.high IS NOT NULL",
    ])
    return conn.execute(f"""
        SELECT b.item_id,
               c.title, c.issue, c.year, f.grade,
               b.winning_bid AS cost_basis,
               f.high AS current_fmv_high,
               (f.high - b.winning_bid) AS unrealized_gain_loss,
               COALESCE(b.auction_end_at, b.resolved_at) AS won_at
        FROM bids b
        JOIN bid_fmvs bf ON bf.bid_id = b.id
        JOIN fmv f       ON f.id = bf.fmv_id
        JOIN comics c    ON c.id = f.comic_id
        WHERE {where}
        ORDER BY unrealized_gain_loss DESC
    """).fetchall()


# ---------------------------------------------------------------------------
# Comps and fmv_history read endpoints (BUI-662)
# ---------------------------------------------------------------------------

# Neither read function below is ever called from the pricing path — this
# project writes the archive and never reads it back into a price (see the
# comps-data-flywheel plan's Scope Boundaries). See
# tests/test_fmv_history.py's contract test, which greps apps/fmv for exactly
# that.

DEFAULT_COMPS_READ_LIMIT = 100
DEFAULT_FMV_HISTORY_READ_LIMIT = 100


def _resolve_comic_id(
    conn: sqlite3.Connection,
    *,
    comic_id: int | None,
    title: str | None,
    issue: str | None,
    year: int | None,
) -> int | None:
    """Resolve a `comic_id` or `(title, issue[, year])` pair to a comics.id.

    Returns None when the identity is UNRESOLVABLE: neither `comic_id` nor
    `(title AND issue)` was supplied, or what was supplied matches no row in
    `comics`. Both `get_comps` and `get_fmv_history` below treat that as
    distinct from "resolved, but nothing on file for it" — the caller 400s
    on None (wrong/unknown book) versus 200 + [] on an empty result (a known
    book we simply have no rows for yet). Same resolution shape as
    `list_comics` (case-insensitive title match, optional year).

    BUI-698: when a `year` is supplied but no row matches it exactly, falls
    back to a YEARLESS placeholder row for the same (title, issue) before
    giving up. This mirrors `upsert_comic`'s own reconciliation rule — a
    yearless row IS the same book as a later-yeared write, just "not yet
    promoted" (see its docstring's "Yeared insert finds an existing yearless
    row... promotes it"). Confirmed live: a 2026-08-07 FMV run 400'd
    `title=Invincible&issue=77&year=2011` at 05:25:45 because comic_id 743
    was still yearless at that instant — `fmv_history` shows it was promoted
    to year=2011 by a live fetch at 09:57:42, almost 4.5 hours later. Without
    this fallback, the READ path 400s on exactly the book the WRITE path
    already considers resolved, for as long as the placeholder sits
    unpromoted — which BUI-663's advisory caller hits routinely, since it
    fires precisely when a live fetch (the thing that promotes the row) has
    just failed.

    Guarded against cross-volume ambiguity (mirrors `upsert_comic`'s PER-104
    guard): the fallback only fires when the yearless row is the SOLE
    candidate for (title, issue). If a yeared row already exists at a
    DIFFERENT year, the yearless row might belong to THAT volume instead —
    resolving to it would silently answer with the wrong book, which is worse
    than the 400 it replaces. In that case resolution still fails (None).
    """
    if comic_id is not None:
        row = conn.execute(
            "SELECT id FROM comics WHERE id=?", (comic_id,)
        ).fetchone()
        return row["id"] if row is not None else None
    if title is None or issue is None:
        return None
    clauses = ["LOWER(title) = LOWER(?)", "issue = ?"]
    params: list[Any] = [title, issue]
    if year is not None:
        clauses.append("year = ?")
        params.append(year)
    row = conn.execute(
        f"SELECT id FROM comics WHERE {' AND '.join(clauses)} LIMIT 1",
        params,
    ).fetchone()
    if row is not None:
        return row["id"]
    if year is None:
        return None
    # BUI-698 fallback: no exact-year match. Only resolve onto a yearless
    # placeholder when it is the sole candidate for this (title, issue).
    other_yeared = conn.execute(
        "SELECT 1 FROM comics WHERE LOWER(title) = LOWER(?) AND issue = ? "
        "AND year IS NOT NULL LIMIT 1",
        (title, issue),
    ).fetchone()
    if other_yeared is not None:
        return None
    row = conn.execute(
        "SELECT id FROM comics WHERE LOWER(title) = LOWER(?) AND issue = ? "
        "AND year IS NULL LIMIT 1",
        (title, issue),
    ).fetchone()
    return row["id"] if row is not None else None


def get_comps(
    conn: sqlite3.Connection,
    *,
    comic_id: int | None = None,
    title: str | None = None,
    issue: str | None = None,
    year: int | None = None,
    grade: float | None = None,
    days: float | None = None,
    pool: str | None = None,
    provider: str | None = None,
    include_excluded: bool = False,
    limit: int = DEFAULT_COMPS_READ_LIMIT,
) -> list[sqlite3.Row] | None:
    """Read path for `GET /api/comics/comps` (BUI-662). Newest-first by
    `observed_at`.

    Identity: `comic_id`, or `(title, issue[, year])` — see
    `_resolve_comic_id`, which as of BUI-698 also falls back onto an
    unambiguous yearless placeholder row when a `year` is supplied but no
    exact-year match exists. Returns None when the identity is unresolvable
    (the route 400s); returns [] when it resolves to a real book with no
    comps on file (the route 200s) — "no comps" must never be confusable with
    "wrong book." The None-vs-[] contract itself is unchanged by BUI-698;
    only which identities count as "resolved" grew slightly less strict.

    `days` filters on `observed_at` (when the comp was fetched), never
    `first_seen_at` (when this row was first written to the ledger) — a
    re-observed comp's `observed_at` advances even though `first_seen_at`
    doesn't, and staleness here is about the market data's age, not the
    ledger row's age. Comparison goes through SQLite's own `datetime()`
    (mirrors `_RESOLVED_RECENCY_CLAUSE`), not a Python-formatted string, since
    `observed_at` may carry a 'Z' suffix that doesn't compare correctly
    byte-for-byte against `datetime.isoformat()`'s output.

    `include_excluded` (BUI-947) defaults to False, and that default is the
    whole point of the ticket: a BUI-946-stamped row must stop re-entering
    any pool, and the one place every reader of this ledger passes through is
    here. The ONE caller in the pricing path (`apps/fmv`'s
    `_fetch_ledger_comps`, the sanctioned exception documented on the route)
    therefore gets the filtering for free and cannot forget it — including on
    the `_graded_ledger_advisory` path, which BUI-946 had to leave unfiltered
    because it has no live fetch to learn the drops from.

    Set it True only for an AUDIT: "show me what was stamped and why" is a
    real question and the rows are kept precisely so it can be answered. It
    is never the right flag for a pool.
    """
    resolved_id = _resolve_comic_id(
        conn, comic_id=comic_id, title=title, issue=issue, year=year
    )
    if resolved_id is None:
        return None

    clauses = ["comic_id = ?"]
    params: list[Any] = [resolved_id]
    if not include_excluded:
        clauses.append("excluded_code IS NULL")
    if grade is not None:
        clauses.append("grade = ?")
        params.append(grade)
    if pool is not None:
        clauses.append("pool = ?")
        params.append(pool)
    if provider is not None:
        clauses.append("provider = ?")
        params.append(provider)
    if days is not None:
        clauses.append(
            "observed_at IS NOT NULL AND datetime(observed_at) >= datetime('now', ?)"
        )
        params.append(f"-{days} days")
    where = " AND ".join(clauses)
    params.append(limit)
    return conn.execute(
        f"""
        SELECT * FROM comps
        WHERE {where}
        ORDER BY observed_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()


def stamp_comps_excluded(
    conn: sqlite3.Connection,
    comic_id: int,
    product_ids: list[str],
    code: str,
    pool: str = "slab",
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Stamp one pool's comps of one book as excluded (BUI-947, BUI-1018).

    `dry_run=True` (BUI-1047) runs the same classification and returns the
    same counts the apply would, writing nothing. A product_id repeated in
    one call counts once as stamped and then as already_stamped, exactly as
    the apply path would see it.

    Write path for `POST /api/comics/comps/exclude`. Returns None when
    `comic_id` names no known book — the route 404s on that, the same
    "resolved vs. not resolved must never be confusable with empty" contract
    `get_comps` states above.

    THREE narrowings, each of which is a guard rather than a filter:

    * `pool` (BUI-1018) — `'slab'` (the default, so every pre-BUI-1018 caller
      is unchanged) or `'raw'`, never both in one call. A product_id is
      unique per (provider, pool), so the SAME id can exist in both pools of
      one book; the caller names the pool its evidence is about and only
      that pool's row is stamped. BUI-947 refused raw outright because every
      code came from a graded-mode guard; BUI-1009/994/1010 now hold
      evidence about raw rows (facsimile reprints, X2 copy-count lots,
      wrong-volume fetches), and `get_comps`' `excluded_code IS NULL` filter
      is pool-agnostic, so a stamped raw row leaves the raw pool too. A
      product_id that resolves to no row of the NAMED pool is reported in
      `not_found`, not stamped in the other pool.
    * `comic_id` — a product_id is unique per (provider, pool) but NOT across
      books, and the caller's evidence is always about one book's pool.
    * `excluded_code IS NULL` — the first stamp wins, so `excluded_at` stays
      the moment the row was actually first judged (the same
      first-answer-wins posture `upsert_comps` takes on a price, KTD4). A
      re-stamp is counted in `already_stamped` and changes nothing, which is
      what makes a re-run of the sweep a genuine no-op.

    `product_ids` are compared as TEXT (the column's own type) after `str()`,
    so an int-typed id from a JSON body cannot silently fail to match — the
    same normalization `_merge_slab_pool`'s `dropped_ids` uses.

    Returns `{comic_id, code, stamped, already_stamped, not_found}` where
    `not_found` lists every id that matched no row of the named pool of this
    book (no such comp, or it lives in the other pool). The caller
    gets counts AND the ids, because "I stamped 4 of the 5 I sent" is a
    different fact from "I stamped 4".

    A stamp SURVIVES re-observation: `upsert_comps`' `ON CONFLICT DO UPDATE`
    touches only `last_seen_at`/`seen_count`/`conflict_count`, so a later
    fetch that sees the listing again bumps the bookkeeping and leaves the
    stamp standing. That is the intended direction — a guard's verdict is
    about the listing's identity, which re-seeing it does not change.
    (A live comp of the same listing still prices normally; only the stored
    copy is held out, so a wrong stamp costs pool depth, never a price.)

    A wrong stamp IS correctable — see `unstamp_comps_excluded` below (BUI-962,
    `POST /api/comics/comps/unstamp`). That replaces this docstring's earlier
    claim that un-stamping was "deliberately not an API, made with a direct
    `UPDATE comps SET excluded_code = NULL`": a direct SQL write is not a
    correction path an autonomous operator can take (only `comics-api POST`
    is a sanctioned mutation of this DB), so the only honest fix was to build
    the API rather than keep pointing at one.
    """
    if conn.execute(
        "SELECT 1 FROM comics WHERE id = ?", (comic_id,)
    ).fetchone() is None:
        return None
    if pool not in COMPS_EXCLUSION_POOLS:
        raise ValueError(
            f"unknown pool {pool!r} (expected one of {COMPS_EXCLUSION_POOLS})"
        )
    if code not in COMPS_EXCLUSION_CODES:
        # Defense in depth behind `models.CompsExcludeRequest`: the column
        # carries no CHECK (see COMPS_EXCLUSION_CODES), so this is the only
        # thing standing between a direct-Python caller and a code the
        # readers would never recognize.
        raise ValueError(
            f"unknown exclusion code {code!r} "
            f"(expected one of {COMPS_EXCLUSION_CODES})"
        )

    now = datetime.now(timezone.utc).isoformat()
    stamped = 0
    already = 0
    not_found: list[str] = []
    would_stamp_ids: set[int] = set()
    for raw_pid in product_ids:
        pid = str(raw_pid)
        row = conn.execute(
            "SELECT id, excluded_code FROM comps "
            "WHERE comic_id = ? AND pool = ? AND product_id = ?",
            (comic_id, pool, pid),
        ).fetchone()
        if row is None:
            not_found.append(pid)
            continue
        if row["excluded_code"] is not None or row["id"] in would_stamp_ids:
            already += 1
            continue
        if dry_run:
            would_stamp_ids.add(row["id"])
        else:
            conn.execute(
                "UPDATE comps SET excluded_code = ?, excluded_at = ? "
                "WHERE id = ?",
                (code, now, row["id"]),
            )
        stamped += 1
    if not dry_run:
        conn.commit()
    if stamped and not dry_run:
        logger.info(
            "stamp_comps_excluded: comic_id=%s pool=%s code=%s stamped=%d "
            "already=%d not_found=%d",
            comic_id, pool, code, stamped, already, len(not_found),
        )
    result: dict[str, Any] = {
        "comic_id": comic_id,
        "pool": pool,
        "code": code,
        "stamped": stamped,
        "already_stamped": already,
        "not_found": not_found,
    }
    if dry_run:
        # Apply responses keep their pre-BUI-1047 shape byte-for-byte.
        result["dry_run"] = True
    return result


def unstamp_comps_excluded(
    conn: sqlite3.Connection,
    ids: list[int],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Clear a previously-stamped comp's `excluded_code`/`excluded_at` (BUI-962).

    The correction path for `stamp_comps_excluded` above. Write path for
    `POST /api/comics/comps/unstamp` — see that endpoint's docstring for why
    this exists: an autonomous operator may mutate the comics server's data
    only through `comics-api POST`, never a file-level `UPDATE`, so a
    correction reachable only by hand-editing SQL was no correction path at
    all for that operator.

    Scoped by the comps table's own primary key `id` — the same `id` every
    row already carries in `GET /api/comics/comps` (`SELECT *`), including on
    an `include_excluded=true` audit read, which is how an operator finds the
    row to correct in the first place. Deliberately NOT `(comic_id,
    product_id)` like `stamp_comps_excluded`: that pair exists there because
    the STAMP is a judgement about one book's pool and the caller supplies
    the book; the CORRECTION targets one already-written row an operator has
    already identified, and `id` is the one identity nothing else about that
    row (which book, which product_id, which pool) can get wrong.

    `dry_run=True` (mirrors `sweep_orphan_yearless_comics`'s own `dry_run`
    parameter, and `/api/sweep-orphans`'s default) computes and returns the
    exact same three-way partition below WITHOUT writing — so a caller can
    preview precisely what an apply call would do before committing to it.

    Every id in `ids` is independently classified into exactly one of three
    disjoint buckets, because "I would clear 2 of the 3 you gave me" is a
    different fact from "I would clear 2":

    * `unstamped` — currently stamped (`excluded_code IS NOT NULL`); cleared
      by this call (or, under `dry_run`, WOULD be).
    * `not_stamped` — a real `comps` row, but already un-stamped. Left alone;
      re-running a correction over the same ids is therefore a genuine no-op,
      the same idempotence `stamp_comps_excluded` guarantees in the other
      direction.
    * `not_found` — no `comps` row has that id at all (a typo, or a row a
      prior remediation already deleted).
    """
    unstamped: list[int] = []
    not_stamped: list[int] = []
    not_found: list[int] = []
    # De-duplicated, order preserved: a caller repeating an id in `ids` must
    # still see it classified into exactly ONE bucket, not counted twice —
    # `stamp_comps_excluded`'s interleaved read-then-write gets this for
    # free (a re-seen id reads back as already-stamped on its second pass);
    # this function reads everything up front, so it needs the dedup itself.
    for raw_id in dict.fromkeys(ids):
        row = conn.execute(
            "SELECT id, excluded_code FROM comps WHERE id = ?", (raw_id,)
        ).fetchone()
        if row is None:
            not_found.append(raw_id)
        elif row["excluded_code"] is None:
            not_stamped.append(raw_id)
        else:
            unstamped.append(raw_id)

    if not dry_run and unstamped:
        placeholders = ",".join("?" * len(unstamped))
        conn.execute(
            f"UPDATE comps SET excluded_code = NULL, excluded_at = NULL "
            f"WHERE id IN ({placeholders})",
            unstamped,
        )
        conn.commit()
        logger.info(
            "unstamp_comps_excluded: unstamped=%d not_stamped=%d not_found=%d",
            len(unstamped), len(not_stamped), len(not_found),
        )

    return {
        "dry_run": dry_run,
        "unstamped": unstamped,
        "not_stamped": not_stamped,
        "not_found": not_found,
    }


def stamp_comps_excluded_by_id(
    conn: sqlite3.Connection,
    ids: list[int],
    code: str,
    *,
    pool: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Stamp comps rows as excluded by ledger `id` (BUI-1023).

    The id-addressed counterpart to `stamp_comps_excluded`, which needs a
    `comic_id` and so cannot reach a row whose `comic_id` IS NULL. Same
    stamp-never-delete, first-stamp-wins semantics: the UPDATE is guarded by
    `excluded_code IS NULL`, so a stamped row keeps its original
    `excluded_code`/`excluded_at`.

    Each distinct id lands in exactly one bucket, and every bucket except
    `not_found` carries the identifying fields of the row (id, comic_id, pool,
    provider, product_id, title, price, sold_date, excluded_code) so the
    dry-run is itself the audit:

    * `stamped` -- unstamped, (under `dry_run`, WOULD be) stamped now.
    * `already_stamped` -- has an `excluded_code`; left exactly as it was.
    * `wrong_pool` -- `pool` was given and the row lives in the other pool.
    * `not_found` -- no comps row has that id.

    Does not commit: the caller owns the transaction. Raises ValueError on an
    unknown `code`/`pool` (defense in depth behind the request model).
    """
    if code not in COMPS_EXCLUSION_CODES:
        raise ValueError(
            f"unknown exclusion code {code!r} "
            f"(expected one of {COMPS_EXCLUSION_CODES})"
        )
    if pool is not None and pool not in COMPS_EXCLUSION_POOLS:
        raise ValueError(
            f"unknown pool {pool!r} (expected one of {COMPS_EXCLUSION_POOLS})"
        )
    now = datetime.now(timezone.utc).isoformat()
    stamped: list[dict[str, Any]] = []
    already: list[dict[str, Any]] = []
    wrong_pool: list[dict[str, Any]] = []
    not_found: list[int] = []
    for cid in dict.fromkeys(ids):
        row = conn.execute(
            "SELECT id, comic_id, pool, provider, product_id, title, price, "
            "sold_date, excluded_code FROM comps WHERE id = ?",
            (cid,),
        ).fetchone()
        if row is None:
            not_found.append(cid)
            continue
        info = dict(row)
        if pool is not None and row["pool"] != pool:
            wrong_pool.append(info)
        elif row["excluded_code"] is not None:
            already.append(info)
        else:
            if not dry_run:
                cur = conn.execute(
                    "UPDATE comps SET excluded_code = ?, excluded_at = ? "
                    "WHERE id = ? AND excluded_code IS NULL",
                    (code, now, cid),
                )
                if cur.rowcount != 1:  # lost a race since the read
                    already.append(info)
                    continue
            stamped.append(info)
    if not dry_run and stamped:
        logger.info(
            "stamp_comps_excluded_by_id: code=%s stamped=%d already=%d "
            "wrong_pool=%d not_found=%d",
            code, len(stamped), len(already), len(wrong_pool), len(not_found),
        )
    return {
        "dry_run": dry_run,
        "code": code,
        "pool": pool,
        "stamped": stamped,
        "already_stamped": already,
        "wrong_pool": wrong_pool,
        "not_found": not_found,
    }


DEFAULT_COMPS_ALL_LIMIT = 500
MAX_COMPS_ALL_LIMIT = 2000


def list_all_comps(
    conn: sqlite3.Connection,
    *,
    pool: str | None = None,
    after_id: int = 0,
    limit: int = DEFAULT_COMPS_ALL_LIMIT,
) -> list[sqlite3.Row]:
    """Page through the WHOLE `comps` ledger by id — READ-ONLY, DIAGNOSTIC/
    AUDIT ONLY (BUI-1008).

    Every other comps read (`get_comps`) resolves ONE book first
    (`comic_id`, or `(title, issue[, year])`) and cannot enumerate the
    archive without already knowing every book identity in it — exactly the
    gap a restamp sweep (`POST /api/comics/comps/restamp`'s client) needs
    closed: it must walk every stored row to recompute `grade`/`label`/
    `page_quality` against the current parser and diff. This is the
    smallest read path that closes it: a plain cursor over `id`, no book
    resolution, no join.

    `after_id` (default 0, i.e. start from the beginning — every `id` is a
    positive autoincrement primary key) is the page cursor: a caller passes
    the previous page's last row's `id` to get the next page, so paging is
    stable under concurrent inserts (a new row always sorts after every id
    already paged past) the way an OFFSET-based page would not be. `limit`
    is capped at `MAX_COMPS_ALL_LIMIT` server-side — a caller cannot request
    an unbounded single-query read of the largest table in the schema.

    **Never call this from the pricing path** — same scope boundary as
    `get_comps`/`get_fmv_history` (see their docstrings): this returns
    stored history, never something to price a book from.
    """
    limit = min(limit, MAX_COMPS_ALL_LIMIT)
    clauses = ["id > ?"]
    params: list[Any] = [after_id]
    if pool is not None:
        clauses.append("pool = ?")
        params.append(pool)
    where = " AND ".join(clauses)
    return conn.execute(
        f"SELECT * FROM comps WHERE {where} ORDER BY id LIMIT ?",
        (*params, limit),
    ).fetchall()


def restamp_comps(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Compare-and-set restamp of `comps.grade`/`label`/`page_quality`
    (BUI-998/BUI-1008).

    The GENERIC counterpart to BUI-997's one-off `certifier='none'`
    migration. BUI-997 could get away with a startup migration because its
    rule was a one-line regex the server itself could re-run against every
    row. BUI-1008's rule is `sold_comps.parse_grade` — a large, `apps/ebay`
    -only function this server cannot import (apps/fmv shells out to it;
    the overlay is not even in that dependency chain) — so the recompute has
    to happen CLIENT-side (the `apps/ebay` restamp script), and only the
    DIFF is posted here. BUI-998's label/page_quality rows are cheap enough
    to recompute the same way, so one endpoint serves both rather than
    growing a second near-identical migration.

    COMPARE-AND-SET, not blind write: each item names the row (`id`, the
    `comps` table's own primary key — same addressing as
    `unstamp_comps_excluded`, for the same reason: an operator/script already
    holds it from a prior read, and it is the one identity nothing else about
    the row can get wrong) plus `expected` (what the caller's read of the row
    believed the field held) and `new` (what the freshly-recomputed parser
    says it should hold). A row is written only when its CURRENT stored value
    still equals `expected` — if some other writer already changed it since
    the caller's read (a live re-fetch upserting a fresher grade, another
    restamp call, a hand correction), the row is reported `skipped_stale` and
    left untouched rather than overwritten blind. This is the same
    read-diff-then-conditionally-write shape `derive_pricing_basis` already
    protects the *live* upsert path with (BUI-952) — here it protects a
    *batch* one against racing the live path instead of against a stale
    caller re-running the same idea.

    `field` is one of `COMPS_RESTAMP_FIELDS` — re-checked here (defense in
    depth behind `models.CompsRestampItem`) so a direct-Python caller cannot
    supply a column name the API would refuse, the same posture
    `stamp_comps_excluded` takes on `code`. Because `field` selects a SQL
    identifier, not a bound parameter, it MUST be validated against this
    closed tuple before ever reaching an f-string — done unconditionally,
    before any row is touched.

    An unknown `id` is reported in `not_found`, never a 404/500 — a restamp
    call is a BATCH of independent items, and one stale id must not fail the
    rest of the batch (the same "report, don't obey" posture
    `stamp_comps_excluded`'s `not_found` bucket already takes on an id that
    resolves to no row, or the wrong pool).

    ONE TRANSACTION PER CALL: every compare-and-set UPDATE below runs before
    the single `conn.commit()` at the end (or not at all, under
    `dry_run=True`) — Python's sqlite3 module opens an implicit transaction
    before the first UPDATE and holds it open across the whole loop, exactly
    the pattern `stamp_comps_excluded` already relies on for the same
    guarantee. NEVER deletes — a restamp corrects a stored field in place,
    the row itself is never at risk.

    Returns `{dry_run, matched, changed, skipped_stale, not_found, results}`.
    `matched` is rows this call actually found (`changed + skipped_stale`) —
    the complement of `not_found` within `len(items)` — reported separately
    from `changed` because "I found 40 of the 42 you named" is a different
    fact from "I changed 40". `results` carries one entry per item so a
    caller can act on (or just log) exactly which id landed in which bucket,
    the same granularity `stamp_comps_excluded`'s `not_found` id list gives.
    """
    now = datetime.now(timezone.utc).isoformat()
    matched = changed = skipped_stale = not_found = 0
    results: list[dict[str, Any]] = []
    for item in items:
        field = item["field"]
        if field not in COMPS_RESTAMP_FIELDS:
            raise ValueError(
                f"unknown restamp field {field!r} "
                f"(expected one of {COMPS_RESTAMP_FIELDS})"
            )
        if field == "best_offer" and (
            item["expected"] is not None or item["new"] not in (0, 1)
        ):
            # BUI-1280 / KTD4: best_offer is FILL-ONLY (NULL -> 0/1), the
            # same rule upsert_comps's COALESCE keeps. A stored fact is
            # never rewritten, whatever the caller claims to expect.
            raise ValueError(
                "best_offer restamp is fill-only: expected must be null "
                "and new must be 0 or 1"
            )
        row_id = item["id"]
        row = conn.execute(
            f"SELECT {field} AS current_value FROM comps WHERE id = ?",
            (row_id,),
        ).fetchone()
        if row is None:
            not_found += 1
            results.append({
                "id": row_id, "field": field, "status": "not_found",
            })
            continue
        matched += 1
        current = row["current_value"]
        expected = item["expected"]
        if current != expected:
            skipped_stale += 1
            results.append({
                "id": row_id, "field": field, "status": "skipped_stale",
                "current": current, "expected": expected,
            })
            continue
        new_value = item["new"]
        if not dry_run:
            # Atomic compare-and-set: the guard lives in the UPDATE itself,
            # so a writer landing between the SELECT above and here is
            # caught (rowcount 0) instead of overwritten.
            cur = conn.execute(
                f"UPDATE comps SET {field} = ? WHERE id = ? AND {field} IS ?",
                (new_value, row_id, expected),
            )
            if cur.rowcount == 0:
                skipped_stale += 1
                results.append({
                    "id": row_id, "field": field, "status": "skipped_stale",
                    "current": current, "expected": expected,
                })
                continue
        changed += 1
        results.append({
            "id": row_id, "field": field, "status": "changed",
            "from": current, "to": new_value,
        })
    if not dry_run and changed:
        conn.commit()
        logger.info(
            "restamp_comps: matched=%d changed=%d skipped_stale=%d "
            "not_found=%d at=%s",
            matched, changed, skipped_stale, not_found, now,
        )
    return {
        "dry_run": dry_run,
        "matched": matched,
        "changed": changed,
        "skipped_stale": skipped_stale,
        "not_found": not_found,
        "results": results,
    }


def get_fmv_history(
    conn: sqlite3.Connection,
    *,
    comic_id: int | None = None,
    title: str | None = None,
    issue: str | None = None,
    year: int | None = None,
    grade: float | None = None,
    limit: int = DEFAULT_FMV_HISTORY_READ_LIMIT,
) -> list[sqlite3.Row] | None:
    """Read path for `GET /api/comics/fmv-history` (BUI-662). Newest-first by
    `recorded_at`.

    Identity and the None-vs-[] contract are identical to `get_comps` above
    (see `_resolve_comic_id`) — an unresolvable book returns None (the route
    400s), a resolved book with no history rows returns [] (the route 200s).
    """
    resolved_id = _resolve_comic_id(
        conn, comic_id=comic_id, title=title, issue=issue, year=year
    )
    if resolved_id is None:
        return None

    clauses = ["comic_id = ?"]
    params: list[Any] = [resolved_id]
    if grade is not None:
        clauses.append("grade = ?")
        params.append(grade)
    where = " AND ".join(clauses)
    params.append(limit)
    return conn.execute(
        f"""
        SELECT * FROM fmv_history
        WHERE {where}
        ORDER BY recorded_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()


# ---------------------------------------------------------------------------
# Seller-scan seen-tracking (BUI-113)
# ---------------------------------------------------------------------------


def get_seen_item_ids(
    conn: sqlite3.Connection, seller: str | None = None
) -> set[str]:
    """Return the set of seller-scan item_ids already surfaced.

    `seller` is an optional filter; omitted (the default) returns every seen
    item_id, which is what seller_scan.py wants — item_ids are globally unique
    on eBay, so a match surfaced under any seller shouldn't re-appear.
    """
    if seller is not None:
        rows = conn.execute(
            "SELECT item_id FROM seller_scan_seen WHERE seller=?", (seller,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT item_id FROM seller_scan_seen").fetchall()
    return {r["item_id"] for r in rows}


def mark_items_seen(
    conn: sqlite3.Connection, item_ids: list[str], seller: str | None = None
) -> int:
    """Record item_ids as surfaced. Returns the number of newly-inserted rows.

    INSERT OR IGNORE preserves the original first_seen_at (and seller) on a
    re-mark, so the timestamp reflects when a match was *first* shown.
    """
    inserted = 0
    for item_id in item_ids:
        cur = conn.execute(
            "INSERT OR IGNORE INTO seller_scan_seen (item_id, seller) VALUES (?, ?)",
            (item_id, seller),
        )
        inserted += cur.rowcount
    conn.commit()
    return inserted


def remove_seen_for_seller(conn: sqlite3.Connection, seller: str) -> int:
    """Remove every seller-scan seen entry for `seller` (BUI-542 `--forget`).

    Returns the number of rows removed. Deliberately scoped to one seller —
    there is no "forget everyone" call site; a targeted recovery for the
    seller whose output was lost shouldn't have a blast radius covering every
    other seller's seen-set too. Does not touch anything else: in particular
    the BUI-301 rejected-candidate cache is a separate, client-side (JSON
    file) system that this never sees.
    """
    cur = conn.execute(
        "DELETE FROM seller_scan_seen WHERE seller=?", (seller,)
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# Collection-wins seen-tracking (BUI-121)
# ---------------------------------------------------------------------------


def get_collection_wins_seen(conn: sqlite3.Connection) -> set[str]:
    """Return the set of item_ids already recorded into the collection.

    Used by /comic:collection-add to skip WON snipes that were processed in a
    prior run. No seller dimension — every recorded win is globally unique by
    item_id.
    """
    rows = conn.execute("SELECT item_id FROM collection_wins_seen").fetchall()
    return {r["item_id"] for r in rows}


def get_reversed_win_bids(
    conn: sqlite3.Connection, outbid_status: str, reversed_note: str
) -> list[sqlite3.Row]:
    """Bids rows whose Gixen WON eBay reversed to LOST (BUI-1346/BUI-1348).

    Matches on BOTH the stored eBay status and the notes marker that
    server.win_confirm writes, so a row only one of them touched is not
    reported. Includes purge-swept rows (status REMOVED, prior_status LOST):
    a win recorded into the collection before the purge is just as stale.
    The caller passes server.db's EBAY_BID_STATUS_OUTBID and
    WIN_REVERSED_NOTE so the vocabulary has one owner. Read-only.
    """
    return conn.execute(
        "SELECT id, item_id, ebay_title, status, prior_status, max_bid, "
        "winning_bid, auction_end_at, ebay_bid_checked_at FROM bids "
        "WHERE ebay_bid_status = ? AND instr(COALESCE(notes, ''), ?) > 0 "
        "ORDER BY id DESC",
        (outbid_status, reversed_note),
    ).fetchall()


def mark_collection_wins_seen(
    conn: sqlite3.Connection, item_ids: list[str]
) -> int:
    """Record item_ids as processed wins. Returns the number of newly-inserted rows.

    INSERT OR IGNORE preserves the original first_seen_at on a re-mark, so the
    timestamp reflects when a win was *first* processed.
    """
    inserted = 0
    for item_id in item_ids:
        cur = conn.execute(
            "INSERT OR IGNORE INTO collection_wins_seen (item_id) VALUES (?)",
            (item_id,),
        )
        inserted += cur.rowcount
    conn.commit()
    return inserted


def get_reversed_wins_dismissed(conn: sqlite3.Connection) -> set[str]:
    """Return the item_ids of reversed wins a human has dismissed (BUI-1355)."""
    rows = conn.execute("SELECT item_id FROM reversed_wins_dismissed").fetchall()
    return {r["item_id"] for r in rows}


def dismiss_reversed_wins(
    conn: sqlite3.Connection, item_ids: list[str], note: str | None = None
) -> int:
    """Dismiss reversed-win item_ids. Returns the number newly inserted.

    INSERT OR IGNORE keeps the original dismissed_at and note on a re-dismiss.
    """
    inserted = 0
    for item_id in item_ids:
        cur = conn.execute(
            "INSERT OR IGNORE INTO reversed_wins_dismissed (item_id, note) "
            "VALUES (?, ?)",
            (item_id, note),
        )
        inserted += cur.rowcount
    conn.commit()
    return inserted


# ---------------------------------------------------------------------------
# Rejected-writes ledger (BUI-601)
# ---------------------------------------------------------------------------

# How long a rejection stays queryable. Long enough to cover "I ran the FMV
# refresh some time last week and a book went missing" (the BUI-593 shape),
# short enough that the table stays a diagnostic surface rather than an
# archive. Pruned opportunistically on insert — there is no separate sweeper
# job to forget to run (which would itself be a fails-green instance).
REJECTED_WRITES_RETENTION_DAYS = 30

# A second, independent bound. Retention alone is time-based, so a caller stuck
# in a retry loop could still pile up unboundedly *within* the window — and a
# retry loop against a rejecting endpoint is exactly the traffic this ledger
# attracts. Capping on row id (an INTEGER PRIMARY KEY, so monotonic) keeps the
# newest N and makes the delete an indexed range scan rather than a sort. The
# cap is never allowed to be lossy for the recent past the dashboard reads:
# 5000 rows is orders of magnitude more than the 50 the badge shows or the
# handful a real incident produces.
REJECTED_WRITES_MAX_ROWS = 5000

# Default lookback for the /api/comics/health/rejections badge. A rejection
# older than this is still in the table (see retention above) and reachable by
# passing an explicit `hours`, it just doesn't light the dashboard up forever.
DEFAULT_REJECTIONS_WINDOW_HOURS = 24.0

_REJECTIONS_MAX_LIMIT = 500


def record_rejected_write(
    conn: sqlite3.Connection,
    *,
    method: str,
    path: str,
    status: int,
    query: str | None = None,
    detail: str | None = None,
    payload: str | None = None,
    at: str | None = None,
) -> int:
    """Append one refused request (write or, since BUI-707, GET) to the
    ledger. Returns its row id.

    Commit-free by design: the caller owns the transaction (routes.py writes
    through `write_transaction()` under the app-wide write lock, per BUI-408).
    `at` is injectable so tests can pin the clock; production passes None and
    gets `datetime.now(timezone.utc).isoformat()`, matching every other
    timestamp this module writes.
    """
    created_at = at or datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO rejected_writes "
        "(created_at, method, path, query, status, detail, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (created_at, method, path, query, int(status), detail, payload),
    )
    _prune_rejected_writes(conn, now=created_at)
    return int(cur.lastrowid or 0)


def _prune_rejected_writes(conn: sqlite3.Connection, *, now: str) -> int:
    """Enforce both ledger bounds — age and row count. Returns rows deleted.

    An unparseable `now` skips only the age sweep rather than raising: pruning
    is housekeeping, and letting it abort the INSERT it rides along with would
    trade a slightly oversized table for a lost rejection — the one thing this
    ledger must not do. The row cap still applies in that case.
    """
    deleted = 0
    try:
        parsed = datetime.fromisoformat(now)
    except (TypeError, ValueError):
        logger.warning("rejected_writes prune skipped: unparseable timestamp %r", now)
    else:
        cutoff = (parsed - timedelta(days=REJECTED_WRITES_RETENTION_DAYS)).isoformat()
        deleted += conn.execute(
            "DELETE FROM rejected_writes WHERE created_at < ?", (cutoff,)
        ).rowcount
    deleted += conn.execute(
        "DELETE FROM rejected_writes WHERE id <= "
        "(SELECT MAX(id) FROM rejected_writes) - ?",
        (REJECTED_WRITES_MAX_ROWS,),
    ).rowcount
    return deleted


def rejected_writes_report(
    conn: sqlite3.Connection,
    *,
    hours: float = DEFAULT_REJECTIONS_WINDOW_HOURS,
    limit: int = 50,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The /api/comics/health/rejections payload: a count plus recent rows.

    `count` is the total in the window; `rejections` is the newest `limit` of
    them. Those are deliberately allowed to disagree — the dashboard badge
    reads `count` (it must not under-report because the row list is capped),
    while a human reads the rows.
    """
    ref = now or datetime.now(timezone.utc)
    since = (ref - timedelta(hours=hours)).isoformat()
    capped = max(1, min(int(limit), _REJECTIONS_MAX_LIMIT))
    count = conn.execute(
        "SELECT COUNT(*) FROM rejected_writes WHERE created_at >= ?", (since,)
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT id, created_at, method, path, query, status, detail, payload "
        "FROM rejected_writes WHERE created_at >= ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (since, capped),
    ).fetchall()
    return {
        "count": int(count),
        "window_hours": hours,
        "since": since,
        "limit": capped,
        "retention_days": REJECTED_WRITES_RETENTION_DAYS,
        "rejections": [dict(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# Job heartbeats + cadence watchdog (BUI-602)
# ---------------------------------------------------------------------------

# ===========================================================================
# THE CONTRACT TABLE — job -> cadence -> success definition.
#
# This constant IS the design doc for the Silent-Failure Observability
# project (BUI-601/BUI-602); there is no separate plan. Its prose twin lives
# at docs/reference/job-heartbeat-contract.md and is pinned to this dict by
# tests/test_heartbeat_contract_doc.py, so the two cannot drift.
#
# WHY THIS EXISTS: the repo's dominant trap class is "fails green" — a job
# that dies, or silently no-ops, looks exactly like a healthy one. Error-based
# alerting structurally cannot see it, because there is no error. The only
# thing that distinguishes "ran and found nothing" from "did not run" is a
# positive signal emitted on success. That is the heartbeat.
#
# Fields:
#   cadence_hours  Expected interval between successes. A job whose last
#                  success is older than cadence_hours * STALE_FACTOR is
#                  flagged `stale`. Sized to the SLOWEST normal run, not the
#                  average — a watchdog that cries wolf gets muted, and a
#                  muted watchdog is another fails-green instance.
#   success        What counts as a success. Deliberately narrow: a run that
#                  completed but wrote nothing because its input was empty
#                  still pings (it worked); a run that crashed, timed out, or
#                  hard-failed its own exit-code gate must NOT ping.
#   wired          True once the caller actually pings on success. False means
#                  the contract is declared but NOT yet instrumented — such a
#                  job reports `pending_instrumentation`, never `ok`. It is
#                  never silently treated as healthy.
#   ping           The exact call the caller must add to become wired.
# ===========================================================================

# A job is flagged only once it is this many cadences late, so ordinary jitter
# (a scan that starts 20 minutes behind, a laptop asleep past its cron slot)
# does not produce a false alarm.
HEARTBEAT_STALE_FACTOR = 2.0

JOB_CONTRACTS: dict[str, dict[str, Any]] = {
    "gixen-sync": {
        "cadence_hours": 1.0,
        "success": (
            "One completed pass of the comics server's background Gixen "
            "snipe-sync loop (server.main._sync_gixen) that reached its write "
            "phase without raising. GIXEN_SYNC_INTERVAL defaults to 600s, so "
            "a healthy server pings ~6x/hour; the 1h cadence tolerates the "
            "documented flapping/backoff (BUI-562) without alarming."
        ),
        "wired": True,
        "ping": (
            "server.main._sync_gixen, as the last statement INSIDE its apply-"
            "phase write_transaction(), via the on_sync_observed hookspec "
            "(BUI-624) — gixen-cli cannot import this package, so the ping "
            "crosses the boundary outward as a hook, and gixen_overlay.plugin "
            "stores it with record_heartbeat(conn, \"gixen-sync\"). It is the "
            "one job whose ping is NOT an HTTP POST: firing inside the "
            "transaction leaves no post-commit I/O that could turn a healthy "
            "sync into a _sync_loop backoff, and binds the heartbeat to the "
            "fate of the cycle's own writes."
        ),
    },
    "collection-sync": {
        "cadence_hours": 336.0,
        "success": (
            "A /comic:collection-sync round-trip that completed its Step 5 "
            "re-import and its Step 6 post-import safety check. An aborted "
            "sync (the "
            "'Deleted from Collection.' probe tripping, the BUI-122 guard) "
            "must NOT ping — an abort is the sync working correctly but NOT "
            "having synced. Manual/user-invoked, hence the long cadence; the "
            "signal being watched for is 'I have not synced in a month and "
            "wins are piling up unpushed', not a missed tick."
        ),
        "wired": True,
        "ping": (
            ".claude/commands/comic/collection-sync.md, after the Step 5 "
            "re-import reconciles and the Step 6 post-import safety check "
            "passes: comics-api POST /api/heartbeat/collection-sync"
        ),
    },
    "fmv-refresh": {
        "cadence_hours": 168.0,
        "success": (
            "A comic-fmv batch that fetched sold comps AND persisted them — "
            "the write must be confirmed, not just attempted. BUI-593 is "
            "precisely a run where the fetch succeeded and the write 422'd, "
            "so 'comic-fmv exited 0' alone is NOT the success definition; the "
            "upsert response must have been accepted. Pairs with the BUI-601 "
            "ledger: the heartbeat says the refresh ran, the ledger says what "
            "it failed to store."
        ),
        "wired": True,
        "ping": (
            "apps/fmv/src/fmv_runner.py's run(), once per batch, gated on at "
            "least one /api/comics upsert having returned 2xx (a persisted row "
            "carries a non-null fmv_id): POST /api/heartbeat/fmv-refresh. A "
            "batch that fetch-erred, 422'd, or came entirely from cache "
            "refreshed nothing and does NOT ping."
        ),
    },
    "sentinel-probe": {
        "cadence_hours": 168.0,
        "success": (
            "A `comic-fmv --sentinel-probe` run (BUI-603) in which every "
            "sentinel book AND the negative control passed — exit 0. This one "
            "is deliberately STRICTER than the others: exit 1 means the probe "
            "ran fine and found the comp pipeline miscalibrated, and it "
            "already alarms through its own exit code, so re-reporting it as a "
            "healthy run would be the fails-green shape one layer up. The "
            "consequence is intended: a persistently failing probe eventually "
            "also goes stale here, which is a second, louder alarm about the "
            "same fact and never a quieter one. Exit 2 (the probe could not "
            "complete) must not ping either. BUI-1082: exit 1 and exit 2 "
            "instead POST /api/heartbeat/sentinel-probe/failure, so the row "
            "reads `failing` the day it fails. BUI-1081: a sentinel with a "
            "graded pool under 3 comps is INCONCLUSIVE (passes, never seeds a "
            "baseline) while at least 2 sentinels made a real comparison."
        ),
        "wired": True,
        "ping": (
            "apps/fmv/src/sentinel_probe.py's _ping_heartbeat, called from "
            "run_sentinel_probe only on the all-pass branch: POST "
            "/api/heartbeat/sentinel-probe. Best-effort — a failed ping never "
            "changes the probe's own exit code, which is the primary alert "
            "surface. Scheduling: docs/reference/sentinel-probe-scheduling.md "
            "(weekly — each run spends real provider request budget)."
        ),
    },
    "slab-watch-collect": {
        "cadence_hours": 672.0,
        "success": (
            "A `comic-fmv --slab-watch-collect` run (BUI-951) in which every "
            "comp fetch it attempted AND every ledger write it attempted "
            "succeeded — exit 0. Mirrors fmv-refresh's own BUI-593 lesson: a "
            "fetch that ran clean while its POST to the comps ledger failed "
            "must not ping. A run where every watch-set book was already "
            "fresh (no fetch attempted at all) still pings — 'zero results is "
            "a success' applies here exactly as it does to wishlist-sellers. "
            "A run that hit its request cap still pings, as long as nothing "
            "it DID attempt failed; the leftover books are next run's job, "
            "not this run's failure."
        ),
        "wired": True,
        "ping": (
            "apps/fmv/src/fmv_runner.py's run_slab_watch_collect, via "
            "_ping_slab_watch_collect_heartbeat on the no-failure branch: "
            "POST /api/heartbeat/slab-watch-collect. Best-effort — a failed "
            "ping never changes the run's own exit code. Scheduling: "
            "scripts/launchd/com.comics.slab-watch-collect.plist (monthly — "
            "the closest launchd calendar slot to 'every four weeks'; each "
            "run spends real provider request budget, capped by "
            "SLAB_WATCH_MAX_REQUESTS)."
        ),
    },
    "unpriced-rerun": {
        "cadence_hours": 672.0,
        "success": (
            "A `comic-fmv --unpriced-rerun` run (BUI-1080) in which every comp "
            "fetch it attempted AND every fmv/ledger write it attempted "
            "succeeded — exit 0. Same BUI-593 rule as slab-watch-collect: a "
            "fetch that ran clean while its upsert or comps-ledger POST failed "
            "must not ping, and neither must a run where the comics server "
            "could not verify a row's hand-priced provenance or rejected a "
            "write. A run with nothing to re-price still pings ('zero results "
            "is a success'), and so does a run that hit its request cap with "
            "everything it DID attempt succeeding; the leftover rows are next "
            "run's job. A failing run POSTs /api/heartbeat/unpriced-rerun/"
            "failure (BUI-1082) instead."
        ),
        "wired": True,
        "ping": (
            "apps/fmv/src/fmv_runner.py's run_unpriced_rerun, via "
            "_ping_unpriced_rerun_heartbeat on the no-failure branch: "
            "POST /api/heartbeat/unpriced-rerun (failure branch: "
            "_ping_unpriced_rerun_failure -> /failure). Best-effort — a failed "
            "ping never changes the run's exit code. Scheduling: "
            "scripts/launchd/com.comics.unpriced-rerun.plist (the 1st of the "
            "month at 10:00, after slab-watch-collect's 09:30; each run spends "
            "real provider request budget, capped by "
            "UNPRICED_RERUN_MAX_REQUESTS)."
        ),
    },
    "ebay-shipped-submit": {
        "cadence_hours": 72.0,
        "success": (
            "An `ebay-shipped --auto-submit` run (BUI-1238) that finished with "
            "no failure: eBay GetOrders read cleanly and every order it chose "
            "to submit was accepted by EZShip and confirmed in the EZShip "
            "ledger. A run with nothing new to submit still pings ('zero "
            "results is a success'), and so does a run that only held orders "
            "(non-US ship-from or an unsupported carrier): a hold is the "
            "correct outcome and notifies instead. An expired EZShip cookie "
            "(exit 3), a rejected order (exit 4), an unconfirmable submission, "
            "or an eBay failure must not ping; they POST /api/heartbeat/"
            "ebay-shipped-submit/failure instead."
        ),
        "wired": True,
        "ping": (
            "apps/ebay/src/shipped_submit.py's run, via ping_heartbeat on the "
            "no-failure branch: POST /api/heartbeat/ebay-shipped-submit "
            "(failure branch: /failure). Best-effort: a failed ping never "
            "changes the run's exit code. Scheduling: "
            "scripts/launchd/com.comics.ebay-shipped-submit.plist (every 3 "
            "days; the 30-day GetOrders window covers the gap)."
        ),
    },
    "ebay-purchases-pull": {
        "cadence_hours": 216.0,
        "success": (
            "An `ebay-purchases-pull --apply` run (BUI-1415, BUI-1421) that "
            "read eBay GetOrders cleanly and got a 2xx from POST "
            "/api/comics/purchases for every chunk. A window with no orders "
            "still pings ('zero results is a success'). A failed eBay token "
            "or GetOrders read, or a failed POST, must not ping; they POST "
            "/api/heartbeat/ebay-purchases-pull/failure instead. A dry run "
            "never pings."
        ),
        "wired": True,
        "ping": (
            "apps/ebay/src/purchases_pull.py's main, via ping_heartbeat after "
            "a successful --apply POST: POST /api/heartbeat/ebay-purchases-pull "
            "(failure branch: /failure). Best-effort: a failed ping never "
            "changes the run's exit code. Scheduling: "
            "scripts/launchd/com.comics.ebay-purchases-pull.plist (weekly; "
            "216 h is nine days, so one missed run is slack, two are stale)."
        ),
    },
    "slab-alerts": {
        "cadence_hours": 24.0,
        "success": (
            "An `ebay-slab-alerts` scan (BUI-1419, BUI-1664) that finished "
            "with every search, candidate getItem call, and comic-fmv row "
            "clean. A scan that sent no alerts still pings; a hand-run "
            "--max-books scan does not. A failed scan (exit 1) or a "
            "partial one (exit 2) must not ping; they POST "
            "/api/heartbeat/slab-alerts/failure instead. A dry run never "
            "pings."
        ),
        "wired": True,
        "ping": (
            "apps/ebay/src/slab_alerts.py's main, via ping_heartbeat: POST "
            "/api/heartbeat/slab-alerts (failure branch, in _fail: /failure). "
            "Best-effort: a failed ping never changes the scan's exit code. "
            "Scheduling: scripts/launchd/com.comics.slab-alerts.plist (every "
            "24 h, so stale after two missed scans)."
        ),
    },
    "slab-buttons": {
        "cadence_hours": 1.0,
        "success": (
            "An `ebay-slab-buttons` run (BUI-1562) that read Telegram "
            "getUpdates, stored every Act/Pass rating, and sent every reply. "
            "A run with no taps still pings, and so does one that refused a "
            "snipe: a refusal is the correct outcome, and the reply says why. "
            "So does a run with SLAB_ALERT_READ_BUTTONS=0, which reads "
            "nothing. A failed getUpdates, an unreadable state file, or an "
            "unsent reply must not ping; they POST "
            "/api/heartbeat/slab-buttons/failure instead. A dry run never "
            "pings."
        ),
        "wired": True,
        "ping": (
            "apps/ebay/src/slab_buttons.py's main, via ping_heartbeat: POST "
            "/api/heartbeat/slab-buttons (failure branch: /failure). "
            "Best-effort: a failed ping never changes the run's exit code. "
            "Scheduling: scripts/launchd/com.comics.slab-buttons.plist (every "
            "300 s; the 1 h cadence tolerates a slow add or a short outage)."
        ),
    },
    "record-wins": {
        "cadence_hours": 72.0,
        "success": (
            "A `gixen record-wins` run (BUI-1267) that listed snipes, built "
            "the record-win-prep payload, and got a 2xx from "
            "record-win/commit for every ready win. A run with no new wins "
            "still pings, and so does a run whose only new wins need review: "
            "those stay unseen for the next attended /comic:collection-add "
            "and notify instead. A failed prep, a non-2xx commit, or a "
            "timed-out commit must not ping; they POST /api/heartbeat/"
            "record-wins/failure instead."
        ),
        "wired": True,
        "ping": (
            "packages/gixen-cli/cli.py's record_wins_cmd, via "
            "_ping_record_wins: POST /api/heartbeat/record-wins (failure "
            "branch: /failure). Best-effort: a failed ping never changes the "
            "run's exit code. Scheduling: scripts/ebay-shipped-and-wins.sh, "
            "run by scripts/launchd/com.comics.ebay-shipped-submit.plist "
            "(every 3 days, after ebay-shipped --auto-submit)."
        ),
    },
    "ezship-bound-submit": {
        "cadence_hours": 72.0,
        "success": (
            "An `ezship-bound --submit` run (BUI-1425) that finished with no "
            "failure: Gmail, the EZShip order list, and the live category list "
            "all read cleanly, no Gmail search was truncated, and every order "
            "it chose to submit was accepted by EZShip and confirmed in the "
            "EZShip ledger. A run with nothing to submit still pings, and so "
            "does a run that only held orders (no confident category, split "
            "or shared parcels, an unsupported carrier, unparsed mail): a hold "
            "is the correct outcome and notifies instead. An expired EZShip "
            "cookie (exit 3), a rejected order (exit 4), a truncated search "
            "(exit 2), an unconfirmable submission, or a read failure must not "
            "ping; they POST /api/heartbeat/ezship-bound-submit/failure instead."
        ),
        "wired": True,
        "ping": (
            "apps/ebay/src/ezship_bound.py's run_submit, via "
            "ping_submit_heartbeat on the no-failure branch: POST "
            "/api/heartbeat/ezship-bound-submit (failure branch: /failure). "
            "Best-effort: a failed ping never changes the run's exit code. "
            "Scheduling: scripts/ebay-shipped-and-wins.sh, run by "
            "scripts/launchd/com.comics.ebay-shipped-submit.plist (every 3 "
            "days, after gixen record-wins)."
        ),
    },
}

# THE OUTER LAYER — WIRED (BUI-672). Read this before trusting the watchdog.
#
# Everything above is a PULL: something must ask
# GET /api/comics/health/heartbeats for a stale job to be noticed. If the
# comics server is down, or the Mac Mini is asleep, or launchd never restarted
# the process, nobody asks — and the watchdog fails green in exactly the way
# it was built to prevent. A watchdog with no outer ping is its own worst bug
# class.
#
# BUI-672 closes it with an hourly launchd job on the Mac Mini
# (scripts/heartbeat-outer-ping.sh) that polls this endpoint and feeds a
# healthchecks.io dead-man's-switch: ping success on `healthy: true`, ping
# `/fail` naming the offending jobs on `healthy: false`, and — the load-bearing
# case — NO ping at all on anything else (unset config, an unreachable server,
# a non-200, a parse failure, a bug in the script). healthchecks.io alarms on
# a MISSING ping, so that last case is not a gap, it's the mechanism: a dead
# Mini, a dead launchd, a dead comics server, or a broken copy of the script
# all trip the same off-machine alarm a stale job would. See
# docs/reference/job-heartbeat-contract.md (the recipe) and
# docs/reference/heartbeat-outer-ping-scheduling.md (setup + the chosen
# hourly cadence).
#
# This flag must keep describing DEPLOYED reality, never intent. It was
# flipped to "wired" only once a real healthchecks.io check existed and the
# launchd job was installed and verified end to end — the PR that flipped it
# was deliberately held unmerged until a human confirmed both, the same
# discipline BUI-624 used to leave it at "unwired" rather than claim a monitor
# that did not exist yet. If the check or the launchd job is ever removed,
# flip this back to "unwired" in the same change: a stale "wired" claiming a
# monitor nobody is running is the identical lie this project exists to close.
HEARTBEAT_OUTER_PING_STATE = "wired"

# Watchdog verdicts, worst-first. `stale` and `never` are both actionable;
# `pending_instrumentation` is a declared-but-unbuilt contract and is NOT a
# claim of health.
HEARTBEAT_STATUS_OK = "ok"
HEARTBEAT_STATUS_STALE = "stale"
HEARTBEAT_STATUS_NEVER = "never"
HEARTBEAT_STATUS_PENDING = "pending_instrumentation"
# BUI-1082: the job RAN and reported failure, and no success has landed since.
# Worse than stale (it is a positive signal of breakage, not silence).
HEARTBEAT_STATUS_FAILING = "failing"


def record_heartbeat(
    conn: sqlite3.Connection,
    job: str,
    *,
    detail: str | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    """Record a successful run of `job`. Returns the stored row.

    Upsert on the job name: one row per job, so the table never grows. The
    ON CONFLICT branch keeps `success_count` monotonic, which is what tells
    "pinged once during setup and never again" apart from "pinging steadily".

    Commit-free — the caller owns the transaction (see record_rejected_write).
    Unknown job names are accepted at this layer on purpose; the endpoint is
    where the JOB_CONTRACTS allow-list is enforced, so this stays a plain
    storage primitive.
    """
    ts = at or datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO heartbeats (job, last_success_at, detail, success_count) "
        "VALUES (?, ?, ?, 1) "
        "ON CONFLICT(job) DO UPDATE SET "
        "  last_success_at = excluded.last_success_at, "
        "  detail = excluded.detail, "
        "  success_count = heartbeats.success_count + 1",
        (job, ts, detail),
    )
    row = conn.execute(
        "SELECT job, last_success_at, detail, success_count FROM heartbeats WHERE job=?",
        (job,),
    ).fetchone()
    return dict(row)


def record_heartbeat_failure(
    conn: sqlite3.Connection,
    job: str,
    *,
    detail: str | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    """Record that `job` ran and FAILED (BUI-1082). Returns the stored row.

    Upsert, one row per job, like `record_heartbeat`. A later success ping does
    not delete this row; `heartbeat_report` calls the job failing only while the
    failure is newer than the last success, so the row doubles as history.
    Commit-free; the endpoint enforces the JOB_CONTRACTS allow-list.
    """
    ts = at or datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO heartbeat_failures (job, last_failure_at, detail, failure_count) "
        "VALUES (?, ?, ?, 1) "
        "ON CONFLICT(job) DO UPDATE SET "
        "  last_failure_at = excluded.last_failure_at, "
        "  detail = excluded.detail, "
        "  failure_count = heartbeat_failures.failure_count + 1",
        (job, ts, detail),
    )
    row = conn.execute(
        "SELECT job, last_failure_at, detail, failure_count "
        "FROM heartbeat_failures WHERE job=?",
        (job,),
    ).fetchone()
    return dict(row)


def _heartbeat_age_hours(last_success_at: str, ref: datetime) -> float | None:
    """Hours since `last_success_at`, or None if the stored value is unparseable.

    A corrupt timestamp must not read as "recent" — callers treat None as
    unknown-and-therefore-not-ok, never as fresh.
    """
    try:
        seen = datetime.fromisoformat(last_success_at)
    except (TypeError, ValueError):
        return None
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return (ref - seen).total_seconds() / 3600.0


def _failure_is_current(failure_at: str, success_at: str | None) -> bool:
    """True when a recorded failure has not been superseded by a later success."""
    if success_at is None:
        return True
    try:
        f = datetime.fromisoformat(failure_at)
        ok = datetime.fromisoformat(success_at)
    except (TypeError, ValueError):
        return True
    if f.tzinfo is None:
        f = f.replace(tzinfo=timezone.utc)
    if ok.tzinfo is None:
        ok = ok.replace(tzinfo=timezone.utc)
    return f > ok


def heartbeat_report(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The watchdog verdict for every job in the contract table.

    Iterates JOB_CONTRACTS, not the heartbeats table — a job that has NEVER
    pinged is the single most important thing this can report, and iterating
    stored rows would render it as absence (i.e. as nothing wrong at all).
    Heartbeat rows for jobs not in the contract are surfaced separately under
    `unknown_jobs` rather than dropped, so a typo'd ping is visible instead of
    looking like a job that never ran.
    """
    ref = now or datetime.now(timezone.utc)
    stored = {
        r["job"]: r
        for r in conn.execute(
            "SELECT job, last_success_at, detail, success_count FROM heartbeats"
        ).fetchall()
    }

    # BUI-1082: the table is absent on a DB the migration has not reached yet
    # (a report against an old schema must not 500).
    try:
        failures = {
            r["job"]: r
            for r in conn.execute(
                "SELECT job, last_failure_at, detail, failure_count "
                "FROM heartbeat_failures"
            ).fetchall()
        }
    except sqlite3.OperationalError:
        failures = {}

    jobs: list[dict[str, Any]] = []
    for name, contract in JOB_CONTRACTS.items():
        row = stored.pop(name, None)
        fail = failures.get(name)
        cadence = float(contract["cadence_hours"])
        entry: dict[str, Any] = {
            "job": name,
            "cadence_hours": cadence,
            "stale_after_hours": cadence * HEARTBEAT_STALE_FACTOR,
            "success": contract["success"],
            "wired": bool(contract["wired"]),
            "last_success_at": row["last_success_at"] if row else None,
            "success_count": row["success_count"] if row else 0,
            "age_hours": None,
            "last_failure_at": fail["last_failure_at"] if fail else None,
            "last_failure_detail": fail["detail"] if fail else None,
            "failure_count": fail["failure_count"] if fail else 0,
        }
        if row is None:
            # Never pinged. If nobody has wired the caller yet that is expected
            # and reported as such; if the caller IS wired, silence is the
            # alarm.
            entry["status"] = (
                HEARTBEAT_STATUS_NEVER
                if contract["wired"]
                else HEARTBEAT_STATUS_PENDING
            )
            entry["ping"] = contract["ping"]
        else:
            age = _heartbeat_age_hours(row["last_success_at"], ref)
            entry["age_hours"] = None if age is None else round(age, 3)
            if age is None or age > cadence * HEARTBEAT_STALE_FACTOR:
                entry["status"] = HEARTBEAT_STATUS_STALE
            else:
                entry["status"] = HEARTBEAT_STATUS_OK
        # BUI-1082: a failure newer than the last success (or with no success
        # at all) outranks ok/stale/never. An unparseable timestamp on either
        # side reads as failing, never as recovered.
        if fail is not None and _failure_is_current(
            fail["last_failure_at"], row["last_success_at"] if row else None
        ):
            entry["status"] = HEARTBEAT_STATUS_FAILING
        jobs.append(entry)

    failing = [j["job"] for j in jobs if j["status"] == HEARTBEAT_STATUS_FAILING]
    stale = [j["job"] for j in jobs if j["status"] == HEARTBEAT_STATUS_STALE]
    never = [j["job"] for j in jobs if j["status"] == HEARTBEAT_STATUS_NEVER]
    pending = [j["job"] for j in jobs if j["status"] == HEARTBEAT_STATUS_PENDING]
    return {
        # `healthy` means "every job in the contract is verified to be
        # running" — so an uninstrumented job makes it False, exactly like a
        # stale one. That is the honest answer and it matters: the outer-ping
        # recipe in docs/reference/job-heartbeat-contract.md alarms on
        # `healthy == false`, and a version that ignored
        # pending_instrumentation would report a clean bill of health for a
        # system observing nothing at all — this project's own bug class,
        # reintroduced one layer up. Consumers wanting the narrower question
        # ("is anything I AM watching broken?") read stale_jobs +
        # never_seen_jobs directly.
        "healthy": not failing and not stale and not never and not pending,
        "failing_jobs": failing,
        "stale_jobs": stale,
        "never_seen_jobs": never,
        "pending_instrumentation_jobs": pending,
        "checked_at": ref.isoformat(),
        "stale_factor": HEARTBEAT_STALE_FACTOR,
        # The endpoint declares its own blind spot — see
        # HEARTBEAT_OUTER_PING_STATE above.
        "outer_ping": HEARTBEAT_OUTER_PING_STATE,
        "jobs": jobs,
        "unknown_jobs": sorted(stored),
    }
