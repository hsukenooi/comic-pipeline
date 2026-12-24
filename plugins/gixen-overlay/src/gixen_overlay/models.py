"""Pydantic models for comic overlay API endpoints."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from gixen_overlay.db import (
    COMP_PAGE_QUALITIES,
    COMP_PAGE_QUALITY_UNKNOWN,
    COMPS_EXCLUSION_CODES,
    COMPS_EXCLUSION_POOLS,
    COMPS_POOLS,
    COMPS_PROVENANCES,
    COMPS_RESTAMP_FIELDS,
    FMV_BID_TIERS,
    FMV_CERTIFIER_NONE,
    FMV_CERTIFIERS,
    FMV_LABEL_UNIVERSAL,
    FMV_LABELS,
    FMV_PRICING_BASES,
    FMV_PROPOSAL_DECISIONS,
    FMV_PROPOSAL_PATHS,
    FMV_PROPOSAL_SOURCES,
    FMV_PROVENANCES,
)

# Every needs_manual reason `comic-fmv` may post as `fmv_flag_reason` (BUI-593).
#
# This is a CROSS-PACKAGE CONTRACT with `apps/fmv/src/fmv_runner.py`, which is
# the sole producer of these values. There is no import edge to enforce it:
# apps/fmv is not a workspace member and reaches the server over HTTP, so a
# producer-side addition cannot fail to compile here — it fails at runtime with
# a 422 that discards the ENTIRE upsert, not just the flag.
#
# That is exactly how BUI-588 broke: it added `variant_dropped` on the producer
# side and to every doc (comic/verify.md, comic/buy.md, comic/fmv.md,
# fmv-math-spec.md) but not here, making every variant-dropped book unpriceable
# — inverting the intent of the mark, which exists to surface such books for
# hand-pricing rather than to block them.
#
# `tests/test_flag_reason_contract.py` is the canary. Anything added to
# `forced_flag_reason=` in fmv_runner must be added here in the same commit.
#
# BUI-925 adds ten more, in three groups. The first nine are the graded
# pricing mode's own refusals (plan U3/U7): a certified book whose LABEL or
# CERTIFIER puts it outside the priceable market
# (`label_signature_series`/`label_qualified`/`label_restored`/
# `label_conserved`/`certifier_other`), one with no slab comps at its
# certifier at all (`no_certifier_pool`), and the three ladder refusals
# (`ladder_too_thin`/`ladder_non_monotone`/`outside_ladder`) — a slab is
# priced off neighbouring grade rungs, so too few rungs, a non-monotone
# neighbourhood, or a target outside the observed ladder each mean "there is
# no honest number here", exactly like `too_sparse` does on the raw path.
# The tenth, `graded_mode_unavailable` (BUI-928), is the interim short-
# circuit: until the graded mode ships, `comic-fmv` marks every certified row
# needs_manual with that reason rather than pricing a slab off the raw
# market. It is accepted here even though today's producer never POSTs it
# (the row is short-circuited before any upsert) — the whole failure mode
# this vocabulary guards against is a producer-side reason the validator
# rejects, and a 422 discards the ENTIRE upsert.
FMV_FLAG_REASONS = (
    "one_sided", "too_wide", "too_sparse", "variant_dropped",
    "label_signature_series", "label_qualified", "label_restored",
    "label_conserved", "certifier_other", "no_certifier_pool",
    "ladder_too_thin", "ladder_non_monotone", "outside_ladder",
    "graded_mode_unavailable",
)


# ---------------------------------------------------------------------------
# BUI-925: the price identity's certifier/label, shared by every request model
# that names a grade.
#
# `comic_id + grade` stopped being the whole key of an `fmv` row in BUI-924 —
# `(comic_id, grade, certifier, label)` is. Every model below that names a
# grade therefore has to name the other two components too, or it addresses
# "either row" once a slab price sits beside a raw one at the same grade.
#
# ABSENT MEANS RAW, never "any". That is the fail-closed direction and it is
# the entire point: every client that predates the column — and every hand-
# rolled curl — was written when `fmv` held raw prices only, so a request that
# does not name a certifier is asking about the raw market whether it knows it
# or not. Handing one of them a CGC slab's band would set a raw bid cap off a
# slab market, several times the right number.
#
# One helper pair rather than five copied validator bodies: the failure this
# is protecting is a vocabulary that drifts between the models, so there is
# exactly one place to change.
def _coerce_vocabulary(
    value: Any, vocabulary: tuple[str, ...], default: str, field: str
) -> str:
    """Normalize one closed-vocabulary identity field, in `mode="before"`.

    Absent, null and empty all mean the DEFAULT sentinel; anything else must
    be in the vocabulary. A non-string is rejected as a ValueError (a 422)
    rather than being allowed to raise `AttributeError` out of `.strip()`,
    which pydantic would surface as a 500 — a malformed payload must never be
    a server error on the money path.
    """
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{field} must be one of: " + ", ".join(vocabulary))
    if value.strip() == "":
        return default
    if value not in vocabulary:
        raise ValueError(f"{field} must be one of: " + ", ".join(vocabulary))
    return value


def _coerce_certifier(v: Any) -> str:
    """Normalize a request's certifier: absent/empty -> 'none', else validate."""
    return _coerce_vocabulary(v, FMV_CERTIFIERS, FMV_CERTIFIER_NONE, "certifier")


def _coerce_label(v: Any) -> str:
    """Normalize a request's label: absent/empty -> 'universal', else validate."""
    return _coerce_vocabulary(v, FMV_LABELS, FMV_LABEL_UNIVERSAL, "label")


def _coerce_page_quality(v: Any) -> str:
    """Normalize a comp's page quality: absent/empty -> 'unknown'."""
    return _coerce_vocabulary(
        v, COMP_PAGE_QUALITIES, COMP_PAGE_QUALITY_UNKNOWN, "page_quality"
    )


class UpsertComicRequest(BaseModel):
    title: str
    issue: str
    year: int | None = None
    variant: str | None = None
    grade: float | None = None
    fmv_low: float | None = None
    fmv_high: float | None = None
    fmv_comps: int | None = None
    fmv_confidence: str | None = None
    fmv_notes: str | None = None
    fmv_flag_reason: str | None = None
    # BUI-712: the BUI-522 ungraded-market anchor (median + raw-copy count off
    # the grade-less comps build_pool drops) as structured fields, posted
    # ALONGSIDE (not instead of) the `ungraded_anchor=$X (nN raw)` fmv_notes
    # token fmv_runner._build_notes already writes — the notes token stays a
    # human-readable trace, these are the machine-readable source of truth for
    # the /comics dashboard. Same cross-package-contract shape as
    # FMV_FLAG_REASONS above: fmv_runner is the sole producer, so a field added
    # here must land in the same commit as its fmv_runner.py counterpart.
    fmv_ungraded_anchor: float | None = None
    fmv_ungraded_anchor_n: int | None = None
    # BUI-769: how this row's number was arrived at — 'hand' for an operator's
    # own priced band, 'machine' for `comic-fmv`'s pooled answer. The durable
    # replacement for claiming provenance in the `fmv_notes` PREFIX, which
    # fails open to any reword. Omitting it is SAFE and means "no claim": the
    # upsert leaves whatever the row already carries (see upsert_fmv), so a
    # caller that has never heard of this field cannot strip a hand claim.
    #
    # Unlike fmv_flag_reason/fmv_ungraded_anchor above, fmv_runner is NOT the
    # sole producer — an operator hand-pricing a row posts `"hand"` here by
    # hand, which is the entire point (provenance is claimed, not inferred;
    # see CONCEPTS.md). What the closed vocabulary buys over the old prefix is
    # that a mistyped claim now 422s loudly instead of silently failing open.
    fmv_provenance: str | None = None
    # BUI-925: the other two components of the `fmv` row identity (BUI-924),
    # UNPREFIXED to match what `GET /api/comics` serves back. Omitted means
    # the RAW row ('none'/'universal') — see `_coerce_certifier` above for why
    # absent is a sentinel here and not "any".
    certifier: str = FMV_CERTIFIER_NONE
    label: str = FMV_LABEL_UNIVERSAL
    # BUI-925: how the number was arrived at. The vocabulary is
    # FMV_PRICING_BASES and only FMV_PRICING_BASES — naming the values a
    # second time here is how the two lists drift, and BUI-952 added one.
    # Optional and NOT defaulted here: omitting it means
    # "derive it", and `upsert_fmv` derives it from the notes tokens on every
    # upsert (`derive_pricing_basis`), which is what keeps a raw row posted by
    # an older `comic-fmv` during the server-first deploy window carrying its
    # haircut. Defaulting it to 'direct' here would instead assert a claim the
    # caller never made, and 'direct' is precisely the value that means "no
    # haircut" — the expensive direction.
    pricing_basis: str | None = None
    # BUI-1028: the bid cap of a refused raw row. Only valid alongside
    # `fmv_flag_reason` and `pricing_basis='ceiling'`, with no fmv_low/high —
    # see `upsert_fmv` for why it is its own column and not a price.
    fmv_ceiling_cap: float | None = None
    # BUI-1219: the raw direct pool's median and five-tier bid tier, the
    # inputs to the median-anchored bid cap. Sent together, on a priced,
    # unflagged row only; see `upsert_fmv` for the ON CONFLICT treatment.
    fmv_median: float | None = None
    fmv_bid_tier: str | None = None
    # BUI-1242: a slab row's pre-widening band top, the basis its max_bid
    # rides (`fmv_high` is the widened published band). Priced, unflagged,
    # certified rows only, never above `fmv_high`.
    fmv_bid_high: float | None = None
    locg_id: int | None = None
    locg_variant_id: int | None = None

    @field_validator("fmv_confidence")
    @classmethod
    def validate_confidence(cls, v: str | None) -> str | None:
        if v is not None and v not in ("high", "medium", "low"):
            raise ValueError("fmv_confidence must be high, medium, or low")
        return v

    @field_validator("fmv_flag_reason")
    @classmethod
    def validate_flag_reason(cls, v: str | None) -> str | None:
        # BUI-132: the BUI-86 needs_manual reasons. Empty string is normalized
        # to None (no flag) so callers can post "" to mean "not flagged".
        if v is not None and v.strip() == "":
            return None
        if v is not None and v not in FMV_FLAG_REASONS:
            raise ValueError(
                "fmv_flag_reason must be one of: " + ", ".join(FMV_FLAG_REASONS)
            )
        return v

    @field_validator("fmv_provenance")
    @classmethod
    def validate_provenance(cls, v: str | None) -> str | None:
        # BUI-769. Empty string normalizes to None (no claim), mirroring
        # validate_flag_reason. Anything else outside the vocabulary is a
        # LOUD failure, not a silent pass-through: the whole defect being
        # fixed is a provenance claim that could be misspelled into
        # invisibility, so `"Hand"`, `"hand-priced"` and `"OVERRIDE"` must all
        # 422 rather than be stored as an unreadable claim. (The row is still
        # protected while the operator re-posts — the 422 discards the whole
        # upsert, so nothing is overwritten either.)
        if v is not None and v.strip() == "":
            return None
        if v is not None and v not in FMV_PROVENANCES:
            raise ValueError(
                "fmv_provenance must be one of: " + ", ".join(FMV_PROVENANCES)
            )
        return v

    @field_validator("certifier", mode="before")
    @classmethod
    def validate_certifier(cls, v: Any) -> str:
        return _coerce_certifier(v)

    @field_validator("label", mode="before")
    @classmethod
    def validate_label(cls, v: Any) -> str:
        return _coerce_label(v)

    @field_validator("pricing_basis")
    @classmethod
    def validate_pricing_basis(cls, v: str | None) -> str | None:
        # Empty string normalizes to None ("derive it"), mirroring
        # validate_flag_reason/validate_provenance. Anything else outside the
        # vocabulary 422s loudly rather than being stored as an unreadable
        # claim — the same reasoning as fmv_provenance, and here it also
        # protects a CHECK constraint from an IntegrityError five frames down.
        if v is not None and v.strip() == "":
            return None
        if v is not None and v not in FMV_PRICING_BASES:
            raise ValueError(
                "pricing_basis must be one of: " + ", ".join(FMV_PRICING_BASES)
            )
        return v

    @model_validator(mode="after")
    def validate_ceiling_cap_shape(self) -> "UpsertComicRequest":
        # BUI-1028: a ceiling cap is the bid cap of a REFUSED row, so the
        # three fields that make one must arrive together, with no price
        # beside it. Rejecting here (422) rather than in `upsert_fmv` keeps a
        # malformed write a loud client error instead of a 500 from the db
        # layer, and discards the WHOLE upsert the way every other validator
        # here does.
        cap, basis = self.fmv_ceiling_cap, self.pricing_basis
        if cap is None and basis != "ceiling":
            return self
        if cap is None or basis != "ceiling":
            raise ValueError(
                "fmv_ceiling_cap and pricing_basis='ceiling' must be sent "
                "together")
        if not cap > 0:
            raise ValueError("fmv_ceiling_cap must be positive")
        if not self.fmv_flag_reason:
            raise ValueError("fmv_ceiling_cap requires fmv_flag_reason")
        if self.fmv_low is not None or self.fmv_high is not None:
            raise ValueError(
                "fmv_ceiling_cap cannot be sent with fmv_low/fmv_high")
        return self

    @model_validator(mode="after")
    def validate_median_bid_tier_shape(self) -> "UpsertComicRequest":
        # BUI-1219: mirrors `upsert_fmv`'s guard as a 422 (not a 500 from the
        # db layer). The pair rides only on a priced, unflagged RAW row; the
        # pricing-basis half of the raw-direct rule is checked in `upsert_fmv`
        # because the basis may be derived there from the notes.
        if self.fmv_bid_tier is not None and self.fmv_bid_tier.strip() == "":
            self.fmv_bid_tier = None
        median, tier = self.fmv_median, self.fmv_bid_tier
        if median is None and tier is None:
            return self
        if median is None or tier is None:
            raise ValueError("fmv_median and fmv_bid_tier must be sent together")
        if not median >= 0:
            raise ValueError("fmv_median must be >= 0")
        if tier not in FMV_BID_TIERS:
            raise ValueError(
                "fmv_bid_tier must be one of: " + ", ".join(FMV_BID_TIERS))
        if (self.fmv_low is None or self.fmv_high is None
                or self.fmv_flag_reason):
            raise ValueError(
                "fmv_median/fmv_bid_tier require a priced, unflagged row")
        if self.certifier != FMV_CERTIFIER_NONE:
            raise ValueError("fmv_median/fmv_bid_tier are raw-row only")
        return self

    @model_validator(mode="after")
    def validate_bid_high_shape(self) -> "UpsertComicRequest":
        # BUI-1242: mirrors `upsert_fmv`'s guard as a 422.
        bid_high = self.fmv_bid_high
        if bid_high is None:
            return self
        if not bid_high >= 0:
            raise ValueError("fmv_bid_high must be >= 0")
        if (self.fmv_low is None or self.fmv_high is None
                or self.fmv_flag_reason):
            raise ValueError("fmv_bid_high requires a priced, unflagged row")
        if self.certifier == FMV_CERTIFIER_NONE:
            raise ValueError("fmv_bid_high is slab-row only")
        if bid_high > self.fmv_high:
            raise ValueError("fmv_bid_high cannot exceed fmv_high")
        return self


class LocgLinkRequest(BaseModel):
    locg_id: int
    locg_variant_id: int | None = None
    issue: str | None = None  # if set, target a specific issue within a lot
    year: int | None = None  # BUI-715: cover year for the auto-created lot issue;
    # falls back to the bid's primary comic's year when omitted (unchanged
    # behavior for existing callers) — lets a caller that already knows the
    # year for the *other* issue in a lot supply it even when the primary
    # book on the bid is itself still yearless.


class LinkFmvRequest(BaseModel):
    """Inputs for POST /api/bids/{item_id}/link-fmv.

    Three resolution strategies, tried in order: `comic_id` (internal DB id),
    `locg_id`, then `(series, issue, [year])`. `grade` is always required —
    each strategy narrows by grade. At least one of comic_id/locg_id/series
    must be provided.

    BUI-925: every one of those three strategies narrows by
    `(certifier, label)` too. Without it, a link-fmv for a CBCS 9.8 would
    happily return the CGC 9.8 row sitting beside it — the bid cap would then
    come from a different market than the book being bought. Omitted means
    the raw row; a caller that wants a slab has to name it, and gets a 404
    (never a neighbouring row) when that exact identity is not priced.
    """

    grade: float
    comic_id: int | None = None
    locg_id: int | None = None
    series: str | None = None
    issue: str | None = None
    year: int | None = None
    certifier: str = FMV_CERTIFIER_NONE
    label: str = FMV_LABEL_UNIVERSAL
    # BUI-1047: `item_id` repeats across bids rows (re-adds, tombstones) and
    # the path alone resolves to the NEWEST row. Naming `bid_id` (a bids.id
    # that must belong to the path's item_id) targets an older row, mirroring
    # `UnlinkFmvRequest.bid_id`. Omitted keeps the newest-row behavior.
    bid_id: int | None = None

    @field_validator("certifier", mode="before")
    @classmethod
    def validate_certifier(cls, v: Any) -> str:
        return _coerce_certifier(v)

    @field_validator("label", mode="before")
    @classmethod
    def validate_label(cls, v: Any) -> str:
        return _coerce_label(v)


class VerifyItem(BaseModel):
    """One entry of a working list, as fed to POST /api/comics/verify.

    BUI-925: `certifier`/`label` make verify key on the FULL price identity.
    Without them a raw `fmv` row wrongly linked to a CGC bid verifies
    `fully_linked` — the one verdict that tells the buy flow "this bid's cap
    is backed by a real price for this book", when it is backed by a price
    for a different one. Omitted means raw, so an old client's payload
    behaves exactly as before.
    """

    item_id: str
    grade: float | None = None
    locg_id: int | None = None
    certifier: str = FMV_CERTIFIER_NONE
    label: str = FMV_LABEL_UNIVERSAL

    @field_validator("certifier", mode="before")
    @classmethod
    def validate_certifier(cls, v: Any) -> str:
        return _coerce_certifier(v)

    @field_validator("label", mode="before")
    @classmethod
    def validate_label(cls, v: Any) -> str:
        return _coerce_label(v)


class VerifyRequest(BaseModel):
    items: list[VerifyItem]


# BUI-1497: == locg.commands.WISH_TIERS (pinned by test_wish_tiers.py).
WishTier = Literal["fill_in", "want", "must_have"]


class WishTierUpdate(BaseModel):
    """One wish-list entry's new tier. ``series_name`` is needed only when two
    entries share a name."""

    name: str
    tier: WishTier
    series_name: str | None = None

    @field_validator("name")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("name must be non-empty")
        return v


class WishTierRequest(BaseModel):
    """POST /api/comics/wish-list/tier (BUI-1497)."""

    items: list[WishTierUpdate] = Field(min_length=1)


class WishRenameSeriesRequest(BaseModel):
    """POST /api/comics/wish-list/rename-series (BUI-1623).

    ``name`` and ``series_name`` (the current series) match exactly.
    """

    name: str
    series_name: str
    new_series_name: str
    dry_run: bool = False


class WishFillDetailsRequest(BaseModel):
    """POST /api/comics/wish-list/fill-details (BUI-1633).

    ``store_dates`` maps a wish's exact name to Metron's store date for it.
    """

    store_dates: dict[str, str] = Field(default_factory=dict)
    dry_run: bool = True


class WishRestoreRequest(BaseModel):
    """POST /api/comics/wish-list/restore (BUI-1624)."""

    name: str
    series_name: str | None = None


class WishListAddRequest(BaseModel):
    """POST /api/comics/wish-list — append one issue to the wish-list (BUI-92).

    ``force`` (BUI-130) bypasses the already-owned guard. By default the endpoint
    rejects a title already in the collection with 409, because wish-listing an
    owned book is the BUI-122 data-loss trigger; ``force=true`` is the escape
    hatch for the rare intentional case (a different printing/variant).

    ``year`` (BUI-184) is the **per-issue cover year** of the book being
    wish-listed (e.g. 1968 for ``"The Mighty Thor #154"``). Supplying it lets the
    owned-guard's year-gated masthead fallback catch a book stored under its base
    masthead (an owned ``"Thor #154"``). It is OPTIONAL and defaults to omitted —
    when absent, the guard behaves exactly as before. CRITICAL (BUI-129): pass the
    issue's *cover* year, never a series START year (``year_began``), or the
    matcher's per-issue year gate falsely reports owned mid-run issues as
    not-owned and the guard fails open.

    BUI-387: ``year`` is now also PERSISTED on the created wish entry (a separate
    ``year`` field), not only consumed by the add-time owned-guard. The stored
    Cover Year lets the later conflicts audit year-scope this wish so a vintage
    want stops re-flagging against an owned modern volume on every audit. Same
    BUI-129 rule: it must be the issue's cover year, never ``year_began``.
    """

    title: str
    force: bool = False
    year: str | None = None
    tier: WishTier | None = None  # BUI-1497: absent reads as fill_in
    # BUI-1633: Metron's store_date for the issue. Saved as the release date only
    # when it is known to match the site's.
    store_date: str | None = None

    @field_validator("title")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("title must be non-empty")
        return v


class WishListAddBatchRequest(BaseModel):
    """POST /api/comics/wish-list/batch (BUI-447).

    A list of ``{title, year?, force?}`` entries — reuses ``WishListAddRequest``
    directly as the per-item shape (identical fields, identical non-empty-title
    validator) rather than minting a parallel model, so a batch item validates
    byte-for-byte the same way a standalone add does. Eliminates the per-issue
    HTTP fan-out ``/comic:wishlist-add`` Step 5 used to do (a 40-issue run was
    40 sequential ``POST /api/comics/wish-list`` calls).

    Each item is added via the exact same owned-guard + ``cmd_wish_list_add``
    idempotency path the single-item endpoint uses — see
    ``api_wish_list_add_batch`` in routes.py. The owned-guard (BUI-130/BUI-122)
    runs PER ITEM and is never bypassed by another item's ``force`` flag.
    """

    items: list[WishListAddRequest]

    @field_validator("items")
    @classmethod
    def _non_empty(cls, v: list[WishListAddRequest]) -> list[WishListAddRequest]:
        if not v:
            raise ValueError("items must be a non-empty list")
        return v


class CollectionCheckItem(BaseModel):
    """One (series, issue, [year], [variant]) pair for the batch check.

    Mirrors the query params of the single-item `GET
    /api/comics/collection/check`. ``year`` is the issue's **cover year**
    (never a series start year — the BUI-129 trap); it is gated on
    ``release_date.startswith(year)`` and is optional.
    """

    series: str
    issue: str
    year: str | None = None
    variant: str | None = None

    @field_validator("series", "issue")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("series and issue must be non-empty")
        return v


class CollectionCheckBatchRequest(BaseModel):
    """POST /api/comics/collection/check/batch (BUI-204).

    A list of (series, issue, year?, variant?) pairs checked in one call,
    eliminating the per-issue HTTP fan-out `/comic:wishlist-add` used to do.
    Each item is verified with the exact same matcher the single-item endpoint
    uses, and the per-item result shape is identical (R11 preserved: an
    un-imported store fails the whole call rather than reporting every item
    'not owned').
    """

    items: list[CollectionCheckItem]


class SeriesNameResolveRequest(BaseModel):
    """POST /api/comics/collection/series-names/resolve (BUI-449).

    Takes one or more query series names (e.g. Metron's "Uncanny X-Men
    (Vol. 1)") and reconciles each to the LOCG catalog spelling, or a "no
    confident match" verdict — the matcher-owned replacement for a caller
    pulling the FULL catalog series-name array (`GET
    /api/comics/collection/series-names`) into model context and hand-rolling
    its own normalized/fuzzy matching (the BUI-353-class duplication that
    `/comic:collection-check` Pattern C and `/comic:wishlist-add` Step 3 each
    did independently).
    """

    names: list[str]

    @field_validator("names")
    @classmethod
    def _non_empty(cls, v: list[str]) -> list[str]:
        if not v or not all(isinstance(n, str) and n.strip() for n in v):
            raise ValueError("names must be a non-empty list of non-empty strings")
        return v


class SellerScanSeenRequest(BaseModel):
    """POST /api/comics/seller-scan/seen — mark item_ids as already surfaced (BUI-113)."""

    item_ids: list[str]
    seller: str | None = None


class RecordWinCommitRequest(BaseModel):
    """POST /api/comics/collection/record-win/commit — merge + record +
    mark-seen + status in one atomic call (BUI-428).

    ``wins`` and ``resolved_reviews`` are the exact same two lists
    /comic:collection-add used to hand-merge inline (`gixen record-win-prep`'s
    ``wins`` output plus Step 2's user-resolved ``needs_review`` entries) —
    the skill documented that an earlier draft of that inline ``a + b``
    silently dropped resolved rows. The endpoint concatenates them itself so
    the merge, and the item_id set later marked seen, can never drift from
    what actually gets submitted to `cmd_collection_record_win`. Both default
    to an empty list so a call with nothing new (everything already seen, or
    nothing resolved in review) can omit either key and still get a fresh
    status read back.

    Each entry in either list is an untyped dict (deliberately — see
    ``cmd_collection_record_win``'s docstring for the shape), so BUI-927
    (U5)'s optional ``grade``/``certifier``/``cert_number`` keys need no
    schema change here: they pass through ``merged_wins`` to
    ``cmd_collection_record_win`` exactly like every other key already does.
    """

    wins: list[dict] = Field(default_factory=list)
    resolved_reviews: list[dict] = Field(default_factory=list)


class EraEvidenceItem(BaseModel):
    """One null-year win to era-check (BUI-498). Only the identity fields the
    server needs to resolve the volume + look up the issue on Metron — the
    same shape ``record_win_prep`` already carries per win. ``item_id`` is
    echoed back so the client can map verdicts, ``edition`` re-attaches the
    Annual/Treasury qualifier ``comic-identify`` strips (BUI-426) so the
    resolver keys off the same series text the record-win commit will."""

    item_id: str | None = None
    series: str | None = None
    issue: str | None = None
    edition: str | None = None


class EraEvidenceRequest(BaseModel):
    """POST /api/comics/collection/record-win/era-evidence — per-null-year-win
    era confirmation for the BUI-498 auto-record gate (see
    ``cmd_collection_record_win_era_evidence``). Provider-neutral name.

    ``wins`` defaults to empty so a call with nothing to check is a no-op that
    returns ``{"results": []}``. Every input win maps to one result; the client
    treats any win absent from ``results`` as HOLD (fail closed)."""

    wins: list[EraEvidenceItem] = Field(default_factory=list)


class CollectionRestoreRequest(BaseModel):
    """POST /api/comics/collection/restore — restore the collection store
    from a named backup (BUI-433).

    ``backup_path`` must be a path this server itself returned from
    ``POST /api/comics/collection/backup`` — the route handler validates it
    resolves to a subdirectory of the server's backups root before touching
    the filesystem, refusing anything else with 422 (never trust a client-
    supplied filesystem path verbatim).
    """

    backup_path: str

    @field_validator("backup_path")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("backup_path must be a non-empty string")
        return v.strip()


class CollectionRemediateDeleteRequest(BaseModel):
    """POST /api/comics/collection/remediate/delete (BUI-427).

    Matcher-**bypassing** deletion by STABLE IDENTITY only — this never routes
    through ``cmd_collection_check``'s masthead-alias / X-Men-split /
    leading-article normalization, which is exactly what can't disambiguate a
    volume-mis-filed row (the reason this endpoint exists — see BUI-424, whose
    remediation had to hand-roll a one-off script keyed on ``gixen_item_id``
    because the BUI-254 ``DELETE /api/comics/collection`` endpoint's matcher
    either targeted the wrong row or refused the deletion outright).

    Supply EXACTLY ONE identity:

      - ``gixen_item_id`` — the row's own stable id, stamped at record-win
        time (the BUI-367 dedup key).
      - ``full_title`` (+ optionally ``release_date``, ``source``) — an exact
        field match on all three. A field you omit is matched against a
        null/empty value on the row, never wildcarded. ``source``
        (``"agent_win"`` vs ``"locg_export"``, etc.) is what disambiguates the
        BUI-424 "duplicate-twin" case, where a buggy win row and a clean
        re-resolution share the same ``full_title`` + ``release_date``.

    ``series_name`` (BUI-1623) optionally narrows either identity to rows with
    exactly that series, volume label included, for two rows that differ only
    there. Omitted, any series matches.

    Same copies-owned semantics as BUI-254: a row with ``in_collection > 1``
    is decremented, a single-copy row is removed outright. ``dry_run=true``
    previews the exact op without mutating.
    """

    gixen_item_id: str | None = None
    full_title: str | None = None
    release_date: str | None = None
    source: str | None = None
    series_name: str | None = None
    dry_run: bool = False


class CollectionRemediateSetCopiesRequest(BaseModel):
    """POST /api/comics/collection/remediate/set-copies (BUI-427).

    Sets (or adjusts) ``in_collection`` — the copies-owned count
    (BUI-249/250/251) — on ONE row located by the same STABLE IDENTITY
    ``CollectionRemediateDeleteRequest`` uses (never the fuzzy check-matcher;
    see that model's docstring for the two identity modes).

    Supply EXACTLY ONE of:

      - ``in_collection`` — an explicit absolute value (must be ``>= 0``).
      - ``delta`` — a signed adjustment relative to the row's CURRENT count;
        refused (never clamped) if it would take the count below 0.

    Unlike remediate/delete, this NEVER removes the row even when the result
    is 0 — ``in_collection == 0`` is itself a valid tracked-but-not-owned
    state (a wish/pull-list row per BUI-249/250/251), distinct from row
    absence. Pair with remediate/delete to actually remove a mis-filed row.

    ``dry_run=true`` previews the exact op without mutating.
    """

    gixen_item_id: str | None = None
    full_title: str | None = None
    release_date: str | None = None
    source: str | None = None
    in_collection: int | None = None
    delta: int | None = None
    dry_run: bool = False


class _QuarantineIdentityRequest(BaseModel):
    """The row-naming half both BUI-648 quarantine endpoints share.

    Names ONE row by the store's own identity tuple —
    ``(publisher_name, series_name, full_title, release_date)`` — and exactly
    one row must match; two matches is refused before any write. An omitted
    field matches a null/empty field on the row, never a wildcard.

    Deliberately NOT keyed on ``gixen_item_id``: a lot or run bought together
    shares one across every issue in it (BUI-500), so it names a purchase, not
    a book. And deliberately not routed through the check-matcher, whose
    masthead-alias / X-Men-split / cross-volume normalization makes it the
    wrong tool for naming ONE row (the same reasoning as
    ``CollectionRemediateDeleteRequest``).
    """

    publisher_name: str | None = None
    series_name: str | None = None
    full_title: str
    release_date: str | None = None

    @field_validator("full_title")
    @classmethod
    def _full_title_non_empty(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError("full_title must be a non-empty string")
        return v


class CollectionUnquarantineRequest(_QuarantineIdentityRequest):
    """POST /api/comics/collection/unquarantine (BUI-648).

    Identity contract per :class:`_QuarantineIdentityRequest`. ``by`` is
    optional and lands in the audit record beside the marker being lifted.
    """

    by: str | None = None


class CollectionQuarantineRequest(_QuarantineIdentityRequest):
    """POST /api/comics/collection/quarantine (BUI-648).

    Identity contract per :class:`_QuarantineIdentityRequest` (see it for why
    ``gixen_item_id`` is not an option), plus the marker fields.

    ``reason``/``ticket``/``by`` are ALL required and non-empty. That is the
    marker's own contract (``locg.collection_cache.quarantine_marker``), not
    ceremony: quarantine pulls the row out of every matcher pool, and one that
    cannot say who hid it, when, why and under which ticket is one nobody can
    ever safely lift.

    ``force`` overrides the last-owned-row guard and REQUIRES ``force_reason``,
    which is stored on the row under ``quarantined.forced``. It is a separate
    field from ``reason`` because they answer different questions — ``reason``
    says why the row is quarantined, ``force_reason`` says why it was safe to
    hide the LAST owned copy, and the second is what an operator debugging a
    duplicate purchase needs to read.
    """

    by: str
    reason: str
    ticket: str
    force: bool = False
    force_reason: str | None = None

    @field_validator("by", "reason", "ticket")
    @classmethod
    def _marker_field_non_empty(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError(
                "reason, ticket and by must all be non-empty — a quarantine "
                "nobody can attribute is one nobody can safely lift"
            )
        return v


class SiteListingEntry(BaseModel):
    """A site entry, spelled as the site spells it (BUI-1620)."""

    series_name: str
    full_title: str
    release_date: str
    publisher_name: str | None = None


class CollectionSiteListingRequest(_QuarantineIdentityRequest):
    """POST /api/comics/collection/site-listing (BUI-1620).

    Names one row by its identity, and the site entry it is logged under.
    ``listed_as`` is required but may be null, which removes the link, so
    leaving it out by mistake can never remove one.
    """

    listed_as: SiteListingEntry | None
    reason: str
    by: str


class CompItem(BaseModel):
    """One comp within a `POST /api/comics/comps` batch (BUI-656).

    Mirrors the parsed-comp shape `apps/ebay`'s `parse_comp`/
    `parse_comp_sold_comps` already produce (KTD1 — a ledger row and a pool
    row are the same object, so a future reader never has to ask which
    filters had run). Only `provider`, `product_id`, `pool`, and `provenance`
    are required; every other field is optional market/provenance data and
    defaults to NULL when the caller omits it.

    `pool` and `provenance` are closed vocabularies (`COMPS_POOLS`/
    `COMPS_PROVENANCES`, imported from `gixen_overlay.db` so this validation
    and the table's CHECK constraints share one source of truth) — an
    unrecognized value 422s the WHOLE request before anything is written,
    which `LedgerRoute` persists to `rejected_writes` for free.
    """

    pool: str
    provider: str
    product_id: str
    title: str | None = None
    price: float | None = None
    sold_date: str | None = None
    grade: float | None = None
    buying_format: str | None = None
    link: str | None = None
    query: str | None = None
    tier: str | None = None
    from_cache: bool | None = None
    observed_at: str | None = None
    provenance: str
    # BUI-925: the comp's own price identity. DESCRIPTIVE here, not part of
    # `idx_comps_identity` (BUI-924: `pool` already separates raw from slab and
    # a provider's `product_id` is unique within a pool) — what they buy is a
    # slab pool that can be filtered to one certifier and label, which is what
    # the graded pricing mode prices off. Each defaults to an explicit
    # sentinel rather than NULL so "this is a raw copy" and "nobody read the
    # page quality" are statable facts instead of absences.
    certifier: str = FMV_CERTIFIER_NONE
    label: str = FMV_LABEL_UNIVERSAL
    page_quality: str | None = COMP_PAGE_QUALITY_UNKNOWN
    # BUI-1234: the provider's best-offer badge. On a best-offer sale `price`
    # is the LIST price (BUI-1222), so the pricing math needs the flag to
    # scale it. NULL means "never reported" (SerpApi rows, pre-BUI-1234 rows).
    best_offer: bool | None = None
    # BUI-1480: the seller's eBay username and the buyer-paid shipping cost
    # (USD; 0.0 = free shipping). NULL means "never reported". Descriptive
    # only: no pricing path reads them.
    seller: str | None = None
    shipping: float | None = Field(default=None, ge=0)

    @field_validator("pool")
    @classmethod
    def _validate_pool(cls, v: str) -> str:
        if v not in COMPS_POOLS:
            raise ValueError(f"pool must be one of: {', '.join(COMPS_POOLS)}")
        return v

    @field_validator("provenance")
    @classmethod
    def _validate_provenance(cls, v: str) -> str:
        if v not in COMPS_PROVENANCES:
            raise ValueError(
                f"provenance must be one of: {', '.join(COMPS_PROVENANCES)}"
            )
        return v

    @field_validator("certifier", mode="before")
    @classmethod
    def _validate_certifier(cls, v: Any) -> str:
        return _coerce_certifier(v)

    @field_validator("label", mode="before")
    @classmethod
    def _validate_label(cls, v: Any) -> str:
        return _coerce_label(v)

    @field_validator("page_quality", mode="before")
    @classmethod
    def _validate_page_quality(cls, v: Any) -> str:
        return _coerce_page_quality(v)


class CompsIngestRequest(BaseModel):
    """POST /api/comics/comps — ingest a batch of comps for one book (BUI-656).

    `comic_id` is nullable and shared by every comp in the batch (KTD3: never
    inferred — a backfilled response whose book could not be resolved posts
    `comic_id: null`). One call is one priced book's comps (raw + slab
    together, distinguished per-comp by `pool`) — see `apps/fmv`'s
    `_post_comps`, which posts once per book immediately after the upsert
    that yields `comic_id`.
    """

    comic_id: int | None = None
    comps: list[CompItem]

    @field_validator("comps")
    @classmethod
    def _non_empty(cls, v: list[CompItem]) -> list[CompItem]:
        if not v:
            raise ValueError("comps must be a non-empty list")
        return v


class CompsExcludeRequest(BaseModel):
    """POST /api/comics/comps/exclude — stamp slab or raw comps as excluded (BUI-947, BUI-1018).

    Unlike `CompsIngestRequest` above, `comic_id` is REQUIRED and not
    nullable. An exclusion is always a judgement about ONE book's pool — the
    guard that produced it ran with that book's issue number and variant in
    hand — and a product_id is unique per (provider, pool), never across
    books. There is no honest "stamp this everywhere".

    `product_ids` are strings because the column is TEXT; an int in the JSON
    body is coerced by pydantic rather than silently failing to match later.

    `code` is validated against `COMPS_EXCLUSION_CODES`, imported from
    `gixen_overlay.db` so this and `stamp_comps_excluded` share one source of
    truth. An unknown code 422s the WHOLE call before anything is stamped —
    `LedgerRoute` persists that to `rejected_writes` for free, which matters
    more here than for most writes: the producer is `comic-fmv` forwarding a
    code invented in `apps/ebay`, across the HTTP-only package boundary where
    nothing at build time can notice a new guard code the server has never
    heard of.
    """

    comic_id: int
    product_ids: list[str]
    code: str
    # BUI-1018: which pool the product_ids live in. Default 'slab' keeps every
    # pre-existing caller (comic-fmv's BUI-947 stamp) byte-identical.
    pool: str = "slab"
    # BUI-1047: opt-in preview. Defaults to False (APPLY), unlike the sibling
    # unstamp/exclude-by-id/restamp routes that default to True, because the
    # production callers (`fmv_runner._post_comps_exclusions`,
    # `backfill_comps_ledger.py`) send no `dry_run` and rely on the write.
    # Flipping the default would turn every stamp they send into a silent
    # no-op. Send `dry_run: true` to preview.
    dry_run: bool = False

    @field_validator("pool")
    @classmethod
    def _validate_pool(cls, v: str) -> str:
        if v not in COMPS_EXCLUSION_POOLS:
            raise ValueError(
                f"pool must be one of: {', '.join(COMPS_EXCLUSION_POOLS)}"
            )
        return v

    @field_validator("product_ids")
    @classmethod
    def _non_empty_ids(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("product_ids must be a non-empty list")
        return v

    @field_validator("code")
    @classmethod
    def _validate_code(cls, v: str) -> str:
        if v not in COMPS_EXCLUSION_CODES:
            raise ValueError(
                f"code must be one of: {', '.join(COMPS_EXCLUSION_CODES)}"
            )
        return v


class CompsUnstampRequest(BaseModel):
    """POST /api/comics/comps/unstamp — correct an exclusion stamp (BUI-962).

    The correction counterpart to `CompsExcludeRequest` above — see
    `unstamp_comps_excluded`'s docstring in `gixen_overlay.db` for the full
    reasoning. `ids` are the `comps` table's own primary keys (as returned by
    `GET /api/comics/comps`, including on an `include_excluded=true` audit
    read), never `product_ids`: a row an operator has already found on an
    audit is already uniquely identified by that id, and asking for a
    `comic_id` besides would just be a second way to name the same row wrong.

    `dry_run` defaults to `True` (mirrors `/api/sweep-orphans`): the safe
    default previews which of `ids` are currently stamped and so WOULD be
    cleared, without writing. Pass `dry_run: false` to commit.

    There is no "clear everything stamped" shape, on purpose — same posture
    as the BUI-130 wish-list conflict removal's `names` scoping: a correction
    is a considered act on rows an operator has already reviewed, never a
    bulk sweep.
    """

    ids: list[int]
    dry_run: bool = True

    @field_validator("ids")
    @classmethod
    def _non_empty_ids(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("ids must be a non-empty list")
        return v


class CompsExcludeByIdRequest(BaseModel):
    """POST /api/comics/comps/exclude-by-id -- stamp comps rows by ledger id (BUI-1023).

    The id-addressed sibling of `CompsExcludeRequest`. That route resolves rows
    by `(comic_id, pool, product_id)` and so can never reach a ledger row whose
    `comic_id` is NULL (the FK is ON DELETE SET NULL, and an ingest may omit
    it). `ids` are the `comps` table's own primary keys, exactly as on
    `POST /api/comics/comps/unstamp`. Same code vocabulary, same first-stamp-
    wins compare-and-set, and the same `dry_run` default-True safety as the
    unstamp route. `pool`, when given, is a guard: a row living in the other
    pool is reported in `wrong_pool` and left alone.
    """

    ids: list[int]
    code: str
    pool: str | None = None
    dry_run: bool = True

    @field_validator("ids")
    @classmethod
    def _non_empty_ids(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("ids must be a non-empty list")
        return v

    @field_validator("pool")
    @classmethod
    def _validate_pool(cls, v: str | None) -> str | None:
        if v is not None and v not in COMPS_EXCLUSION_POOLS:
            raise ValueError(
                f"pool must be one of: {', '.join(COMPS_EXCLUSION_POOLS)}"
            )
        return v

    @field_validator("code")
    @classmethod
    def _validate_code(cls, v: str) -> str:
        if v not in COMPS_EXCLUSION_CODES:
            raise ValueError(
                f"code must be one of: {', '.join(COMPS_EXCLUSION_CODES)}"
            )
        return v


class UnlinkFmvRequest(BaseModel):
    """POST /api/bids/{item_id}/unlink-fmv -- remove one bid->fmv link (BUI-1023).

    `fmv_id` is the `fmv.id` (NOT the comic id) whose `bid_fmvs` link should
    go. `bid_id` (the `bids.id` row id) is optional and only needed when
    `item_id` resolves to more than one bid row that carries the link.
    `dry_run` defaults True: preview, then repeat with `dry_run: false`.
    """

    fmv_id: int
    bid_id: int | None = None
    dry_run: bool = True


class RetireFmvRequest(BaseModel):
    """POST /api/comics/fmv/{fmv_id}/retire -- retire an orphaned fmv stub (BUI-1030).

    `replacement_fmv_id` is the live row that supersedes the stub. `dry_run`
    defaults True: the preview reports every inbound reference and the
    identity check without writing.
    """

    replacement_fmv_id: int
    dry_run: bool = True


class CompsRestampItem(BaseModel):
    """One compare-and-set write within a
    `POST /api/comics/comps/restamp` batch (BUI-998/BUI-1008).

    `id` is the `comps` table's own primary key — the same addressing
    `CompsUnstampRequest.ids` uses, for the same reason (a row a caller
    already read is already uniquely named by it). `field` is one of
    `COMPS_RESTAMP_FIELDS` (`grade`/`label`/`page_quality` — deliberately
    NOT `certifier`, which BUI-997's own migration already restamped).

    `expected`/`new` are typed loosely (`float | str | None`) because the
    field they describe is polymorphic: a `grade` item's values are numeric,
    a `label`/`page_quality` item's are closed-vocabulary strings. The
    `_validate_value_shape` model validator below narrows each by `field` —
    `label`/`page_quality` values are checked against `FMV_LABELS`/
    `COMP_PAGE_QUALITIES`, the SAME tuples the `comps` table's own CHECK
    constraints enforce (`gixen_overlay.db`'s `create_tables`), so an
    unrecognized value 422s the whole call before anything is written rather
    than dying on an `IntegrityError` partway through the batch. `grade`
    values are checked only for type — the column carries no CHECK.
    """

    id: int
    field: str
    expected: float | str | None = None
    new: float | str | None = None

    @field_validator("field")
    @classmethod
    def _validate_field(cls, v: str) -> str:
        if v not in COMPS_RESTAMP_FIELDS:
            raise ValueError(
                f"field must be one of: {', '.join(COMPS_RESTAMP_FIELDS)}"
            )
        return v

    @model_validator(mode="after")
    def _validate_value_shape(self) -> "CompsRestampItem":
        if self.field == "grade":
            for name, v in (("expected", self.expected), ("new", self.new)):
                if v is not None and not isinstance(v, (int, float)):
                    raise ValueError(f"grade {name} must be numeric or null")
        elif self.field == "best_offer":
            # BUI-1280: fill-only (KTD4) - NULL -> 0/1, never a rewrite.
            if self.expected is not None:
                raise ValueError("best_offer expected must be null (fill-only)")
            if isinstance(self.new, bool) or self.new not in (0, 1):
                raise ValueError("best_offer new must be 0 or 1")
        else:
            vocab = FMV_LABELS if self.field == "label" else COMP_PAGE_QUALITIES
            for name, v in (("expected", self.expected), ("new", self.new)):
                if v is None or v not in vocab:
                    raise ValueError(
                        f"{self.field} {name} must be one of: {', '.join(vocab)}"
                    )
        return self


class CompsRestampRequest(BaseModel):
    """POST /api/comics/comps/restamp — compare-and-set restamp of
    `grade`/`label`/`page_quality` on already-stored `comps` rows
    (BUI-998/BUI-1008).

    The generic counterpart to BUI-997's one-off `certifier` migration — see
    `restamp_comps`'s docstring in `gixen_overlay.db` for the full design
    (why compare-and-set, why `id`-addressed, why not `certifier`). This
    model is deliberately thin: everything that can 422 the WHOLE call lives
    in `CompsRestampItem`'s own validators, so a single bad item in a large
    batch is refused before a single row is touched, the same
    all-or-nothing-at-validation-time posture `CompsIngestRequest` takes.

    `dry_run` defaults to `True` (mirrors `CompsUnstampRequest`): the safe
    default previews the exact same `{matched, changed, skipped_stale,
    not_found, results}` partition an apply call would return, without
    writing. Pass `dry_run: false` to commit.
    """

    dry_run: bool = True
    items: list[CompsRestampItem]

    @field_validator("items")
    @classmethod
    def _non_empty_items(cls, v: list[CompsRestampItem]) -> list[CompsRestampItem]:
        if not v:
            raise ValueError("items must be a non-empty list")
        return v


class FmvProposalItem(BaseModel):
    """One decision on a refused book (BUI-1569). `apps/fmv`'s
    `record_decisions` is the only producer. `max_bid` fields are null for a
    Skip; the shape checks keep a log row from contradicting itself."""

    item_id: str = Field(min_length=1)
    comic_id: int | None = None
    fmv_id: int | None = None
    grade: float | None = None
    certifier: str = FMV_CERTIFIER_NONE
    label: str = FMV_LABEL_UNIVERSAL
    flag_reason: str
    path: str
    source: str
    proposed_max_bid: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    final_max_bid: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    decision: str
    evidence: str | None = None

    @field_validator("certifier", mode="before")
    @classmethod
    def _certifier(cls, v: Any) -> str:
        return _coerce_certifier(v)

    @field_validator("label", mode="before")
    @classmethod
    def _label(cls, v: Any) -> str:
        return _coerce_label(v)

    @model_validator(mode="after")
    def _shape(self) -> "FmvProposalItem":
        for name, value, allowed in (
            ("flag_reason", self.flag_reason, FMV_FLAG_REASONS),
            ("path", self.path, FMV_PROPOSAL_PATHS),
            ("source", self.source, FMV_PROPOSAL_SOURCES),
            ("decision", self.decision, FMV_PROPOSAL_DECISIONS),
        ):
            if value not in allowed:
                raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
        if (self.path == "skip") != (self.proposed_max_bid is None):
            raise ValueError("proposed_max_bid is null exactly when path is skip")
        if self.decision == "skip" and self.final_max_bid is not None:
            raise ValueError("a skip has no final_max_bid")
        if self.decision == "change" and self.final_max_bid is None:
            raise ValueError("a change needs a final_max_bid")
        if (self.decision == "approve"
                and self.final_max_bid != self.proposed_max_bid):
            raise ValueError("an approve keeps the proposed number")
        return self


class FmvSeenState(BaseModel):
    """The price state a results file was made from, as the API served it."""

    provenance: str | None
    ceiling_cap: float | None
    flag_reason: str | None
    notes: str | None
    comps: int | None
    updated_at: str = Field(min_length=1)


class FmvCurationItem(BaseModel):
    """The cap one refused row should hold now. A null `cap` is a skip: it
    undoes a cap saved earlier under the same `run_id`, and nothing else.
    `year` is the auction's year, null when it is unknown."""

    fmv_id: int
    cap: float | None = Field(gt=0, allow_inf_nan=False)
    year: int | None = None
    note: str | None = None
    seen: FmvSeenState | None = None

    @model_validator(mode="after")
    def _shape(self) -> "FmvCurationItem":
        if self.cap is not None and (not self.note or self.seen is None):
            raise ValueError("a cap needs a note and the seen state")
        return self


class FmvProposalsRequest(BaseModel):
    """POST /api/comics/fmv-proposals. `run_id` names the results file that
    `saves` came from."""

    proposals: list[FmvProposalItem] = Field(min_length=1, max_length=500)
    run_id: str | None = Field(default=None, min_length=1)
    saves: list[FmvCurationItem] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def _saves(self) -> "FmvProposalsRequest":
        if self.saves and self.run_id is None:
            raise ValueError("saves need a run_id")
        if len({s.fmv_id for s in self.saves}) != len(self.saves):
            raise ValueError("one save per fmv_id")
        return self


class SlabWatchRequest(BaseModel):
    """POST /api/comics/{comic_id}/slab-watch — hand override (BUI-950).

    `slab_watch` is `1` (hand include — always in the slab watch set), `0`
    (hand exclude — always out), or `None`/omitted (clear the override, fall
    back to `SLAB_WATCH_MIN_FMV`). Note pydantic's default `int` coercion
    accepts JSON `true`/`false` as `1`/`0` here, same as any other `int`
    field in this module — that is accepted, not a gap. Any other value
    (`2`, a string, a float) 422s the whole call before anything is written
    — same request-model-boundary posture as `CompsExcludeRequest.code`
    above, and the same CHECK constraint (`comics.slab_watch`) backs it up
    server-side as defense in depth.

    BUI-1416 adds `min_grade` (CGC scale, 0.5-10.0) and `ceiling` (USD,
    > 0). Semantics, decided by which keys the body carries: an OMITTED
    `min_grade`/`ceiling` leaves the stored value untouched; an explicit
    JSON `null` clears it. `slab_watch` keeps its legacy behaviour (omitted
    or null clears the override) EXCEPT when the body carries `min_grade`
    or `ceiling` without `slab_watch`: then the on/off flag is left alone,
    so setting a target never silently wipes the override. Out-of-range
    values 422.
    """

    slab_watch: int | None = None
    min_grade: float | None = None
    ceiling: float | None = None

    @field_validator("min_grade")
    @classmethod
    def _validate_min_grade(cls, v: float | None) -> float | None:
        if v is not None and not (0.5 <= v <= 10.0):
            raise ValueError("min_grade must be between 0.5 and 10.0")
        return v

    @field_validator("ceiling")
    @classmethod
    def _validate_ceiling(cls, v: float | None) -> float | None:
        if v is not None and not (v > 0 and v != float("inf")):
            raise ValueError("ceiling must be a positive, finite number")
        return v

    @field_validator("slab_watch")
    @classmethod
    def _validate_slab_watch(cls, v: int | None) -> int | None:
        if v not in (0, 1, None):
            raise ValueError("slab_watch must be 1, 0, or null")
        return v
