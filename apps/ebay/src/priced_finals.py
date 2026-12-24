"""Final prices of every auction `comic-fmv` priced (BUI-1638).

The daily `ebay-slab-alerts` scan calls `collect` last. For each listing the
comics server still lists as pending:

1. Browse getItem (free) gives the end time, seller, and listing type, and
   for a while after the end, the last bid. It proves a sale only when the
   auction ran to its end with a bid and any reserve met.
2. When Browse no longer has an ended auction, eBay's `itemBiddingActivity`
   (free, about 90 days) gives its last bid. It cannot show an unmet reserve,
   so a rare unsold auction can read as sold.

A failed lookup changes nothing and is tried again next scan, up to
GIVE_UP_AFTER. No paid request is ever made, and nothing here bids.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ebay_bid_status import GRAPHQL_PAUSE_S, SourceUnavailable, fetch_graphql_item
from ebay_fetch import fetch_item_with_status, get_token, load_config, parse_item
from ebay_user_token import UserTokenError, get_user_access_token
from slab_finals import EARLY_END_SLACK, _when, browse_price

PENDING = "/api/comics/priced-auctions/pending"
ITEMS = "/api/comics/priced-auctions/items"
MAX_CHECKS = 150  # listings per scan, so at most this many calls to each source
GIVE_UP_AFTER = timedelta(days=80)


def _browse_answer(item: dict, row: dict, now: datetime) -> dict[str, Any]:
    """What a Browse item says: listing facts, plus the outcome once it ended."""
    parsed = parse_item(item)
    out = {k: v for k, v in (("seller", parsed.get("seller")),
                             ("listing_type", parsed.get("listing_type")),
                             ("end_date", parsed.get("end_date_iso"))) if v}
    if parsed.get("listing_type") != "Auction":
        return {**out, "final_status": "not_auction"}
    end, scheduled = _when(parsed.get("end_date_iso")), _when(row.get("end_date"))
    if end is None or end > now:
        return out
    price = browse_price(item, row, now)
    if price is not None:
        return {**out, "final_status": "sold", "final_price": price}
    if (not parsed.get("bid_count") or item.get("reservePriceMet") is False
            or (scheduled and end < scheduled - EARLY_END_SLACK)):
        return {**out, "final_status": "unsold"}
    return {**out, "final_status": "unknown"}  # sold, but not in US dollars


def _bid_answer(result: dict) -> dict[str, Any]:
    if not result.get("resolved"):
        return {}
    price = result.get("final_price")
    if not price:
        return {"final_status": "unsold"}
    if result.get("currency") not in (None, "USD"):
        return {"final_status": "unknown"}
    return {"final_status": "sold", "final_price": price}


def _browse_lookup() -> Callable[[str], tuple[dict | None, int | None]]:
    client_id, client_secret, base_url = load_config()
    token = get_token(client_id, client_secret, base_url)
    return lambda item_id: fetch_item_with_status(item_id, token, base_url)


def _bid_lookup() -> Callable[[str], dict]:
    token = get_user_access_token()

    def look(item_id: str) -> dict:
        time.sleep(GRAPHQL_PAUSE_S)
        return fetch_graphql_item(token, item_id)
    return look


def collect(get: Callable[[str], Any], post: Callable[[str, dict], Any], now: datetime,
            *, browse=None, bids=None) -> dict[str, int]:
    """Look up pending listings and store what eBay says. Returns counts."""
    pending = get(PENDING)["items"]
    counts = {"priced_pending": len(pending), "priced_settled": 0, "priced_failed": 0}
    if not pending:
        return counts
    # Ended ones first: their final price is what expires.
    due = sorted(pending, key=lambda r: not r["over"])[:MAX_CHECKS]
    browse = browse or _browse_lookup()
    found = []
    for row in due:
        item, status = browse(row["item_id"])
        answer = _browse_answer(item, row, now) if item else {}
        if row["over"] and item is None and status == 404:
            try:
                bids = bids or _bid_lookup()
                answer = _bid_answer(bids(row["item_id"]))
            except (SourceUnavailable, UserTokenError) as e:
                print(f"warning: priced auction {row['item_id']}: {e}", file=sys.stderr)
        first = _when(row["first_priced_at"])
        if not answer and row["over"] and first and now - first > GIVE_UP_AFTER:
            answer = {"final_status": "unknown"}
        if not answer:
            counts["priced_failed"] += status != 404 or row["over"]
            continue
        if "final_status" in answer:
            counts["priced_settled"] += 1
            answer["final_checked_at"] = now.astimezone(timezone.utc).isoformat()
        found.append({"item_id": row["item_id"], **answer})
    if found:
        post(ITEMS, {"items": found})
    return counts
