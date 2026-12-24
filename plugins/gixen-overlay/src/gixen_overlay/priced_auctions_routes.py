"""BUI-1638: `/api/comics/priced-auctions*`. Storage and the live test live in
`gixen_overlay.priced_auctions`; the scores are read through
`GET /api/comics/accuracy`. Nothing here prices a book or bids.
"""
from __future__ import annotations

import re
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, field_validator, model_validator

from gixen_overlay.ledger import LedgerRoute
from gixen_overlay.priced_auctions import (
    pending_priced_items,
    record_priced_auctions,
    update_priced_items,
)
from server.db import write_transaction
from server.main import _get_db_path, _write_locked

router = APIRouter(route_class=LedgerRoute)

_ITEM_ID_RE = re.compile(r"^\d{6,20}$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T")


def _check_item_id(v: str) -> str:
    v = v.strip()
    if not _ITEM_ID_RE.match(v):
        raise ValueError("item_id must be a numeric eBay item id")
    return v


def _check_iso(v: str | None) -> str | None:
    if v is not None and not _ISO_RE.match(v):
        raise ValueError("timestamps must be ISO 8601")
    return v


class PricedAuctionIn(BaseModel):
    item_id: str
    run_id: str = Field(min_length=1, max_length=64)
    comic_id: int | None = Field(default=None, ge=1)
    fmv_id: int | None = Field(default=None, ge=1)
    grade: float | None = Field(default=None, ge=0, le=10.0)
    certifier: str = Field(default="none", max_length=20)
    label: str = Field(default="universal", max_length=40)
    low: float | None = Field(default=None, ge=0)
    high: float | None = Field(default=None, ge=0)
    median: float | None = Field(default=None, ge=0)
    comps: int | None = Field(default=None, ge=0)
    confidence: str | None = Field(default=None, max_length=20)
    flag_reason: str | None = Field(default=None, max_length=40)
    source: str | None = Field(default=None, max_length=40)
    seller: str | None = Field(default=None, max_length=100)
    listing_type: str | None = Field(default=None, max_length=20)
    end_date: str | None = Field(default=None, max_length=40)

    _item = field_validator("item_id")(_check_item_id)
    _ts = field_validator("end_date")(_check_iso)


class PricedAuctionBatch(BaseModel):
    auctions: list[PricedAuctionIn] = Field(max_length=1000)


class PricedItemIn(BaseModel):
    """Only the fields sent change (`model_fields_set`)."""
    item_id: str
    seller: str | None = Field(default=None, max_length=100)
    listing_type: str | None = Field(default=None, max_length=20)
    end_date: str | None = Field(default=None, max_length=40)
    final_price: float | None = Field(default=None, gt=0)
    final_status: Literal["sold", "unsold", "not_auction", "unknown"] | None = None
    final_checked_at: str | None = Field(default=None, max_length=40)

    _item = field_validator("item_id")(_check_item_id)
    _ts = field_validator("end_date", "final_checked_at")(_check_iso)

    @model_validator(mode="after")
    def _price_means_sold(self) -> "PricedItemIn":
        if (self.final_price is not None) != (self.final_status == "sold"):
            raise ValueError("final_price goes with final_status 'sold', and only with it")
        return self


class PricedItemBatch(BaseModel):
    items: list[PricedItemIn] = Field(max_length=1000)


@router.post("/api/comics/priced-auctions")
async def api_record_priced_auctions(req: PricedAuctionBatch) -> dict[str, Any]:
    """Log the range shown for each listing. Returns `{logged, duplicates}`."""
    async with _write_locked():
        with write_transaction(_get_db_path()) as wconn:
            return record_priced_auctions(wconn, [a.model_dump() for a in req.auctions])


@router.get("/api/comics/priced-auctions/pending")
async def api_pending_priced_auctions(request: Request, running: bool = False) -> dict[str, Any]:
    """Listings that need an end time or a final price (`over`: it has ended).
    `running=true` adds auctions still open."""
    items = pending_priced_items(request.app.state.db, running=running)
    return {"count": len(items), "items": items}


@router.post("/api/comics/priced-auctions/items")
async def api_update_priced_items(req: PricedItemBatch) -> dict[str, Any]:
    """Store end times and final prices. Returns `{updated, ignored}`."""
    rows = [i.model_dump(include=i.model_fields_set | {"item_id"}) for i in req.items]
    async with _write_locked():
        with write_transaction(_get_db_path()) as wconn:
            return update_priced_items(wconn, rows)
