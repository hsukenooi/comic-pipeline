"""Comic FastAPI routes for the gixen-overlay plugin."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, File, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse

from gixen_overlay.db import (
    DEFAULT_REJECTIONS_WINDOW_HOURS,
    FMV_CERTIFIER_NONE,
    FMV_CERTIFIERS,
    FMV_LABEL_UNIVERSAL,
    JOB_CONTRACTS,
    certifier_from_title,
    heartbeat_report,
    record_heartbeat,
    record_heartbeat_failure,
    multi_issue_lot_reason,
    rejected_writes_report,
    upsert_comic,
    upsert_fmv,
    upsert_comps,
    append_fmv_history,
    FmvCurationConflict,
    record_fmv_decisions,
    list_fmv_proposals,
    link_fmv_to_bid,
    get_primary_fmv_for_bid,
    list_comics,
    sweep_orphan_yearless_comics,
    get_seen_item_ids,
    mark_items_seen,
    remove_seen_for_seller,
    get_collection_wins_seen,
    dismiss_reversed_wins,
    get_reversed_win_bids,
    get_reversed_wins_dismissed,
    mark_collection_wins_seen,
    get_first_party_outcomes,
    calibration_report,
    fmv_accuracy_report,
    get_won_auctions_cost_basis,
    get_comps,
    get_fmv_history,
    stamp_comps_excluded,
    stamp_comps_excluded_by_id,
    unlink_fmv_from_bid,
    retire_fmv_stub,
    FmvRemediationRefused,
    unstamp_comps_excluded,
    list_all_comps,
    restamp_comps,
    list_comics_for_slab_watch,
    set_comic_slab_watch,
    DEFAULT_OUTCOME_GRADE_WINDOW,
    DEFAULT_OUTCOME_RECENCY_DAYS,
    DEFAULT_CALIBRATION_MIN_LOSSES,
    DEFAULT_COMPS_READ_LIMIT,
    DEFAULT_FMV_HISTORY_READ_LIMIT,
    DEFAULT_COMPS_ALL_LIMIT,
    SLAB_WATCH_DEFAULT_MIN_FMV,
)
from gixen_overlay.ledger import LedgerRoute
from gixen_overlay import locg_lookup
from gixen_overlay.locg_lookup import resolve_year_and_locg
from gixen_overlay.models import (
    UpsertComicRequest,
    FmvProposalsRequest,
    CompsIngestRequest,
    CompsExcludeRequest,
    CompsExcludeByIdRequest,
    UnlinkFmvRequest,
    RetireFmvRequest,
    CompsUnstampRequest,
    CompsRestampRequest,
    LocgLinkRequest,
    LinkFmvRequest,
    VerifyRequest,
    WishListAddRequest,
    WishRenameSeriesRequest,
    WishFillDetailsRequest,
    WishRestoreRequest,
    WishTierRequest,
    WishListAddBatchRequest,
    RecordWinCommitRequest,
    EraEvidenceRequest,
    CollectionRestoreRequest,
    CollectionRemediateDeleteRequest,
    CollectionRemediateSetCopiesRequest,
    CollectionQuarantineRequest,
    CollectionSiteListingRequest,
    CollectionUnquarantineRequest,
    SellerScanSeenRequest,
    CollectionCheckBatchRequest,
    SeriesNameResolveRequest,
    SlabWatchRequest,
)
from gixen_overlay.title_parser import parse_title
from server.db import (
    EBAY_BID_STATUS_OUTBID,
    WIN_REVERSED_NOTE,
    get_bid_by_item_id,
    resolve_server_dir,
    TOMBSTONE_STATUSES_SQL,
    is_seller_restriction,
    write_transaction,
)
from server.main import (
    _ensure_fresh_sync,
    iso_to_relative,
    _spawn_fallback_task,
    _get_db_path,
    _write_locked,
)

# BUI-91/92: the overlay wraps locg-cli's existing collection + wish-list logic
# (the accumulated matcher with its four documented bugfixes, plus the three
# write paths) behind /api/comics/* instead of porting any of it to SQL. These
# imports prove the locg workspace dependency resolves (exercised by the
# workspace-imports canary).
from locg.collection_cache import (
    CollectionCache,
    collection_backups_root,
    _normalize_series_key,
)
from locg.collection_io import MAX_XLSX_BYTES
from locg.commands import (
    _decrement_or_remove,
    _split_wish_list_name,
    cmd_collection_check,
    collection_check_reports_owned,
    cmd_collection_export,
    cmd_collection_import,
    cmd_collection_quarantine,
    cmd_collection_set_site_listing,
    cmd_collection_record_win,
    cmd_collection_record_win_era_evidence,
    cmd_collection_remediate_delete,
    cmd_collection_remediate_set_copies,
    cmd_collection_unquarantine,
    cmd_collection_series_names,
    cmd_collection_series_names_resolve,
    cmd_collection_status,
    cmd_wish_list_add,
    cmd_wish_list_conflicts,
    cmd_wish_list_from_cache,
    cmd_wish_list_remove,
    cmd_wish_list_remove_conflicts,
    cmd_wish_list_fill_details,
    cmd_wish_list_rename_series,
    cmd_wish_list_restore,
    cmd_wish_list_set_tiers,
    wish_tier_for,
)
from openpyxl.utils.exceptions import InvalidFileException

logger = logging.getLogger(__name__)


_NO_CACHE_HEADERS = {"Cache-Control": "no-cache"}
_NUMERIC_RE = re.compile(r"[^0-9.]")

# BUI-106: stream uploads to the tempfile in bounded chunks so an over-cap POST
# is rejected before its whole body is buffered into memory/disk. 1 MB keeps
# peak memory to one chunk while staying well under the MAX_XLSX_BYTES cap.
_UPLOAD_CHUNK_BYTES = 1024 * 1024


router = APIRouter(route_class=LedgerRoute)


def _ensure_collection_store() -> None:
    """Point locg-cli's cache resolver at a server-owned, provider-neutral store.

    ``locg.config._cache_dir()`` resolves ``LOCG_DATA_DIR`` env →
    ``<repo>/data/locg`` → ``~/.cache/locg``. On the Mac Mini's editable checkout
    the default would be the repo's ``data/locg/`` — the very location BUI-93
    retires as the source of truth. So when ``LOCG_DATA_DIR`` is unset we point
    it at a server-owned directory beside the comics-server DB
    (``<dir(DB_PATH)>/collection-store``, default
    ``~/.comics-server/collection-store``, with a ``~/.gixen-server`` fallback
    for any machine that hasn't run the BUI-220/BUI-463 dir migration yet —
    see ``resolve_server_dir``). The
    directory is named neutrally, not "locg" (R1: "the path is not named for
    LOCG"). An explicitly-set ``LOCG_DATA_DIR`` always wins, so the Mac Mini
    launch env and the tests (which point it at a tmp dir) both override this
    default.

    BUI-490: the early return below never re-derives the store from a changed
    ``DB_PATH`` once ``LOCG_DATA_DIR`` is set — this is safe because ``DB_PATH``
    is immutable for the life of a server process. ``server.main.lifespan()``
    reads ``os.getenv("DB_PATH", ...)`` exactly once at startup into the
    module-global ``_db_path`` (see BUI-408's comment there), and no request
    handler anywhere in this codebase ever writes ``os.environ["DB_PATH"]`` —
    it is read-only after process start (confirmed via
    ``grep -rn "DB_PATH"`` across the workspace: every non-test write site is
    the one-time lifespan assignment; all others are reads). A single server
    process therefore only ever resolves one store directory, computed on the
    first collection request and reused for the rest of the process's life —
    there is no "mid-process DB_PATH change" for this function to miss. (Test
    suites use ``monkeypatch.setenv``/``delenv``, which pytest scopes to one
    test and reverts afterward — never a live mutation visible to a running
    app instance.) A future multi-DB or config-reload mode would need to
    revisit this.
    """
    if os.environ.get("LOCG_DATA_DIR", "").strip():
        return
    db_path = Path(os.environ.get("DB_PATH") or (resolve_server_dir() / "db.sqlite"))
    store = db_path.parent / "collection-store"
    store.mkdir(parents=True, exist_ok=True)
    os.environ["LOCG_DATA_DIR"] = str(store)


def _collection_backups_root() -> Path:
    """Directory holding durable named collection-store snapshots (BUI-433).

    Formula lifted into ``locg.collection_cache.collection_backups_root``
    (BUI-471) — it used to be hand-duplicated here and in
    ``locg.commands._backfill_backup_dir``. Can only be shared in this
    direction (the overlay depends on locg-cli as a workspace package, never
    the reverse), so locg-cli is where the shared formula lives.
    """
    _ensure_collection_store()
    return collection_backups_root(Path(os.environ["LOCG_DATA_DIR"]))


@router.get("/comics")
def variant_v2_comics():
    return FileResponse(
        Path(__file__).parent / "static" / "v2-comics.html",
        headers=_NO_CACHE_HEADERS,
    )


@router.get("/api/comics")
async def api_list_comics(
    request: Request,
    title: str | None = None,
    issue: str | None = None,
    year: int | None = None,
    grade: float | None = None,
    locg_id: int | None = None,
    locg_variant_id: int | None = None,
    variant: str | None = None,
    max_age_days: float | None = None,
    certifier: str | None = None,
):
    """List comics enriched with FMV data.

    `locg_id` + `grade` is the canonical lookup for FMV cache reuse — see
    `comic-fmv` (apps/fmv) and `/comic:fmv`. `locg_variant_id` (BUI-139) scopes
    the lookup to one variant so a base cover and a Newsstand variant of the
    same issue (same `locg_id`) don't reuse each other's FMV. `max_age_days`
    excludes rows whose `fmv_updated_at` is older than the cutoff so callers
    can't reuse stale FMVs by accident.

    `variant` (BUI-777) filters on `comics.variant`, the third component of the
    identity `upsert_comic` keys a row on. Every row now also RETURNS `variant`
    — that is the half `comic-fmv`'s hand-priced guard actually consumes, since
    an absent query param cannot express "the base edition" (variant IS NULL),
    only "no filter". Both halves are purely additive: a caller that omits the
    param and ignores the extra field sees exactly the previous behavior.

    `certifier` (BUI-925) scopes the join to ONE price market. Unlike every
    other filter here, an ABSENT parameter is not "no filter" — it means
    `'none'`, the raw market (see `list_comics`). Every row also returns
    `certifier`, `label`, and `pricing_basis`, and the mere PRESENCE of the
    `certifier` key is load-bearing: it is the graded mode's deploy-order
    probe (plan KTD "Deploy-order guard"), because an old server silently
    drops the query parameter and would hand a slab target the raw row.
    """
    if certifier is not None and certifier not in FMV_CERTIFIERS:
        # 422 rather than the ValueError `list_comics` would raise (a 500):
        # an unrecognized value is a caller bug, and it must not be
        # answerable with an empty list, which reads as "this book has no
        # price on file" and sends the caller off to fetch one.
        raise HTTPException(
            status_code=422,
            detail=f"certifier must be one of: {', '.join(FMV_CERTIFIERS)}",
        )
    db = request.app.state.db
    rows = list_comics(
        db,
        title=title,
        issue=issue,
        year=year,
        grade=grade,
        locg_id=locg_id,
        locg_variant_id=locg_variant_id,
        variant=variant,
        max_age_days=max_age_days,
        certifier=certifier,
    )
    return [dict(r) for r in rows]


@router.get("/api/comics/outcomes")
async def api_comics_outcomes(
    request: Request,
    grade: float,
    title: str | None = None,
    issue: str | None = None,
    year: int | None = None,
    locg_id: int | None = None,
    locg_variant_id: int | None = None,
    window: float = DEFAULT_OUTCOME_GRADE_WINDOW,
    days: float = DEFAULT_OUTCOME_RECENCY_DAYS,
    certifier: str | None = None,
):
    """BUI-286: the user's own resolved auctions for a (comic, grade) window.

    Feeds `apps/fmv`'s first-party-comp merge (Issue A) — comic-fmv calls this
    over HTTP (it has no direct DB access; the DB lives on the comics server)
    the same way it already round-trips `/api/comics` for cache reuse and
    upsert. Deliberately provider-neutral (never `/locg/*`) per the overlay's
    endpoint convention, and deliberately reusable as-is by the later
    loss-vs-FMV calibration report (Issue C) so "a resolved auction" is
    defined exactly once.

    Comic resolution: `locg_id` (+ optional `locg_variant_id`) when given,
    else `title` + `issue` (+ optional `year`) — same as `/api/comics`.

    Always both WON and LOST (R2/KTD-3) — see `get_first_party_outcomes` for
    why there is no parameter to narrow this to wins alone.

    `certifier` (BUI-925) scopes the outcomes to one market; absent means the
    raw one. These rows are merged directly into the caller's comp pool, so a
    slab win must never surface for a raw book.
    """
    if certifier is not None and certifier not in FMV_CERTIFIERS:
        raise HTTPException(
            status_code=422,
            detail=f"certifier must be one of: {', '.join(FMV_CERTIFIERS)}",
        )
    db = request.app.state.db
    rows = get_first_party_outcomes(
        db,
        grade=grade,
        title=title,
        issue=issue,
        year=year,
        locg_id=locg_id,
        locg_variant_id=locg_variant_id,
        window=window,
        days=days,
        certifier=certifier or FMV_CERTIFIER_NONE,
    )
    return [dict(r) for r in rows]


@router.get("/api/comics/calibration")
async def api_comics_calibration(
    request: Request,
    days: float = DEFAULT_OUTCOME_RECENCY_DAYS,
    min_losses: int = DEFAULT_CALIBRATION_MIN_LOSSES,
):
    """BUI-288 (Issue C): calibration report — DIAGNOSTIC ONLY.

    Ranks priced (comic, grade) books with evidence that `fmv.high` is set
    too low, so a human can decide which ones to recompute `comic-fmv` for.
    This endpoint performs **no writes** — it is a read-only aggregate over
    `get_first_party_outcomes`'s "a resolved auction" definition (see
    `calibration_report` in `db.py`) plus each book's own `fmv.high`.

    **Two independent admit paths (BUI-543), either one surfaces a row:**
    win-based exceedance (`contested_win_margin > 1`, exact/uncensored — the
    headline, admits regardless of loss history including zero losses) and
    loss-based overshoot (`overshoot > 1` with >= `min_losses` losses — the
    labeled secondary, censored/confounded). **Never raw win/loss rate** —
    losing is the intended outcome of the bid haircut, so a high loss count
    alone is not surfaced on its own; only *persistently clearing above
    fmv.high*, or *confirmed win-based exceedance*, is. See
    `calibration_report`'s docstring for the full rationale (R4/R5 in the
    auction-outcome-feedback plan) before changing this endpoint's shape.

    `min_losses` (default 2, FIX 3) governs only the loss-based path — a
    (comic, grade) needs at least this many losses in-window before its
    loss-based overshoot can surface it (a single high-overshoot loss is a
    bidding-war outlier, not a persistent pattern). It never gates a row's
    existence: a book with a qualifying win margin surfaces however many
    losses it has, including none.

    Each row carries `win_backed` / `loss_backed` booleans so a caller can
    tell which admit path(s) fired without needing to know `min_losses`.

    Consumed by the `/comic:calibration-report` skill, which curls this
    endpoint and renders the ranked table — mirroring how `wishlist-sellers`
    and `seller-scan` are thin CLI/skill layers over server-owned aggregates.
    """
    db = request.app.state.db
    return calibration_report(db, days=days, min_losses=min_losses)


@router.get("/api/comics/accuracy")
async def api_comics_accuracy(
    request: Request,
    days: float | None = None,
    include_rows: bool = False,
):
    """BUI-977: fixed-window FMV accuracy report — DIAGNOSTIC ONLY, read-only,
    never an input to a bid.

    Real-estate-style accuracy report, distinct from `/api/comics/calibration`
    above: that endpoint ranks books whose `fmv.high` looks too low from
    win/loss evidence; this one scores every eligible resolved auction's
    final price (`winning_bid`) against the FMV band's midpoint
    `(low+high)/2`, with no admit gate — every eligible row counts, whether
    the band called it well or badly.

    Reports, overall and per calendar month of
    `COALESCE(auction_end_at, resolved_at)`, split by WON/LOST at both
    levels: `n`; the share within +/-10% and +/-20% of the midpoint; MdAPE
    (median absolute percentage error vs the midpoint); mean signed error vs
    the midpoint (positive means the price cleared above the midpoint, i.e.
    the band priced the book low); stored-band coverage (in/above/below
    `[low, high]`); and median band width as a percentage of the midpoint.

    **The band scored is the one in force when the bid was added** — the
    latest `fmv_history` snapshot at-or-before `bids.added_at`, falling back
    to the current `fmv` row only when no such snapshot exists (reported per
    row as `band_source`, tallied in `band_source_counts`) — never the
    current `fmv` row unconditionally, which would partly grade a band
    against auctions whose own price had already fed back into it (comp-pool
    leakage via `get_first_party_outcomes`). See `fmv_accuracy_report` in
    `db.py` for the exact query, the added_at/recorded_at timestamp-format
    normalization it depends on, and the full exclusion list (multi-comic
    lots, an unresolved band).

    `days` (default `None`, unlike `/api/comics/calibration`'s 180-day
    default): omit for every resolved auction on file; pass to bound the
    report to the last N days by the same recency rule `/api/comics/history`
    uses.

    `include_rows` (default `False`): also return one row per scored
    auction — see `fmv_accuracy_report`'s docstring for the field list — so a
    later analysis ticket can consume the raw rows instead of only the
    aggregates.

    Also reports two additive slices (BUI-983), each with the same metric set
    as `overall`: `by_width_bucket` (`zero` | `under_30pct` | `30_50pct` |
    `50pct_plus`, by `(high-low)/midpoint`) and `by_prepost_bui528`
    (`pre_bui_528` | `post_bui_528` | `unknown`, by each row's own band-write
    timestamp against BUI-528's merge) — see `fmv_accuracy_report`'s
    docstring for why: the pre-BUI-528 zero-width band shape depresses the
    baseline, so these let a reader tell that apart from current pricing.

    Consumed by the `/comic:accuracy-report` skill, which curls this endpoint
    and renders the summary tables — the same thin CLI/skill-over-server-
    aggregate shape `/comic:calibration-report` already uses.
    """
    db = request.app.state.db
    return fmv_accuracy_report(db, days=days, include_rows=include_rows)


@router.get("/api/comics/won-auctions/value")
async def api_won_auctions_value(request: Request):
    """BUI-664: cost basis vs. current FMV for WON Gixen auctions with a
    linked, priced FMV — DIAGNOSTIC ONLY, read-only, never an input to a bid.

    **This is deliberately NOT a portfolio view, and the naming says so on
    purpose.** Measured on the live Mini 2026-08-03: 172 WON bids qualify
    (a WON auction whose primary-linked `fmv.high` is priced) against 2,191
    owned collection rows total, of which only 256 (11.7%) carry a
    `price_paid` and 71 a `gixen_item_id` at all — most owned books were
    added via LOCG import or a manual record-win with no cost basis captured
    here, or have no FMV link. A mark-to-market view claiming to cover "your
    collection" over that ~8% would mislead more than it informs; the
    honest, narrower thing — cost basis for the auctions we actually won
    through Gixen — is what this endpoint ships instead. See
    `get_won_auctions_cost_basis` in `db.py` for the exact query and why it
    is WON-only (a different, and unrelated, question from R2/KTD-3's
    WON+LOST-together rule for FMV pricing feedback).

    Response field names carry the same narrowness the path does:
    `won_auctions` (never `portfolio` / `items` / `holdings`), each row's
    `cost_basis` (from `bids.winning_bid`, never "price_paid" — that field
    lives on the collection store, a different source this endpoint does not
    touch), `current_fmv_high`, and `unrealized_gain_loss`
    (`current_fmv_high - cost_basis`) — "unrealized" because none of these
    books have been sold. Sorted by `unrealized_gain_loss` descending
    (biggest apparent winners first); not caller-configurable.

    `coverage_note` restates the scope in the response body itself, so a
    caller that renders this JSON directly (or a human skimming a curl
    response) cannot mistake `count` for "how many books I own" — see the
    BUI-664 ticket's own framing: naming this correctly was as much the
    deliverable as the query.
    """
    db = request.app.state.db
    rows = get_won_auctions_cost_basis(db)
    return {
        "coverage": "won_auctions_only",
        "coverage_note": (
            "Cost basis vs. current FMV for WON Gixen auctions with a "
            "linked, priced FMV ONLY — this is NOT your full collection. "
            "`count` below is exactly how many auctions qualify right now; "
            "most owned books have no purchase price captured here (LOCG "
            "import, manual record-win) or no linked FMV — see BUI-664."
        ),
        "count": len(rows),
        "won_auctions": [dict(r) for r in rows],
    }


@router.post("/api/comics")
async def api_upsert_comic(req: UpsertComicRequest, request: Request):
    """Upsert a comic (and optional FMV at grade) and return both ids.

    Response includes `comic_id` (alias of `id` — the comics row PK) and
    `fmv_id` (the upserted fmv row, or null when no grade was provided).
    PER-144: callers like `fmv_runner` need both ids in one round-trip so
    they can thread them straight into `gixen-cli add` for link-fmv.

    **422 on a multi-issue lot title (BUI-625, BUI-596 class D).** A lot
    listing names several books, and `issue` carries only the first, so there
    is no honest `comics` row to write: storing it asserts that a five-book lot
    IS issue 18, and then merges with the real single issue. Every other
    malformed-title shape has a correct row that normalization can find, so it
    is cleaned and written; this one does not, so it is refused. `LedgerRoute`
    persists the refusal to `rejected_writes`, readable at
    `GET /api/comics/health/rejections` — the refusal is surfaced, not
    silently dropped. Post one request per issue to record a lot.
    """
    lot_reason = multi_issue_lot_reason(req.title, req.issue)
    if lot_reason is not None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Refusing to create a comics row for a multi-issue lot: "
                f"{lot_reason}. One comics row cannot stand for several books, "
                f"and issue={req.issue!r} names only the first of them. POST one "
                f"request per issue instead. title={req.title!r}"
            ),
        )
    db = request.app.state.db
    comic_id = upsert_comic(
        db,
        title=req.title,
        issue=req.issue,
        year=req.year,
        locg_id=req.locg_id,
        locg_variant_id=req.locg_variant_id,
        variant=req.variant,
    )
    fmv_id: int | None = None
    if req.grade is not None:
        fmv_id = upsert_fmv(
            db,
            comic_id=comic_id,
            grade=req.grade,
            low=req.fmv_low,
            high=req.fmv_high,
            comps=req.fmv_comps,
            confidence=req.fmv_confidence,
            notes=req.fmv_notes,
            flag_reason=req.fmv_flag_reason,
            ungraded_anchor=req.fmv_ungraded_anchor,
            ungraded_anchor_n=req.fmv_ungraded_anchor_n,
            provenance=req.fmv_provenance,  # BUI-769
            # BUI-925: the rest of the row IDENTITY. Omitted by an older
            # client, these arrive here already normalized to the raw
            # sentinels by the model's validators, so such a write lands on
            # the raw row and leaves any slab row beside it untouched.
            certifier=req.certifier,
            label=req.label,
            pricing_basis=req.pricing_basis,
            ceiling_cap=req.fmv_ceiling_cap,  # BUI-1028
            median=req.fmv_median,  # BUI-1219
            bid_tier=req.fmv_bid_tier,  # BUI-1219
            bid_high=req.fmv_bid_high,  # BUI-1242
        )
        # BUI-659: append an immutable snapshot of the row upsert_fmv just
        # wrote to fmv_history. Runs AFTER upsert_fmv's own commit — the fmv
        # row is already durable by this point — in its own try/except with
        # a loud log, so a failed append can never turn a successful upsert
        # into an error response (mirrors the ledger's own
        # never-break-the-request posture in ledger.py). The multi-issue-lot
        # 422 above returns before this line is ever reached, so a rejected
        # upsert appends no history row, matching the acceptance criterion.
        try:
            append_fmv_history(db, fmv_id)
        except Exception:  # noqa: BLE001  # archive append must never fail the write
            logger.exception(
                "append_fmv_history failed for fmv_id=%s comic_id=%s grade=%s "
                "— the fmv row itself is written; only its history snapshot "
                "was lost",
                fmv_id, comic_id, req.grade,
            )
    row = db.execute("SELECT * FROM comics WHERE id=?", (comic_id,)).fetchone()
    # BUI-925: echo the identity the row was written at. `upsert_fmv` conflicts
    # and re-reads on the full `(comic_id, grade, certifier, label)` key, so
    # the values it stored ARE these normalized ones — no re-SELECT can
    # disagree. The echo is the graded client's SECOND assertion that it is
    # talking to a certifier-aware server, never its gate: an old server drops
    # the unknown key and 200s, so the gate has to be the read-side probe
    # (`GET /api/comics` returning a `certifier` key) BEFORE any write.
    # BUI-1569: the stored price state, under the names `GET /api/comics` uses.
    # `comic-fmv --record-decisions` sends it back, so a later save can tell
    # whether the row changed since this write.
    state = db.execute(
        "SELECT provenance AS fmv_provenance, ceiling_cap AS fmv_ceiling_cap, "
        "flag_reason AS fmv_flag_reason, notes AS fmv_notes, "
        "comps AS fmv_comps, updated_at AS fmv_updated_at "
        "FROM fmv WHERE id=?", (fmv_id,)
    ).fetchone()
    return {
        **dict(row),
        "comic_id": comic_id,
        "fmv_id": fmv_id,
        "certifier": req.certifier,
        "label": req.label,
        **(dict(state) if state is not None else {}),
    }


@router.post("/api/comics/fmv-proposals")
async def api_log_fmv_proposals(req: FmvProposalsRequest, request: Request):
    """Save the user's curated caps on refused books and log every decision
    (BUI-1569), all or nothing. One bad row 422s the whole call, and a stored
    row that changed since the results file was made 409s it. Repeating a call
    is safe: a log row identical to the item's latest is counted under
    `duplicates`. Returns `{logged, duplicates, saved, restored}`."""
    db = request.app.state.db
    try:
        answer = record_fmv_decisions(
            db, proposals=[p.model_dump() for p in req.proposals],
            run_id=req.run_id, saves=[s.model_dump() for s in req.saves])
    except FmvCurationConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    for fmv_id in answer["saved"]:
        try:
            append_fmv_history(db, fmv_id)
        except Exception:  # noqa: BLE001  # archive append must never fail the write
            logger.exception(
                "append_fmv_history failed for curated fmv_id=%s", fmv_id)
    return answer


@router.get("/api/comics/fmv-proposals")
async def api_list_fmv_proposals(
    request: Request, item_id: str | None = None,
    limit: int = Query(default=500, ge=1, le=5000),
):
    """Logged proposals, newest first, each beside its auction's final price
    (BUI-1569): `{count, proposals: [...]}`. An unknown price is null, with
    `final_price_tried` naming the sources looked at. See
    `list_fmv_proposals`."""
    rows = list_fmv_proposals(request.app.state.db, item_id=item_id, limit=limit)
    return {"count": len(rows), "proposals": rows}


@router.post("/api/comics/comps")
async def api_ingest_comps(req: CompsIngestRequest, request: Request):
    """Ingest a batch of comps for one book (or an identity-free backfill
    response) into the comps ledger (BUI-656, tier 1 of the comps-data-
    flywheel plan's KTD1).

    `comic_id` is nullable and never inferred (KTD3) — a backfilled response
    whose book could not be resolved posts `comic_id: null` and the row lands
    with no identity rather than a guessed one. Re-observing a comp already on
    file (same `provider` + `product_id` + `comic_id` + `pool`) never rewrites
    the stored `price`/`sold_date`/`title`/`link` — a sold listing is
    immutable, so the first recorded value wins (KTD4); a disagreeing price or
    sold date only increments `conflict_count` and logs both values.

    An unknown `pool` or `provenance` on any comp 422s the WHOLE batch before
    anything is written — `LedgerRoute` persists that refusal to
    `rejected_writes` for free (`GET /api/comics/health/rejections`).

    Returns `{comic_id, inserted, updated, conflicts}` so the caller
    (`comic-fmv`) can report exactly what happened rather than a bare 200 —
    KTD5's "a run cannot end clean while its comps went nowhere."
    """
    db = request.app.state.db
    result = upsert_comps(
        db,
        req.comic_id,
        [c.model_dump() for c in req.comps],
    )
    return {"comic_id": req.comic_id, **result}


_UNRESOLVABLE_IDENTITY_DETAIL = (
    "unresolvable comic identity — supply comic_id, or title+issue "
    "(+ optional year) matching a known book"
)


@router.get("/api/comics/comps")
async def api_comics_comps(
    request: Request,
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
):
    """BUI-662: read the comps ledger for one book — DIAGNOSTIC/ARCHIVE ONLY.

    Read-only counterpart to `POST /api/comics/comps` (BUI-656) above, on the
    same path. Identity: `comic_id`, or `(title, issue[, year])` mirroring
    `/api/comics`' resolution. A known book with no comps returns 200 + an
    empty list; an unresolvable identity (no book matches, or neither
    identity was supplied) returns 400 — "no comps" must never be confusable
    with "wrong book" (the fetch-err-versus-genuine-zero lesson this project
    keeps re-learning). `days` filters on `observed_at`, not `first_seen_at`.

    **BUI-663 (2026-08-04) narrowed the old "never call this from the pricing
    path" rule to exactly one sanctioned caller**, and everything about that
    caller is the reason the exception is safe. `apps/fmv`'s
    `_fetch_ledger_comps` reads this endpoint ONLY when both sold-comps
    providers have already failed for a book, and what it produces is an
    ADVISORY band: `max_bid` is nulled, and the row is never upserted, so a
    ledger-derived number reaches no `fmv` row and therefore no bid cap. Any
    other GET from the pricing path is still the violation — enforced by
    `tests/test_fmv_history.py`'s contract test, which now parses `apps/fmv`'s
    AST and permits that one function by name.

    BUI-663's own measurement is why this endpoint needs no staleness
    parameters on that path: both providers serve a ~90-day sold window, so
    p99 of every comp ever priced is 90 days old; a 365d/730d `days` cutoff
    moves 0 of 483 pools and a 90d cutoff moves 3, all UPWARD. The measured
    hazard of a stale ledger price is pool THINNESS, not price drift, so the
    caller gates on pool depth and passes no `days` at all.

    **BUI-698 (2026-08-08):** a 2026-08-07 run saw ~70 of these advisory
    reads 400 (only 6 produced a band). Root cause was two-fold, both fixed
    without touching the 400-vs-200-empty-list contract above:

    1. Most failures were books never yet priced — genuinely unresolvable,
       400-by-design, exactly BUI-663's documented tradeoff. That half is
       NOT a bug; it is the sanctioned caller discovering, correctly, that
       the ledger has nothing on this book yet.
    2. A real minority WERE a bug: `_resolve_comic_id` required an exact
       `year` match and had no fallback onto a YEARLESS placeholder row for
       the same (title, issue) — even though `upsert_comic` (the write side)
       treats that placeholder as the identical book, just not yet promoted.
       A book archived yearless therefore 400'd on this read the instant a
       caller supplied a year, which is the common case. `_resolve_comic_id`
       now falls back to the yearless row when it is the sole candidate for
       (title, issue) — see its docstring for the confirmed live timeline
       (comic_id 743 400'd at 05:25:45, promoted to yeared at 09:57:42).

    Because case 1 is expected steady-state for the sanctioned caller, NOT
    a fetch failure, `_fetch_ledger_comps` (BUI-698) stopped logging it as
    one — this endpoint still 400s exactly as before; only the caller's
    noise changed.

    **BUI-947:** `include_excluded` (default false) is the read half of the
    exclusion stamp. Stamped rows are INVISIBLE by default, so the sanctioned
    pricing caller above is filtered without knowing the concept exists — and
    so is every other reader that does not opt in. Pass `include_excluded=true`
    only to AUDIT what was stamped (`excluded_code` / `excluded_at` come back
    on every row either way, since this returns `SELECT *`); it is never the
    right flag for anything that builds a pool.
    """
    db = request.app.state.db
    rows = get_comps(
        db,
        comic_id=comic_id,
        title=title,
        issue=issue,
        year=year,
        grade=grade,
        days=days,
        pool=pool,
        provider=provider,
        include_excluded=include_excluded,
        limit=limit,
    )
    if rows is None:
        raise HTTPException(status_code=400, detail=_UNRESOLVABLE_IDENTITY_DETAIL)
    return [dict(r) for r in rows]


@router.post("/api/comics/comps/exclude")
async def api_comics_comps_exclude(req: CompsExcludeRequest, request: Request):
    """BUI-947/BUI-1018: stamp one pool's comps of one book as excluded.

    The write half of the exclusion stamp, and the residual BUI-946 could not
    close. BUI-946 drops a ledger row at MERGE time when this run's live fetch
    re-examined the same listing and its graded guards rejected it. A listing
    that has aged past the provider's ~90-day sold window is never re-fetched,
    so no fetch ever reports it, and its stored copy keeps entering the slab
    pool at 0.5 weight for up to 365 days. Stamping it here takes it out of
    every pool for good, in one place, for every reader.

    STAMP, NEVER DELETE. The row stays, with `excluded_code` naming which
    guard judged it and `excluded_at` when. The listing is usually
    unre-fetchable by then, so this row is the only surviving record that it
    existed — and a wrong exclusion has to be discoverable and reversible,
    which a DELETE would make neither.

    Body: `{comic_id, product_ids: [...], code, pool?, dry_run?}` (`pool` is
    'slab' by default, or 'raw' — BUI-1018).

    `dry_run` (BUI-1047) defaults to FALSE, i.e. APPLY, unlike the sibling
    unstamp/exclude-by-id/restamp routes (default true). The production
    callers (`comic-fmv`'s `_post_comps_exclusions`, `backfill_comps_ledger`)
    send no `dry_run` and depend on the write, so a safe-by-default flip
    would silently stop every stamp they send. `dry_run: true` returns the
    exact apply response plus `dry_run: true`, writing nothing. Exactly one `code` per call
    — group by code caller-side rather than sending a mixed batch, so the
    reason on every stamped row is the reason that call carried.

    Semantics, matched to the neighbouring comps routes:
      * 404 — `comic_id` names no known book. The sibling GET 400s an
        unresolvable `(title, issue)`; this takes an explicit id, and a
        missing row addressed by primary key is a 404, not a bad query.
      * 422 — an unknown `code`, an empty `product_ids`, or a missing field
        (`CompsExcludeRequest`). The whole call is refused before anything is
        stamped, and `LedgerRoute` persists the refusal to `rejected_writes`.
      * 200 — `{comic_id, pool, code, stamped, already_stamped, not_found}`.

    RAW rows (BUI-1018): pass `pool: 'raw'`. BUI-947 refused them because the
    codes came from graded-mode guards, but raw rows now have evidence of the
    same kinds (facsimile reprints, copy-count lots, wrong-volume fetches).
    Same stamp-not-delete, first-stamp-wins semantics and code vocabulary;
    `GET /api/comics/comps` hides a stamped raw row by default exactly as it
    does a slab one (the `excluded_code IS NULL` filter is pool-agnostic). A
    product_id is unique per (provider, pool), not across pools, so only the
    NAMED pool's row is stamped; an id that lives only in the other pool comes
    back in `not_found`. An unknown `pool` 422s.

    IDEMPOTENT: a row already stamped is counted in `already_stamped` and
    left exactly as it was, so re-running the BUI-947 sweep over an
    already-swept archive writes nothing and changes no `excluded_at`.
    """
    db = request.app.state.db
    result = stamp_comps_excluded(
        db, req.comic_id, req.product_ids, req.code, req.pool,
        dry_run=req.dry_run,
    )
    if result is None:
        raise HTTPException(
            status_code=404, detail=f"comic_id {req.comic_id} not in DB"
        )
    return result


@router.post("/api/comics/comps/exclude-by-id")
async def api_comics_comps_exclude_by_id(
    req: CompsExcludeByIdRequest, request: Request
):
    """BUI-1023: stamp comps rows as excluded by ledger `id`, no `comic_id`.

    `POST /api/comics/comps/exclude` addresses rows by `(comic_id, pool,
    product_id)`, so it cannot reach a row whose `comic_id` is NULL. This is
    the id-addressed sibling: same code vocabulary, same stamp-never-delete,
    first-stamp-wins compare-and-set (`excluded_code IS NULL`), and the same
    `dry_run` (default `true`) as `POST /api/comics/comps/unstamp`.

    Body: `{ids: [...], code, pool?, dry_run}`. `pool`, when given, is a
    guard: a row in the other pool lands in `wrong_pool` untouched.

    Returns `{dry_run, code, pool, stamped, already_stamped, wrong_pool,
    not_found}`; every bucket but `not_found` lists the row's identifying
    fields (id, comic_id, pool, provider, product_id, title, price,
    sold_date), so the dry-run is the audit. 200 always.
    """
    async with _write_locked():
        with write_transaction(_get_db_path()) as wconn:
            return stamp_comps_excluded_by_id(
                wconn, req.ids, req.code, pool=req.pool, dry_run=req.dry_run
            )


@router.post("/api/comics/comps/unstamp")
async def api_comics_comps_unstamp(req: CompsUnstampRequest, request: Request):
    """BUI-962: correct an exclusion stamp — clear `excluded_code`/
    `excluded_at` for specific, already-reviewed comps rows.

    The correction path the BUI-947 exclude endpoint above never got.
    `stamp_comps_excluded`'s own docstring used to name the only fix for a
    wrong stamp as a direct `UPDATE comps SET excluded_code = NULL` — a
    correction an autonomous operator cannot make: this repo's operating
    rule is that only `comics-api POST` may mutate the comics server's data,
    never a file-level UPDATE. This endpoint is that fix, over HTTP, so the
    correction path an operator can actually use now exists.

    Body: `{ids: [...], dry_run}`. `ids` are the `comps` table's own primary
    keys — the same `id` every row already carries on `GET /api/comics/comps`
    (`include_excluded=true` for the audit read that finds the row worth
    correcting in the first place) — never `product_ids`: a row an operator
    has already identified on that audit is already uniquely named by its
    own id, and requiring a `comic_id` besides would only be a second way to
    get the same row wrong.

    `dry_run` (default `true`, mirrors `/api/sweep-orphans`) computes and
    returns the exact same partition an apply call would, without writing —
    review the preview, then repeat the call with `dry_run: false` to commit.

    There is no "clear everything stamped" shape, by design: a correction is
    a considered act on rows an operator has already reviewed, never a bulk
    sweep — same posture the BUI-130 wish-list conflict removal takes on its
    `names` scoping.

    Returns `{dry_run, unstamped, not_stamped, not_found}` (see
    `unstamp_comps_excluded`'s docstring for what each bucket means) — 200
    always, even when every id lands in `not_stamped`/`not_found`, because
    "none of these needed correcting" is a legitimate, non-error outcome for
    a caller re-checking a stale list.
    """
    db = request.app.state.db
    return unstamp_comps_excluded(db, req.ids, dry_run=req.dry_run)


@router.get("/api/comics/comps/all")
async def api_comics_comps_all(
    request: Request,
    pool: str | None = None,
    after_id: int = 0,
    limit: int = DEFAULT_COMPS_ALL_LIMIT,
):
    """BUI-1008: page through the WHOLE comps ledger by id — READ-ONLY,
    DIAGNOSTIC/AUDIT ONLY, never scoped to one book.

    Every other comps read (`GET /api/comics/comps` above) resolves ONE book
    first and cannot enumerate the archive without already knowing every
    book identity in it. This is the smallest path that closes that gap —
    added for exactly one sanctioned caller, the `apps/ebay` restamp script
    that recomputes `parse_grade`/label/page-quality over every stored row
    and diffs against what is on file, so it can post only the rows that
    actually changed to `POST /api/comics/comps/restamp`.

    `after_id` is a cursor, not a page number — pass the previous page's
    last row's `id` to continue; stable under concurrent inserts, unlike an
    OFFSET. `pool` optionally narrows to `'raw'` or `'slab'`. `limit` is
    capped server-side (see `list_all_comps`'s `MAX_COMPS_ALL_LIMIT`).

    **Never call this from the pricing path** — same scope boundary as
    `GET /api/comics/comps`/`GET /api/comics/fmv-history`; see their
    docstrings.
    """
    db = request.app.state.db
    rows = list_all_comps(db, pool=pool, after_id=after_id, limit=limit)
    return [dict(r) for r in rows]


@router.post("/api/comics/comps/restamp")
async def api_comics_comps_restamp(req: CompsRestampRequest, request: Request):
    """BUI-998/BUI-1008: compare-and-set restamp of `comps.grade`/`label`/
    `page_quality` for specific, already-computed rows.

    The write half of the generic restamp path — see `restamp_comps`'s
    docstring in `gixen_overlay.db` for the full design (compare-and-set
    semantics, why this covers both BUI-998's label/page_quality slab rows
    and BUI-1008's raw grade rows in one endpoint, and why `certifier` is
    excluded). Every 422-worthy condition (unknown `field`, an
    out-of-vocabulary `label`/`page_quality`, a non-numeric `grade`, an
    empty `items` list) lives in `CompsRestampRequest`/`CompsRestampItem`'s
    own validators, so a malformed batch is refused before any row is
    touched — no partial write from a bad item buried in a large batch.

    An unknown `id` never 404s the call — a restamp is a BATCH of
    independent items, so it is reported in the response's `not_found`
    bucket instead, the same posture `POST /api/comics/comps/unstamp` takes.

    `dry_run` (default `true`) computes and returns the exact partition an
    apply call would, without writing — preview, then repeat with
    `dry_run: false` to commit.

    Returns `{dry_run, matched, changed, skipped_stale, not_found, results}`
    — 200 always; "nothing here needed restamping" is a legitimate outcome
    for a caller re-running a diff over an already-fixed archive.
    """
    db = request.app.state.db
    return restamp_comps(
        db,
        [item.model_dump() for item in req.items],
        dry_run=req.dry_run,
    )


@router.get("/api/comics/fmv-history")
async def api_comics_fmv_history(
    request: Request,
    comic_id: int | None = None,
    title: str | None = None,
    issue: str | None = None,
    year: int | None = None,
    grade: float | None = None,
    limit: int = DEFAULT_FMV_HISTORY_READ_LIMIT,
):
    """BUI-662: read fmv_history for one book — DIAGNOSTIC/ARCHIVE ONLY.

    Every FMV snapshot `POST /api/comics` (BUI-659) ever appended for this
    book, newest-first by `recorded_at`. Identity and the 200-empty-list vs.
    400-unresolvable contract are identical to `GET /api/comics/comps` above
    — see that endpoint's docstring.

    **Never call this from the pricing path** — same scope boundary as
    `GET /api/comics/comps`; see that docstring's last paragraph.
    """
    db = request.app.state.db
    rows = get_fmv_history(
        db,
        comic_id=comic_id,
        title=title,
        issue=issue,
        year=year,
        grade=grade,
        limit=limit,
    )
    if rows is None:
        raise HTTPException(status_code=400, detail=_UNRESOLVABLE_IDENTITY_DETAIL)
    return [dict(r) for r in rows]


@router.post("/api/bids/{item_id}/link-fmv")
async def api_link_fmv(item_id: str, req: LinkFmvRequest, request: Request):
    """Link a bid to its FMV row.

    Tries three resolution strategies in order, narrowed by grade:

    Every strategy narrows by the FULL price identity — grade *and*
    `(certifier, label)` (BUI-925). A request that names no certifier asks
    about the raw row and can only ever get the raw row; a request naming
    `cbcs` 404s when only the CGC row exists at that grade, rather than
    linking the bid to a different market's price.

    1. `comic_id` — direct lookup against `fmv(comic_id, grade)`. Use this
       when the caller already knows the internal DB id (e.g. `fmv_runner`
       threading the id back from `POST /api/comics`).
    2. `locg_id` — JOIN comics on locg_id. The canonical path historically,
       but `comics.locg_id` is NULL after most FMV runs (LOCG cache returns
       null ids; live `locg lookup` is Cloudflare-blocked).
    3. `(series, issue, [year])` — case-insensitive title + issue match,
       optionally narrowed by year. The fallback that keeps link-fmv working
       when locg_id never got populated (PER-140 Gap 2).

    BUI-1047: `item_id` is not unique across bids rows, and the path alone
    resolves to the newest one. An optional body `bid_id` (a `bids.id` that
    must belong to this `item_id`, else 404 like unlink-fmv) links that
    specific row instead. Absent, the newest row is linked as before.

    Populates the bid_fmvs junction table and sets bids.fmv_id so the
    /api/comics/snipes dashboard can show cond_grade and fmv_low/fmv_high.

    BUI-715: when the caller supplies `year` and the matched book's comics
    row is still yearless, promote it in the same call — extends
    `upsert_comic`'s existing yearless→yeared reconciliation (db.py) onto the
    link path instead of leaving a caller-known year stranded on a book that
    already has an fmv/bid link. Reuses `upsert_comic` rather than writing a
    parallel merge, so the same PER-104 conflicting-sibling guard and
    fmv/bid_fmvs reparenting apply here too. If promotion merges into a
    pre-existing yeared sibling (a different comic id), the fmv row to link
    is re-resolved by (new comic id, grade) — `upsert_comic`'s merge always
    leaves exactly one fmv row at that grade on the survivor.
    """
    if not re.match(r"^\d+$", item_id):
        raise HTTPException(status_code=422, detail="item_id must be numeric")
    db = request.app.state.db

    bid = get_bid_by_item_id(db, item_id)
    if bid is None:
        raise HTTPException(status_code=404, detail=f"Item {item_id} not in DB")
    if req.bid_id is not None and req.bid_id != bid["id"]:
        # BUI-1047: target an older row of a repeated item_id. Same 404 as
        # unlink-fmv when the id is not a row of THIS item.
        bid = db.execute(
            "SELECT * FROM bids WHERE id = ? AND item_id = ?",
            (req.bid_id, item_id),
        ).fetchone()
        if bid is None:
            raise HTTPException(
                status_code=404,
                detail=f"bid row {req.bid_id} is not a row of item {item_id}",
            )

    fmv_row, strategy = _resolve_fmv_for_link(db, req)
    if fmv_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"No FMV found (strategies attempted: {', '.join(strategy)})",
        )

    fmv_id = fmv_row["fmv_id"]
    if req.year is not None:
        comic = db.execute(
            "SELECT c.id, c.title, c.issue, c.year, c.variant, c.locg_id, c.locg_variant_id "
            "FROM fmv f JOIN comics c ON c.id = f.comic_id WHERE f.id = ?",
            (fmv_id,),
        ).fetchone()
        if comic is not None and comic["year"] is None:
            skip_reason: dict[str, str] = {}
            promoted_comic_id = upsert_comic(
                db,
                title=comic["title"],
                issue=comic["issue"],
                year=req.year,
                variant=comic["variant"],
                locg_id=comic["locg_id"],
                locg_variant_id=comic["locg_variant_id"],
                skip_reason=skip_reason,
            )
            # A refused merge (BUI-1572) keeps the row the caller resolved.
            if not skip_reason and promoted_comic_id != comic["id"]:
                # BUI-925: re-resolve on the FULL key. `upsert_comic`'s merge
                # leaves exactly one fmv row per identity on the survivor, but
                # "one row at that grade" stopped being true once a slab row
                # can sit beside a raw one — an unqualified lookup here would
                # return either, and `fmv_id` is what the bid gets linked to.
                merged_fmv = db.execute(
                    "SELECT id FROM fmv "
                    "WHERE comic_id=? AND grade=? AND certifier=? AND label=?",
                    (promoted_comic_id, req.grade, req.certifier, req.label),
                ).fetchone()
                if merged_fmv is not None:
                    fmv_id = merged_fmv["id"]

    link_fmv_to_bid(db, bid["id"], fmv_id, is_primary=True)
    return {"item_id": item_id, "fmv_id": fmv_id, "linked": True}


def _resolve_fmv_for_link(db, req: LinkFmvRequest) -> tuple[Any | None, list[str]]:
    """Resolve fmv_id for link-fmv. Returns (row, list-of-strategies-attempted).

    Strategies are tried in order and short-circuit on first hit. The
    attempted list is reported back in the 404 detail so callers can tell
    which inputs were too sparse.

    BUI-925: EVERY strategy carries `(certifier, label)` alongside the grade.
    Before that, all four queries keyed on `(comic_id|locg_id|title+issue,
    grade)` and `LIMIT 1` — which, the moment a slab row exists beside a raw
    one at the same grade, returns whichever SQLite reaches first. This is the
    resolver `on_bid_write_committed` and both policy arms also call, so the
    ambiguity would have reached the bid cap, not just the link. The certifier
    is named in each `attempted` string too, so a 404 says which market it
    looked in. (The volume ambiguity in the title strategies — two comics rows
    that differ only by year — is pre-existing and out of scope.)
    """
    attempted: list[str] = []
    certifier, label = req.certifier, req.label
    identity = f"certifier={certifier}+label={label}"

    if req.comic_id is not None:
        attempted.append(f"comic_id={req.comic_id}+grade={req.grade}+{identity}")
        row = db.execute(
            "SELECT id AS fmv_id FROM fmv "
            "WHERE comic_id=? AND grade=? AND certifier=? AND label=? LIMIT 1",
            (req.comic_id, req.grade, certifier, label),
        ).fetchone()
        if row is not None:
            return row, attempted

    if req.locg_id is not None:
        attempted.append(f"locg_id={req.locg_id}+grade={req.grade}+{identity}")
        row = db.execute(
            """
            SELECT f.id AS fmv_id
            FROM fmv f
            JOIN comics c ON c.id = f.comic_id
            WHERE c.locg_id = ? AND f.grade = ?
              AND f.certifier = ? AND f.label = ?
            LIMIT 1
            """,
            (req.locg_id, req.grade, certifier, label),
        ).fetchone()
        if row is not None:
            return row, attempted

    if req.series and req.issue:
        if req.year is not None:
            attempted.append(
                f"series={req.series!r}+issue={req.issue!r}+year={req.year}"
                f"+grade={req.grade}+{identity}"
            )
            row = db.execute(
                """
                SELECT f.id AS fmv_id
                FROM fmv f
                JOIN comics c ON c.id = f.comic_id
                WHERE LOWER(c.title) = LOWER(?) AND c.issue = ?
                  AND c.year = ? AND f.grade = ?
                  AND f.certifier = ? AND f.label = ?
                LIMIT 1
                """,
                (req.series, req.issue, req.year, req.grade, certifier, label),
            ).fetchone()
            if row is not None:
                return row, attempted
        attempted.append(
            f"series={req.series!r}+issue={req.issue!r}+grade={req.grade}+{identity}"
        )
        row = db.execute(
            """
            SELECT f.id AS fmv_id
            FROM fmv f
            JOIN comics c ON c.id = f.comic_id
            WHERE LOWER(c.title) = LOWER(?) AND c.issue = ?
              AND f.grade = ?
              AND f.certifier = ? AND f.label = ?
            LIMIT 1
            """,
            (req.series, req.issue, req.grade, certifier, label),
        ).fetchone()
        if row is not None:
            return row, attempted

    if not attempted:
        attempted.append("none — provide comic_id, locg_id, or series+issue")
    return None, attempted


@router.post("/api/bids/{item_id}/unlink-fmv")
async def api_unlink_fmv(item_id: str, req: UnlinkFmvRequest, request: Request):
    """BUI-1023: remove one bid -> fmv link; the inverse of link-fmv.

    Body: `{fmv_id, bid_id?, dry_run}`. `fmv_id` is an `fmv.id` (NOT a comic
    id); `dry_run` defaults `true` (preview, then repeat with `false`).
    `item_id` is not unique across bid rows: the rows carrying the link are
    the candidates; several -> 409 until `bid_id` names one. No such link ->
    404, whose detail lists the bid's current links. See
    `unlink_fmv_from_bid` for the legacy `bids.fmv_id` repoint rule.

    Returns `{dry_run, item_id, bid, removed_link, legacy_fmv_id_before,
    legacy_fmv_id_after, promoted_fmv_id, remaining_links}`.
    """
    if not re.match(r"^\d+$", item_id):
        raise HTTPException(status_code=422, detail="item_id must be numeric")
    try:
        async with _write_locked():
            with write_transaction(_get_db_path()) as wconn:
                return unlink_fmv_from_bid(
                    wconn, item_id, req.fmv_id,
                    bid_id=req.bid_id, dry_run=req.dry_run,
                )
    except FmvRemediationRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e


@router.post("/api/comics/fmv/{fmv_id}/retire")
async def api_retire_fmv(fmv_id: int, req: RetireFmvRequest, request: Request):
    """BUI-1030: retire an orphaned, unpriced fmv stub onto its replacement.

    Body: `{replacement_fmv_id, dry_run}` (`dry_run` defaults `true`). The
    stub is stamped `flag_reason='superseded'` (never deleted) after every
    inbound reference is repointed, all in one transaction. The response
    reports each inbound path, queried directly (never via JOIN), the
    identity check against the replacement, and the reference columns
    scanned. 404: stub or replacement missing. 409 `{reasons: [...], ...}`:
    priced or flagged stub, identity mismatch, or a reference this route
    cannot repoint. See `retire_fmv_stub`.
    """
    try:
        async with _write_locked():
            with write_transaction(_get_db_path()) as wconn:
                return retire_fmv_stub(
                    wconn, fmv_id, req.replacement_fmv_id, dry_run=req.dry_run
                )
    except FmvRemediationRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e


@router.post("/api/bids/{item_id}/comics/locg")
async def api_link_locg(item_id: str, req: LocgLinkRequest, request: Request):
    """Persist a resolved LOCG ID against a specific comic in a bid's set.

    DEPRECATED (BUI-24, BUI-25): LOCG IDs are no longer resolved live — the LOCG
    API 403s everything and the tool pivoted to a local-first model. The canonical
    flow is now `locg collection record-win` -> `locg collection export` -> manual
    LOCG Bulk Import -> `locg collection import` (see
    docs/solutions/integration-issues/locg-bulk-import-recipe-2026-05-22.md). This
    route stays functional for legacy snipes — it preserves existing values (R47)
    — but should not be used by new flows; v2 may remove it.

    Without `issue`: target the bid's primary fmv's comic (`bid.fmv_id → fmv.comic_id`).
    With `issue`: find an fmv in the bid's junction matching that issue;
    if missing, auto-upsert one using the primary's series/year.
    """
    if not re.match(r"^\d+$", item_id):
        raise HTTPException(status_code=422, detail="item_id must be numeric")
    db = request.app.state.db

    bid_row = get_bid_by_item_id(db, item_id)
    if bid_row is None:
        raise HTTPException(status_code=404, detail=f"Item {item_id} not in DB")

    target_fmv_id: int | None = None
    target_comic_id: int | None = None

    # BUI-408 (Stage 1 of BUI-400's shared-connection isolation rollout): the
    # whole function is await-free (no network call — see BUI-24/25's
    # docstring), so the entire resolve-then-write sequence below — including
    # the auto-create upserts (upsert_comic/upsert_fmv/link_fmv_to_bid), which
    # used to land + self-commit directly on the shared singleton `db`
    # (app.state.db) with NO lock, same as the final UPDATE — now runs on ONE
    # short-lived write_transaction() connection under the same app-wide
    # _write_lock every gixen-cli writer uses (design doc finding 1's second
    # lock-free writer, alongside _sync_loop -> _sync_gixen). Bundling
    # read-decide-write into one transaction is also strictly safer than the
    # split that used to exist: upsert_comic/upsert_fmv/link_fmv_to_bid each
    # self-commit independently (gixen_overlay/db.py), so a failure partway
    # through used to leave a created comic/fmv committed even though the
    # overall link never completed; a raised HTTPException inside this block
    # now rolls back the whole partial sequence instead.
    async with _write_locked():
        with write_transaction(_get_db_path()) as wconn:
            if req.issue is not None:
                # Find an fmv whose comic has the requested issue, linked to this bid
                match = wconn.execute(
                    """
                    SELECT bf.fmv_id, c.id AS comic_id
                    FROM bid_fmvs bf
                    JOIN fmv f ON f.id = bf.fmv_id
                    JOIN comics c ON c.id = f.comic_id
                    WHERE bf.bid_id = ? AND c.issue = ?
                    LIMIT 1
                    """,
                    (bid_row["id"], req.issue),
                ).fetchone()
                if match:
                    target_fmv_id = match["fmv_id"]
                    target_comic_id = match["comic_id"]
                else:
                    primary = get_primary_fmv_for_bid(wconn, bid_row["id"])
                    if primary is None:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"Bid {item_id} has no primary fmv; cannot infer series/year "
                                "for auto-create. Run extract-comics first or use cli.py add."
                            ),
                        )
                    target_comic_id = upsert_comic(
                        wconn,
                        title=primary["title"],
                        issue=req.issue,
                        # BUI-715: prefer a caller-supplied year for this issue
                        # over the primary book's year — a lot's other issues
                        # aren't necessarily the same cover year as the
                        # primary, and the primary itself may still be
                        # yearless. Falls back to the old behavior when the
                        # caller omits it.
                        year=req.year if req.year is not None else primary["year"],
                    )
                    # Create an fmv stub at the primary's grade for the lot issue
                    new_fmv_id = upsert_fmv(wconn, target_comic_id, primary["grade"])
                    link_fmv_to_bid(wconn, bid_row["id"], new_fmv_id, is_primary=False)
                    target_fmv_id = new_fmv_id
            else:
                primary_fmv_id = bid_row["fmv_id"]
                if primary_fmv_id is None:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"Bid {item_id} has no primary fmv. Pass --issue to target a "
                            "specific issue or run extract-comics first."
                        ),
                    )
                target_fmv_id = primary_fmv_id
                fmv_row = wconn.execute(
                    "SELECT comic_id FROM fmv WHERE id=?", (primary_fmv_id,)
                ).fetchone()
                target_comic_id = fmv_row["comic_id"] if fmv_row else None

            if target_comic_id is None:
                raise HTTPException(status_code=500, detail="Could not resolve target comic")

            wconn.execute(
                """
                UPDATE comics
                SET locg_id = ?,
                    locg_variant_id = COALESCE(?, locg_variant_id)
                WHERE id = ?
                """,
                (req.locg_id, req.locg_variant_id, target_comic_id),
            )

            # Read-back also happens on `wconn`, INSIDE the block — not on
            # the shared `db` afterward: `db` can have its own open
            # transaction from an unrelated in-flight _sync_gixen cycle
            # (commit-free DML, then an await, per its own design), which
            # pins `db` to a snapshot that predates this commit — a `db`
            # read right after would risk returning stale data for the
            # comic this just wrote.
            row = wconn.execute(
                "SELECT id AS comic_id, title, issue, year, locg_id, locg_variant_id "
                "FROM comics WHERE id = ?",
                (target_comic_id,),
            ).fetchone()

    # is_primary: target fmv matches the bid's primary fmv_id
    is_primary = (target_fmv_id == bid_row["fmv_id"])
    return {**dict(row), "is_primary": is_primary}


@router.post("/api/comics/verify")
async def api_verify(req: VerifyRequest, request: Request):
    """Verify each working-list item's bid → fmv → comic linkage is complete.

    PER-99: `/comic:buy` and `/comic:snipe-add` write across `bids`, `comics`,
    `fmv`, and `bid_fmvs` but no single step asserts every link landed. This
    endpoint walks the chain for each input item_id + grade (+ optional locg_id)
    and assigns a verdict so the caller can surface gaps in the run summary.

    Verdicts (ladder — first failure wins):
      - `no_bid`         — no bids row for item_id
      - `no_comic`       — no comic linked via bid_fmvs (or via locg_id if given)
      - `no_fmv_at_grade`— comic exists but no fmv row at the requested grade
      - `no_fmv_at_certifier` — a linked fmv row IS at the requested grade, but
        only at a DIFFERENT certifier/label (BUI-925)
      - `needs_manual`   — fmv flagged (BUI-86/BUI-132): intentionally unpriceable, hand-price it
      - `fmv_stub`       — fmv row exists but low/high are NULL (`/comic:fmv` never ran)
      - `partial`        — fmv populated but bid_fmvs junction or bids.fmv_id is missing
      - `fully_linked`   — all five checks pass

    `missing` lists the specific failed checks so callers don't have to map
    verdict → user-visible message themselves. Likewise (BUI-507) each result
    carries a `guidance` string — the one-line, per-verdict advice that used
    to live only in `verify.md`'s ORCHESTRATOR NOTES — so callers (the
    standalone `/comic:verify` skill and `/comic:buy` Step 6 via add-batch's
    `--verify`) can surface it without reading that file or re-deriving their
    own copy of the mapping.
    """
    db = request.app.state.db
    results = []

    for item in req.items:
        result = _verify_one(
            db, item.item_id, item.grade, item.locg_id,
            certifier=item.certifier, label=item.label,
        )
        results.append(result)

    summary = {
        "total": len(results),
        "fully_linked": sum(1 for r in results if r["verdict"] == "fully_linked"),
        "issues": sum(1 for r in results if r["verdict"] != "fully_linked"),
    }
    return {"summary": summary, "results": results}


# BUI-507: single source of truth for per-verdict guidance. Previously this
# mapping was duplicated in verify.md's ORCHESTRATOR NOTES § Per-verdict
# guidance for /comic:buy Step 6 to read; now the endpoint emits it directly
# and both /comic:buy Step 6 and standalone /comic:verify render the same
# server-provided string instead of maintaining their own copy.
_VERDICT_GUIDANCE: dict[str, str] = {
    "fmv_stub": "Run `/comic:fmv` for this comic at the missing grade(s).",
    "no_fmv_at_grade": (
        "The bid's grade doesn't have an FMV row yet. Run `/comic:fmv` at "
        "this grade."
    ),
    "no_comic": (
        "No comic linked. Run `POST /api/extract-comics` or re-run "
        "`/comic:snipe-add` with `--locg-id` set."
    ),
    "partial": (
        "Junction or `bids.fmv_id` is out of sync. Surface to user for "
        "manual reconciliation."
    ),
    "no_bid": (
        "Snipe never landed in the DB. Confirm `COMICS_SERVER_URL` was set "
        "during `/comic:snipe-add` and the snipe is on Gixen."
    ),
    "fully_linked": "",
}

# BUI-925: the needs_manual reasons the GRADED pricing path emits, each with
# the one thing to do about it. Kept separate from `_VERDICT_GUIDANCE` for the
# same reason `needs_manual` itself is templated: the advice depends on the
# reason, not the verdict. A reason with no entry here falls back to the raw
# path's interpolation/CGC-proxy advice below, which is the honest default —
# it is what every pre-BUI-925 reason (`one_sided`, `too_wide`, `too_sparse`,
# `variant_dropped`) means.
_NEEDS_MANUAL_REASON_ADVICE: dict[str, str] = {
    "label_signature_series": (
        "a Signature Series slab prices off its own market, not the Universal "
        "one — hand-price it from SS comps at this grade"
    ),
    "label_qualified": (
        "a Qualified (green label) slab is not comparable to Universal comps "
        "— hand-price it"
    ),
    "label_restored": (
        "a Restored (purple label) slab is not comparable to Universal comps "
        "— hand-price it"
    ),
    "label_conserved": (
        "a Conserved slab is not comparable to Universal comps — hand-price it"
    ),
    "certifier_other": (
        "only CGC and CBCS are priced automatically; this book names a third "
        "grader — hand-price it"
    ),
    "no_certifier_pool": (
        "no sold slab comps exist at this certifier — hand-price it, or price "
        "the raw copy and apply your own slab premium"
    ),
    "ladder_too_thin": (
        "fewer than three usable grade rungs, so there is nothing to "
        "interpolate between — hand-price it"
    ),
    "ladder_non_monotone": (
        "the neighbouring grade rungs are not monotone around this grade, so "
        "an interpolation would be meaningless — hand-price it"
    ),
    "outside_ladder": (
        "this grade sits outside the observed rungs; extrapolating past them "
        "is never done — hand-price it"
    ),
    "graded_mode_unavailable": (
        "certified books are not auto-priced yet (the graded FMV mode has not "
        "shipped) — hand-price it from slab comps at this certifier and grade"
    ),
    # BUI-1046: a thin pool (empty, one comp, or two that diverge) can fill
    # later, so this is the one reason a re-run is the right move.
    "too_sparse": (
        "the comp pool is too thin to price (empty, a single comp, or two "
        "that disagree); re-run `/comic:fmv` later, once more comps have "
        "sold, and it can price this book. To bid before then, hand-price it"
    ),
    # BUI-1030: server-written only (retire_fmv_stub), never posted by a producer.
    "superseded": (
        "this row is a retired duplicate stub (see its `superseded_by` note); "
        "relink the bid to the live row for this book instead of pricing it"
    ),
}

# BUI-1046: reasons whose cause is a pool that can change, so the generic
# "Do NOT re-run" tail would contradict the specific advice.
_NEEDS_MANUAL_RERUNNABLE: frozenset[str] = frozenset({"too_sparse"})


def _guidance_for(
    verdict: str,
    flag_reason: str | None = None,
    *,
    wanted: str | None = None,
    found: str | None = None,
) -> str:
    """Return the one-line guidance string for a verdict.

    `needs_manual` is templated (it embeds the row's `flag_reason`), so it's
    built here rather than stored in `_VERDICT_GUIDANCE`. `no_fmv_at_certifier`
    (BUI-925) is templated for the same reason — its whole job is to NAME the
    two identities, since "there is a price at this grade, but for a different
    market" is only actionable once you can see which market you have and
    which one you asked for. Every other verdict `_verify_one` can emit —
    including `fully_linked`, which maps to `""` — has a static entry in
    `_VERDICT_GUIDANCE`; there is no verdict this function can silently
    return `None` for.
    """
    if verdict == "no_fmv_at_certifier":
        return (
            f"This bid is linked to a priced FMV row at the right grade, but "
            f"for `{found}` — you asked about `{wanted}`. A slab and a raw "
            f"copy are different markets, so that price is not this book's. "
            f"Run `/comic:fmv` at `{wanted}`, or re-link the bid if the "
            f"certifier on the listing is wrong."
        )
    if verdict == "needs_manual":
        specific = _NEEDS_MANUAL_REASON_ADVICE.get(flag_reason or "")
        if specific is not None and flag_reason in _NEEDS_MANUAL_RERUNNABLE:
            return (
                f"This book is flagged `needs_manual` (reason: `{flag_reason}`) "
                f"— {specific}."
            )
        if specific is not None:
            return (
                f"This book is flagged `needs_manual` (reason: `{flag_reason}`) "
                f"— {specific}. Do NOT re-run `/comic:fmv`; it will just "
                f"re-flag it."
            )
        return (
            f"This book is flagged `needs_manual` (reason: `{flag_reason}`) — "
            "its comp pool can't be auto-priced. Hand-price it via grade-curve "
            "interpolation or the CGC proxy (see `docs/conventions/fmv-math-spec.md` "
            "§7/§7a), or skip. Do NOT re-run `/comic:fmv` — it will just re-flag it."
        )
    return _VERDICT_GUIDANCE[verdict]


def _no_fmv_at_certifier(base: dict, bid, wrong, certifier: str, label: str) -> dict:
    """BUI-925: the `no_fmv_at_certifier` result for one verify item.

    `wrong` is a junction row that would have been THE match but for its
    certifier/label. It is reported (its comic_id/fmv_id are echoed) rather
    than hidden, because the operator's next move — re-price at this
    certifier, or re-link the bid — depends on seeing which row is actually
    on the bid.
    """
    return {
        **base,
        "verdict": "no_fmv_at_certifier",
        "missing": [
            (
                f"fmv row at grade {base['grade']}"
                if base["grade"] is not None else "fmv row at any grade"
            )
            + f" for certifier {certifier!r} label {label!r}"
        ],
        "found_certifier": wrong["certifier"],
        "found_label": wrong["label"],
        "comic_id": wrong["comic_id"],
        "fmv_id": wrong["fmv_id"],
        "bid_fmv_id": bid["fmv_id"],
        "guidance": _guidance_for(
            "no_fmv_at_certifier",
            wanted=f"{certifier}/{label}",
            found=f"{wrong['certifier']}/{wrong['label']}",
        ),
    }


def _verify_one(
    db,
    item_id: str,
    grade: float | None,
    locg_id: int | None,
    certifier: str = FMV_CERTIFIER_NONE,
    label: str = FMV_LABEL_UNIVERSAL,
) -> dict:
    """Walk bid → bid_fmvs → fmv → comics for one working-list item.

    The grade-matched fmv is the canonical pivot: we look for a row whose
    grade exactly matches the requested grade (when given). `bids.fmv_id` is
    a denormalized pointer that should agree with the primary `bid_fmvs` row
    — we check both because past incidents (PER-90) showed they can drift.

    BUI-925: the pivot is the FULL identity — grade AND `(certifier, label)`.
    A junction row at the right grade but a different certifier or label is
    NOT a match; it yields the distinct `no_fmv_at_certifier` verdict. Without
    that, a raw row wrongly linked to a CGC bid verified `fully_linked` — the
    verdict that tells the buy flow "this cap is backed by a real price for
    this book", while the number came from a different market. Defaults are
    the raw sentinels, so an old client's payload (no certifier) verifies
    exactly as before: every pre-BUI-924 fmv row is `none`/`universal`.
    """
    base: dict[str, Any] = {
        "item_id": item_id,
        "grade": grade,
        "locg_id": locg_id,
        "certifier": certifier,
        "label": label,
        "missing": [],
    }

    # BUI-152: an item_id can have multiple bids rows — a prior terminal
    # (LOST/ENDED) or tombstoned (REMOVED) row plus a fresh PENDING re-add, or
    # BUI-67 dedup losers. Without ORDER BY, fetchone() returns the OLDEST
    # (lowest rowid) row, whose bid_fmvs/fmv_id were never populated for the new
    # snipe — so verify would mis-verdict a fully-linked live bid as
    # no_comic/fmv_stub. Resolve the freshest row, matching the convention in
    # server.db.get_bid_by_item_id (ORDER BY id DESC LIMIT 1).
    bid = db.execute(
        "SELECT id, fmv_id FROM bids WHERE item_id = ? ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    if bid is None:
        return {**base, "verdict": "no_bid", "missing": ["bids row"],
                "guidance": _guidance_for("no_bid")}

    # All comics linked to this bid via the junction, plus optional grade filter.
    fmv_query = (
        "SELECT bf.fmv_id, bf.is_primary, "
        "       f.grade, f.low, f.high, f.flag_reason, "
        "       f.certifier, f.label, "
        "       c.id AS comic_id, c.title, c.issue, c.year, c.locg_id "
        "FROM bid_fmvs bf "
        "JOIN fmv f ON f.id = bf.fmv_id "
        "JOIN comics c ON c.id = f.comic_id "
        "WHERE bf.bid_id = ?"
    )
    fmv_rows = db.execute(fmv_query, (bid["id"],)).fetchall()

    # BUI-925: the identity half of "is this the right row". Applied to the
    # locg_id and grade strategies alike — a canonical locg_id match on a raw
    # row is still the wrong price for a CGC bid.
    def _identity_matches(r) -> bool:
        return r["certifier"] == certifier and r["label"] == label

    # Match strategy: prefer locg_id (canonical), fall back to grade.
    match = None
    if locg_id is not None:
        match = next((r for r in fmv_rows if r["locg_id"] == locg_id
                      and (grade is None or r["grade"] == grade)
                      and _identity_matches(r)), None)
    if match is None and grade is not None:
        match = next((r for r in fmv_rows
                      if r["grade"] == grade and _identity_matches(r)), None)
    if match is None and grade is not None:
        # BUI-925: a linked row IS at the requested grade, but for another
        # certifier/label. Reported BEFORE the last-resort primary fallback
        # below, which would otherwise hand that row to the fully_linked /
        # fmv_stub ladder and call a slab price this raw bid's price (or the
        # reverse). This branch is the one that has to fire, not no_comic and
        # not no_fmv_at_grade: the book and the grade are both right, and only
        # the market is wrong, which is a different fix.
        wrong = next((r for r in fmv_rows if r["grade"] == grade), None)
        if wrong is not None:
            return _no_fmv_at_certifier(base, bid, wrong, certifier, label)
    if match is None and grade is None and fmv_rows:
        # Same failure with no grade to pivot on: the caller named a certifier,
        # and NOTHING linked to this bid is at it. Without this the last-resort
        # fallback below would hand back the primary row — a raw price — and
        # the ladder would verdict it `fully_linked` for a CGC item.
        if not any(_identity_matches(r) for r in fmv_rows):
            wrong = next((r for r in fmv_rows if r["is_primary"]), fmv_rows[0])
            return _no_fmv_at_certifier(base, bid, wrong, certifier, label)
    if match is None and fmv_rows:
        # Last resort: take the primary, so we can still report partial states.
        match = next((r for r in fmv_rows if r["is_primary"]), fmv_rows[0])

    if match is None:
        # No comic linked at all. If locg_id was given, check whether the
        # comic exists in the table — useful to distinguish "linkage missing"
        # from "we don't know this comic".
        missing = ["bid_fmvs junction"]
        if locg_id is not None:
            comic_exists = db.execute(
                "SELECT 1 FROM comics WHERE locg_id = ?", (locg_id,)
            ).fetchone()
            if comic_exists is None:
                missing = ["comics row", "fmv row", "bid_fmvs junction"]
        return {**base, "verdict": "no_comic", "missing": missing,
                "bid_fmv_id": bid["fmv_id"],
                "guidance": _guidance_for("no_comic")}

    # We have a candidate comic. Did we match on grade?
    if grade is not None and match["grade"] != grade:
        return {**base, "verdict": "no_fmv_at_grade",
                "missing": [f"fmv row at grade {grade}"],
                "comic_id": match["comic_id"],
                "bid_fmv_id": bid["fmv_id"],
                "guidance": _guidance_for("no_fmv_at_grade")}

    # fmv exists at the right grade. Is it an intentionally-unpriceable book?
    # BUI-132: a needs_manual book (BUI-86) carries a structured flag_reason and
    # has NULL low/high *by design* — it would otherwise fall through to the
    # fmv_stub branch below and wrongly advise "re-run /comic:fmv" (a no-op,
    # since re-running just re-flags it). Emit a DISTINCT verdict so the caller
    # tells the user to hand-price it instead.
    if match["flag_reason"] is not None:
        return {**base, "verdict": "needs_manual",
                "missing": [],
                "flag_reason": match["flag_reason"],
                "comic_id": match["comic_id"],
                "fmv_id": match["fmv_id"],
                "bid_fmv_id": bid["fmv_id"],
                "guidance": _guidance_for("needs_manual", match["flag_reason"])}

    # fmv exists at the right grade. Is it stubbed?
    if match["low"] is None or match["high"] is None:
        missing = []
        if match["low"] is None:
            missing.append("fmv.low")
        if match["high"] is None:
            missing.append("fmv.high")
        return {**base, "verdict": "fmv_stub",
                "missing": missing,
                "comic_id": match["comic_id"],
                "fmv_id": match["fmv_id"],
                "bid_fmv_id": bid["fmv_id"],
                "guidance": _guidance_for("fmv_stub")}

    # fmv populated. Check bids.fmv_id agrees with the matched fmv. The
    # junction row is implicit (the match came from bid_fmvs), but
    # bids.fmv_id can still be NULL or point at a different fmv.
    partial_missing = []
    if bid["fmv_id"] is None:
        partial_missing.append("bids.fmv_id")
    elif bid["fmv_id"] != match["fmv_id"]:
        partial_missing.append(
            f"bids.fmv_id={bid['fmv_id']} mismatches matched fmv_id={match['fmv_id']}"
        )
    # Locg sanity check, only when caller passed locg_id.
    if locg_id is not None and match["locg_id"] != locg_id:
        partial_missing.append(
            f"comic.locg_id={match['locg_id']} mismatches expected {locg_id}"
        )

    if partial_missing:
        return {**base, "verdict": "partial",
                "missing": partial_missing,
                "comic_id": match["comic_id"],
                "fmv_id": match["fmv_id"],
                "bid_fmv_id": bid["fmv_id"],
                "guidance": _guidance_for("partial")}

    return {**base, "verdict": "fully_linked",
            "comic_id": match["comic_id"],
            "fmv_id": match["fmv_id"],
            "bid_fmv_id": bid["fmv_id"],
            "guidance": _guidance_for("fully_linked")}


def _parse_current_bid(value: str | None) -> float | None:
    """Extract a numeric value from a cached_current_bid string ('10.00 USD' -> 10.0).

    Mirrors the JS `parseAmt` in server/static/index.html so server-side
    value_pct math sees the same numbers the client does. Non-negative
    inputs only — the regex strips minus signs along with everything else,
    so this would silently sign-flip negative values. eBay current bids are
    always non-negative; do not reuse this for refund/credit fields.
    """
    if value is None:
        return None
    cleaned = _NUMERIC_RE.sub("", str(value))
    if not cleaned or cleaned == ".":
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _build_comics_row(row):
    """Shape one joined snipe row into the /api/comics/{snipes,history} response.

    `row` is the sqlite3.Row produced by the JOIN query below — base `bids.*`
    columns plus the aggregates `primary_grade`, `fmv_low_sum`, `fmv_high_sum`,
    `lot_count`, `fmv_low_null_count`, `fmv_high_null_count`.
    """
    item = dict(row)
    lot_count = item["lot_count"] or 0
    needs_linking = lot_count == 0

    # FMV aggregation rules:
    # - unlinked: both null
    # - lot (N>=2): null both when any component is unpriced — avoids silent
    #   understatement (SQLite SUM ignores NULLs and would produce a partial sum)
    # - single comic (N==1): keep whatever bound exists; value_pct guards
    #   against the partial-bound case separately
    if needs_linking:
        fmv_low = None
        fmv_high = None
    elif lot_count >= 2 and (item["fmv_low_null_count"] or item["fmv_high_null_count"]):
        fmv_low = None
        fmv_high = None
    else:
        fmv_low = item["fmv_low_sum"]
        fmv_high = item["fmv_high_sum"]

    max_bid_numeric = item["max_bid"]
    current_bid_numeric = _parse_current_bid(item.get("cached_current_bid"))

    # value_pct: only meaningful for single-comic linked rows with both bounds.
    value_pct = None
    if (
        lot_count == 1
        and fmv_low is not None
        and fmv_high is not None
        and current_bid_numeric is not None
    ):
        midpoint = (fmv_low + fmv_high) / 2
        if midpoint > 0:
            value_pct = current_bid_numeric / midpoint * 100

    end_date_iso = item.get("auction_end_at") or item.get("resolved_at")
    return {
        # Base /api/snipes shape — preserved so JS can share render helpers.
        "item_id": item["item_id"],
        "title": item.get("ebay_title") or None,
        "current_bid": item.get("cached_current_bid"),
        "max_bid": f"{item['max_bid']:.2f} USD",
        "bid_offset": item["bid_offset"],
        "snipe_group": item["snipe_group"],
        "time_to_end": iso_to_relative(end_date_iso),
        "end_date_iso": end_date_iso,
        "status": item["status"],
        "status_mirror": item.get("status_mirror"),
        # BUI-1116: Gixen's seller-wide refusal text (or None). The dashboard
        # renders a red "blocked" pill from this instead of "missed"/"outbid".
        "blocked_reason": (
            item["status_mirror"]
            if is_seller_restriction(item.get("status_mirror")) else None
        ),
        "winning_bid": item.get("winning_bid"),
        "seller": item.get("seller"),
        "cached_at": item.get("cached_at"),
        "local_snipe_at": item.get("local_snipe_at"),
        "local_snipe_result": item.get("local_snipe_result"),
        # BUI-716: mirrors _serialize_snipe_row — True while a requested
        # removal awaits Gixen confirmation; the dashboard grays these rows.
        "removal_pending": item.get("removal_requested_at") is not None,
        # Raw numerics so JS doesn't need to re-parse for math.
        "max_bid_numeric": max_bid_numeric,
        "current_bid_numeric": current_bid_numeric,
        # Comic enrichment.
        "cond_grade": item["primary_grade"],
        # BUI-925: the rest of the primary book's price identity, beside the
        # grade it qualifies. A `9.2` on the dashboard means two different
        # prices depending on these, so shipping the grade without them is
        # shipping an ambiguous number. This is the linked FMV ROW's identity
        # (`primary_certifier`), not `bids.certifier` (BUI-926) — the two can
        # disagree, and that disagreement is precisely what verify reports as
        # `no_fmv_at_certifier`, so the row shows the identity the displayed
        # band actually came from. Built here, in the ONE row builder both
        # /api/comics/snipes and /api/comics/history call, so the BUI-50
        # parity rule holds structurally rather than by review.
        "certifier": item["primary_certifier"],
        "label": item["primary_label"],
        "cond_extra_count": max(0, lot_count - 1),
        "fmv_low": fmv_low,
        "fmv_high": fmv_high,
        "value_pct": value_pct,
        "lot_count": lot_count,
        "needs_linking": needs_linking,
        # BUI-712: the primary fmv's flag_reason + BUI-522 ungraded anchor,
        # exposed as real fields (not client-side notes parsing — the ticket's
        # own contract). Present whenever a primary fmv is linked, priced or
        # not; the frontend renders them only for the unpriced-but-linked case
        # (fmv_low/fmv_high None, needs_linking False) — a priced row ignores
        # them, and an unlinked row never has them (aggregate over zero rows).
        # Deliberately NOT folded into value_pct/fmv_low/fmv_high math above:
        # the anchor is context for a human, never a price (BUI-522/BUI-713
        # contract) — it must never drive deal-coloring, sorting-as-price, or
        # any bid math.
        "flag_reason": item.get("primary_flag_reason"),
        "ungraded_anchor": item.get("primary_ungraded_anchor"),
        "ungraded_anchor_n": item.get("primary_ungraded_anchor_n"),
        # BUI-1076: the primary fmv's BUI-1028 ceiling_cap (the bid cap of a
        # refused raw row). Same contract as the anchor: display only, never
        # folded into value_pct, deal coloring, sorting, or bid math.
        "ceiling_cap": item.get("primary_ceiling_cap"),
    }


_COMICS_AGGREGATES = """
    MAX(CASE WHEN bf.is_primary = 1 THEN f.grade END) AS primary_grade,
    SUM(f.low) AS fmv_low_sum,
    SUM(f.high) AS fmv_high_sum,
    COUNT(bf.fmv_id) AS lot_count,
    SUM(CASE WHEN bf.fmv_id IS NOT NULL AND f.low IS NULL THEN 1 ELSE 0 END) AS fmv_low_null_count,
    SUM(CASE WHEN bf.fmv_id IS NOT NULL AND f.high IS NULL THEN 1 ELSE 0 END) AS fmv_high_null_count,
    -- BUI-712: the primary book's flag_reason + BUI-522 ungraded anchor, so an
    -- unpriced-but-linked row can render `~$335 raw (n=11)` instead of a bare
    -- `—`. Same MAX(CASE WHEN bf.is_primary...) shape as primary_grade above —
    -- one scalar per group, taken from the primary fmv row only (a lot's
    -- non-primary issues don't drive the displayed anchor).
    MAX(CASE WHEN bf.is_primary = 1 THEN f.flag_reason END) AS primary_flag_reason,
    MAX(CASE WHEN bf.is_primary = 1 THEN f.ungraded_anchor END) AS primary_ungraded_anchor,
    MAX(CASE WHEN bf.is_primary = 1 THEN f.ungraded_anchor_n END) AS primary_ungraded_anchor_n,
    -- BUI-1076: the primary book's BUI-1028 ceiling_cap, same primary-only shape.
    MAX(CASE WHEN bf.is_primary = 1 THEN f.ceiling_cap END) AS primary_ceiling_cap,
    -- BUI-925: the primary book's certifier and label. Same one-scalar-per-
    -- group shape as primary_grade above, and in this SHARED fragment
    -- precisely so the snipes and history endpoints cannot drift apart on it
    -- (docs/solutions/ui-bugs/purged-snipes-shown-as-won-2026-06-01.md).
    MAX(CASE WHEN bf.is_primary = 1 THEN f.certifier END) AS primary_certifier,
    MAX(CASE WHEN bf.is_primary = 1 THEN f.label END) AS primary_label
"""


@router.get("/api/comics/snipes")
async def api_comics_snipes(request: Request):
    """Active snipes joined with comic enrichment.

    Same pull-on-visit + fallback semantics as gixen-cli's /api/snipes:
    triggers _ensure_fresh_sync (deduped within _SYNC_TTL) and spawns the
    fallback task, then returns DB rows.
    """
    await _ensure_fresh_sync()
    _spawn_fallback_task()

    db = request.app.state.db
    rows = db.execute(f"""
        SELECT b.*, {_COMICS_AGGREGATES}
        FROM bids b
        LEFT JOIN bid_fmvs bf ON bf.bid_id = b.id
        LEFT JOIN fmv f ON f.id = bf.fmv_id
        -- Active = live (PENDING) snipes only. Terminal outcomes
        -- (WON/LOST/ENDED/FAILED) belong to /api/comics/history, not here, and
        -- the soft-delete tombstone ('PURGED' legacy + 'REMOVED' BUI-49 rename)
        -- is excluded too. Making the server authoritative (BUI-83) stops a
        -- resolved snipe with no auction_end_at from being pinned in Active when
        -- the front-end isEnded() heuristic can't detect the end (no end-date and
        -- a status string it doesn't treat as ended).
        WHERE b.status NOT IN ({TOMBSTONE_STATUSES_SQL}, 'WON', 'LOST', 'ENDED', 'FAILED')
        GROUP BY b.id
        ORDER BY b.added_at DESC
    """).fetchall()
    return [_build_comics_row(r) for r in rows]


@router.get("/api/comics/history")
async def api_comics_history(request: Request):
    """Recently-ended snipes (past 7 days) joined with comic enrichment.

    Mirrors /api/history's filter (auction_end_at within 7 days OR resolved_at
    fallback for snipes without an end-date) and MAX(id) per item_id dedup,
    so a re-added snipe appears once.
    """
    db = request.app.state.db
    rows = db.execute(f"""
        SELECT b.*, {_COMICS_AGGREGATES}
        FROM bids b
        INNER JOIN (
            SELECT item_id, MAX(id) AS max_id
            FROM bids
            -- Exclude the soft-delete tombstone ('PURGED' legacy + 'REMOVED'
            -- BUI-49 rename) so removed snipes never leak into "recently ended"
            -- (BUI-50). Filtering inside the dedup subquery — not just the outer
            -- query — means MAX(id) picks the latest *non-tombstone* row, so a
            -- legit LOST/WON row still shows even if a later same-item snipe was
            -- added then removed (higher id, tombstone). Mirrors
            -- api_comics_snipes' status filter.
            WHERE status NOT IN ({TOMBSTONE_STATUSES_SQL})
            AND (
              (
                auction_end_at IS NOT NULL
                AND datetime(auction_end_at) <= datetime('now')
                AND datetime(auction_end_at) >= datetime('now', '-7 days')
              ) OR (
                auction_end_at IS NULL
                AND resolved_at IS NOT NULL
                AND datetime(resolved_at) >= datetime('now', '-7 days')
              )
            )
            GROUP BY item_id
        ) latest ON b.id = latest.max_id
        LEFT JOIN bid_fmvs bf ON bf.bid_id = b.id
        LEFT JOIN fmv f ON f.id = bf.fmv_id
        GROUP BY b.id
        ORDER BY COALESCE(b.auction_end_at, b.resolved_at) DESC
    """).fetchall()
    return [_build_comics_row(r) for r in rows]


@router.get("/api/seller-reliability")
async def api_seller_reliability(request: Request, seller: str):
    """Average grade deviation for one seller (BUI-78).

    `avg_deviation = AVG(seller_grade - photo_grade)` over the seller's RAW
    bids that have BOTH grades and are not tombstoned (status NOT IN
    PURGED/REMOVED — the BUI-50 parity rule). Positive = the seller
    over-states condition.

    BUI-925: `certifier = 'none'` scopes this to raw bids. The whole metric is
    "how far does this seller's own condition claim sit from what the photos
    show" — a certified book carries a third party's grade instead, so it has
    no seller claim to deviate and would only add noise (BUI-926 already stops
    a certified add from writing `seller_grade`/`photo_grade` at all, making
    this belt-and-suspenders for rows written any other way). Legacy bids keep
    counting: the column is `NOT NULL DEFAULT 'none'`, so every pre-migration
    row is inside this filter, not silently dropped out of it.

    The key is
    the lowercased eBay username (matching what the buy flow writes at INSERT);
    auction outcome is irrelevant to grading accuracy, so all live/terminal
    statuses count. No min-sample cutoff — the caller (/comic:buy) decides.

    Deliberately does NOT trigger `_ensure_fresh_sync`: it reads locally written
    historical grades, not live Gixen state, so a sync would add latency for no
    freshness gain.
    """
    seller = seller.strip()
    if not seller or len(seller) > 128:
        raise HTTPException(status_code=422, detail="seller must be 1-128 characters")
    key = seller.lower()
    db = request.app.state.db
    row = db.execute(
        f"""
        SELECT AVG(seller_grade - photo_grade) AS avg_dev, COUNT(*) AS n
        FROM bids
        WHERE LOWER(seller) = ?
          AND seller_grade IS NOT NULL
          AND photo_grade IS NOT NULL
          AND certifier = '{FMV_CERTIFIER_NONE}'
          AND status NOT IN ({TOMBSTONE_STATUSES_SQL})
        """,
        (key,),
    ).fetchone()
    n = row["n"] or 0
    return {
        "seller": key,
        "avg_deviation": round(row["avg_dev"], 4) if n else None,
        "sample_size": n,
    }


def _link_issue_to_bid(
    db,
    *,
    bid_id: int,
    series: str,
    issue: str,
    year,
    grade,
    confidence,
    locg_id,
    locg_variant_id,
    is_primary: bool,
    certifier: str = FMV_CERTIFIER_NONE,
    label: str = FMV_LABEL_UNIVERSAL,
) -> bool:
    """Upsert one comic/issue and link it to `bid_id` via fmv_id.

    Returns True iff a bids -> bid_fmvs junction row was written for this issue.

    BUI-925: `certifier`/`label` are the rest of the `fmv` identity and are
    applied to EVERY lookup here, including the no-grade `any_valued`
    fallback. This is the title-derived auto-link that fires on every bid
    write, so it is the widest path by which a bid can acquire a price it was
    never priced against: with `certifier` unqualified, a raw-titled bid on a
    book whose raw row is an unpriced stub and whose CGC row is priced would
    have linked to the CGC band and set its cap off the slab market. The
    caller derives the certifier from the eBay title (`certifier_from_title`),
    which yields `'none'` for the overwhelming majority of listings — and
    `'none'` can only ever match a raw row.

    `label` has no title parser yet (U1 puts label tokens in `ebay-fetch`,
    which this path does not run), so it stays `'universal'`. That is the
    fail-closed choice, not an oversight: a Signature Series slab whose title
    this path reads will simply not match the SS row, and the worst case is an
    unpriced stub at `(cgc, universal)` — never an SS price on a Universal
    bid, or the reverse.
    """
    comic_id = upsert_comic(
        db,
        title=series,
        issue=issue,
        year=year,
        locg_id=locg_id,
        locg_variant_id=locg_variant_id,
    )
    if grade is not None:
        # BUI-144/145: scope to the comic_id upsert_comic just
        # returned, not a title/issue re-match. The old query
        # ignored year AND variant, so a bid could link to a valued
        # FMV of a DIFFERENT edition (e.g. ASM 1963 #1 priced at the
        # 2018 reprint's FMV) — comic_id already encodes year+variant,
        # so this is correct for free and mirrors the no-grade branch.
        existing_valued = db.execute(
            "SELECT f.id FROM fmv f "
            "WHERE f.comic_id=? AND f.grade=? AND f.certifier=? AND f.label=? "
            "AND f.low IS NOT NULL "
            "LIMIT 1",
            (comic_id, grade, certifier, label),
        ).fetchone()
        if existing_valued:
            fmv_id = existing_valued["id"]
        else:
            fmv_id = upsert_fmv(
                db,
                comic_id=comic_id,
                grade=grade,
                notes=f"auto-linked from eBay title (confidence={confidence})",
                certifier=certifier,
                label=label,
            )
        link_fmv_to_bid(db, bid_id, fmv_id, is_primary=is_primary)
        return True
    else:
        # No parseable grade — link to any existing valued FMV for this comic
        # AT THIS CERTIFIER (BUI-925). "Any grade" was always loose; "any
        # market" is not survivable, because this branch is exactly the one
        # that runs when the title gave us the least information.
        any_valued = db.execute(
            "SELECT f.id FROM fmv f "
            "WHERE f.comic_id=? AND f.certifier=? AND f.label=? "
            "AND f.low IS NOT NULL LIMIT 1",
            (comic_id, certifier, label),
        ).fetchone()
        if any_valued:
            link_fmv_to_bid(db, bid_id, any_valued["id"], is_primary=is_primary)
            return True
    return False


@router.post("/api/extract-comics")
async def api_extract_comics(request: Request):
    """Parse cached eBay titles for unlinked bids and link them via fmv_id.

    Idempotent: skips bids that already have fmv_id set.
    """
    db = request.app.state.db

    rows = db.execute(
        f"""
        SELECT id, item_id, ebay_title
        FROM bids
        WHERE fmv_id IS NULL
          AND ebay_title IS NOT NULL
          AND ebay_title != ''
          AND status NOT IN ({TOMBSTONE_STATUSES_SQL})
        """
    ).fetchall()

    processed = 0
    linked = 0
    skipped: list[dict] = []
    errors: list[dict] = []

    for row in rows:
        processed += 1
        item_id = row["item_id"]
        title = row["ebay_title"]
        try:
            parsed = parse_title(title)
        except Exception as e:  # noqa: BLE001  # per-snipe parse — capture error, continue batch
            errors.append({"item_id": item_id, "error": f"parse failed: {e}"})
            continue

        if not parsed.series:
            skipped.append({"item_id": item_id, "reason": "no series extracted"})
            continue
        issues = parsed.issues or ([parsed.issue] if parsed.issue else [])
        if not issues:
            skipped.append({"item_id": item_id, "reason": "no issue extracted"})
            continue
        year = parsed.year
        # PER-98: year is optional. Try a best-effort Metron-backed resolution
        # (BUI-719 — LOCG blocks programmatic access, so `locg_id` is never
        # populated by this path anymore; only `.year`). When it fails, fall
        # through with year=None — upsert_comic handles yearless rows and
        # promotes them to yeared rows later if this resolves on a later run.
        primary_resolution = None
        if year is None:
            primary_resolution = resolve_year_and_locg(parsed.series, issues[0])
            if primary_resolution is not None:
                year = primary_resolution.year

        # BUI-925: the listing's own claim about which market this book
        # trades in. `bids.ebay_title` is all this path has (it never sees the
        # eBay item specifics `ebay-fetch --identify` reads), so an unmatched
        # title is 'none' and the link stays on the raw row.
        title_certifier = certifier_from_title(title)

        try:
            wrote_junction = False
            for idx, issue in enumerate(issues):
                if _link_issue_to_bid(
                    db,
                    bid_id=row["id"],
                    series=parsed.series,
                    issue=issue,
                    year=year,
                    grade=parsed.grade,
                    confidence=parsed.confidence,
                    locg_id=primary_resolution.locg_id if (primary_resolution and idx == 0) else None,
                    locg_variant_id=primary_resolution.locg_variant_id if (primary_resolution and idx == 0) else None,
                    is_primary=(idx == 0),
                    certifier=title_certifier,
                ):
                    wrote_junction = True
            if wrote_junction:
                linked += 1
            else:
                skipped.append({"item_id": item_id, "reason": "no grade parsed"})
        except Exception as e:  # noqa: BLE001  # per-snipe FMV link — capture error, continue batch
            errors.append({"item_id": item_id, "error": f"link failed: {e}"})

    return {
        "processed": processed,
        "linked": linked,
        "skipped": skipped,
        "errors": errors,
    }


@router.post("/api/sweep-orphans")
async def api_sweep_orphans(request: Request, dry_run: bool = True):
    """Merge yearless comics rows that have a yeared sibling.

    Safe to call repeatedly — idempotent. Defaults to dry_run=True so a
    plain POST returns a preview without touching data. Pass ?dry_run=false
    to perform the actual merge.
    """
    db = request.app.state.db
    return sweep_orphan_yearless_comics(db, dry_run=dry_run)


# BUI-912: serializes `POST /api/comics/backfill-year` passes. Module-level
# (not per-app) because the comics server is one process with one app; created
# at import time, which is safe on 3.10+ where `asyncio.Lock` no longer binds a
# loop on construction.
_BACKFILL_YEAR_LOCK = asyncio.Lock()


@router.post("/api/comics/backfill-year")
async def api_backfill_year(
    request: Request,
    dry_run: bool = True,
    active_only: bool = True,
    limit: int = 25,
    offset: int = 0,
):
    """One-time backfill (BUI-715) for NULL-year comics rows.

    Scans comics with `year IS NULL`, tries `resolve_year_and_locg` (the same
    best-effort Metron-backed lookup `POST /api/extract-comics` already uses
    for the same purpose — BUI-719: the resolution source moved from LOCG to
    Metron, but the function name and call site here are unchanged) on each,
    and — when it resolves — writes the year through
    `upsert_comic`, so the write goes through this process's single `db`
    connection (the same one every other overlay write uses) rather than a
    standalone script opening the DB file directly. That is what makes this
    endpoint the sanctioned remediation path instead of a hand-rolled sqlite3
    script: the comics-table remediation lore (docs/solutions) is exactly
    that ad hoc direct-file writes on a running server race the live sync
    loop, and `bids.fmv_id` has no FK so a dangling reference from a bad
    direct write is invisible to `foreign_key_check`. Routing through
    `upsert_comic` also means a NULL-year row with a pre-existing yeared
    sibling merges (BUI-715's own core deliverable — see `upsert_comic`'s
    docstring) instead of leaving a duplicate identity behind.

    `active_only=True` (default) scopes the scan to comics with at least one
    `bid_fmvs` link — i.e. books actually tied to a snipe — matching this
    ticket's acceptance criterion ("existing NULL-year rows for actively-
    linked comics are backfilled"). Pass `active_only=false` to widen the
    scan to every yearless comics row, including ones with no bid history.

    `dry_run=True` (default, mirrors `/api/sweep-orphans`) previews without
    writing: each result carries `resolved` (bool) and, when true, the year
    that WOULD be written. Pass `?dry_run=false` to commit. `limit` defaults
    to a deliberately small 25 and bounds how many rows are scanned in one
    call — each resolution shells out to the `locg` CLI (subprocess, 30s
    timeout apiece), so a page still costs up to `limit * 30s` of WALL CLOCK.
    **Since BUI-912 that wall clock is no longer an event-loop stall:** the
    shell-out is awaited through `asyncio.to_thread`, so `/health`, the
    dashboard and gixen-cli's sync loop keep serving throughout (at `limit=3`
    the health gate used to report the server unresponsive for ~90s, which read
    as an outage). Keep the limit small anyway — the CALLER's timeout still has
    to cover the whole page (`comics-api` defaults `COMICS_CURL_MAX_TIME=30`,
    shorter than a single row), and Metron allows ~20 req/min, so a wide page
    spends most of itself rate-limited. Call repeatedly with a small limit to
    page through a larger backlog instead of raising it. **Two passes at once
    are refused with 409** (also BUI-912: the offload is what made an overlap
    possible at all) — page sequentially, and on a caller-side timeout reconcile
    against the store rather than blind-retrying.

    **Paging protocol (BUI-721):** the scan is `WHERE year IS NULL ORDER BY
    id LIMIT ? OFFSET ?` — a row that resolves and writes leaves the `year IS
    NULL` population (so it never occupies a later page), but a row that
    stays unresolved (Metron miss, or the PER-104 guard below) does NOT, so
    it re-occupies the head of every subsequent scan unless explicitly paged
    past. **Do not compute `offset` as `round_number * limit`** — the
    population shrinks by however many rows each round *writes*, not by
    `limit`, so a naive multiple skips over never-scanned rows. Instead pass
    the previous response's `next_offset` verbatim as this call's `offset`;
    it already accounts for exactly how many rows from prior calls remain
    unresolved and stayed in the population. (In a `dry_run` pass `next_offset`
    advances by the whole page instead: a preview writes nothing, so *no* row
    leaves the population and every scanned row would otherwise be re-served
    at the head.) Repeat with `offset=0` on the
    first call and `offset=<previous next_offset>` on each subsequent call
    until a response comes back with `scanned: 0` — at that point every row
    in scope has been visited exactly once (full coverage), whether it wrote,
    failed, or was guard-skipped. A row that failed for a transient reason
    (e.g. a rate limit) is not retried automatically within one such pass —
    start a fresh pass at `offset=0` later to retry. **Which rows are worth
    that retry is now stated, not inferred (BUI-788): every unresolved entry
    carries `retryable`.** (The old rule of thumb here — "entries without a
    `skipped` code are worth retrying" — was too generous in one direction:
    a genuine Metron "no such issue" has no `skipped` code either, and
    re-running it forever buys nothing.) A throttled row is unresolved, so it
    stays in the `year IS NULL` population and is already accounted for by
    `next_offset` exactly like any other unresolved row — the paging
    arithmetic below is unaffected by this classification. Keep
    `dry_run` and `active_only` fixed for the whole paging sequence — each
    defines a different `year IS NULL` population (a dry_run preview never
    calls `upsert_comic`, so it can't see PER-104 guard skips the way a real
    run does; `active_only` changes the WHERE/JOIN entirely), and a
    `next_offset` computed under one combination does not correspond to a
    row's position under another.

    Returns `{dry_run, active_only, offset, next_offset, scanned, resolved,
    unresolved, unresolved_by_reason, retryable_unresolved,
    metron_credentials_missing, metron_credentials_message, results}` —
    `results` entries that fail to resolve carry
    `resolved: false` and no `year`, so a caller can tell "nothing to do yet"
    apart from "this call did nothing" (the same fetch-err-vs-genuine-zero
    distinction this project keeps re-learning elsewhere).

    **BUI-788:** every unresolved entry also carries `reason` and
    `retryable`, and the response rolls those up as `unresolved_by_reason`
    (counts per reason, summing to `unresolved`) and `retryable_unresolved`.
    The load-bearing split is `throttled`/`timeout` — Metron never answered,
    a re-run can still resolve the row — against `unresolvable`, where Metron
    answered and the answer is no. Those were one indistinguishable verdict
    until BUI-788, which is why BUI-773's 90-row residual read as fully
    structural when 5 of the 90 resolved immediately on retry. See
    `locg_lookup.RESOLVE_REASONS` for the full taxonomy. A row whose
    resolution succeeded but whose write was declined by `upsert_comic`'s
    PER-104 guard (a yeared sibling exists at a different year — see
    `upsert_comic`'s docstring) also reports `resolved: false`, plus
    `skipped: "yeared_sibling_conflict"` and the `year` Metron returned (for
    diagnosis). A merge refused because two curated prices differ (BUI-1572)
    reports the same way with `skipped: "curated_price_conflict"` — never `resolved: true` for a row whose `year` column is
    still `NULL` after the call (docs/solutions/conventions/
    an-endpoint-success-report-is-not-a-write.md: BUI-721 was exactly this —
    the response claimed a write that never happened).

    **BUI-914:** one of those reasons is not like the others. With Metron
    credentials absent every row returns `credentials`, non-retryable — right
    per row, and misleading in aggregate: an operator config error renders as a
    population of books Metron genuinely cannot resolve, with nothing saying
    which of the two you are looking at. So the FIRST `credentials` verdict sets
    `metron_credentials_missing: true`, fills `metron_credentials_message` with
    the fix, logs one `logger.error`, and HALTS the pass — the remaining rows
    would each spend a subprocess and up to 30s to report the same thing.
    `scanned` then counts the rows actually attempted, not the page, and
    `next_offset` advances only by those, so nothing is paged past unscanned.
    The pass is INCOMPLETE: fix the credentials, then restart at `offset=0`.
    (`metron_credentials_missing` is `false` on every healthy response, and
    `metron_credentials_message` is `null` there, so a caller can gate on the
    flag unconditionally.)
    """
    db = request.app.state.db
    # BUI-912: one pass at a time. Until the resolution moved off the request
    # loop (see `asyncio.to_thread` below) this handler contained no `await` at
    # all, so two overlapping calls were impossible by construction — the
    # second could not start until the first returned. The offload opens that
    # window, and two passes at the same `offset` would scan the same rows,
    # spend two Metron lookups apiece against a ~20 req/min budget, and each
    # compute a `next_offset` the other invalidates. Reject the overlap loudly
    # instead of queueing behind the lock: a caller whose curl aborted on
    # `COMICS_CURL_MAX_TIME` while the server kept working must learn the pass
    # is STILL RUNNING, not silently start a duplicate of it.
    #
    # `locked()` then `async with` is atomic here, and only here: this is one
    # event loop thread, and `asyncio.Lock.acquire()` on an uncontended lock
    # returns without suspending, so no second request can be scheduled between
    # the two. Do not add an `await` between them.
    if _BACKFILL_YEAR_LOCK.locked():
        raise HTTPException(
            status_code=409,
            detail=(
                "a backfill-year pass is already running on this server — wait "
                "for it to finish and page from its next_offset; do not retry "
                "blind (its writes are committed row by row)"
            ),
        )
    async with _BACKFILL_YEAR_LOCK:
        scope_sql = (
            "SELECT DISTINCT c.id, c.title, c.issue, c.variant, c.locg_id, c.locg_variant_id "
            "FROM comics c "
            "JOIN fmv f ON f.comic_id = c.id "
            "JOIN bid_fmvs bf ON bf.fmv_id = f.id "
            "WHERE c.year IS NULL ORDER BY c.id LIMIT ? OFFSET ?"
            if active_only
            else "SELECT id, title, issue, variant, locg_id, locg_variant_id "
            "FROM comics WHERE year IS NULL ORDER BY id LIMIT ? OFFSET ?"
        )
        rows = db.execute(scope_sql, (limit, offset)).fetchall()

        results: list[dict] = []
        resolved_count = 0
        # BUI-914: rows actually ATTEMPTED, which is `len(rows)` unless the
        # credentials short-circuit below cut the page short. Every count and the
        # `next_offset` arithmetic keys off this rather than the page size, so a
        # halted pass never advances the caller past a row it never scanned.
        scanned_count = 0
        credentials_missing = False
        unresolved_by_reason: dict[str, int] = {}

        def _note_unresolved(entry: dict, reason: str, retryable: bool) -> None:
            """Stamp an unresolved entry with WHY, and count it (BUI-788)."""
            entry["reason"] = reason
            entry["retryable"] = retryable
            unresolved_by_reason[reason] = unresolved_by_reason.get(reason, 0) + 1

        for row in rows:
            scanned_count += 1
            outcome: dict[str, object] = {}
            # BUI-912: `resolve_year_and_locg` shells out to the `locg` CLI and
            # blocks for up to `LOCG_TIMEOUT_SECONDS` (30s) per row. Run it on a
            # worker thread so this single-process server's event loop stays free
            # — `/health`, the dashboard and gixen-cli's sync loop all share it,
            # and at `limit=3` the health gate used to read as a ~90s outage.
            #
            # ONLY the shell-out moves. Every DB read and write in this handler
            # stays on the loop thread, for two independent reasons: `app.state.db`
            # is a `sqlite3.connect()` with the default `check_same_thread=True`
            # (server/db.py), so touching it off-thread raises ProgrammingError;
            # and the loop thread is what serializes overlay writes against the
            # sync loop's own writes on the same connection. So this is a pure
            # yield point, not a move of the transaction boundary.
            #
            # What a yield point costs: a cancellation (server shutdown, or a
            # client disconnect if the server ever propagates one) unblocks
            # THIS coroutine but cannot kill the worker thread — the `locg`
            # child runs on to its own `LOCG_TIMEOUT_SECONDS` kill, so a
            # shutdown can lag by up to that, and rows already written stay
            # written with no response to carry their `next_offset` back. That
            # is the same "halt and reconcile against the store, never
            # blind-retry" case a caller-side timeout already had, with less
            # work lost, not a new one.
            resolution = await asyncio.to_thread(
                resolve_year_and_locg, row["title"], row["issue"], outcome=outcome
            )
            if resolution is None:
                reason = str(outcome.get("reason") or locg_lookup.REASON_CLI_ERROR)
                miss_entry: dict[str, Any] = {
                    "comic_id": row["id"],
                    "title": row["title"],
                    "issue": row["issue"],
                    "resolved": False,
                }
                _note_unresolved(
                    miss_entry,
                    reason,
                    bool(outcome.get("retryable", locg_lookup.is_retryable_reason(reason))),
                )
                results.append(miss_entry)
                if reason == locg_lookup.REASON_CREDENTIALS:
                    # BUI-914: per row this verdict is accurate; in aggregate it
                    # lies. Without credentials EVERY row comes back `credentials`
                    # and non-retryable, so an operator config error renders as a
                    # population of books Metron genuinely cannot resolve. Say it
                    # once, in the response and in the log, and stop — the
                    # remaining rows would each cost a subprocess and up to 30s to
                    # produce the same verdict.
                    credentials_missing = True
                    logger.error(
                        "backfill-year: Metron credentials are missing or rejected — "
                        "no row can resolve. Set METRON_USERNAME/METRON_PASSWORD for "
                        "the comics server (~/.comics-server/.env, then launchctl "
                        "kickstart) and re-run from offset=0. Halted after %d of %d "
                        "scanned row(s) rather than spending a lookup apiece on the "
                        "same verdict.",
                        scanned_count,
                        len(rows),
                    )
                    break
                continue
            entry: dict[str, Any] = {
                "comic_id": row["id"],
                "title": row["title"],
                "issue": row["issue"],
            }
            if not dry_run:
                # locg_id/locg_variant_id: pass the resolution's values as-is (not
                # `or row[...]`) — upsert_comic COALESCEs a None against the
                # existing stored value internally, so this already preserves
                # row["locg_id"] when the resolution didn't find one, without an
                # `or` that would (incorrectly, if unlikely) treat a real 0 as
                # missing.
                skip_reason: dict[str, str] = {}
                new_comic_id = upsert_comic(
                    db,
                    title=row["title"],
                    issue=row["issue"],
                    year=resolution.year,
                    variant=row["variant"],
                    locg_id=resolution.locg_id,
                    locg_variant_id=resolution.locg_variant_id,
                    skip_reason=skip_reason,
                )
                if skip_reason:
                    # BUI-721: upsert_comic's PER-104 guard declined the write —
                    # the row's year is still NULL. Report it as unresolved, not
                    # as the successful write it never was.
                    entry["resolved"] = False
                    entry["skipped"] = skip_reason["code"]
                    entry["year"] = resolution.year
                    # BUI-788: a guard skip is unresolved for a THIRD kind of
                    # reason — Metron answered fine, the write was refused. It is
                    # terminal (the guard refuses the same write every time), so
                    # it must not inflate the retryable count. Carrying its own
                    # code into the same `reason` field is what keeps
                    # `unresolved_by_reason` summing to `unresolved`.
                    _note_unresolved(entry, skip_reason["code"], False)
                else:
                    resolved_count += 1
                    entry["resolved"] = True
                    entry["year"] = resolution.year
                    entry["comic_id_after"] = new_comic_id
                    entry["merged"] = new_comic_id != row["id"]
            else:
                # Preview only — upsert_comic (and its PER-104 guard) is never
                # called, so there is nothing to disprove this optimistic read.
                resolved_count += 1
                entry["resolved"] = True
                entry["year"] = resolution.year
            results.append(entry)

        unresolved_count = scanned_count - resolved_count
        # `next_offset` must advance by however many of THIS page's rows are still
        # in the `year IS NULL` population on the next call — those are the ones a
        # plain LIMIT would otherwise re-serve at the head. In a real run that is
        # the unresolved ones (a written row leaves the population). In a DRY RUN
        # nothing is written, so *every* scanned row stays — advancing by
        # `unresolved_count` there re-scans the resolvable ones, and when a whole
        # page resolves it advances by zero and the caller loops forever burning a
        # Metron call per row per round. `dry_run=True` is this endpoint's default
        # and the paging protocol above says to call until `scanned: 0`, so that
        # loop is the reachable default path, not a corner case.
        # BUI-914: `scanned_count`, not `len(rows)` — identical unless the
        # credentials short-circuit halted the page, where advancing by the page
        # size would page the caller PAST rows that were never scanned. The
        # per-mode choice itself is BUI-721's and is unchanged.
        consumed = scanned_count if dry_run else unresolved_count
        return {
            "dry_run": dry_run,
            "active_only": active_only,
            "offset": offset,
            "next_offset": offset + consumed,
            "scanned": scanned_count,
            "resolved": resolved_count,
            "unresolved": unresolved_count,
            # BUI-788: the unresolved count split by cause, and how much of it a
            # re-run could still recover. `unresolved` alone reads as "Metron
            # doesn't know these books" — which is what made BUI-773's 90-row
            # residual look structural when 5 of the 90 resolved on a retry.
            # These two always agree with `unresolved`: every unresolved row is
            # counted under exactly one reason.
            "unresolved_by_reason": unresolved_by_reason,
            "retryable_unresolved": sum(
                1 for e in results if e.get("resolved") is False and e.get("retryable") is True
            ),
            # BUI-914: the one endpoint-level operator signal. `credentials` is a
            # per-row reason like any other, and as a per-row reason it is right —
            # but it is the only one that means "nothing about this population is
            # knowable until an operator fixes the server", so it is also reported
            # once at the top, where an aggregate reader cannot miss it, and the
            # pass halts. `false` on every healthy response, so a caller can gate
            # on it unconditionally.
            "metron_credentials_missing": credentials_missing,
            "metron_credentials_message": (
                (
                    "Metron credentials are missing or rejected on the comics "
                    "server, so no row can resolve. Set METRON_USERNAME and "
                    "METRON_PASSWORD in ~/.comics-server/.env, launchctl kickstart "
                    "the server, then re-run this pass from offset=0. Halted after "
                    f"{scanned_count} of {len(rows)} scanned row(s)."
                )
                if credentials_missing
                else None
            ),
            "results": results,
        }


# ---------------------------------------------------------------------------
# BUI-91: server-authoritative collection + wish-list READ endpoints.
#
# These wrap the existing locg-cli functions against the server-owned canonical
# store (see _ensure_collection_store). Provider-neutral names — the served data
# is a *collection* and a *wish-list*, not "the locg collection" (LOCG is one
# import source, not the data's identity). None of these touch the SQLite DB, so
# they take no `request` / `app.state.db`.
# ---------------------------------------------------------------------------


def _wish_items_or_empty() -> list[dict[str, Any]]:
    """Wish-list entries for the advisory ``wish_tier`` (BUI-1497). A missing or
    corrupt wish-list means no tier, never a failed ownership check."""
    try:
        items = cmd_wish_list_from_cache()
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    return [i for i in items or [] if isinstance(i, dict) and isinstance(i.get("name"), str)]


@router.get("/api/comics/collection/check")
async def api_collection_check(
    series: str,
    issue: str,
    year: str | None = None,
    variant: str | None = None,
):
    """Collection-ownership check (R2). Returns the exact verdict shape the
    `locg collection check` CLI returns today:
    ``{match_status, full_title_matched, cache_age_days}``.

    A corrupt/crashed store raises RuntimeError from CollectionCache.load(); we
    surface it as HTTP 500 rather than letting it 500 unhandled. The consumer
    MUST treat any non-200 (or an unreachable server) as a hard error and never
    render "not owned" from it (R11) — a silent miss buys a duplicate.

    BUI-284: with no ``year``, ``match_status`` may be ``ambiguous_cross_volume``
    (the issue is owned under more than one masthead volume and can't be
    disambiguated without a cover year). It passes through as a 200 — the caller
    must flag it and re-check WITH a year, never read it as owned or not-owned.

    BUI-364: every verdict carries ``printing_conflict`` (bool). True means the
    ownership verdict was satisfied by a row whose full_title names a printing
    ("2nd Printing", …) the query never asked for — printings are distinct
    collectibles, so treat the verdict as qualified, not as a plain "owned";
    ``printing_candidates`` lists the same-issue rows across printings with
    their owned/wish state. Advisory only: ``match_status`` is unchanged, and
    the caller must flag it for the user, never auto-flip the verdict (R11).
    """
    _ensure_collection_store()
    try:
        result = cmd_collection_check(series=series, issue=issue, variant=variant, year=year)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    # R11 defense-in-depth at the endpoint, not just in the skill: a store that
    # was never imported answers `not_in_cache` for EVERY comic. Returning that
    # as a 200 lets any caller that skips the bootstrap status guard read it as
    # "not owned → safe to buy" and buy duplicates. cache_age_days is None iff
    # last_full_import is null (never imported), so refuse with 409 instead of
    # emitting a "not owned" verdict we cannot actually stand behind.
    if result["match_status"] == "not_in_cache" and result["cache_age_days"] is None:
        raise HTTPException(
            status_code=409,
            detail="collection store has no import yet — cannot determine ownership "
            "(refusing to report 'not owned', R11)",
        )
    result["wish_tier"] = wish_tier_for(
        series, issue, _wish_items_or_empty(), year=year, variant=variant
    )
    return result


@router.post("/api/comics/collection/check/batch")
async def api_collection_check_batch(req: CollectionCheckBatchRequest):
    """Batch collection-ownership check (BUI-204).

    Accepts a list of ``{series, issue, year?, variant?}`` pairs and returns a
    per-item result list, each entry carrying the same verdict shape the
    single-item ``GET /api/comics/collection/check`` returns
    (``{match_status, full_title_matched, cache_age_days}``) plus its echoed
    ``series``/``issue`` so the caller can correlate without relying on order.
    Eliminates the per-issue HTTP fan-out ``/comic:wishlist-add`` used to do.

    Each pair is run through the *same* ``cmd_collection_check`` matcher, so the
    `match_status` semantics (``in_collection`` / ``not_in_cache``, leading-article
    normalization, the year-gated masthead fallback) are identical to the
    single-item endpoint — this is a fan-out, not a reimplementation.

    R11 is preserved as a whole-batch guard: a never-imported store would answer
    ``not_in_cache`` for every item, so rather than returning a list of
    confident-looking "not owned" verdicts we 409 the entire call (the same
    refusal the single-item endpoint makes, lifted to the batch boundary). A
    corrupt/crashed store surfaces as 500. An empty ``items`` list is a 422.

    BUI-284: a per-item verdict may be ``ambiguous_cross_volume`` (owned under
    more than one masthead volume, no year to disambiguate) — same passthrough
    semantics as the single-item endpoint; the caller flags and re-checks it.

    BUI-364: per-item verdicts carry the same ``printing_conflict`` (and, when
    True, ``printing_candidates``) fields the single-item endpoint returns —
    the batch is a fan-out of the same matcher, so the printing-conflation
    surfacing cannot drift between the two. Advisory only; flag, never flip.
    """
    if not req.items:
        raise HTTPException(status_code=422, detail="items must be a non-empty list")
    _ensure_collection_store()

    # R11 whole-batch guard: refuse the entire call against a never-imported
    # store instead of emitting a per-item "not owned" we cannot stand behind.
    # cache_age_days is None iff last_full_import is null, so the cheapest probe
    # is the status read used by the other guards in this module.
    _require_imported_collection()

    wish_items = _wish_items_or_empty()
    results: list[dict[str, Any]] = []
    for item in req.items:
        try:
            result = cmd_collection_check(
                series=item.series,
                issue=item.issue,
                variant=item.variant,
                year=item.year,
            )
        except RuntimeError as exc:
            # A store that crashes mid-batch is a hard failure for the whole
            # call (R11): never let one item's failure read as "not owned".
            raise HTTPException(
                status_code=500, detail=f"collection store unavailable: {exc}"
            ) from exc
        result["wish_tier"] = wish_tier_for(
            item.series, item.issue, wish_items, year=item.year, variant=item.variant
        )
        results.append({"series": item.series, "issue": item.issue, **result})

    return {"count": len(results), "results": results}


@router.get("/api/comics/collection/status")
async def api_collection_status():
    """Collection cache status metrics (last_full_import, row_count,
    cache_age_days, pending_push_count, locg_cli_version, ...). Used by the
    collection-check bootstrap guard."""
    _ensure_collection_store()
    try:
        return cmd_collection_status()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc


@router.get("/api/comics/collection/series-names")
async def api_collection_series_names():
    """Series names present in the collection cache (BUI-129).

    Lets a caller resolve a Metron/identify series name to the exact LOCG
    catalog spelling before calling `/check` — or surface a "not found — did you
    mean X?" hint — instead of trusting a silent `not_in_cache` that may just be
    an exact-match miss. Provider-neutral, read-only."""
    _ensure_collection_store()
    try:
        return cmd_collection_series_names()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc


@router.post("/api/comics/collection/series-names/resolve")
async def api_collection_series_names_resolve(req: SeriesNameResolveRequest):
    """Reconcile one or more query series names to the LOCG catalog spelling
    (BUI-449).

    Thin wrapper over locg-cli's `cmd_collection_series_names_resolve` — the
    ONE tested place the reconciliation (an exact normalized-key match, then a
    confidence-gated fuzzy fallback) lives, beside `cmd_collection_series_names`
    itself. Replaces the `/comic:collection-check` Pattern C /
    `/comic:wishlist-add` Step 3 pattern of pulling the whole catalog array
    into model context and hand-matching it in-model.

    Returns ``{"results": [{"query", "resolved", "match_kind"}, ...]}`` in the
    same order as the request `names`. `resolved` is null (and `match_kind`
    null) when there is no confident match — treat that as "not found", never
    guess a volume from it.
    """
    _ensure_collection_store()
    try:
        return cmd_collection_series_names_resolve(req.names)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc


@router.get("/api/comics/wish-list")
async def api_wish_list(title: str | None = None):
    """Wish-list read (R3) for seller-scan to match against. Returns
    ``[{name, id, ...}]``. A never-imported wish-list (FileNotFoundError) yields
    an empty list: an empty wish-list is a correct, non-dangerous answer (a miss
    only fails to surface a wanted book; it cannot buy a dupe).

    BUI-387: entries are returned verbatim, so a year-scoped wish now also
    carries its per-issue ``year`` (Cover Year) field — seller-scan can read it
    to narrow a match to the wanted volume. It is absent on unstamped (pre-387)
    wishes; a consumer must treat a missing ``year`` as year-blind, never as a
    signal to reject."""
    _ensure_collection_store()
    try:
        return cmd_wish_list_from_cache(title)
    except (FileNotFoundError, json.JSONDecodeError):
        # BUI-184: a missing OR corrupt wish-list cache yields an empty list, not
        # a 500. An empty wish-list is a correct, non-dangerous answer (a miss
        # only fails to surface a wanted book; it cannot buy a dupe), and a 500
        # here would break seller-scan entirely on a single bad write.
        return []


def _read_slab_watch_min_fmv() -> float:
    """Read `SLAB_WATCH_MIN_FMV` per request (BUI-950), never cached.

    Same KTD2/non-disabling-default posture as policy.py's
    `_read_policy_float` (`POLICY_FMV_MULTIPLE`/`POLICY_FMV_STALE_DAYS`):
    leaving the env var unset does NOT turn threshold-based inclusion off,
    it falls back to `SLAB_WATCH_DEFAULT_MIN_FMV`. Unlike that helper this
    isn't feeding a policy-check result object (there is no "unevaluable"
    verdict for a plain listing endpoint to report), so a present-but-
    non-numeric value degrades to the same default rather than 500ing the
    whole listing — logged loudly so a config typo stays visible instead of
    silently changing the watch set's size.
    """
    raw = os.getenv("SLAB_WATCH_MIN_FMV")
    if raw is None or not raw.strip():
        return SLAB_WATCH_DEFAULT_MIN_FMV
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "gixen_overlay.routes: SLAB_WATCH_MIN_FMV=%r does not parse as "
            "a number; falling back to default $%.2f",
            raw, SLAB_WATCH_DEFAULT_MIN_FMV,
        )
        return SLAB_WATCH_DEFAULT_MIN_FMV


def _wish_item_tiebreak_year(item: dict[str, Any]) -> int | None:
    """Best-effort year for BREAKING a tie among multiple `comics` matches
    (BUI-950) — never a gate. Prefers the wish's own stamped per-issue Cover
    Year (`item["year"]`, BUI-387 — absent on unstamped pre-387 wishes), and
    falls back to the year parsed off `release_date` (e.g. ``"1998-05-27"``)
    only when no stamped year exists. Both are LOCG-side dates, not Metron
    cover dates, and the two can legitimately disagree (see BUI-950's
    ticket text) — that disagreement is exactly why this is a tiebreak
    among already-key-matched candidates, never a filter that could reject
    the correct one.
    """
    stamped = item.get("year")
    if stamped:
        try:
            return int(str(stamped)[:4])
        except ValueError:
            pass
    release_date = item.get("release_date")
    if release_date:
        try:
            return int(str(release_date)[:4])
        except ValueError:
            pass
    return None


@router.get("/api/comics/slab-watch")
async def api_slab_watch(request: Request):
    """BUI-950: the slab watch set — wish-list books worth pricing as slabs.

    A wish-list book qualifies when its highest RAW `fmv.high` across any
    grade (`certifier='none'`, hand-priced or pooled — see
    `list_comics_for_slab_watch`) is at or above `SLAB_WATCH_MIN_FMV`
    (default $100, read PER REQUEST via `_read_slab_watch_min_fmv`, never
    cached), OR the matched `comics` row carries a hand INCLUDE
    (`slab_watch=1`, see `POST .../slab-watch` below) — UNLESS it carries a
    hand EXCLUDE (`slab_watch=0`), which always wins and drops it from the
    set regardless of price. A book with no raw `fmv` row at all can only
    ever enter by the hand-include path (never by threshold — there is
    nothing to compare against the line).

    **The identity join.** The wish list is a JSON store (`locg-cli`'s
    cache), not a SQL table, so this is a Python-side join, not a SQL one:
    each wish entry's raw `name` (e.g. ``"300 #1"``) is split into
    (series, issue) with `_split_wish_list_name` — the SAME parser
    `cmd_wish_list_conflicts` uses, so this endpoint's notion of "series"
    and "issue" for a wish agrees with the rest of locg-cli rather than
    reinventing its own. The series half is folded through
    `_normalize_series_key` (strips `(Vol. N)`/`(YYYY)` decoration, leading
    articles, and punctuation) and matched against every `comics.title`
    folded the same way, then narrowed to an exact `comics.issue` match.
    Deliberately loose: `_normalize_series_key` collapses different eras of
    the same masthead onto one key (see the "LOCG reuses Vol. N labels"
    project memory), so when more than one `comics` row shares a
    (key, issue), `_wish_item_tiebreak_year` picks the one whose year is
    closest to the wish's own — but a MISSING or non-matching year never
    excludes a candidate outright, it just leaves the tie broken
    arbitrarily (lowest `comics.id`). This is the ticket's own explicit
    instruction: "year only as a tiebreak … never as a gate."

    **Owned-book exclusion — deliberately NOT done here.** BUI-950 asks for
    owned books to be excluded, noting the wish-list store is "already only
    wishes" as the baseline. The one existing helper that finds owned-but-
    wished books, `cmd_wish_list_conflicts` (BUI-130), does a full
    `cmd_collection_check` pass per wish item — hundreds of individual
    `CollectionCache().load()` calls (it does not accept a shared `cache=`
    from its own caller) — which is the right cost for its own endpoint
    (`GET /api/comics/wish-list/conflicts`, a deliberate audit a human or
    `/comic:collection-sync`'s conflict-cleaning step runs) but is real
    added per-request latency to fold into a plain threshold listing that
    exists to feed a scheduled collection job and `comic-fmv
    --list-slab-watch`. The failure mode if a conflict slips through
    un-cleaned is also low-stakes here specifically: this endpoint only
    decides which books' SLAB comps get fetched next, never writes
    anything and is nowhere near the BUI-122 export/delete path that makes
    an owned-but-wished book dangerous. Operators clear conflicts via the
    dedicated audit/remove pair before they'd ever reach this endpoint in
    steady state. If that stops being true, add the exclusion by
    intersecting this endpoint's matched comic_ids against
    `cmd_wish_list_conflicts()["conflicts"]` — the data needed is already
    one function call away.

    Returns ``{threshold, count, items: [{comic_id, title, issue, year,
    variant, raw_high, reason: "threshold"|"hand", certifier, min_grade, ceiling,
    wish_tier}]}`` (`min_grade`/`ceiling` are the BUI-1416 targets, null when
    unset; `wish_tier` is the BUI-1497 want tier, and `ebay-slab-alerts` scans
    `must_have` books only). `certifier` is
    always ``"cgc"`` for now (BUI-950's stated default grader to fetch) —
    there is no per-book grader override yet, so this is a flat constant,
    not a stored field; widen it if/when a book needs a different grader.
    An unparseable wish name (no ``#`` token) or one with no matching
    `comics` row is silently skipped, same fail-soft posture as the
    wish-list endpoints above it (a miss here only means a book won't get
    slab comps fetched, never a wrong price or a lost book).
    """
    _ensure_collection_store()
    try:
        wish_items = cmd_wish_list_from_cache()
    except (FileNotFoundError, json.JSONDecodeError):
        wish_items = []

    tier_items = [i for i in wish_items if isinstance(i.get("name"), str)]

    threshold = _read_slab_watch_min_fmv()
    db = request.app.state.db
    comic_rows = list_comics_for_slab_watch(db)

    by_key: dict[str, list[Any]] = {}
    for row in comic_rows:
        key = _normalize_series_key(row["title"] or "")
        by_key.setdefault(key, []).append(row)

    checked = 0
    unparseable = 0
    no_match = 0
    resolved: dict[int, dict[str, Any]] = {}
    for it in wish_items:
        name = it.get("name") or ""
        parsed = _split_wish_list_name(name)
        if parsed is None:
            unparseable += 1
            continue
        series, issue = parsed
        checked += 1
        key = _normalize_series_key(series)
        candidates = [
            r for r in by_key.get(key, []) if (r["issue"] or "") == issue
        ]
        if not candidates:
            no_match += 1
            continue
        comic_row = candidates[0]
        if len(candidates) > 1:
            wish_year = _wish_item_tiebreak_year(it)
            if wish_year is not None:
                year_matches = [r for r in candidates if r["year"] == wish_year]
                if year_matches:
                    comic_row = year_matches[0]
        if comic_row["id"] in resolved:
            continue

        slab_watch = comic_row["slab_watch"]
        raw_high = comic_row["raw_high"]
        if slab_watch == 0:
            continue
        if slab_watch == 1:
            reason = "hand"
        elif raw_high is not None and raw_high >= threshold:
            reason = "threshold"
        else:
            continue
        resolved[comic_row["id"]] = {
            "comic_id": comic_row["id"],
            "title": comic_row["title"],
            "issue": comic_row["issue"],
            "year": comic_row["year"],
            "variant": comic_row["variant"],
            "raw_high": raw_high,
            "reason": reason,
            "certifier": "cgc",
            "min_grade": comic_row["slab_min_grade"],
            "ceiling": comic_row["slab_ceiling"],
            # Not `it["tier"]`: the join above is loose on year, and a wish for
            # another volume must not lend this book its tier.
            "wish_tier": wish_tier_for(
                comic_row["title"], comic_row["issue"], tier_items,
                year=str(comic_row["year"]) if comic_row["year"] else None,
                variant=comic_row["variant"],
            ),
        }

    items = list(resolved.values())
    logger.info(
        "api_slab_watch: wish_items=%d checked=%d unparseable=%d no_match=%d "
        "threshold=%.2f count=%d",
        len(wish_items), checked, unparseable, no_match, threshold, len(items),
    )
    return {"threshold": threshold, "count": len(items), "items": items}


@router.post("/api/comics/{comic_id}/slab-watch")
async def api_set_slab_watch(
    comic_id: int, req: SlabWatchRequest, request: Request
):
    """BUI-950: set or clear the hand override for one comic's slab-watch
    membership.

    `req.slab_watch`: `1` hand-includes the comic (always in the set,
    whatever its raw FMV), `0` hand-excludes it (always out), `null` clears
    the override back to threshold-only. BUI-1416: `min_grade` (0.5-10.0)
    and `ceiling` (USD > 0) store the hunt-list targets; omit to leave
    unchanged, send `null` to clear. Returns `{comic_id, slab_watch,
    min_grade, ceiling}`. See `SlabWatchRequest` for the 422 boundary and
    `set_comic_slab_watch` for the write.

    404 when `comic_id` names no known book — mirrors
    `POST /api/comics/comps/exclude`'s contract (an id-addressed write
    against a missing row is a 404, not a bad query).
    """
    db = request.app.state.db
    sent = req.model_fields_set
    kwargs: dict[str, Any] = {}
    if "min_grade" in sent:
        kwargs["min_grade"] = req.min_grade
    if "ceiling" in sent:
        kwargs["ceiling"] = req.ceiling
    # Legacy: omitted/null slab_watch clears the override. A body that sets
    # a target without slab_watch leaves the flag alone (BUI-1416).
    if "slab_watch" in sent or not kwargs:
        kwargs["slab_watch"] = req.slab_watch
    result = set_comic_slab_watch(db, comic_id, **kwargs)
    if result is None:
        raise HTTPException(
            status_code=404, detail=f"comic_id {comic_id} not in DB"
        )
    return result


def _require_imported_collection() -> None:
    """409 if the collection store has never been imported (BUI-130, R11).

    An un-imported store answers ``not_in_cache`` for every comic, so a
    wish-list conflict audit run against it would report zero conflicts — a
    false "all clear" that hides real owned-but-wished books. Refuse rather than
    emit an ownership answer we cannot stand behind. Mirrors the guard on
    ``GET /api/comics/collection/check``.
    """
    try:
        status = cmd_collection_status()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    if status.get("last_full_import") is None:
        raise HTTPException(
            status_code=409,
            detail="collection store has no import yet — cannot determine ownership "
            "(refusing to audit the wish-list against an empty collection, R11)",
        )


def _raise_if_explicit_store_required(result: dict[str, Any], action: str) -> None:
    """BUI-489 backstop, shared by every wish-list write endpoint added/
    touched in this ticket (``api_wish_list_add``, ``api_wish_list_add_
    batch``, ``api_wish_list_remove``, ``api_wish_list_remove_conflicts``).

    ``_ensure_collection_store()`` sets ``LOCG_DATA_DIR`` before every one of
    these calls, so the underlying ``cmd_wish_list_*`` guard this checks for
    is unreachable from here in practice — but a refusal served as a plain
    200 (or folded into a generic per-item/per-title error branch) would read
    as "nothing to report" instead of "the store couldn't be resolved,
    nothing was written". ``action`` is a short present-tense clause
    describing what was refused, e.g. ``"add"``/``"remove"``/``"remove
    conflicts"`` — folded into the 500 detail's ``message``.

    Kept separate from ``_REMEDIATION_STATUS_CODES``/``_remediation_
    response``: the remediation endpoints pass the refusal dict through as
    ``detail`` VERBATIM (a caller reads ``detail["status"]``), while this
    helper reshapes it (a caller reads ``detail["error"]``) — an established,
    pre-existing shape difference (see ``api_collection_import``'s and
    ``api_record_win_commit``'s identical reshaping, BUI-476) this helper
    only consolidates, not unifies across both families.
    """
    if result.get("status") != "explicit_store_required":
        return
    raise HTTPException(
        status_code=500,
        detail=jsonable_encoder({
            **result,
            "error": "explicit_store_required",
            "refusal_detail": result.get("error"),
            "message": f"wish-list {action} refused to resolve a store; nothing was written",
        }),
    )


@router.get("/api/comics/wish-list/conflicts")
async def api_wish_list_conflicts():
    """Audit the wish-list for items already in the collection (BUI-130, Part 1).

    Cross-references every wish-list entry against the collection — the same
    per-item check ``/comic:wishlist-add`` does at add time, applied
    retroactively. Owned-but-wished books are the BUI-122 data-loss risk: a
    sync exports them with ``In Collection=0`` and LOCG removes them. This is
    the dry-run preview; ``POST .../remove-conflicts`` performs the removal.

    Returns ``{total, checked, unparseable, conflicts:[{name, series, issue,
    id, full_title_matched, series_name, release_date}], printing_conflicts:[
    {..., printing_candidates}]}``. ``series_name``/``release_date`` (BUI-266)
    are the matched owned row's BUI-249 provenance — this audit is
    year/variant-blind by necessity (a wish-list name carries no per-issue
    year), so review these before scoping a ``POST .../remove-conflicts`` call
    to catch a decoy cross-era/cross-edition match.

    BUI-372: ``printing_conflicts`` holds matches where the owned row is a
    DIFFERENT printing than the wished title (printings are distinct
    collectibles) — NOT genuine conflicts, so they're never in ``conflicts``
    and ``POST .../remove-conflicts`` can never remove one, scoped or
    unscoped.

    409 when the store was never imported (R11); an absent wish-list yields an
    empty (zero-conflict) result.
    """
    _ensure_collection_store()
    _require_imported_collection()
    try:
        return cmd_wish_list_conflicts()
    except FileNotFoundError:
        return {"total": 0, "checked": 0, "unparseable": [], "conflicts": [], "printing_conflicts": []}


@router.post("/api/comics/wish-list/remove-conflicts")
async def api_wish_list_remove_conflicts(payload: dict = Body(default={})):
    """Remove wish-list item(s) already in the collection (BUI-130, Part 2).

    BUI-266 (P1 data foot-gun): this endpoint used to unconditionally sweep
    the ENTIRE conflict set — a caller clearing a handful of just-discovered
    conflicts had no way to avoid also removing every OTHER pre-existing
    conflict already in the wish-list. The BUI-259 incident removed 114 wishes
    when ~6 were intended, including decoy cross-volume/cross-edition false
    matches (a UK-reprint "The Avengers (1973 - 1976)" #52 pulled against an
    owned 1968 Vol. 1; a base "Uncanny X-Men #201" pulled against an owned
    Newsstand copy) — the audit is year/variant-blind by necessity (a
    wish-list name carries no per-issue year), so a caller MUST be able to
    review each match's provenance before it's removed.

    Body (all optional, JSON): ``{"names": [...], "confirm": bool}``.

    * ``names``: scope the removal to exactly these wish-list ``name`` values
      (as returned by ``GET .../conflicts``). Each is re-checked against a
      FRESH audit — a name that is no longer a genuine conflict is reported as
      an error, never silently removed. This is the RECOMMENDED path: run the
      GET audit, review each conflict's ``series_name``/``release_date``
      provenance for a decoy, then submit only the reviewed names.
    * No ``names`` and ``confirm`` is not ``true``: returns the SAME preview
      the GET audit returns (with ``dry_run: true``) and mutates nothing —
      the safe default for an unscoped call.
    * No ``names`` and ``confirm: true``: removes every current conflict (the
      original global-sweep behavior), for a caller that has already reviewed
      the audit and explicitly wants everything cleared.

    Returns ``{removed, removed_count, errors, remaining, checked,
    unparseable, scoped, printing_conflicts}`` (mutating calls) or the audit
    shape plus ``dry_run: true`` (preview). Same 409 never-imported guard as
    the audit (R11). Each removed entry carries ``matched_series_name`` /
    ``matched_release_date`` — the BUI-249 provenance of the owned row it was
    matched against.

    BUI-372: ``printing_conflicts`` (never removed — see the audit endpoint)
    is echoed back so a caller can see what was excluded as a distinct-printing
    decoy rather than silently dropped. Naming one in ``names`` is reported as
    an error distinct from "not a conflict at all" — see
    :func:`cmd_wish_list_remove_conflicts`.
    """
    _ensure_collection_store()
    _require_imported_collection()
    names = payload.get("names")
    if names is not None and (
        not isinstance(names, list) or not all(isinstance(n, str) for n in names)
    ):
        raise HTTPException(status_code=422, detail="'names' must be a list of strings")
    confirm = bool(payload.get("confirm", False))

    def _checked(result: dict[str, Any]) -> dict[str, Any]:
        # cmd_wish_list_remove_conflicts checks LOCG_DATA_DIR only (no
        # cache= override — see its docstring); _raise_if_explicit_store_
        # required 500s rather than letting a refusal read as "nothing was
        # a conflict".
        _raise_if_explicit_store_required(result, "remove-conflicts")
        return result

    try:
        if names:
            return _checked(cmd_wish_list_remove_conflicts(names=names))
        if not confirm:
            audit = cmd_wish_list_conflicts()
            return {**audit, "dry_run": True, "removed": [], "removed_count": 0}
        return _checked(cmd_wish_list_remove_conflicts())
    except FileNotFoundError:
        return {
            "removed": [],
            "removed_count": 0,
            # Pre-existing gap (found in review): the normal-path response
            # always includes "scoped"; this fallback previously omitted it.
            "scoped": names is not None,
            "errors": [],
            "remaining": 0,
            "checked": 0,
            "unparseable": [],
            "printing_conflicts": [],
        }


@router.get("/api/comics/collection/export")
async def api_collection_export(push_wishes: bool = False):
    """Export pending-push rows to a LOCG-bulk-import CSV (+ .notes.md), read
    from the server store, for the collection-add round-trip. Returns the file
    *contents* (``csv``, ``notes_md``) plus the counts so the caller can save
    them locally and upload to LOCG.

    Wins-only by default — the default export can never emit ``In Collection=0``
    (the LOCG-delete trigger). ``push_wishes=true`` is the opt-in, owned-safe
    wish mirror (deferred per BUI-208 OQ-3).

    BUI-489: 409s when ``cmd_collection_export`` reports its distinct
    not-imported signal (a store empty on every axis — no comics, no
    wish-list entries, no completed import) rather than reading
    ``result["csv_path"]`` unconditionally, which the not-imported branch
    never populates. Never fires for a legitimately-imported store, nor for
    the record-win-only or wish-only-add flows (both populate real,
    exportable data with ``last_full_import`` still unset) — see
    ``cmd_collection_export``'s own docstring for the exact condition."""
    _ensure_collection_store()
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / "locg-bulk-import.csv"
        try:
            result = cmd_collection_export(out_path=str(csv_path), push_wishes=push_wishes)
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
        if result.get("status") == "not_imported":
            raise HTTPException(status_code=409, detail=result)
        csv_text = Path(result["csv_path"]).read_text()
        notes_path = Path(result["notes_md_path"])
        notes_text = notes_path.read_text() if notes_path.exists() else ""
    return {**result, "csv": csv_text, "notes_md": notes_text}


# ---------------------------------------------------------------------------
# BUI-92: server-authoritative collection + wish-list WRITE endpoints.
#
# The three write paths apply to the server-owned canonical store using the
# EXISTING locg-cli write functions, serialized server-side (CollectionCache
# already does flock + atomic tempfile-rename). After any write lands, both
# machines see it on their next API read — no git commit/push/pull (R8).
# ---------------------------------------------------------------------------


@router.post("/api/comics/collection/backup")
async def api_collection_backup():
    """Durable, named snapshot of the collection store, taken locally on the
    Mac Mini (BUI-433).

    Replaces `/comic:collection-sync` Step 1's client-orchestrated
    `cp -r` + `ssh` + `case "$(hostname)"` MacBook/Mac-Mini branching — the
    store lives on the server host, so the server copies it locally instead
    of a client guessing at a hostname pattern to decide whether to SSH in.

    Distinct from `CollectionCache`'s in-store rotating `.bak.0/1/2` ring
    (`_rotate_backups`) that every `apply()` write cycle rotates through and
    evicts after 3 generations — see `_collection_backups_root`. Each call
    creates a new timestamped subdirectory holding a verified byte-for-byte
    copy of `collection.json` + `wish-list.json` (whichever exist).

    Returns `{status, backup_path, files, comics_count, wish_list_count}`.
    Hard-fails with 500 rather than reporting success when the copy
    verification fails OR when the backup captured zero rows across both
    files — an empty backup is indistinguishable from a broken one and must
    never be mistaken for "the store is safely backed up", the invariant
    `/comic:collection-sync` Step 1 depends on before any destructive write.
    """
    _ensure_collection_store()
    backups_root = _collection_backups_root()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    dest_dir = backups_root / ts
    cache = CollectionCache()
    try:
        result = cache.backup_store(dest_dir)
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=f"backup failed: {exc}") from exc

    if result["comics_count"] == 0 and result["wish_list_count"] == 0:
        raise HTTPException(
            status_code=500,
            detail=(
                f"backup at {result['backup_path']} captured zero rows across "
                "collection.json and wish-list.json — refusing to report "
                "success on an empty/failed backup"
            ),
        )

    return {"status": "ok", **result}


@router.post("/api/comics/collection/restore")
async def api_collection_restore(req: CollectionRestoreRequest):
    """Restore the collection store from a named backup (BUI-433).

    Makes `/comic:collection-sync`'s abort path EXECUTABLE: Steps 3/3b used
    to say "restore from the Step 1 backup" with no actual command behind
    it. `backup_path` must resolve under this server's backups root
    (`_collection_backups_root` — i.e. a path this server itself returned
    from `POST .../collection/backup`); anything else is refused with 422,
    closing off a path-traversal read/write from request input.

    Restores `collection.json` + `wish-list.json` (whichever are present in
    the backup) back onto the live store, each verified byte-for-byte, under
    the same exclusive lock `CollectionCache.apply()` uses so a restore can
    never race a concurrent write. Returns the same shape `backup` does,
    read back from the just-restored live files.
    """
    _ensure_collection_store()
    backups_root = _collection_backups_root().resolve()
    candidate = Path(req.backup_path).expanduser().resolve()
    if backups_root not in candidate.parents:
        raise HTTPException(
            status_code=422,
            detail=(
                "backup_path must be a backup created by POST "
                f".../collection/backup under {backups_root} — refusing to "
                "restore from an arbitrary path"
            ),
        )

    cache = CollectionCache()
    try:
        result = cache.restore_from(candidate)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, TimeoutError, OSError) as exc:
        raise HTTPException(status_code=500, detail=f"restore failed: {exc}") from exc

    return {"status": "ok", **result}


@router.post("/api/comics/collection/import")
async def api_collection_import(file: UploadFile = File(...)):
    """Apply a full LOCG XLSX import to the server store (R5).

    The interactive Playwright login + XLSX download stay local; the client
    POSTs the .xlsx *file* here and the server runs the existing merge
    (`cmd_collection_import` → agent_win reconciliation, identity-tuple upsert,
    rename detection, wish-list rebuild). Uploading the file the server already
    knows how to import reuses that battle-tested path wholesale rather than
    re-deriving it from structured rows.
    """
    _ensure_collection_store()
    suffix = Path(file.filename or "import.xlsx").suffix or ".xlsx"
    tmp_path: str | None = None
    try:
        # BUI-106: stream to disk in bounded chunks and abort the moment the
        # running total exceeds MAX_XLSX_BYTES, so a multi-GB POST can't exhaust
        # memory/disk before locg-cli's stat()-based 10 MB guard fires on the
        # already-buffered file. At most one chunk past the cap is read/written.
        total = 0
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp_path = tmp.name  # set before write so a read failure still cleans up
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_XLSX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Upload exceeds the "
                            f"{MAX_XLSX_BYTES // (1024 * 1024)} MB limit."
                        ),
                    )
                tmp.write(chunk)
        import_result = cmd_collection_import(tmp_path)
        if import_result.get("status") == "explicit_store_required":
            # BUI-476 backstop, symmetric with api_record_win_commit's. Also
            # unreachable (`_ensure_collection_store()` above sets
            # LOCG_DATA_DIR, outside this try), but a refusal served as a 200
            # would slip past `/comic:collection-sync`'s `curl -sf` check and
            # read as a successful reconcile that in fact imported nothing.
            # HTTPException is not in the except tuple below, so this escapes.
            # BUI-491: jsonable_encoder guards against a future non-JSON value
            # (Path/datetime) landing in import_result and raising TypeError at
            # response-render time — which would abort the response instead of
            # delivering this 500 body.
            raise HTTPException(
                status_code=500,
                detail=jsonable_encoder({
                    **import_result,
                    "error": "explicit_store_required",
                    "refusal_detail": import_result.get("error"),
                    "message": (
                        "import refused to resolve a collection store; "
                        "nothing was imported"
                    ),
                }),
            )
        return import_result
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    except (InvalidFileException, zipfile.BadZipFile, ValueError, KeyError) as exc:
        # Bad/corrupt/wrong-shape upload -> client error. Anything else (OSError,
        # an internal merge bug) is NOT caught here, so it surfaces as a 500
        # rather than being mislabeled a client error.
        raise HTTPException(status_code=422, detail=f"import failed: bad upload ({exc})") from exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


@router.post("/api/comics/collection/record-win/commit")
async def api_record_win_commit(request: Request, req: RecordWinCommitRequest):
    """Collapse /comic:collection-add Steps 3/3b/5 into one atomic call (BUI-428).

    Takes the SAME two lists the skill used to hand-merge inline
    (`gixen record-win-prep`'s ``wins`` plus Step 2's user-resolved
    ``resolved_reviews``) and concatenates them here — the merge leaves the
    LLM entirely, so it can never again silently drop resolved rows the way
    the skill's old inline ``a + b`` once did. Then, in one call:

      1. Records the merged list via `cmd_collection_record_win` (unchanged
         Metron resolution + BUI-34 already-owned dedup), off the event loop
         via `asyncio.to_thread` — BUI-255 rationale: a throttled Metron
         lookup can sleep up to ~60s, and running that directly on this
         coroutine would stall every other endpoint.
      2. On an unhandled exception or a BUI-137 `partial_failure`, raises a
         500 (same detail shape as the BUI-137/BUI-184 handling below) and
         returns *before* the mark-seen step below runs. Record and mark-seen
         are therefore atomic: nothing is ever marked seen on a partial or
         failed commit.
      3. On full success (no exception, `partial_failure` is falsy), marks
         seen (BUI-1387: except self-collision-held items) exactly the item_ids THIS call merged and submitted — never a
         re-derivation from a client-side file that might disagree with what
         was actually recorded (the BUI-428 bug: a bad client merge keyed
         record-win and mark-seen off two different sets).
      4. Reads a fresh `cmd_collection_status()` and folds `pending_push_count`
         / `oldest_pending_days` into the response, so the skill's old
         separate Step 5 status re-fetch is no longer needed — `cmd_collection_export`
         (a separate, unavoidably client-side call — see `api_collection_export`)
         never mutates pushed/pending state, so this status read stays accurate
         even before the caller exports.

    Export stays a separate client call (`GET /api/comics/collection/export`):
    it returns `csv`/`notes_md` file contents for the human LOCG upload, which
    cannot move server-side.
    """
    _ensure_collection_store()
    # BUI-1615: only an entry a person resolved may claim a separate cover, so
    # the flag is dropped from the automatic list.
    auto_wins = [{k: v for k, v in w.items() if k != "separate_cover"} for w in req.wins]
    merged_wins = [*auto_wins, *req.resolved_reviews]

    try:
        result = await asyncio.to_thread(cmd_collection_record_win, merged_wins)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=500, detail=f"collection store unavailable: {exc}"
        ) from exc
    except Exception as exc:
        # BUI-184 backstop. Raised BEFORE any mark-seen call, so an
        # unhandled mid-batch exception — commit state uncertain — never
        # marks anything seen.
        raise HTTPException(
            status_code=500,
            detail={
                "error": "record_win_failed",
                "message": (
                    "record-win raised mid-batch; the commit state is uncertain "
                    "— re-check the collection / re-import before treating any "
                    "of these wins as recorded. Nothing was marked seen."
                ),
                "exception": f"{type(exc).__name__}: {exc}",
            },
        ) from exc

    if result.get("status") == "explicit_store_required":
        # BUI-476 backstop. `_ensure_collection_store()` above guarantees
        # LOCG_DATA_DIR is set, so record-win's store guard is unreachable from
        # here — but the mark-seen below keys off `merged_wins`, NOT off what
        # was actually written, so a refusal that slipped through would mark
        # every win seen having recorded none of them, and BUI-121's seen-set
        # makes that unrecoverable by re-running. Raise before mark-seen rather
        # than trust the reachability argument to survive a future refactor.
        raise HTTPException(
            status_code=500,
            # `result` is spread FIRST: the refusal payload carries its own
            # `error` (the explanatory sentence), and the endpoint's own
            # `error` is the machine-readable code the caller branches on,
            # so ours must win the key collision — but its text is the only
            # thing that says WHICH var is unset and how to set it, so keep
            # it under a non-colliding key rather than dropping it.
            # BUI-491: jsonable_encoder guards against a future non-JSON value
            # (Path/datetime) landing in result and raising TypeError at
            # response-render time — an aborted response instead of this 500
            # body.
            detail=jsonable_encoder({
                **result,
                "error": "explicit_store_required",
                "refusal_detail": result.get("error"),
                "message": (
                    "record-win refused to resolve a collection store; nothing "
                    "was recorded and nothing was marked seen"
                ),
            }),
        )

    if result.get("partial_failure"):
        # BUI-137: some chunk failed to commit partway through. Raised BEFORE
        # any mark-seen call below — never mark seen on a partial commit, so a
        # later re-run still sees these item_ids as unprocessed and retries
        # them rather than silently skipping lost wins.
        # BUI-491: jsonable_encoder guards against a future non-JSON value
        # (Path/datetime) landing in result and raising TypeError at
        # response-render time — an aborted response instead of this 500 body.
        raise HTTPException(
            status_code=500,
            detail=jsonable_encoder({
                "error": "partial_failure",
                "message": (
                    "one or more chunks failed to commit; some wins were NOT "
                    "recorded — nothing was marked seen"
                ),
                **result,
            }),
        )

    # Full success only past this point. The committed set is exactly the
    # item_ids of THIS call's own merged_wins (deduped, preserving order) —
    # not a re-read of any client file — so mark-seen can never key off a
    # different set than what cmd_collection_record_win just processed.
    # Includes skipped-already-owned item_ids on purpose: they were fully
    # processed (matched an owned row), just not re-written, matching the
    # existing BUI-121 "don't reprocess" semantics the old client-side
    # dict.fromkeys(...) derivation already relied on.
    #
    # BUI-1387: an item that took a self-collision (two books, one item ID +
    # issue key; BUI-1384) is HELD: its first book is on disk but a later one
    # was refused, so the item is never marked seen and the next run retries it
    # (a re-record overwrites the same key in place, no duplicate). Every other
    # item is marked seen as before. The collision stays loud through
    # `held_item_ids` / `self_collision_titles` in a 200 body.
    held_item_ids = list(
        dict.fromkeys(
            str(i).strip() for i in (result.get("self_collision_item_ids") or []) if str(i).strip()
        )
    )
    if result.get("self_collision_titles") and not held_item_ids:
        # Titles without item IDs: cannot say which item to hold, so hold the
        # whole commit rather than mark an unrecorded book seen.
        raise HTTPException(
            status_code=500,
            detail=jsonable_encoder({
                **result,
                "error": "self_collision",
                "message": (
                    "two books in this commit share one item ID and issue, and "
                    "the colliding item could not be identified — nothing was "
                    "marked seen"
                ),
            }),
        )
    held = set(held_item_ids)
    committed_item_ids = list(
        dict.fromkeys(
            item_id
            for w in merged_wins
            if (item_id := str(w.get("item_id") or "").strip()) and item_id not in held
        )
    )
    db = request.app.state.db
    marked = mark_collection_wins_seen(db, committed_item_ids)

    status = cmd_collection_status()
    return {
        **result,
        "committed_item_ids": committed_item_ids,
        "held_item_ids": held_item_ids,
        "marked_seen": marked,
        "pending_push_count": status.get("pending_push_count"),
        "oldest_pending_days": status.get("oldest_pending_days"),
    }


@router.post("/api/comics/collection/record-win/era-evidence")
async def api_record_win_era_evidence(req: EraEvidenceRequest):
    """BUI-498: confirm a null-year win's era before auto-recording it.

    ``record_win_prep`` holds EVERY null-year win for review by default
    (BUI-475) because a null-year win's era cannot be confirmed from local
    collection evidence (``resolve_series_for_win`` fails open to the sole
    owned volume — the BUI-421 mis-file). This read-only endpoint recovers the
    safe auto-record path: for each null-year win it returns ``era_confirmed``
    from the ONLY signal that can confirm the era — the issue's Metron cover
    year vs the resolved volume's INDEPENDENT window (see
    ``cmd_collection_record_win_era_evidence``). The client moves an
    era-confirmed win from ``needs_review`` into ``wins``; an unconfirmed one
    stays held.

    Runs off the event loop via ``asyncio.to_thread`` (BUI-255/BUI-428): the
    Metron lookups it makes can sleep on the BUI-465 pacer, and blocking this
    coroutine would stall the single-worker comics server.

    Fails CLOSED end to end: this handler never fabricates a confirmation, and
    ``cmd_collection_record_win_era_evidence`` returns ``era_confirmed=False``
    on every ambiguous/failed path, so a stale Mini (this route absent -> 404),
    an unreachable server, or a Metron outage all degrade to the client's
    hold-all default rather than to a wrong-era auto-record.
    """
    _ensure_collection_store()
    items = [w.model_dump() for w in req.wins]
    return await asyncio.to_thread(cmd_collection_record_win_era_evidence, items)


def _is_pinned_collection_row(
    row: dict[str, Any], full_title: str, release_date: str | None
) -> bool:
    """Pin predicate (BUI-254 S1): is `row` an owned row matching BOTH
    `full_title` and `release_date`? See `_pinned_collection_rows` for the
    full rationale. Shared by the dry-run preview, the pre-check, and the
    locked `_mutate` closure in `api_collection_delete` so all three apply
    the identical classification.
    """
    return bool(
        row.get("in_collection")
        and row.get("full_title") == full_title
        and (row.get("release_date") or None) == release_date
    )


def _pinned_collection_rows(
    comics: list[dict[str, Any]], full_title: str, release_date: str | None
) -> list[dict[str, Any]]:
    """Owned rows matching BOTH `full_title` and `release_date` (BUI-254 S1).

    `full_title` alone is not a unique key: LOCG's `full_title` carries no year
    (BUI-199 — "Hulk #1", not "Hulk (2008) #1"), so a collection owning both the
    1962 and 2008 "Hulk #1" has TWO owned rows with an identical `full_title`.
    `cmd_collection_check`'s year gate already resolved that ambiguity down to
    ONE row (its `matched_release_date` is that exact row's `release_date`, or
    `None` when the matched row is itself dateless) — pin on it too so the row
    this endpoint touches is provably the SAME row `cmd_collection_check`
    reported as in_collection, not just "the first row with this title".
    """
    return [row for row in comics if _is_pinned_collection_row(row, full_title, release_date)]


@router.delete("/api/comics/collection")
async def api_collection_delete(
    series: str,
    issue: str,
    year: str | None = None,
    variant: str | None = None,
    dry_run: bool = False,
):
    """Remove a single erroneous entry from the collection (BUI-254).

    The collection's only write paths were `import` (bulk) and `record-win`
    (append) — there was no way to undo one mistaken entry short of exporting it
    with `In Collection=0` and letting LOCG delete it on sync, the exact
    mechanism that caused the BUI-122 data-loss incident. This is a deliberate
    HARD delete instead, not a tombstone: unlike the `bids` table (BUI-49),
    where the tombstone protects against an *automated* sweep/live-cancel, this
    endpoint is only ever invoked manually for a single confirmed mistake, so a
    tombstone would just be dead weight the read paths have to keep filtering
    (the BUI-50 lesson: an added filter is an added way to forget the filter).
    The full removed record is returned AND logged to the import-history audit
    log, so a mistaken removal can still be manually reversed via `record-win`
    or a fresh import even with no live row to restore from.

    Locates the row with the SAME matcher `cmd_collection_check` uses (masthead
    aliases, the X-Men issue-number split, leading-zero/leading-article
    normalization, the year gate) — not a reimplementation. The row is then
    pinned by `full_title` AND `release_date` together (`_pinned_collection_rows`,
    BUI-254 S1): `full_title` alone can collide across eras of the same issue
    number (e.g. two owned "Hulk #1" rows, 1962 and 2008), so a bare
    `full_title` match could silently touch the wrong one. If the pin still
    matches more than one row (e.g. two genuinely dateless rows sharing a
    title), that's an unresolvable ambiguity — refuse with 409 rather than
    guess via first-match. `in_collection` is a copies-owned count
    (BUI-249/250/251): a row with more than one copy is decremented, a
    single-copy row is removed outright, so deleting one erroneous copy never
    un-owns the others. Pass `dry_run=true` to preview the record that WOULD be
    removed/decremented without mutating the store (the same dry-run-then-
    confirm shape `/comic:wishlist-add` and `/comic:collection-sync` use) — the
    preview and the real delete share the exact same pinning predicate, so what
    you preview is what you'd delete.

    404 when no owned row matches; 409 when the store was never imported (R11)
    or when the pin is ambiguous.
    """
    series = series.strip()
    issue = issue.strip()
    if not series or not issue:
        raise HTTPException(status_code=422, detail="series and issue must both be non-empty")

    _ensure_collection_store()
    _require_imported_collection()

    try:
        check = cmd_collection_check(series=series, issue=issue, variant=variant, year=year)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    if check["match_status"] != "in_collection":
        raise HTTPException(
            status_code=404,
            detail=f"'{series} #{issue}' is not in the collection — nothing to remove",
        )
    full_title = check["full_title_matched"]
    # Normalize "" to None here, once: cmd_collection_check sets
    # matched_release_date straight from the matched row's release_date, which
    # can be "" (not just missing) for an owned-but-dateless row — the year
    # gate fail-opens on an empty date, so such a row still reports
    # in_collection. _pinned_collection_rows folds the ROW side's
    # release_date the same "" -> None way; if this side stayed unnormalized
    # ("" != None), the pin would reject the very row cmd_collection_check
    # just confirmed is owned, 404ing a legitimately deletable dateless row.
    matched_release_date = check.get("matched_release_date") or None

    cache = CollectionCache()

    if dry_run:
        # Read-only preview: no lock, no mutation, no audit entry. Re-reads
        # rather than reusing the check above so the previewed record reflects
        # the store at read time, not a snapshot from before this request.
        payload = cache.load()
        candidates = _pinned_collection_rows(payload.get("comics", []), full_title, matched_release_date)
        if not candidates:
            raise HTTPException(
                status_code=404,
                detail=f"'{series} #{issue}' is not in the collection — nothing to remove",
            )
        if len(candidates) > 1:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"ambiguous match: {len(candidates)} owned rows share full_title="
                    f"{full_title!r} and release_date={matched_release_date!r} — "
                    "refusing to guess which one to remove"
                ),
            )
        row = candidates[0]
        # BUI-454: same copies-owned math as the real mutate below, shared via
        # BUI-427's `_decrement_or_remove` (locg-cli) instead of re-deriving
        # the > 1 check independently here.
        decrements, remaining = _decrement_or_remove(row.get("in_collection") or 0)
        return {
            "status": "preview",
            "action": "would_decrement" if decrements else "would_remove",
            "would_remove": dict(row),
            "remaining_copies": remaining,
        }

    # Cheap no-lock pre-check: refuse an ambiguous pin BEFORE touching
    # cache.apply(), so a refused (409) delete is a true no-op — it doesn't
    # rotate the .bak ring or rewrite last_writer metadata for a delete that
    # never actually happened. Repeated ambiguous calls would otherwise churn
    # the backup ring and could evict older, distinct backups. The in-`_mutate`
    # ambiguity guard below stays as the authoritative, race-safe backstop: if
    # the store changes between this pre-check and the lock (e.g. a second
    # copy of the same dateless row is imported in between), that guard still
    # catches it before any row is touched.
    if len(_pinned_collection_rows(cache.load().get("comics", []), full_title, matched_release_date)) > 1:
        raise HTTPException(
            status_code=409,
            detail=(
                f"ambiguous match: multiple owned rows share full_title="
                f"{full_title!r} and release_date={matched_release_date!r} — "
                "refusing to guess which one to remove"
            ),
        )

    removed: dict[str, Any] | None = None
    action: str | None = None
    remaining_copies = 0
    ambiguous_count = 0

    def _mutate(payload: dict[str, Any]) -> None:
        nonlocal removed, action, remaining_copies, ambiguous_count
        comics = payload.get("comics", [])
        candidates = [
            i for i, row in enumerate(comics)
            if _is_pinned_collection_row(row, full_title, matched_release_date)
        ]
        if len(candidates) > 1:
            ambiguous_count = len(candidates)
            return
        if not candidates:
            return
        i = candidates[0]
        row = comics[i]
        removed = dict(row)
        # BUI-454: same helper as the dry-run preview above (BUI-427's
        # `_decrement_or_remove`) — one place derives the decrement-vs-remove
        # decision instead of two independent copies-math sites.
        decrements, remaining = _decrement_or_remove(row.get("in_collection") or 0)
        if decrements:
            row["in_collection"] = remaining
            action = "decremented"
            remaining_copies = remaining
        else:
            del comics[i]
            action = "removed"

    cache.apply(_mutate, command="collection-delete")

    if ambiguous_count:
        raise HTTPException(
            status_code=409,
            detail=(
                f"ambiguous match: {ambiguous_count} owned rows share full_title="
                f"{full_title!r} and release_date={matched_release_date!r} — "
                "refusing to guess which one to remove"
            ),
        )

    if removed is None:
        # Lost a race with a concurrent write between the check above and the
        # locked apply() call — the row was already gone by the time the lock
        # was acquired.
        raise HTTPException(
            status_code=404,
            detail=f"'{series} #{issue}' is not in the collection — nothing to remove",
        )

    # Log the full removed record so a mistaken deletion can be manually
    # reversed via record-win/re-import even though this is a hard delete with
    # no tombstone row to restore from.
    cache.append_audit({
        "type": "collection_delete",
        "ts": datetime.now(timezone.utc).isoformat(),
        "command": "collection-delete",
        "details": {"query": {"series": series, "issue": issue}, "action": action, "removed": removed},
    })

    return {"status": "ok", "action": action, "removed": removed, "remaining_copies": remaining_copies}


# ---------------------------------------------------------------------------
# BUI-454: `api_collection_delete` above was backported onto BUI-427's
# `_decrement_or_remove` for the copies-owned math (both the dry-run preview
# and the locked mutate now call it), removing that duplication. It was
# deliberately NOT backported onto `_REMEDIATION_STATUS_CODES`/
# `_remediation_response` below, even though the four HTTP codes happen to
# line up numerically (422/409/404/409): that mapper raises with
# `detail=result` — the WHOLE `cmd_collection_remediate_*` status dict, e.g.
# `{"status": "not_found"}` — whereas `api_collection_delete` raises with a
# human-readable string detail carrying endpoint-specific context (series,
# issue, full_title, release_date, candidate count). Routing this endpoint's
# errors through `_remediation_response` would silently swap that detail
# shape from string to dict and drop the diagnostic content, a real response-
# body change for callers/log-scrapers even though no test currently pins the
# string. It would also couple two endpoints' status vocabularies that are
# only coincidentally numeric matches today (`_REMEDIATION_STATUS_CODES` has
# no entry for `api_collection_delete`'s 500-on-`RuntimeError` case, and any
# future edit to that table for remediate's needs would silently reach into
# this delete path too). Kept as its own inline `raise HTTPException(...)`
# per branch instead.
#
# BUI-427: matcher-BYPASSING remediation. `api_collection_delete` above
# locates its target via `cmd_collection_check` — the SAME masthead-alias /
# X-Men-split / leading-article matcher that breaks down on a volume-mis-
# filed row (it can resolve to the WRONG row, or refuse a legitimate
# deletion with ambiguous_cross_volume -> 404). BUI-424's remediation had to
# hand-roll a one-off `CollectionCache.apply` script keyed on `gixen_item_id`
# to work around both failure modes. These two endpoints are the supported,
# reviewable replacement: they locate the target row by STABLE IDENTITY only
# (`gixen_item_id`, or `full_title`+`release_date`+`source`) via
# `cmd_collection_remediate_delete`/`cmd_collection_remediate_set_copies` —
# never through `cmd_collection_check` — and reuse `CollectionCache.apply`'s
# flock + `.bak` rotation + audit trail exactly as `api_collection_delete`
# does. Status codes are a plain dict->HTTPException mapping so both routes
# share the exact same translation.
# ---------------------------------------------------------------------------

_REMEDIATION_STATUS_CODES: dict[str, int] = {
    "invalid_request": 422,
    "not_imported": 409,
    "not_found": 404,
    "ambiguous": 409,
    # BUI-489 backstop, symmetric with api_collection_import's /
    # api_record_win_commit's explicit_store_required handling. Also
    # "unreachable" — _ensure_collection_store() above sets LOCG_DATA_DIR
    # before either remediation call — but a refusal served as a 200 would
    # read as a successful delete/set-copies that in fact touched nothing.
    "explicit_store_required": 500,
}


def _status_mapped_response(
    result: dict[str, Any], codes: dict[str, int]
) -> dict[str, Any]:
    """Raise the `HTTPException` `codes` maps `result["status"]` to, else
    return `result` as the 200 body.

    `detail` is the WHOLE result dict, verbatim, so a caller reads
    `detail["status"]` and every field beside it (`count`, `reason_detail`, …)
    survives alongside the message. A status absent from `codes` passes through
    as 200 — which is why each family keeps its OWN table (see
    `_REMEDIATION_STATUS_CODES` and `_QUARANTINE_STATUS_CODES`): a shared table
    would let one family's new status silently acquire the other's code.
    """
    status = result.get("status")
    code = codes.get(status) if isinstance(status, str) else None
    if code is not None:
        raise HTTPException(status_code=code, detail=result)
    return result


def _remediation_response(result: dict[str, Any]) -> dict[str, Any]:
    """Translate a `cmd_collection_remediate_*` result into the HTTP shape.

    `"ok"`/`"preview"` pass through as the 200 body; every other `status`
    value raises the matching `HTTPException` (detail = the result dict, so
    `count`/etc. survive alongside the message) rather than returning 200
    with a body a caller could mistake for success.
    """
    return _status_mapped_response(result, _REMEDIATION_STATUS_CODES)


# ---------------------------------------------------------------------------
# BUI-648: the quarantine write path, served.
#
# The store lives on the Mac Mini, so a reversal you cannot reach from the
# server is not a reversal — `unquarantine` is served alongside `quarantine`
# rather than left as a CLI-only escape hatch.
#
# Its own status table, deliberately not folded into
# `_REMEDIATION_STATUS_CODES` even though four codes coincide: `last_owned_row`
# and `not_quarantined` mean nothing to the remediation ops, and a future edit
# to either table for one family's needs must not silently reach into the
# other's contract (the same reasoning the DELETE endpoint's separate mapping
# carries above).
# ---------------------------------------------------------------------------

_QUARANTINE_STATUS_CODES: dict[str, int] = {
    "invalid_request": 422,
    "not_found": 404,
    "ambiguous": 409,
    # The last-owned-row guard. 409 rather than 422: the request is perfectly
    # well-formed, it is the STORE's state that makes it unsafe — quarantining
    # here would leave no owned row answering an ownership check for the book,
    # so `collection check` would report it not-owned and the buy path would
    # re-buy it. Retry with `force` + `force_reason` to override.
    "last_owned_row": 409,
    "already_quarantined": 409,
    "not_quarantined": 409,
    # BUI-489 backstop, same shape and same "unreachable in practice" caveat as
    # the remediation table's entry above.
    "explicit_store_required": 500,
}


def _quarantine_response(result: dict[str, Any]) -> dict[str, Any]:
    """Translate a `cmd_collection_(un)quarantine` result into the HTTP shape."""
    return _status_mapped_response(result, _QUARANTINE_STATUS_CODES)


@router.post("/api/comics/collection/remediate/delete")
async def api_collection_remediate_delete(req: CollectionRemediateDeleteRequest):
    """Matcher-bypassing delete/decrement of ONE row by stable identity (BUI-427).

    See `CollectionRemediateDeleteRequest` for the identity modes and
    `cmd_collection_remediate_delete` for the full TOCTOU-safe apply shape
    (cheap pre-check, then a locked re-resolve + self-verify inside
    `CollectionCache.apply()`, mirroring `api_collection_delete`/BUI-417).
    """
    _ensure_collection_store()
    try:
        result = cmd_collection_remediate_delete(
            gixen_item_id=req.gixen_item_id,
            full_title=req.full_title,
            release_date=req.release_date,
            source=req.source,
            series_name=req.series_name,
            dry_run=req.dry_run,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    return _remediation_response(result)


@router.post("/api/comics/collection/remediate/set-copies")
async def api_collection_remediate_set_copies(req: CollectionRemediateSetCopiesRequest):
    """Matcher-bypassing copy-count set/adjust on ONE row by stable identity (BUI-427).

    See `CollectionRemediateSetCopiesRequest` for the identity modes and the
    `in_collection`/`delta` semantics; `cmd_collection_remediate_set_copies`
    for the TOCTOU-safe apply shape. Unlike delete, this never removes the
    row even when the result is 0 copies — `in_collection == 0` is itself a
    valid tracked-but-not-owned state (BUI-249/250/251).
    """
    _ensure_collection_store()
    try:
        result = cmd_collection_remediate_set_copies(
            gixen_item_id=req.gixen_item_id,
            full_title=req.full_title,
            release_date=req.release_date,
            source=req.source,
            in_collection=req.in_collection,
            delta=req.delta,
            dry_run=req.dry_run,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    return _remediation_response(result)


@router.post("/api/comics/collection/quarantine")
async def api_collection_quarantine(req: CollectionQuarantineRequest):
    """Quarantine ONE collection row by its four-field identity (BUI-648).

    Hides the row from every ownership/wish candidate pool while leaving it
    fully present in the owned-safe export layer — a quarantined row is still a
    book you OWN, and dropping it from the export's owned index is the BUI-122
    delete path (BUI-647 documents both sides).

    Refuses with **409 `last_owned_row`** when no other owned, non-quarantined
    row answers the same ownership question: hiding the last owned copy makes
    `collection check` report the book not-owned, and the buy path re-buys it.
    `force` overrides that and REQUIRES `force_reason`, which is stored on the
    row. Every ordinary quarantine proceeds with no ceremony.

    The write goes through `CollectionCache.apply` (exclusive flock, .bak
    rotation, atomic write), re-resolving the identity AND re-running the guard
    inside the lock. The 200 body carries the appended `audit` record.
    """
    _ensure_collection_store()
    try:
        result = cmd_collection_quarantine(
            publisher_name=req.publisher_name,
            series_name=req.series_name,
            full_title=req.full_title,
            release_date=req.release_date,
            reason=req.reason,
            ticket=req.ticket,
            by=req.by,
            force=req.force,
            force_reason=req.force_reason,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    return _quarantine_response(result)


@router.post("/api/comics/collection/unquarantine")
async def api_collection_unquarantine(req: CollectionUnquarantineRequest):
    """Lift a quarantine from ONE collection row by its identity (BUI-648).

    The exact reverse of `POST .../collection/quarantine`, served because the
    store lives on the Mac Mini — a reversal only reachable from a CLI on the
    right host is not a reversal. No guard: restoring a row to the matcher
    pools can only ADD ownership evidence. 409 `not_quarantined` when the row
    carries no marker, so a no-op is never reported as a lift. The 200 body
    carries the appended `audit` record, including the marker that was removed.
    """
    _ensure_collection_store()
    try:
        result = cmd_collection_unquarantine(
            publisher_name=req.publisher_name,
            series_name=req.series_name,
            full_title=req.full_title,
            release_date=req.release_date,
            by=req.by,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    return _quarantine_response(result)


_SITE_LISTING_STATUS_CODES: dict[str, int] = {
    "invalid_request": 422,
    "not_found": 404,
    "ambiguous": 409,
    "not_owned": 409,
    "listing_taken": 409,
    "not_linked": 409,
    "explicit_store_required": 500,
}


@router.post("/api/comics/collection/site-listing")
async def api_collection_site_listing(req: CollectionSiteListingRequest):
    """Link ONE owned row to the site entry it is logged under (BUI-1620).

    For an edition the site has no entry for. The import then matches that
    entry to this row and keeps the row's own title, and the upload file uses
    the entry's title. `listed_as: null` removes the link. 409 `listing_taken`
    when another row already is, or is linked to, that entry.
    """
    _ensure_collection_store()
    try:
        result = cmd_collection_set_site_listing(
            publisher_name=req.publisher_name,
            series_name=req.series_name,
            full_title=req.full_title,
            release_date=req.release_date,
            listed_as=req.listed_as.model_dump() if req.listed_as else None,
            reason=req.reason,
            by=req.by,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    return _status_mapped_response(result, _SITE_LISTING_STATUS_CODES)


@router.post("/api/comics/wish-list")
async def api_wish_list_add(req: WishListAddRequest):
    """Append an issue to the wish-list on the server (R7).

    BUI-47 semantics carry over: a server-side wish-list append is still
    overwritten by the next full import unless exported to LOCG first.

    BUI-130 (Part 3): reject a title already in the collection with 409 — the
    same guard ``/comic:wishlist-add`` enforces, now at the API boundary so
    anything that bypasses the skill can't create the BUI-122 conflict. Parsing
    failures and stores that can't verify ownership fail open (the export-side
    BUI-122 fix is the real safety net); pass ``force=true`` to override
    intentionally (a different printing/variant).

    BUI-372: the 409 ``detail`` is a dict (``{error, message, full_title_matched,
    printing_conflict, printing_candidates}``), additive over the prior plain
    string so an existing consumer reading ``detail`` as text still finds it at
    ``detail["message"]``. ``full_title_matched`` reuses the name
    ``cmd_collection_check`` itself uses for this value (also the name the
    batch-check response and the wish-list conflicts audit use) rather than
    minting a new spelling for the same concept. ``printing_conflict``/
    ``printing_candidates`` (BUI-364 shape, straight from ``cmd_collection_check``)
    let a caller tell a genuine duplicate apart from a distinct-printing decoy —
    where ``force=true`` is the
    CORRECT next action, not an override of a real duplicate.

    BUI-285: idempotent. After the owned-guard, an add whose series + issue token
    already exists in the wish-list is a no-op — it returns ``{status: "exists",
    existing, items}`` with 200 instead of appending a duplicate row. A duplicate
    would be double-pushed to LOCG (``wish_rows_for_export``) and would defeat the
    BUI-266 scoped conflict-removal (its name-keyed dict collapses a dup pair,
    leaving one behind). The dedup is name-based (decorated series + issue), so a
    distinct volume of the same masthead still appends, and ``force=true`` bypasses
    it (the escape hatch for a genuinely distinct printing/variant).
    """
    _ensure_collection_store()
    if not req.force:
        parsed = _split_wish_list_name(req.title)
        if parsed is not None:
            series, issue = parsed
            # BUI-184/BUI-197: forward the caller-supplied per-issue cover year
            # (req.year) so cmd_collection_check can catch a book stored under its
            # base masthead. As of BUI-197 the masthead alias is resolved via
            # owned_match_keys, which is year-free, so the guard now fires WITH or
            # WITHOUT a year (e.g. "The Mighty Thor #154" → owned "Thor #154"
            # blocks even when req.year is None) — strictly safer. When a year IS
            # supplied it still tightens the match (a wrong-era owned row is
            # rejected by the release-date filter, so a wrong year fails OPEN). The
            # BUI-129 trap (forwarding a series START year that hides owned mid-run
            # issues) is the CALLER's responsibility: WishListAddRequest.year is
            # documented as the per-issue cover year, never year_began.
            try:
                check = cmd_collection_check(series=series, issue=issue, year=req.year)
            except RuntimeError:
                check = None  # store unavailable → fail open, don't block the add
            # BUI-284: ambiguous_cross_volume counts as owned — with no year
            # (req.year is often None) an owned-under-multiple-volumes book returns
            # ambiguous, and treating it as not-owned would fail this guard open
            # and re-open the BUI-122 data-loss path.
            if check is not None and collection_check_reports_owned(check):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "already_owned",
                        "message": (
                            f"'{req.title}' is already in the collection "
                            f"({check['full_title_matched']}). Wish-listing an owned book "
                            "risks deleting it on the next sync (BUI-122). Pass force=true "
                            "to override."
                        ),
                        "full_title_matched": check["full_title_matched"],
                        # BUI-372: additive — a caller can tell a genuine
                        # duplicate apart from a distinct-printing decoy (where
                        # force=true is the CORRECT action, not an override of
                        # a real duplicate). printing_candidates is None when
                        # printing_conflict is False (BUI-364 shape).
                        "printing_conflict": check.get("printing_conflict", False),
                        "printing_candidates": check.get("printing_candidates"),
                    },
                )

    # BUI-285/BUI-313: idempotency now lives entirely in cmd_wish_list_add's
    # shared _find_duplicate_wish_entry dedup — a series+issue already on the
    # wish-list returns a 200 {status: "exists", ...} no-op instead of a second
    # appended row (which would double-push to LOCG and defeat the BUI-266 scoped
    # conflict-removal). force=req.force threads through so a force=true request
    # bypasses that dedup too — the escape hatch for a genuinely distinct
    # printing/variant that shares series + issue (mirrors the owned-guard's own
    # force bypass above). Passing it is load-bearing: without it, a force add
    # would still be silently no-op'd by the callee's dedup.
    #
    # BUI-387: req.year is now also PERSISTED on the new entry (a separate `year`
    # field, the issue's per-issue Cover Year — never year_began, BUI-129), not
    # just used for the owned-guard above. Stamping it lets the conflicts audit
    # year-scope this wish so a vintage want no longer re-flags against an owned
    # modern volume every audit. req.year is None for an issue with no cover date
    # → an unstamped, year-blind entry (today's behavior, unchanged).
    result = cmd_wish_list_add(
        req.title, force=req.force, year=req.year, tier=req.tier, store_date=req.store_date
    )
    # BUI-489 backstop: _ensure_collection_store() above sets LOCG_DATA_DIR
    # before this call, making the guard unreachable from here — but a
    # refusal served as a 200 (or folded into the generic 422 below) would
    # read as a successful add that in fact wrote nothing.
    _raise_if_explicit_store_required(result, "add")
    if "error" in result:
        raise HTTPException(status_code=422, detail=result["error"])
    return result


@router.post("/api/comics/wish-list/batch")
async def api_wish_list_add_batch(req: WishListAddBatchRequest):
    """Batch wish-list add (BUI-447).

    Accepts a list of ``{title, year?, force?}`` entries — the same shape as
    the single-item ``POST /api/comics/wish-list`` — and adds each one in a
    single HTTP call. Eliminates the per-issue fan-out ``/comic:wishlist-add``
    Step 5 used to do (a 40-issue run was previously 40 sequential POSTs).
    Returns ``{"count": <n>, "results": [{title, status, ...}, ...]}`` in
    request order.

    Each item is run through the EXACT SAME two checks
    ``api_wish_list_add`` applies, in the same order — this is a fan-out, not a
    reimplementation:

    1. The BUI-130 owned-guard (unless the item itself sets ``force=true``): a
       title already in the collection is rejected. Wish-listing a book you
       already own is the BUI-122 data-loss trigger (a later sync exports it
       with ``In Collection=0``, telling LOCG to delete it from the
       collection), so this guard runs PER ITEM and is never bypassed at the
       batch boundary or by any other item's ``force`` flag. Because a batch
       response is a single 200 covering N items, a rejected item can't use
       the HTTP status line the single endpoint uses (409) — it is reported
       inline instead as ``{"status": "owned-409", "message",
       "full_title_matched", "printing_conflict", "printing_candidates"}``
       (same fields the single endpoint's 409 detail carries) so a caller
       distinguishes it from a real add exactly as it would the standalone
       409.
    2. ``cmd_wish_list_add``'s BUI-285 idempotency dedup: a title whose
       series+issue token already exists on the wish-list is a no-op,
       reported as ``{"status": "exists", "existing", "items"}``.

    A successful add is ``{"status": "ok", "added": {...}, "items": <total>}``.
    A per-item failure from ``cmd_wish_list_add`` itself (e.g. a malformed
    non-4-digit ``year``) is reported as ``{"status": "error", "error":
    <message>}`` rather than aborting the whole batch — one bad item must not
    block the other 39.

    Each item goes through ``cmd_wish_list_add``'s own read-check-write (the
    same call the single endpoint makes), so an owned/duplicate title earlier
    in the SAME batch is already reflected on disk by the time a later item is
    checked — no intra-batch blind spot.
    """
    _ensure_collection_store()

    results: list[dict[str, Any]] = []
    for item in req.items:
        if not item.force:
            parsed = _split_wish_list_name(item.title)
            if parsed is not None:
                series, issue = parsed
                try:
                    check = cmd_collection_check(series=series, issue=issue, year=item.year)
                except RuntimeError:
                    check = None  # store unavailable → fail open, don't block the add
                # BUI-284: ambiguous_cross_volume counts as owned — same rule the
                # single endpoint's owned-guard applies.
                if check is not None and collection_check_reports_owned(check):
                    results.append({
                        "title": item.title,
                        "status": "owned-409",
                        "message": (
                            f"'{item.title}' is already in the collection "
                            f"({check['full_title_matched']}). Wish-listing an owned book "
                            "risks deleting it on the next sync (BUI-122). Pass force=true "
                            "to override."
                        ),
                        "full_title_matched": check["full_title_matched"],
                        "printing_conflict": check.get("printing_conflict", False),
                        "printing_candidates": check.get("printing_candidates"),
                    })
                    continue

        result = cmd_wish_list_add(
            item.title, force=item.force, year=item.year, tier=item.tier,
            store_date=item.store_date,
        )
        # BUI-489 backstop. Found in code review: unlike every other guarded
        # call site, the plain `"error" in result` branch below would have
        # folded a refusal into an ordinary per-item `{"status": "error",
        # ...}` entry, indistinguishable from e.g. a malformed year — losing
        # the loud "the store couldn't be resolved, nothing was written"
        # signal. Every item in the batch would refuse identically (the
        # guard is a function of env state, not per-item), so this raises
        # once for the whole request rather than reporting N duplicate
        # per-item failures.
        _raise_if_explicit_store_required(result, "batch add")
        if "error" in result:
            results.append({"title": item.title, "status": "error", "error": result["error"]})
        elif result.get("status") == "exists":
            results.append({
                "title": item.title,
                "status": "exists",
                "existing": result["existing"],
                "items": result["items"],
            })
        else:
            results.append({
                "title": item.title,
                "status": "ok",
                "added": result["added"],
                "items": result["items"],
            })

    return {"count": len(results), "results": results}


@router.post("/api/comics/wish-list/tier")
async def api_wish_list_set_tiers(req: WishTierRequest):
    """Set want tiers on wish-list entries in bulk (BUI-1497).

    Names that match no entry, or more than one, are reported in ``not_found``
    and ``ambiguous`` and left unchanged. The rest are still written.
    """
    _ensure_collection_store()
    result = cmd_wish_list_set_tiers([item.model_dump() for item in req.items])
    _raise_if_explicit_store_required(result, "set tiers")
    if "error" in result:
        raise HTTPException(status_code=422, detail=result["error"])
    return result


_WISH_ENTRY_STATUS_CODES: dict[str, int] = {
    "invalid_request": 422,
    "not_found": 404,
    "ambiguous": 409,
    "already_exists": 409,
    "explicit_store_required": 500,
}


@router.post("/api/comics/wish-list/rename-series")
async def api_wish_list_rename_series(req: WishRenameSeriesRequest):
    """Rename ONE wish-list entry's series, keeping its tier and dates (BUI-1623).

    409 `already_exists` when the book is already wished under the new series.
    """
    _ensure_collection_store()
    result = cmd_wish_list_rename_series(
        req.name, req.series_name, req.new_series_name, dry_run=req.dry_run
    )
    return _status_mapped_response(result, _WISH_ENTRY_STATUS_CODES)


@router.post("/api/comics/wish-list/fill-details")
async def api_wish_list_fill_details(req: WishFillDetailsRequest):
    """Fill in the series and release date missing from existing wishes (BUI-1633).

    Previews unless `dry_run` is false. Never changes a saved value, and leaves a
    field blank when it isn't certain.
    """
    _ensure_collection_store()
    result = cmd_wish_list_fill_details(req.store_dates, dry_run=req.dry_run)
    return _status_mapped_response(result, _WISH_ENTRY_STATUS_CODES)


@router.post("/api/comics/wish-list/restore")
async def api_wish_list_restore(req: WishRestoreRequest):
    """Put back ONE wish that was removed because the book was bought (BUI-1624),
    from its audit log entry, tier and dates included.

    409 `ambiguous` when the name was removed from two series: pass
    `series_name`.
    """
    _ensure_collection_store()
    result = cmd_wish_list_restore(req.name, req.series_name)
    return _status_mapped_response(result, _WISH_ENTRY_STATUS_CODES)


@router.delete("/api/comics/wish-list")
async def api_wish_list_remove(title: str | None = None):
    """Remove an issue from the wish-list on the server (BUI-128).

    Mirrors `locg wish-list remove`. Uses a `title` query param rather than a
    request body — cleaner REST for DELETE, and lets the caller hit
    `DELETE /api/comics/wish-list?title=...`. Replaces the old SSH-into-the-Mac-
    Mini-and-run-`locg wish-list remove` workaround that broke the
    server-as-source-of-truth model.

    Status codes: 422 for a blank title, 404 when the title isn't present (or the
    wish-list was never imported), 200 on a successful removal. Like the POST
    append, a removal is overwritten by the next full import unless pushed to
    LOCG first.
    """
    _ensure_collection_store()
    result = cmd_wish_list_remove(title or "")
    # BUI-489 backstop. Checked BEFORE the generic "error" in result branch
    # below: that check's blank-vs-not-found split would otherwise misfile
    # this as a plain 404 "not found", which reads as "no such wish", not
    # "the store couldn't be resolved".
    _raise_if_explicit_store_required(result, "remove")
    if "error" in result:
        # A blank title is a malformed request (422); every other error here
        # means the title — or the wish-list cache itself — wasn't found (404).
        is_blank = "non-empty" in result["error"]
        raise HTTPException(
            status_code=422 if is_blank else 404, detail=result["error"]
        )
    return result


# ---------------------------------------------------------------------------
# BUI-113: seller-scan seen-tracking. Lets seller_scan.py default to surfacing
# only wish-list matches it hasn't shown before. Provider-neutral, server-owned
# so the MacBook and Mac Mini share one memory (a JSON cache would diverge —
# the exact failure that motivated the ticket). Best-effort on the client: a
# failed call only costs a duplicate, never a hidden match.
# ---------------------------------------------------------------------------


@router.get("/api/comics/seller-scan/seen")
async def api_seller_scan_seen(request: Request, seller: str | None = None):
    """Return item_ids already surfaced by a seller scan as ``{"item_ids": [...]}``.

    ``seller`` is an optional filter; omitted returns every seen id (item_ids
    are globally unique on eBay, so a default scan filters across all sellers).
    """
    db = request.app.state.db
    return {"item_ids": sorted(get_seen_item_ids(db, seller))}


@router.post("/api/comics/seller-scan/seen")
async def api_seller_scan_seen_add(request: Request, req: SellerScanSeenRequest):
    """Mark item_ids as surfaced. Idempotent — re-marking keeps the first
    first_seen_at. Returns ``{"marked": <newly-inserted count>}``."""
    db = request.app.state.db
    inserted = mark_items_seen(db, req.item_ids, req.seller)
    return {"marked": inserted}


@router.delete("/api/comics/seller-scan/seen")
async def api_seller_scan_seen_remove(request: Request, seller: str):
    """BUI-542: remove every seen entry for `seller` (seller_scan.py's
    ``--forget``), so matches surfaced in a prior scan resurface. `seller` is
    required (not optional like the GET above) — a targeted single-seller
    recovery, never an accidental global wipe. Returns
    ``{"removed": <deleted count>}``. Does not touch the BUI-301
    rejected-candidate cache — that lives entirely client-side in
    seller_scan.py and this endpoint never sees it.
    """
    db = request.app.state.db
    removed = remove_seen_for_seller(db, seller)
    return {"removed": removed}


# ---------------------------------------------------------------------------
# BUI-121: collection-wins seen-tracking. Lets /comic:collection-add skip WON
# snipes already processed in a prior run rather than re-POSTing them all and
# relying on the server's already-owned dedup.
#
# BUI-453: the write side used to be a standalone POST endpoint
# (`api_collection_wins_seen_add`), called by the skill as a separate step
# after recording. BUI-428's `POST .../record-win/commit` replaced that with
# an in-process call to `mark_collection_wins_seen` (see above) keyed off the
# exact item_ids it just committed, so the standalone POST route had no
# remaining HTTP caller and was removed. The GET route below is still live:
# `gixen record-win-prep` (packages/gixen-cli/record_win_prep.py,
# `fetch_seen_ids`) calls it directly to fetch the seen-set BEFORE building a
# new commit payload — do not remove it.
# ---------------------------------------------------------------------------


@router.get("/api/comics/collection/record-win/seen")
async def api_collection_wins_seen(request: Request):
    """Return item_ids already processed by /comic:collection-add as ``{"item_ids": [...]}``.

    Used at the start of a collection-add run (`gixen record-win-prep`) so the
    skill can skip wins that were recorded on a previous run. Still live —
    see the BUI-453 note above before removing.
    """
    db = request.app.state.db
    return {"item_ids": sorted(get_collection_wins_seen(db))}


# The fields a human needs to pick the row out for remediate/delete. Not
# gixen_item_id alone: it is not unique (a lot shares one id across issues).
_REVERSED_WIN_ROW_FIELDS = (
    "full_title", "series_name", "publisher_name", "release_date", "source",
    "in_collection", "gixen_item_id", "metron_id",
)


@router.get("/api/comics/collection/reversed-wins")
async def api_collection_reversed_wins(
    request: Request, include_dismissed: bool = False
):
    """Review list: wins eBay reversed that the collection already recorded (BUI-1348).

    server.win_confirm flips a phantom Gixen WON to LOST when eBay reports
    OUTBID (BUI-1346). If /comic:collection-add recorded that win first, the
    book still reads owned. This lists every reversed win whose item_id is in
    the record-win seen-set or on a collection row's ``gixen_item_id``, with
    ALL matching rows (never one picked: ``gixen_item_id`` is not unique, and
    an agent_win row can have a locg_export twin). A recorded win with no
    matching row may have been absorbed into a locg_export row that does not
    carry the id; check it by title.

    Read-only: it never mutates the collection. A human removes a stale row
    with ``POST /api/comics/collection/remediate/delete`` (``full_title`` +
    ``release_date`` + ``source`` identity, ``dry_run`` first). An unreadable
    store is a 500, never an empty list (R11).

    An entry a human has handled is dismissed with
    ``POST /api/comics/collection/reversed-wins/dismiss`` (BUI-1355) and is
    hidden here. ``include_dismissed=true`` lists it too, flagged
    ``dismissed: true``. Every entry carries ``dismissed``; ``dismissed_count``
    is the number of dismissed entries among the matches (hidden or shown).
    """
    db = request.app.state.db
    bids = get_reversed_win_bids(db, EBAY_BID_STATUS_OUTBID, WIN_REVERSED_NOTE)
    if not bids:
        return {"count": 0, "dismissed_count": 0, "reversed_wins": []}
    dismissed = get_reversed_wins_dismissed(db)
    seen = get_collection_wins_seen(db)
    _ensure_collection_store()
    try:
        comics = CollectionCache().load().get("comics", [])
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"collection store unavailable: {exc}") from exc
    by_item: dict[str, list[dict]] = {}
    for row in comics:
        gid = row.get("gixen_item_id")
        if gid not in (None, ""):
            by_item.setdefault(str(gid), []).append(
                {k: row.get(k) for k in _REVERSED_WIN_ROW_FIELDS}
            )
    out = []
    dismissed_count = 0
    for b in bids:
        item_id = str(b["item_id"])
        rows = by_item.get(item_id, [])
        recorded = item_id in seen
        if not rows and not recorded:
            continue
        is_dismissed = item_id in dismissed
        if is_dismissed:
            dismissed_count += 1
            if not include_dismissed:
                continue
        out.append({
            "item_id": item_id,
            "bid_id": b["id"],
            "ebay_title": b["ebay_title"],
            "bid_status": b["status"],
            "prior_status": b["prior_status"],
            "max_bid": b["max_bid"],
            "winning_bid": b["winning_bid"],
            "auction_end_at": b["auction_end_at"],
            "reversed_at": b["ebay_bid_checked_at"],
            "recorded_by_collection_add": recorded,
            "dismissed": is_dismissed,
            "collection_rows": rows,
        })
    return {"count": len(out), "dismissed_count": dismissed_count, "reversed_wins": out}


@router.post("/api/comics/collection/reversed-wins/dismiss")
async def api_collection_reversed_wins_dismiss(
    request: Request, payload: dict = Body(default={})
):
    """Dismiss reviewed reversed-win entries so the review list empties (BUI-1355).

    Body: ``{"item_ids": [str, ...], "note": optional str}``. Only item_ids
    that are currently reversed wins are written; others come back in
    ``unknown``. Re-dismissing is idempotent (``already_dismissed``). Never
    touches the collection store: removing a stale row stays a separate,
    human-decided ``remediate/delete``. Empty or malformed ``item_ids`` is 422.
    """
    item_ids = payload.get("item_ids")
    note = payload.get("note")
    if (
        not isinstance(item_ids, list)
        or not item_ids
        or not all(isinstance(i, str) and i for i in item_ids)
    ):
        raise HTTPException(status_code=422, detail="item_ids must be a non-empty list of strings")
    if note is not None and not isinstance(note, str):
        raise HTTPException(status_code=422, detail="note must be a string")
    db = request.app.state.db
    reversed_ids = {
        str(b["item_id"])
        for b in get_reversed_win_bids(db, EBAY_BID_STATUS_OUTBID, WIN_REVERSED_NOTE)
    }
    already = get_reversed_wins_dismissed(db)
    ordered = list(dict.fromkeys(item_ids))
    unknown = [i for i in ordered if i not in reversed_ids]
    already_dismissed = [i for i in ordered if i in reversed_ids and i in already]
    fresh = [i for i in ordered if i in reversed_ids and i not in already]
    n_new = dismiss_reversed_wins(db, fresh, note)
    return {"dismissed": n_new, "already_dismissed": already_dismissed, "unknown": unknown}


# ---------------------------------------------------------------------------
# Silent-failure observability (BUI-601 + BUI-602)
#
# Two halves of one idea. The ledger answers "what did the server refuse to
# store?" — the BUI-593 shape, where a write 422'd and the book ended up
# nowhere. The heartbeats answer "did the job that should have written it even
# run?" — the fails-green shape, where a dead job and a healthy one that found
# nothing look identical. Neither question is answerable from error logs alone,
# which is why both needed a table.
# ---------------------------------------------------------------------------


@router.get("/api/comics/health/rejections")
async def api_health_rejections(
    request: Request,
    hours: float = DEFAULT_REJECTIONS_WINDOW_HOURS,
    limit: int = 50,
):
    """Rejected mutating writes in the last `hours` (BUI-601).

    Read-only, and deliberately a plain GET with no auth of its own — it is
    served on the same LAN-local surface as the rest of the dashboard. The
    dashboard badge polls this; a human passing `?hours=720` gets the full
    retention window.
    """
    if hours <= 0:
        raise HTTPException(status_code=422, detail="hours must be > 0")
    db = request.app.state.db
    return rejected_writes_report(db, hours=hours, limit=limit)


@router.get("/api/comics/health/heartbeats")
async def api_health_heartbeats(request: Request):
    """The cadence watchdog verdict for every job in the contract (BUI-602).

    Lives under `/api/comics/health/*` alongside the rejections report because
    both are the dashboard's health surface, while the *ping* below is at
    `/api/heartbeat/{job}` — a job emitting a heartbeat is not a comics-domain
    operation, and the ticket names that path explicitly.

    Note the response carries `outer_ping: db.HEARTBEAT_OUTER_PING_STATE`
    verbatim — never a hand-maintained duplicate of it. BUI-672 wired an
    hourly off-machine healthchecks.io dead-man's-switch
    (`scripts/heartbeat-outer-ping.sh`) that polls this very endpoint and
    alarms on silence, closing the gap where the watchdog could fail green if
    the whole server were down and nothing outside this machine asked. See
    `docs/reference/job-heartbeat-contract.md` and
    `docs/reference/heartbeat-outer-ping-scheduling.md`.
    """
    db = request.app.state.db
    return heartbeat_report(db)


@router.post("/api/heartbeat/{job}")
async def api_heartbeat(job: str, request: Request, detail: str | None = None):
    """Record a SUCCESSFUL run of `job` (BUI-602).

    The job name must be one the contract table declares. An unknown name is a
    404, not a silent accept: a typo'd ping that stored fine would leave the
    real job looking dead forever while the watchdog stayed green — the exact
    failure this endpoint exists to prevent.

    Callers must only ping on success as their contract entry defines it.
    Pinging at the *start* of a run, or on a partial/aborted one, converts
    this from a health signal into noise that always reads healthy.
    """
    contract = JOB_CONTRACTS.get(job)
    if contract is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Unknown job {job!r}. Declare it in gixen_overlay.db.JOB_CONTRACTS "
                f"(with a cadence and a success definition) first. "
                f"Known jobs: {', '.join(sorted(JOB_CONTRACTS))}"
            ),
        )
    async with _write_locked():
        with write_transaction(_get_db_path()) as wconn:
            row = record_heartbeat(wconn, job, detail=detail)
    return {
        "status": "ok",
        "job": row["job"],
        "last_success_at": row["last_success_at"],
        "success_count": row["success_count"],
        "detail": row["detail"],
        "cadence_hours": contract["cadence_hours"],
    }


@router.post("/api/heartbeat/{job}/failure")
async def api_heartbeat_failure(job: str, request: Request, detail: str | None = None):
    """Record that `job` RAN and FAILED (BUI-1082).

    The counterpart of the success ping above, for jobs that already know their
    own verdict. Until a success lands after it, the job reports `failing` in
    `GET /api/comics/health/heartbeats` and the whole report is unhealthy; so a
    probe that ran and found a problem shows red the day it fails instead of
    staying green until the staleness backstop (2x cadence) trips. Same
    404-on-unknown-job rule as the success ping.
    """
    if JOB_CONTRACTS.get(job) is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Unknown job {job!r}. Known jobs: {', '.join(sorted(JOB_CONTRACTS))}"
            ),
        )
    async with _write_locked():
        with write_transaction(_get_db_path()) as wconn:
            row = record_heartbeat_failure(wconn, job, detail=detail)
    return {
        "status": "recorded",
        "job": row["job"],
        "last_failure_at": row["last_failure_at"],
        "failure_count": row["failure_count"],
        "detail": row["detail"],
    }
