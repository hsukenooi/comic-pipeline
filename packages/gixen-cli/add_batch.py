"""add_batch.py — BUI-360: `gixen add-batch`, encoding the BUI-168 mid-batch
failure semantics as deterministic code instead of an LLM-followed skill loop.

`.claude/commands/comic/snipe-add.md`'s "Handling a failed add (BUI-168)"
section is the prose spec this module makes literal:

  1. A non-zero `gixen add` marks that row FAILED with the error — never
     silently skipped, never recorded as added.
  2. Re-check server health before the next row. If the server is down, HALT
     the batch and report every remaining row as NOT_ATTEMPTED rather than
     keep firing adds at a dead server.
  3. Never emit an all-success summary when any row failed.

BUI-697 adds a fourth rule the incident of 2026-08-07 forced: a *client-side
timeout* is not a failure. It is INDETERMINATE — the CLI stopped waiting, the
server did not stop working — and the batch reconciles those rows against
live server state before it reports (see `STATUS_INDETERMINATE` and
`reconcile_indeterminate_rows`).

This module is pure logic (no click, no sys.exit) so it's independently
testable and reusable — `cli.py`'s `add-batch` command wires it to the real
`_server_request_result` HTTP call and prints the human table + JSON summary.
It deliberately reuses the same server-mode request shape as `cli.py`'s
existing `add` command (POST /api/bids, then POST /api/bids/{id}/link-fmv
when grade+comic_id are both given) rather than re-deriving it, so the two
code paths cannot silently drift.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Protocol

# Row outcome statuses.
STATUS_ADDED = "added"
STATUS_UPDATED = "updated"
STATUS_FAILED = "failed"
STATUS_NOT_ATTEMPTED = "not_attempted"
# BUI-623 (U9): distinct from FAILED — a 409 policy block, not a server/
# Gixen fault. `run_batch` below does NOT treat a BLOCKED row as a health-
# check trigger the way it does STATUS_FAILED (BUI-168 halt semantics apply
# only to genuine failures; a policy block is a deliberate, working-as-
# designed rejection, so the batch continues past it).
STATUS_BLOCKED = "blocked"
# BUI-697: a client-side timeout is INDETERMINATE, not failed. The comics
# server keeps working past the CLI's read deadline and frequently commits
# the write after the CLI has stopped waiting — on 2026-08-07 a 36-row batch
# reported 36/36 `failed` while 11 had actually landed, and the 25-row retry
# reported all-failed while all 25 landed. Reporting that as FAILED is a
# real-money lie in both directions: it invites a duplicate add, and it
# skipped the post-add FMV link for every row that did land (they rendered
# permanently unlinked, `link_attempted: false`). Worse, it is what let a
# stale write commit overnight against a queue that had been edited
# underneath it (ASM #61 went live at $1.09 instead of $20). This status
# claims exactly one thing: *we do not know*. `reconcile_indeterminate_rows`
# below is what turns that into knowledge.
STATUS_INDETERMINATE = "indeterminate"

_TERMINAL_OK_STATUSES = (STATUS_ADDED, STATUS_UPDATED)

# BUI-168 halt rule membership: a row with one of these statuses triggers the
# inter-row server-health re-check in `run_batch`. FAILED (a genuine fault)
# and INDETERMINATE (a timeout — the server may well be sick) both qualify;
# BLOCKED deliberately does not (a policy 409 proves the server is up and
# evaluating correctly — see STATUS_BLOCKED's comment).
_HEALTH_RECHECK_STATUSES = (STATUS_FAILED, STATUS_INDETERMINATE)

# BUI-697: how long to let an in-flight write settle before the end-of-batch
# reconcile read. Deliberately short — see `reconcile_indeterminate_rows`,
# which explains why the *reconcile*, not this wait, is the load-bearing part.
RECONCILE_SETTLE_SECONDS = 10.0

# Tolerance for comparing a live snipe's max_bid against what this row sent.
# Half a cent — below any meaningful bid difference, above float round-trip
# noise through JSON/SQLite REAL.
_MAX_BID_EPSILON = 0.005


class AddBatchError(Exception):
    """The input file itself is unusable (not a hard-stop condition of an
    individual row — that's a per-row FAILED result instead, so one bad row
    doesn't block every other row in an otherwise-good batch)."""


class ServerRequestFn(Protocol):
    """Structural type for the injected request callable: same shape as
    `cli._server_request_result` — returns (ok, data, error_message) instead
    of raising/exiting, so this module can decide per-row how to react."""

    def __call__(
        self, method: str, path: str, **kwargs: Any
    ) -> tuple[bool, Any, str | None]: ...


@dataclass
class RowResult:
    """`error` and `link_error` are deliberately separate fields, not one
    overloaded string: `error` is set when the row's own add did not land —
    status == STATUS_FAILED (a server/Gixen fault) or, since BUI-623 (U9),
    status == STATUS_BLOCKED (a 409 policy block; `error` holds the block's
    human-readable message, and `advisories` below carries its structured
    advisory set same as any other row). `link_error` is set when the add
    succeeded but the subsequent link-fmv call failed (status stays
    ADDED/UPDATED — the snipe landed, it's just unlinked). A consumer
    scanning for `error is not None` to mean "this row did not land" must
    not catch a merely-unlinked-but-added row."""

    item_id: str | None
    status: str
    max_bid: float | None = None
    grade: float | None = None
    # BUI-926 (U4): carried alongside `grade` so `verify_items` can send the
    # full price identity per row, same reasoning as `grade` above (a
    # gradeless/uncertified row can't be matched to an fmv row either).
    certifier: str | None = None
    label: str | None = None
    created: bool | None = None
    link_attempted: bool = False
    link_ok: bool | None = None
    error: str | None = None
    link_error: str | None = None
    verify: dict | None = None
    # BUI-506: display-only — the comic's title, threaded through from the
    # row (which build_batch_rows populated from the working list, or a
    # hand-written add-batch ROWS_FILE that includes it directly). Never sent
    # to the server (POST /api/bids has no such field); it exists purely so
    # add-batch's human table and JSON summary can show a name instead of a
    # bare item_id, replacing the /comic:buy Step 5 orchestrator's old
    # in-context "reformat with the comic names ... joined by item_id" pass.
    title: str | None = None
    # BUI-621 (U7): the KTD4 advisory envelope from the POST /api/bids
    # response (see `advisories_from_response`) — empty for a row that never
    # reached the network (validation failure) or whose add call itself
    # failed (STATUS_FAILED), since there is no response to read advisories
    # from in either case. Never populated from the link-fmv response — that
    # call carries no advisories envelope of its own.
    advisories: list[dict] = field(default_factory=list)
    # BUI-697: the end-of-batch reconcile verdict for a row whose add call
    # came back INDETERMINATE — `None` for every row that never needed one.
    # Shape: {"checked": bool, "found": bool | None, "error": str | None,
    # "live_max_bid": float | None}. `checked` is False (and `found` None)
    # when the reconcile read itself failed: an unreadable server tells us
    # nothing, so the row must stay indeterminate rather than be upgraded OR
    # demoted on the strength of a call that never answered.
    reconcile: dict | None = None

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id,
            "status": self.status,
            "max_bid": self.max_bid,
            "grade": self.grade,
            "certifier": self.certifier,
            "label": self.label,
            "created": self.created,
            "link_attempted": self.link_attempted,
            "link_ok": self.link_ok,
            "error": self.error,
            "link_error": self.link_error,
            "verify": self.verify,
            "title": self.title,
            "advisories": self.advisories,
            "reconcile": self.reconcile,
        }


@dataclass
class BatchOutcome:
    rows: list[RowResult] = field(default_factory=list)
    halted: bool = False
    verify_error: str | None = None

    def summary(self) -> dict:
        counts = {
            STATUS_ADDED: 0,
            STATUS_UPDATED: 0,
            STATUS_FAILED: 0,
            STATUS_NOT_ATTEMPTED: 0,
            # BUI-623 (U9): a distinct bucket from FAILED — see STATUS_BLOCKED's
            # own comment. Listed even when zero (same as every other status
            # here) so a reader of just this dict always sees the full
            # added/blocked/failed/remaining picture the plan calls for, not
            # just whichever statuses happened to occur.
            STATUS_BLOCKED: 0,
            # BUI-697: likewise seeded at zero so a reader of just this dict
            # always sees the indeterminate count. A batch that reports
            # `failed: 0` while carrying indeterminate rows has NOT landed
            # everything — that conflation is the whole bug this status fixes.
            STATUS_INDETERMINATE: 0,
        }
        for r in self.rows:
            counts[r.status] = counts.get(r.status, 0) + 1
        # BUI-621 (U7): a total advisory count, so the summary itself proves
        # a batch never "looks clean" when rows carried challenges — a
        # reader of just the summary dict (not every row) still sees it.
        advisory_count = sum(len(r.advisories) for r in self.rows)
        return {"total": len(self.rows), **counts, "advisories": advisory_count}

    def exit_code(self) -> int:
        """Non-zero if ANY row failed to land — a not-attempted row (batch
        halted before reaching it) is just as much a non-success as a failed
        one, so it counts too.

        BUI-623 (U9): a BLOCKED row counts too, by the SAME rationale — its
        write did not land either, even though the block was a deliberate
        policy decision rather than a technical fault and the batch
        continues past it (STATUS_BLOCKED never sets `halted`). Exit code
        communicates row-level completeness to whatever script/skill invoked
        `add-batch`; "2 added + 1 blocked" must not look like full success to
        a caller checking `$?` any more than "2 added + 1 not_attempted"
        does — both mean the caller has follow-up to do (retry, `--ack-
        policy`, or a manual decision) before treating the batch as done.

        BUI-697: an INDETERMINATE row counts too, and it is the one status
        here that does not mean "did not land" — it means "unknown, even
        after the reconcile pass." It still must not exit 0: the caller's
        follow-up (re-read live state before re-adding, editing, or removing
        anything for that item) is precisely what the ASM #61 incident
        skipped. "Unknown" is not success.
        """
        s = self.summary()
        return 0 if (
            s[STATUS_FAILED] == 0
            and s[STATUS_NOT_ATTEMPTED] == 0
            and s[STATUS_BLOCKED] == 0
            and s[STATUS_INDETERMINATE] == 0
        ) else 1

    def to_dict(self) -> dict:
        return {
            "summary": self.summary(),
            "halted": self.halted,
            "verify_error": self.verify_error,
            "rows": [r.to_dict() for r in self.rows],
        }


def parse_rows(raw: Any) -> list[dict]:
    """Validate the top-level shape of the input file. Accepts either a bare
    JSON list of rows, or an object with a top-level "rows" list (forgiving
    of whichever shape the caller produces). Raises AddBatchError for a
    structurally unusable file — a single row's missing/invalid fields is a
    per-row FAILED result at add time instead (see `add_one_row`), not a
    hard stop here.

    Duplicate `item_id`s across rows ARE a structural problem worth a hard
    stop, though: the server upserts on `item_id` (BUI-67), so two rows for
    the same item_id would silently collapse into one bid while both rows
    get reported as independently landed — misleading for a real-money bid
    report. A row missing `item_id` entirely isn't included in this check;
    that's a per-row validation failure in `add_one_row` instead."""
    if isinstance(raw, dict) and "rows" in raw:
        raw = raw["rows"]
    if not isinstance(raw, list):
        raise AddBatchError(
            "input must be a JSON list of rows (or an object with a "
            'top-level "rows" list)'
        )
    rows = []
    seen_item_ids: set[str] = set()
    duplicate_item_ids: set[str] = set()
    for i, row in enumerate(raw):
        if not isinstance(row, dict):
            raise AddBatchError(f"row {i} is not a JSON object: {row!r}")
        item_id = row.get("item_id")
        if item_id:
            if item_id in seen_item_ids:
                duplicate_item_ids.add(item_id)
            seen_item_ids.add(item_id)
        rows.append(row)
    if duplicate_item_ids:
        raise AddBatchError(
            "duplicate item_id(s) in rows file (the server upserts on "
            "item_id, so duplicates would silently collapse into one bid "
            f"while both rows report as landed): {sorted(duplicate_item_ids)}"
        )
    return rows


class _RowValidationError(Exception):
    """Internal only — caught by `add_one_row` to build a FAILED RowResult
    without ever touching the network."""


def _require(row: dict, field_name: str) -> Any:
    value = row.get(field_name)
    if value is None:
        raise _RowValidationError(f"missing required field: {field_name}")
    return value


def _optional_float(row: dict, field_name: str) -> float | None:
    value = row.get(field_name)
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise _RowValidationError(f"invalid {field_name}: {value!r}") from None
    if not math.isfinite(result):
        # NaN/Infinity pass `float()` and Decimal() without error and can
        # slip past a naive server-side "v <= 0" positivity check (NaN
        # compares False either way under IEEE-754) — reject client-side
        # before a degenerate numeric value reaches a real-money bid field.
        raise _RowValidationError(f"invalid {field_name}: {value!r} (not finite)")
    return result


# BUI-1266: /comic:grade's four photo-confidence levels (buy.md Step 2.5),
# the vocabulary fmv_math.bid_factor reads. Validated here so a typo fails
# the row loudly instead of reaching the policy check, which would read an
# unrecognized value as LOW.
GRADE_CONFIDENCE_LEVELS = ("high", "medium", "medium-low", "low")


def _optional_grade_confidence(row: dict) -> str | None:
    value = row.get("grade_confidence")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or value.strip().lower() not in GRADE_CONFIDENCE_LEVELS:
        raise _RowValidationError(
            f"invalid grade_confidence: {value!r} (must be one of "
            f"{'/'.join(GRADE_CONFIDENCE_LEVELS)})"
        )
    return value.strip().lower()


def _optional_int(row: dict, field_name: str, default: int) -> int:
    value = row.get(field_name, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise _RowValidationError(f"invalid {field_name}: {value!r}") from None


def _check_end_date_not_past(row: dict) -> None:
    """BUI-567: reject a row whose auction has already ended, before it
    consumes a Gixen session round-trip. `end_date_iso` is optional (older
    callers/rows.json files never had it) — a row that omits it is not
    validated here at all; the guard only fires when the caller actually
    supplied an end time. Mirrors `_optional_float`'s "fail loud on garbage
    input rather than silently pass it through" shape: a present but
    unparseable `end_date_iso` is rejected too, not treated as "no end time
    known" (that would silently defeat the guard for a malformed value,
    exactly the failure mode BUI-567 exists to close)."""
    value = row.get("end_date_iso")
    if value is None:
        return
    if not isinstance(value, str):
        raise _RowValidationError(
            f"invalid end_date_iso: {value!r} (expected an ISO 8601 string)"
        )
    try:
        end_dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
    except (ValueError, TypeError):
        raise _RowValidationError(
            f"invalid end_date_iso: {value!r} (not a parseable ISO 8601 timestamp)"
        ) from None
    if end_dt <= now:
        raise _RowValidationError(
            f"auction already ended (end_date_iso={value!r}) — a closed "
            "listing cannot be sniped"
        )


def build_bid_payload(
    item_id: str,
    max_bid: Decimal | float,
    offset: int,
    group: int | None,
    *,
    seller: str | None = None,
    seller_grade: float | None = None,
    photo_grade: float | None = None,
    comic_id: int | None = None,
    locg_id: int | None = None,
    grade: float | None = None,
    certifier: str | None = None,
    cert_number: str | None = None,
    label: str | None = None,
    grade_confidence: str | None = None,
    source: str | None = None,
    policy_bypass: bool = False,
) -> dict[str, Any]:
    """The POST /api/bids payload shape, shared by cli.py's single-item
    `add` command and `add_one_row` below so the two request paths cannot
    silently drift on a future field addition to one and not the other.

    BUI-926 (U4): `certifier`/`cert_number` populate `AddBidRequest.certifier`/
    `.cert_number` (server/main.py) and are also folded into each
    `comic_identities` entry alongside `label`, so the server's certifier-
    aware FMV resolution (a later wave) sees the full price identity at add
    time. `certifier=None` means "not supplied" (omitted from the payload,
    same "only send what was given" convention as `source`/`seller` above) —
    it is NEVER coerced to the literal string "none" here, because that
    would turn every plain re-add into an explicit (and wrong) "this bid is
    raw" assertion that could clobber an already-recorded certifier server-
    side (AddBidRequest.certifier=None vs ="none" are deliberately different
    requests — see that field's own docstring).

    A certified row (`certifier` supplied and not the literal "none") NEVER
    sends `seller_grade`/`photo_grade`, even if a caller passed them — those
    columns are seller/photo-assessed *raw* grade observations (BUI-78) and
    have no meaning once a book carries a certified grade instead. This is a
    hard guard, not just an absence: build-batch/build-batch-rows callers
    should never populate both, but a slab is real money, so the payload
    shape itself refuses to let a stray raw-grade value leak onto a
    certified request.

    BUI-621 (U7): `source` populates the optional provenance tag U6 added to
    `AddBidRequest` (`"cli"` from `add`, `"batch"` from `add_one_row`) — omit
    it (None, the default) to leave the key out of the payload entirely,
    matching the existing seller/seller_grade/photo_grade "only send what
    was given" convention below.

    BUI-623 (U9): `policy_bypass` populates `AddBidRequest.policy_bypass`
    (`gixen add --ack-policy`, or a per-row `"policy_bypass": true` in an
    add-batch ROWS_FILE) — omitted from the payload when False (the
    server-side default anyway), same "only send what was given" convention
    as `source` above.

    BUI-619 (U5): `comic_id`/`locg_id`/`grade` build the payload's
    `comic_identities` list — `{comic_id|locg_id, grade}` entries, so the
    server's pre-trade FMV checks (U4) see identity at add time instead of
    only learning it from the post-add link-fmv call below, which STAYS
    (old-server compatibility). `comic_id` wins if both identity forms are
    given, mirroring cli.py's `add` --comic-id/--catalog-id precedence.
    Always a list (empty when no identity was supplied) — never a bare
    optional scalar — so a future lot caller (KTD8) can supply more than
    one entry without a payload-shape change; every caller today sends 0 or
    1. The server links via the overlay's `on_bid_write_committed` hookimpl
    (`plugins/gixen-overlay/src/gixen_overlay/plugin.py`), which lands on
    the same idempotent `link_fmv_to_bid` primary-replacement semantics as
    the legacy link-fmv call, so the two never double-link.

    BUI-708: `group=None` omits `snipe_group` from the payload entirely —
    same "only send what was given" convention as `seller`/`source` below —
    so `AddBidRequest.snipe_group`'s own None-passthrough resolves it
    server-side (existing group on an upsert of a live row, 0 on a fresh
    create) instead of this client silently sending a `0` that un-groups an
    already-grouped snipe. `group=0` is still sent explicitly: 0 is a
    positive "ungrouped" claim (BUI-383), never "unspecified".

    BUI-1266: `grade_confidence` (the photo grader's confidence, the value
    comic-fmv haircut the bid with) rides the `comic_identities` entry so
    the overlay's `recomputed_cap` check reproduces that haircut. Omitted on
    a certified row, like `photo_grade`: a slab bid takes no photo haircut."""
    # BUI-926 (U4): "certified" means a supplied certifier other than the
    # literal raw sentinel "none" — that's what gates the seller_grade/
    # photo_grade suppression below.
    is_certified = certifier is not None and certifier != "none"

    payload: dict[str, Any] = {
        "item_id": item_id,
        "max_bid": float(max_bid),
        "bid_offset": offset,
    }
    if group is not None:
        payload["snipe_group"] = group
    if seller is not None:
        payload["seller"] = seller
    if grade is not None:
        # BUI-926 (U4): AddBidRequest.grade — stored directly on the bid row
        # (db.py's insert_bid/update_bid_grades), independent of whether it
        # also drives a comic_identities entry below (a grade with no
        # comic_id/locg_id still lands on the row; it just has nothing to
        # link against yet).
        payload["grade"] = grade
    if not is_certified:
        if seller_grade is not None:
            payload["seller_grade"] = seller_grade
        if photo_grade is not None:
            payload["photo_grade"] = photo_grade
    if certifier is not None:
        payload["certifier"] = certifier
    if cert_number is not None:
        payload["cert_number"] = cert_number
    if source is not None:
        payload["source"] = source
    if policy_bypass:
        payload["policy_bypass"] = True

    identities: list[dict[str, Any]] = []
    if grade is not None and (comic_id is not None or locg_id is not None):
        identity: dict[str, Any] = {"grade": grade}
        if comic_id is not None:
            identity["comic_id"] = comic_id
        else:
            identity["locg_id"] = locg_id
        if certifier is not None:
            identity["certifier"] = certifier
        if label is not None:
            identity["label"] = label
        if grade_confidence is not None and not is_certified:
            identity["grade_confidence"] = grade_confidence
        identities.append(identity)
    payload["comic_identities"] = identities
    return payload


def created_from_response(resp: Any) -> bool:
    """POST /api/bids upserts (BUI-67); `created=False` means an existing
    live snipe was updated in place. Shared by `add` and `add_one_row` so
    the "missing key defaults to True" rule lives in exactly one place."""
    return resp.get("created", True) if isinstance(resp, dict) else True


def advisories_from_response(resp: Any) -> list[dict]:
    """Extract the KTD4 `advisories` list from a /api/bids or
    /api/bids/{item_id} response. Tolerant of an old server whose 2xx
    responses predate the envelope (missing key), of a non-dict response,
    and of a present-but-malformed `advisories` value — every one of those
    is treated as "no advisories" rather than raised, per BUI-621/U7's
    binding constraint that an old server must never crash the CLI. Shared
    by `add_one_row` below and cli.py's `add`/`edit` commands so the same
    tolerance rule lives in exactly one place."""
    if not isinstance(resp, dict):
        return []
    advisories = resp.get("advisories")
    return advisories if isinstance(advisories, list) else []


def add_one_row(row: dict, *, server_request: ServerRequestFn) -> RowResult:
    """Add exactly one row through the server-mode path — mirrors cli.py's
    `add` command's server branch (POST /api/bids, then a conditional
    POST .../link-fmv), but returns a RowResult instead of printing +
    sys.exit'ing, so the batch loop can keep going after a row fails."""
    item_id = row.get("item_id")
    # BUI-506: display-only, never part of the POST /api/bids payload — read
    # unconditionally (no validation) so it survives even a row that fails
    # validation before reaching the network.
    title = row.get("title")

    try:
        item_id = _require(row, "item_id")
        max_bid_raw = _require(row, "max_bid")
        try:
            bid = Decimal(str(max_bid_raw))
        except InvalidOperation:
            raise _RowValidationError(f"invalid max_bid: {max_bid_raw!r}") from None
        if not bid.is_finite():
            # Decimal("nan")/Decimal("inf") parse without error (unlike
            # InvalidOperation above) and can bypass a naive server-side
            # "v <= 0" positivity check (NaN compares False either way) —
            # reject client-side before it reaches a real-money bid field.
            raise _RowValidationError(f"invalid max_bid: {max_bid_raw!r} (not finite)")

        offset = _optional_int(row, "offset", 6)
        # BUI-708: a row that omits "group" entirely sends no group at all
        # (None -> build_bid_payload omits `snipe_group` from the payload),
        # so a re-run of a rows.json against an already-grouped snipe
        # preserves that group instead of un-grouping it. A row that DOES
        # carry "group" (including an explicit 0) still validates/parses it
        # concretely via `_optional_int` — explicit 0 always means "ungroup".
        group = _optional_int(row, "group", 0) if "group" in row else None
        comic_id = row.get("comic_id")
        if comic_id is not None:
            comic_id = _optional_int(row, "comic_id", 0)
        grade = _optional_float(row, "grade")
        seller = row.get("seller")
        seller_grade = _optional_float(row, "seller_grade")
        photo_grade = _optional_float(row, "photo_grade")
        # BUI-926 (U4): certifier/cert_number/label — validate certifier
        # client-side against the same fixed vocabulary server/main.py's
        # AddBidRequest enforces, so a bad row fails loudly here (FAILED,
        # with a clear message) instead of reaching the network for a 422.
        certifier = row.get("certifier")
        if certifier is not None:
            if not isinstance(certifier, str) or certifier.strip().lower() not in (
                "none", "cgc", "cbcs", "other",
            ):
                raise _RowValidationError(
                    f"invalid certifier: {certifier!r} (must be one of "
                    "none/cgc/cbcs/other)"
                )
            certifier = certifier.strip().lower()
        cert_number = row.get("cert_number")
        if cert_number is not None and not isinstance(cert_number, str):
            cert_number = str(cert_number)
        label = row.get("label")
        grade_confidence = _optional_grade_confidence(row)
        _check_end_date_not_past(row)  # BUI-567: before the network, not after
        # BUI-623 (U9): per-row audited bypass — a ROWS_FILE row may set
        # "policy_bypass": true so this specific row commits past a blocking
        # policy check instead of coming back BLOCKED. Leniently coerced
        # (any truthy JSON value), matching this file's existing tolerant
        # style for row-level flags rather than a hard 422-style rejection.
        policy_bypass = bool(row.get("policy_bypass", False))
    except _RowValidationError as e:
        return RowResult(item_id=item_id, status=STATUS_FAILED, error=str(e), title=title)

    payload = build_bid_payload(
        item_id, bid, offset, group,
        seller=seller, seller_grade=seller_grade, photo_grade=photo_grade,
        # BUI-619 (U5): row schema only ever carries comic_id (cli.py's
        # add-batch docstring: "--comic-id/--catalog-id ambiguity doesn't
        # apply here: this row schema only has comic_id") — no locg_id kwarg.
        comic_id=comic_id, grade=grade,
        # BUI-926 (U4): certified identity, when the row carries it.
        certifier=certifier, cert_number=cert_number, label=label,
        grade_confidence=grade_confidence,  # BUI-1266
        # BUI-621 (U7): every add-batch row is provenance-tagged "batch",
        # distinct from cli.py's `add` command tagging "cli".
        source="batch",
        policy_bypass=policy_bypass,
    )

    ok, resp, err = server_request("post", "/api/bids", json=payload)
    if not ok:
        if isinstance(resp, dict) and resp.get("blocked"):
            # BUI-623 (U9): a 409 policy block is distinct from a genuine
            # add failure — STATUS_BLOCKED, not STATUS_FAILED, so `run_batch`
            # below does not treat it as a BUI-168 health-check trigger (a
            # policy block is not a server fault) and the batch continues.
            # `error` carries the block's human-readable message (mirroring
            # every other row-did-not-land case) and `advisories` carries
            # the same structured KTD4 set a landed row would, so the human
            # table/JSON summary render it the same way.
            return RowResult(
                item_id=item_id, status=STATUS_BLOCKED, max_bid=float(bid),
                grade=grade, certifier=certifier, label=label,
                error=resp.get("message") or err, title=title,
                advisories=resp.get("advisories") or [],
            )
        if isinstance(resp, dict) and resp.get("indeterminate"):
            # BUI-697: the request callable flags a client-side timeout as
            # indeterminate (`cli._server_request_result` returns
            # `{"indeterminate": True, ...}` as `data`, mirroring the BUI-623
            # `{"blocked": ...}` convention above) rather than making this
            # module string-match an error message. We stopped waiting; the
            # server did not stop working. Never STATUS_FAILED.
            return RowResult(
                item_id=item_id, status=STATUS_INDETERMINATE, max_bid=float(bid),
                grade=grade, certifier=certifier, label=label, error=err, title=title,
            )
        return RowResult(
            item_id=item_id, status=STATUS_FAILED, max_bid=float(bid),
            grade=grade, certifier=certifier, label=label, error=err, title=title,
        )

    created = created_from_response(resp)
    status = STATUS_ADDED if created else STATUS_UPDATED
    result = RowResult(
        item_id=item_id, status=status, max_bid=float(bid), grade=grade,
        certifier=certifier, label=label,
        created=created, title=title,
        advisories=advisories_from_response(resp),
    )

    attempt_fmv_link(
        result, comic_id=comic_id, grade=grade, certifier=certifier, label=label,
        server_request=server_request,
    )

    return result


def build_link_fmv_body(
    *,
    grade: float,
    comic_id: Any = None,
    locg_id: Any = None,
    certifier: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """The `POST /api/bids/{item_id}/link-fmv` body, shared by `add-batch` and
    the single-item `gixen add` (BUI-1220). A certified identity (`certifier`
    set and not "none", case-insensitive) sends `certifier` (+ `label` when
    given); a raw payload stays exactly `{comic_id|locg_id, grade}`."""
    body: dict[str, Any] = (
        {"comic_id": comic_id, "grade": grade}
        if comic_id is not None
        else {"locg_id": locg_id, "grade": grade}
    )
    if certifier is not None and certifier.lower() != "none":
        body["certifier"] = certifier
        if label is not None:
            body["label"] = label
    return body


def attempt_fmv_link(
    result: RowResult,
    *,
    comic_id: Any,
    grade: float | None,
    certifier: str | None = None,
    label: str | None = None,
    server_request: ServerRequestFn,
) -> None:
    """The post-add `POST /api/bids/{item_id}/link-fmv` call, mutating
    `result` in place. Factored out of `add_one_row` (BUI-697) so a row whose
    add timed out and was *later reconciled as landed* gets exactly the same
    link attempt every other landed row gets — that is the difference between
    the BUI-697 incident's 25 permanently-unlinked rows (rendering `—` for
    title, grade and FMV range on the dashboard, with no retry path) and 25
    ordinary linked snipes. Only ever call this for a landed row.

    Linking fires only when grade AND comic_id are both present (the existing
    add/add-batch contract) — a gradeless or unidentified row leaves
    `link_attempted` False, exactly as before.

    BUI-1216: a certified row (`certifier` set and not "none") sends
    `certifier` (and `label`, when the row carried one) so the server links
    the slab's own FMV row. LinkFmvRequest defaults to certifier=none, so
    omitting them linked a slab bid to the raw row (or 404'd). A raw row's
    payload stays exactly `{comic_id, grade}`."""
    if grade is None or comic_id is None:
        return
    result.link_attempted = True
    body = build_link_fmv_body(
        grade=grade, comic_id=comic_id, certifier=certifier, label=label,
    )
    link_ok, _link_resp, link_err = server_request(
        "post",
        f"/api/bids/{result.item_id}/link-fmv",
        json=body,
    )
    result.link_ok = link_ok
    if not link_ok:
        # A link failure is tracked separately from `error` (which is
        # reserved for an add-call failure / STATUS_FAILED) — the snipe
        # itself landed (matches `gixen add`'s single-item behavior,
        # which still exits 0 when only the link-fmv call fails), so a
        # consumer scanning for `error is not None` as "this row failed"
        # must not catch a merely-unlinked-but-added row.
        result.link_error = link_err


def run_batch(
    rows: list[dict],
    *,
    server_request: ServerRequestFn,
    health_check: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
    settle_seconds: float = RECONCILE_SETTLE_SECONDS,
) -> BatchOutcome:
    """Run every row strictly sequentially (Gixen sessions are stateful —
    parallel adds fail). On any row FAILED or INDETERMINATE, re-check server
    health before the next row; if the server is down, halt and mark every
    remaining row NOT_ATTEMPTED without another network call (BUI-168).

    BUI-697: after the loop, any INDETERMINATE row is reconciled against
    live server state (`reconcile_indeterminate_rows`) before the outcome is
    returned, so the report reflects what is actually live rather than what
    the CLI's own socket happened to hear back."""
    results: list[RowResult] = []
    halted = False

    for row in rows:
        if halted:
            results.append(
                RowResult(item_id=row.get("item_id"), status=STATUS_NOT_ATTEMPTED,
                          title=row.get("title"))
            )
            continue

        result = add_one_row(row, server_request=server_request)
        results.append(result)

        if result.status in _HEALTH_RECHECK_STATUSES and not health_check():
            halted = True

    outcome = BatchOutcome(rows=results, halted=halted)
    reconcile_indeterminate_rows(
        outcome, rows,
        server_request=server_request, sleep=sleep, settle_seconds=settle_seconds,
    )
    return outcome


def _live_max_bid(snipe: dict) -> float | None:
    """Pull a numeric max_bid out of one `/api/comics/snipes` row. Prefers
    the response's raw `max_bid_numeric`; falls back to parsing the display
    string (`"125.00 USD"`) so an older server without the numeric field
    still reconciles. Returns None when neither is usable — the caller then
    simply skips the amount comparison rather than guessing."""
    numeric = snipe.get("max_bid_numeric")
    if isinstance(numeric, (int, float)) and not isinstance(numeric, bool):
        value = float(numeric)
        return value if math.isfinite(value) else None
    display = snipe.get("max_bid")
    if isinstance(display, str):
        try:
            value = float(display.split()[0])
        except (ValueError, IndexError):
            return None
        return value if math.isfinite(value) else None
    return None


def reconcile_indeterminate_rows(
    outcome: BatchOutcome,
    rows: list[dict],
    *,
    server_request: ServerRequestFn,
    sleep: Callable[[float], None] = time.sleep,
    settle_seconds: float = RECONCILE_SETTLE_SECONDS,
) -> None:
    """BUI-697: resolve every INDETERMINATE row against live server state.

    **The reconcile — not the settle wait, and not a bigger client timeout —
    is the load-bearing part of this fix.** A stalled transfer can exceed any
    bound: on 2026-08-07 `home_2.php` returned healthy TTFB and then stalled
    mid-body, and rows kept landing minutes after the CLI gave up. So no
    choice of `settle_seconds` (or of `COMICS_SERVER_TIMEOUT`) can make a
    timeout determinate; only *reading back what is live* can. The wait exists
    solely to give the common case — a write already committed, or committing
    within seconds — a chance to be visible on the first read; the honest
    answer when it is not visible is still "unknown", never "failed".

    Verdicts, written to `RowResult.reconcile` and reflected in `status`:

    - **found live at this row's max_bid** → upgraded to `STATUS_UPDATED` and
      given its FMV link attempt (`attempt_fmv_link`). `UPDATED` rather than
      `ADDED` because after the fact the CLI genuinely cannot tell a create
      from a BUI-67 upsert, and `UPDATED` is the non-claiming choice: it
      never fabricates an "add" event in the local adds history that
      `--added-since` reads.
    - **found live at a DIFFERENT max_bid** → stays INDETERMINATE. Something
      is live for this item, but it is not demonstrably this row's write, and
      calling that "landed" is exactly the ASM #61 failure (a snipe live at
      $1.09 while the operator believed $20 had landed). The error names both
      amounts so a human can resolve it.
    - **absent** → stays INDETERMINATE, error updated to record that it was
      not live at reconcile time. NOT demoted to FAILED: absence at T+settle
      is evidence, not proof (the 25-row incident retry reported all-failed
      and all 25 appeared live later).
    - **reconcile call itself failed** → stays INDETERMINATE with
      `checked: False`. A server that cannot answer tells us nothing; a row
      is never upgraded or demoted on the strength of a call that failed.

    Mutates `outcome` in place; makes no calls at all when no row is
    indeterminate (so the ordinary batch pays nothing for this).

    Known limitation, deliberately not engineered around: `/api/comics/snipes`
    triggers the comics server's own pull-on-visit sync, so during the very
    slowdown that produced the timeouts this read can itself time out. That
    lands on the `checked: False` branch, which is the safe answer — the rows
    stay indeterminate and the operator is told to re-read live state — rather
    than a wrong one. Reading a cheaper endpoint would trade that honesty for
    possibly-stale data, which is the wrong trade for a real-money report."""
    pending = [r for r in outcome.rows if r.status == STATUS_INDETERMINATE]
    if not pending:
        return

    if settle_seconds and settle_seconds > 0:
        sleep(settle_seconds)

    ok, resp, err = server_request("get", "/api/comics/snipes")
    if not ok or not isinstance(resp, list):
        detail = err or "reconcile call returned no parseable snipe list"
        for r in pending:
            r.reconcile = {
                "checked": False, "found": None, "error": detail, "live_max_bid": None,
            }
            r.error = (
                f"{r.error or 'Server timed out.'} Reconcile against "
                f"/api/comics/snipes also failed ({detail}) — still UNKNOWN "
                "whether this bid landed. Re-check live state before "
                "re-adding, editing, or removing this item."
            )
        return

    live: dict[str, dict] = {}
    for snipe in resp:
        if isinstance(snipe, dict) and snipe.get("item_id") is not None:
            live.setdefault(str(snipe["item_id"]), snipe)

    rows_by_item_id = {
        str(row["item_id"]): row
        for row in rows
        if isinstance(row, dict) and row.get("item_id")
    }

    for r in pending:
        snipe = live.get(str(r.item_id)) if r.item_id else None
        if snipe is None:
            r.reconcile = {
                "checked": True, "found": False, "error": None, "live_max_bid": None,
            }
            r.error = (
                "Server timed out; reconciled against /api/comics/snipes and this "
                "item was NOT live. Still UNKNOWN, not failed — a stalled write "
                "can commit after any bound. Re-check live state before re-adding."
            )
            continue

        observed = _live_max_bid(snipe)
        if (
            r.max_bid is not None
            and observed is not None
            and abs(observed - r.max_bid) > _MAX_BID_EPSILON
        ):
            r.reconcile = {
                "checked": True, "found": True, "error": None, "live_max_bid": observed,
            }
            r.error = (
                f"Server timed out; a snipe for this item IS live but at "
                f"{observed:.2f}, not the {r.max_bid:.2f} this row sent — this "
                "row's write is NOT confirmed. Resolve by hand before treating "
                "either amount as intended."
            )
            continue

        r.status = STATUS_UPDATED
        r.error = None
        r.reconcile = {
            "checked": True, "found": True, "error": None, "live_max_bid": observed,
        }
        row = rows_by_item_id.get(str(r.item_id), {})
        comic_id = row.get("comic_id")
        if comic_id is not None:
            try:
                comic_id = int(comic_id)
            except (TypeError, ValueError):
                comic_id = None
        attempt_fmv_link(
            r, comic_id=comic_id, grade=r.grade,
            certifier=r.certifier, label=r.label, server_request=server_request,
        )


def verify_items(outcome: BatchOutcome) -> list[dict]:
    """Build /api/comics/verify's `items` payload for every landed row that
    carries a grade — a row with no grade can't be matched to an fmv row
    (verify.md's own schema requires it), so gradeless rows are skipped
    rather than sent in as a guaranteed no_fmv_at_grade.

    BUI-926 (U4): `certifier`/`label`, when the row carried them, ride along
    per item so a future certifier-aware verify (BUI-925) can match on the
    full price identity instead of grade alone. The overlay's current
    VerifyItem model silently ignores unknown keys (pydantic's default
    "ignore" extra-fields behavior), so sending them today is inert on an
    unmigrated server, not a compatibility risk."""
    items = []
    for r in outcome.rows:
        if r.status not in _TERMINAL_OK_STATUSES or r.grade is None:
            continue
        item: dict[str, Any] = {"item_id": r.item_id, "grade": r.grade}
        if r.certifier is not None:
            item["certifier"] = r.certifier
        if r.label is not None:
            item["label"] = r.label
        items.append(item)
    return items


def apply_verify_results(outcome: BatchOutcome, verify_response: dict) -> None:
    """Splice /api/comics/verify's per-item verdicts back onto the matching
    RowResult by item_id (first match wins — a working list has at most one
    row per item_id in the add-batch context)."""
    by_item_id = {}
    for r in verify_response.get("results", []):
        by_item_id.setdefault(r.get("item_id"), r)
    for row in outcome.rows:
        if row.item_id in by_item_id:
            row.verify = by_item_id[row.item_id]


# ─── BUI-435: gixen build-batch — deterministic Step-5 row assembly ─────────
#
# /comic:buy Step 5 used to have the model hand-merge three sources in
# context — the comic-fmv --brief lines (item_id -> comic_id/max_bid), the
# working list (grade/seller/seller_grade/photo_grade/listing type), and the
# Step 4 user-approved overrides (max_bid/group/skip) — into the add-batch
# rows schema. Dropping comic_id during that hand-merge is exactly the
# recurring PER-140 "bids.comic_id/fmv_id NULL" bug. This section makes the
# merge a tested, deterministic transform instead: `build_batch_rows` never
# drops comic_id silently, never fabricates a max_bid for a needs-manual row,
# and fails loudly (AddBatchError) on any input it cannot honestly resolve.

# The standard CGC/Overstreet letter-grade scale, intentionally duplicated
# (not imported) from apps/fmv/src/fmv_runner.py's `_LETTER_GRADE_MAP`:
# gixen-cli is a uv workspace member, apps/fmv is not (uv-tool-install-managed,
# PATH-only console script — see root CLAUDE.md "The FMV pipeline shells out
# across package boundaries"), so there is no importable path between them.
# This is a fixed external industry scale, not app logic, so duplicating the
# table is lower-risk than reaching across the workspace boundary for it.
_LETTER_GRADE_MAP: dict[str, float] = {
    "NM/M": 9.8, "NM+": 9.6, "NM": 9.4, "NM-": 9.2,
    "VF/NM": 9.0, "VFNM": 9.0,
    "VF+": 8.5, "VF": 8.0, "VF-": 7.5,
    "FN/VF": 7.0, "FN+": 6.5, "FN": 6.0, "FN-": 5.5,
    "VG/FN": 5.0, "VG+": 4.5, "VG": 4.0, "VG-": 3.5,
    "GD/VG": 3.0, "GD+": 2.5, "GD": 2.0,
    "FR": 1.0, "PR": 0.5,
}

_BIN_TYPE_VALUES = {"bin", "buy it now", "buy-it-now"}


def _coerce_grade_value(value: Any, field_name: str) -> float | None:
    """Numeric passthrough, or a CGC letter grade (e.g. "NM-") -> float.
    `None` passes through as `None` (grade not supplied). Raises
    _RowValidationError for anything else — a grade that is neither numeric
    nor a recognized letter grade must fail loudly, not silently vanish
    (an unlinked grade breaks the FMV link the same way a dropped comic_id
    does). Delegates the actual numeric parse/finite-check to
    `_optional_float` (one source of truth for "coerce a JSON value to a
    finite float") and only adds the letter-grade fallback on top."""
    if isinstance(value, str):
        s = value.strip()
        try:
            return _optional_float({field_name: s}, field_name)
        except _RowValidationError:
            mapped = _LETTER_GRADE_MAP.get(s.upper())
            if mapped is None:
                raise _RowValidationError(
                    f"unrecognized {field_name}: {value!r} (not numeric and "
                    "not a known CGC letter grade)"
                ) from None
            return mapped
    return _optional_float({field_name: value}, field_name)


def _is_bin_listing(row: dict) -> bool:
    value = row.get("listing_type", row.get("type"))
    if not isinstance(value, str):
        return False
    return value.strip().lower() in _BIN_TYPE_VALUES


def _resolve_max_bid(brief_row: dict, row_overrides: dict) -> float | None:
    """The override's max_bid always wins when present and non-null;
    otherwise fall back to the brief's CLI-computed max_bid (which is null
    for a needs-manual row — the caller decides what null means). Delegates
    the parse/finite-check to `_optional_float` and adds only the
    incremental positivity check a real-money bid needs."""
    override_value = row_overrides.get("max_bid")
    raw = override_value if override_value is not None else brief_row.get("max_bid")
    value = _optional_float({"max_bid": raw}, "max_bid")
    if value is not None and value <= 0:
        raise _RowValidationError(
            f"invalid max_bid: {raw!r} (must be a positive finite number)"
        )
    return value


def _resolve_group(row: dict, row_overrides: dict) -> int | None:
    """The override's group always wins when present and non-null;
    otherwise the working-list row's own explicit `group` key, if it has
    one (from a Step 2 bid-group candidate marking); otherwise `None` —
    nothing was explicitly resolved, so the write site (BUI-711) omits the
    output key entirely and `add_one_row`'s own None-passthrough (BUI-708)
    preserves an existing group on upsert instead of un-grouping it.

    Mirrors `add_one_row`'s `"group" in row` idiom (:484) so an explicit 0
    — an override of 0, or a row's own `"group": 0` — is never collapsed
    into 'unspecified': 0 is a positive 'ungroup' claim (BUI-383), and
    Python's `0 if 0 is not None else ...` truthiness trap is exactly what
    dropped it pre-fix (`if group:` at the old write site treated a
    resolved 0 the same as never having resolved anything). Delegates the
    parse to `_optional_int` and adds only the incremental 0-10 range
    check."""
    override_value = row_overrides.get("group")
    if override_value is not None:
        raw = override_value
    elif "group" in row:
        raw = row.get("group")
    else:
        return None
    value = _optional_int({"group": raw}, "group", 0)
    if not (0 <= value <= 10):
        raise _RowValidationError(f"invalid group: {raw!r} (must be 0-10)")
    return value


def _index_rows_by_item_id(rows: list, *, singular: str, plural: str) -> dict[str, dict]:
    """Validate and index a list of row dicts by item_id: every row must be
    a JSON object with a non-empty item_id, unique within this list. Shared
    by `parse_brief_rows` and both of `build_batch_rows`'s validation passes
    (brief rows, working-list rows) so "must be a dict / must have item_id /
    item_id must be unique" isn't retyped at each call site. `singular`
    names one row in an error (e.g. "brief row"); `plural` names the whole
    list in the duplicate-item_id error (e.g. "brief rows")."""
    by_item_id: dict[str, dict] = {}
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise AddBatchError(f"{singular} {i} is not a JSON object: {row!r}")
        item_id = row.get("item_id")
        if not item_id:
            raise AddBatchError(f"{singular} {i} is missing item_id: {row!r}")
        if item_id in by_item_id:
            raise AddBatchError(f"duplicate item_id in {plural}: {item_id!r}")
        by_item_id[item_id] = row
    return by_item_id


def parse_brief_rows(raw: Any) -> list[dict]:
    """Parse `comic-fmv --brief` output into a list of row dicts. Accepts:

      - a bare JSON list of row dicts, or a dict with a top-level "rows" or
        "brief" list (mirrors `parse_rows`' forgiving shape), or
      - the raw captured stdout of `comic-fmv --brief` as a single string
        (human table + one JSON object per line) — each line is checked: a
        line starting with "{" is parsed as JSON; anything else is treated
        as human-table text and ignored. A line that *starts* with "{" but
        fails to parse is a hard AddBatchError (almost certainly a
        truncated/corrupted brief line — silently dropping it would
        silently drop that row's comic_id, PER-140), not a soft skip.

    Raises AddBatchError for a structurally unusable input, a row missing
    `item_id`, or duplicate `item_id`s across brief rows (ambiguous which
    comic_id/max_bid is authoritative for that item)."""
    rows: list[Any]

    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        rows = None
        for key in ("rows", "brief"):
            if key in raw:
                rows = raw[key]
                break
        if rows is None:
            raise AddBatchError(
                'brief input object must have a top-level "rows" or "brief" list'
            )
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if parsed is not None:
            return parse_brief_rows(parsed)
        collected: list[dict] = []
        for i, line in enumerate(raw.splitlines()):
            stripped = line.strip()
            if not stripped or not stripped.startswith("{"):
                continue  # human-readable table output, not a brief line
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as e:
                raise AddBatchError(
                    f"brief input line {i} looks like JSON but failed to "
                    f"parse (likely truncated): {stripped!r} ({e})"
                ) from None
            collected.append(obj)
        if not collected:
            raise AddBatchError(
                "no brief JSON lines found in input (expected one JSON "
                "object per line, as printed by `comic-fmv --brief`)"
            )
        rows = collected
    else:
        raise AddBatchError(
            "brief input must be a JSON list, an object with a rows/brief "
            "list, or comic-fmv --brief's captured stdout"
        )

    if not isinstance(rows, list):
        raise AddBatchError('brief input "rows"/"brief" value must be a list')

    by_item_id = _index_rows_by_item_id(rows, singular="brief row", plural="brief rows")
    return list(by_item_id.values())


@dataclass
class BuildBatchResult:
    rows: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)   # {"item_id","reason"}
    unlinked: list[dict] = field(default_factory=list)  # {"item_id","reason"}


def build_batch_rows(
    brief_rows: list[dict],
    working_list: list[dict],
    overrides: dict[str, dict] | None = None,
) -> BuildBatchResult:
    """Deterministically assemble `gixen add-batch` rows (BUI-435) from the
    three sources /comic:buy's Step 5 used to hand-merge in context:

      - `brief_rows` — comic-fmv --brief output (see `parse_brief_rows`):
        one dict per item_id with {item_id, comic_id, fmv_id, max_bid,
        flag_reason, confidence}.
      - `working_list` — the buy-flow working list, one dict per surviving
        comic: {item_id, title?, grade?, listing_type?/type?, seller?,
        seller_grade?, photo_grade?, group?, end_date_iso?}. `grade`/
        `seller_grade`/`photo_grade` may be numeric or a CGC letter grade
        (e.g. "NM-"). `group` here is the Step 2 bid-group-candidate default.
        A row whose `listing_type`/`type` is "BIN" (case-insensitive) is
        skipped entirely — Gixen is for auctions only. `title` (BUI-506),
        when present, is carried straight into the output row unchanged and
        purely for display — it lets `add-batch` show the comic's name in
        its human table and JSON summary instead of a bare item_id, closing
        the /comic:buy Step 5 orchestrator's old in-context "reformat with
        the comic names ... joined by item_id" pass. Absent `title` is fully
        backward-compatible: the output row simply omits the key, exactly as
        it did before this field existed. `end_date_iso` (BUI-567), when
        present, is likewise carried straight through unchanged — it is what
        lets `add-batch`'s stale-listing guard (`add_one_row` /
        `_check_end_date_not_past`) actually see an end time for a row built
        this way; absent `end_date_iso` is fully backward-compatible (the
        guard simply doesn't fire for that row, same as before this field
        existed).
      - `overrides` — optional {item_id: {"max_bid": ..., "group": ...,
        "skip": bool}}, the Step 4 user-approval gate's per-row overrides.
        A present, non-null `max_bid`/`group` here always wins over the
        brief/working-list default; `skip: true` drops that item_id from
        the batch entirely (and from every other check below, including the
        "must have a matching brief row" check).

    Never drops `comic_id` silently (PER-140): a working-list item_id with
    no matching brief row is a hard AddBatchError unless overridden `skip`.
    A brief row whose `comic_id` is null (FMV upsert skipped, e.g. n=0)
    still lands the bid — `comic_id`/`grade` are simply omitted from that
    row (matching the existing add/add-batch contract: FMV linking only
    fires when both are present) — and it is reported in `.unlinked`, never
    silently.

    A needs-manual row (`flag_reason` set) with no override `max_bid` and no
    `skip` is a hard AddBatchError, whatever the brief `max_bid` says. A null
    one leaves no honest number to bid. A non-null one is the BUI-1028
    ceiling cap on a still-refused row, which is bid only when the user
    approves that number for that book (BUI-1567).

    Raises AddBatchError for any structurally invalid input: a working-list
    row (or override) missing/duplicating `item_id`, an override key that
    doesn't match any working-list row, or an unresolvable max_bid/group/
    grade value.
    """
    overrides = overrides or {}
    if not isinstance(overrides, dict):
        raise AddBatchError(f"overrides must be a JSON object keyed by item_id: {overrides!r}")
    for item_id, ov in overrides.items():
        if not isinstance(ov, dict):
            raise AddBatchError(
                f"override for item_id {item_id!r} must be a JSON object: {ov!r}"
            )

    if not isinstance(brief_rows, list):
        raise AddBatchError(f"brief_rows must be a list of row objects: {brief_rows!r}")
    if not isinstance(working_list, list):
        raise AddBatchError(f"working_list must be a list of row objects: {working_list!r}")

    brief_by_item = _index_rows_by_item_id(brief_rows, singular="brief row", plural="brief rows")
    working_by_item = _index_rows_by_item_id(
        working_list, singular="working-list row", plural="working list"
    )
    working_item_ids = set(working_by_item.keys())

    unknown_overrides = set(overrides) - working_item_ids
    if unknown_overrides:
        raise AddBatchError(
            "override(s) reference item_id(s) not present in the working "
            f"list: {sorted(unknown_overrides)}"
        )

    result = BuildBatchResult()

    for row in working_list:
        item_id = row["item_id"]
        row_overrides = overrides.get(item_id) or {}

        if row_overrides.get("skip"):
            result.skipped.append({"item_id": item_id, "reason": "user_skip"})
            continue

        if _is_bin_listing(row):
            result.skipped.append({"item_id": item_id, "reason": "bin"})
            continue

        brief_row = brief_by_item.get(item_id)
        if brief_row is None:
            raise AddBatchError(
                f"item_id {item_id!r} has no matching comic-fmv --brief row "
                "(never priced) — pass an override with skip=true if this "
                "row is intentionally excluded; never omit it silently"
            )

        try:
            max_bid = _resolve_max_bid(brief_row, row_overrides)
            group = _resolve_group(row, row_overrides)
            grade = _coerce_grade_value(row.get("grade"), "grade")
            seller_grade = _coerce_grade_value(row.get("seller_grade"), "seller_grade")
            photo_grade = _coerce_grade_value(row.get("photo_grade"), "photo_grade")
            # BUI-926 (U4): certifier/cert_number/label — validated with the
            # same vocabulary `add_one_row` enforces, so a bad working-list
            # row fails loudly at build time rather than producing a
            # rows.json that fails every row later.
            certifier = row.get("certifier")
            if certifier is not None:
                if not isinstance(certifier, str) or certifier.strip().lower() not in (
                    "none", "cgc", "cbcs", "other",
                ):
                    raise _RowValidationError(
                        f"invalid certifier: {certifier!r} (must be one of "
                        "none/cgc/cbcs/other)"
                    )
                certifier = certifier.strip().lower()
            cert_number = row.get("cert_number")
            if cert_number is not None and not isinstance(cert_number, str):
                cert_number = str(cert_number)
            label = row.get("label")
            grade_confidence = _optional_grade_confidence(row)
        except _RowValidationError as e:
            raise AddBatchError(f"item_id {item_id!r}: {e}") from None

        flag_reason = brief_row.get("flag_reason")
        if flag_reason and row_overrides.get("max_bid") is None and max_bid is not None:
            raise AddBatchError(
                f"item_id {item_id!r} is needs-manual (flag_reason="
                f"{flag_reason!r}) with a ceiling cap of ${max_bid:g} and no "
                "override max_bid or skip — approve a number (override.max_bid, "
                f"{max_bid:g} to accept the cap) or skip it explicitly "
                "(override.skip); a refused row is never bid without approval"
            )

        if max_bid is None:
            raise AddBatchError(
                f"item_id {item_id!r} is needs-manual (flag_reason="
                f"{brief_row.get('flag_reason')!r}) with no override max_bid "
                "and no skip — hand-price it (override.max_bid) or skip it "
                "explicitly (override.skip); a needs-manual row is never "
                "auto-priced"
            )

        out_row: dict[str, Any] = {"item_id": item_id, "max_bid": max_bid}

        title = row.get("title")
        if title is not None:
            out_row["title"] = title

        # BUI-567: passthrough only — never validated/parsed here. The
        # actual stale-listing rejection happens later, in add_one_row via
        # _check_end_date_not_past, so a malformed value from a working-list
        # row surfaces as that row's FAILED result (with the real network
        # call still skipped), not as a build-batch-time AddBatchError.
        end_date_iso = row.get("end_date_iso")
        if end_date_iso is not None:
            out_row["end_date_iso"] = end_date_iso

        comic_id = brief_row.get("comic_id")
        if comic_id is not None:
            out_row["comic_id"] = comic_id
            if grade is not None:
                out_row["grade"] = grade
        else:
            result.unlinked.append({"item_id": item_id, "reason": "comic_id_null"})

        # BUI-711: `is not None`, not truthy — a resolved 0 (explicit
        # un-group) must still be emitted. Nothing resolved (None) omits
        # the key, so add_one_row's own None-passthrough (BUI-708) leaves
        # an existing group unchanged on upsert.
        if group is not None:
            out_row["group"] = group

        seller = row.get("seller")
        if seller is not None:
            out_row["seller"] = seller
        if seller_grade is not None:
            out_row["seller_grade"] = seller_grade
        if photo_grade is not None:
            out_row["photo_grade"] = photo_grade
        # BUI-1266: a slab takes no photo haircut, so a certified row drops it.
        if grade_confidence is not None and certifier in (None, "none"):
            out_row["grade_confidence"] = grade_confidence

        # BUI-926 (U4): certified identity — copied onto the row when the
        # working-list entry carried it, independent of the comic_id/grade
        # linking gate above (a certifier/cert_number describes the physical
        # book, not whether it resolved to a comic_id).
        if certifier is not None:
            out_row["certifier"] = certifier
        if cert_number is not None:
            out_row["cert_number"] = cert_number
        if label is not None:
            out_row["label"] = label

        result.rows.append(out_row)

    return result
