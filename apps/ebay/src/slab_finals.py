"""Final prices of alerted slab auctions (BUI-1563).

An alert judges an auction by its current bid, and most bidding comes in the
last minutes. `ebay-slab-alerts` calls `record_finals` after its alerts go
out, to store what each ended auction it alerted on really sold for.

Sources, in order, per auction:

1. sold-comps.com, searched by the eBay item id (`sold_comps.fetch_sold_item`).
   OFF by default, because each search is one PAID request. Only an exact
   item-id match counts.
2. The Browse API's getItem (free), which still answers for a while after an
   auction ends. Its last bid counts only when the auction ran to its end with
   a bid and any reserve met.

Neither has it: `final_price` stays null, never a guess. sold-comps.com can lag
a sale, so an auction without a price is looked up again until one check has
run SETTLE_AFTER past its end; that is about two checks for a daily scan. When
a source failed and the other had no price, the auction stays unchecked and the
next scan tries again, up to GIVE_UP_AFTER.

A scan checks at most MAX_CHECKS auctions, which bounds the Browse calls; the
rest wait for the next scan. Paid requests are opt-in:
SLAB_ALERT_MAX_FINAL_LOOKUPS (default 0, Browse only) turns them on and lowers
the cap to that many auctions. None run on a dry run. A transport or HTTP
failure stops them for the rest of the scan (Browse still runs).

Nothing here alerts, bids, or raises for a failed lookup.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import requests

import sold_comps
from ebay_fetch import fetch_item_with_status, get_token, load_config, parse_item, usd_price

SETTLE_AFTER = timedelta(hours=24)
MAX_CHECKS = 10  # auctions per scan, so at most this many Browse getItem calls
# sold-comps.com reaches back 90 days; stop well before that.
GIVE_UP_AFTER = timedelta(days=14)
# itemEndDate this much before the scheduled end means the seller ended it.
EARLY_END_SLACK = timedelta(minutes=5)

# A source answers with (price or None, answered). `answered` False is a failed
# lookup: it says nothing about the auction.
Source = Callable[[dict], "tuple[float | None, bool]"]


def _when(raw: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def pending(rows: list[dict], now: datetime) -> list[dict]:
    """Alerted auctions that ended and still need a final price, never-checked
    first, then the oldest end. An alert without `alerted_max_bid` (Buy It Now,
    or sent before BUI-1562) has no max bid to compare with and is left out."""
    out = []
    for r in rows:
        end = _when(r.get("end_date"))
        if (r.get("listing_type") != "Auction" or not r.get("last_alerted_at")
                or r.get("alerted_max_bid") is None or r.get("final_price") is not None
                or end is None or not end <= now <= end + GIVE_UP_AFTER):
            continue
        checked = _when(r.get("final_checked_at"))
        if checked is None or checked < end + SETTLE_AFTER:
            out.append((checked is not None, end, r))
    return [r for *_, r in sorted(out, key=lambda t: t[:2])]


def browse_price(item: dict, row: dict, now: datetime) -> float | None:
    """The sale price an ended auction's Browse item proves, else None."""
    parsed = parse_item(item)
    end, scheduled = _when(parsed.get("end_date_iso")), _when(row.get("end_date"))
    if parsed.get("listing_type") != "Auction" or end is None or end > now:
        return None
    if scheduled and end < scheduled - EARLY_END_SLACK:
        return None  # ended early by the seller: the last bid bought nothing
    if not parsed.get("bid_count") or item.get("reservePriceMet") is False:
        return None  # unsold: with no bids the price is the opening price
    return usd_price(parsed)


def sold_source() -> Source:
    """sold-comps.com by item id. Goes quiet after a transport failure."""
    state: dict[str, Any] = {"key": None, "down": False}

    def look(row: dict) -> tuple[float | None, bool]:
        if state["down"]:
            return None, False
        try:
            state["key"] = state["key"] or sold_comps.load_sold_comps_key()
            return sold_comps.fetch_sold_item(row["item_id"], state["key"]), True
        except sold_comps.SoldCompsError as e:  # this response only
            print(f"warning: final price {row['item_id']}: {e}", file=sys.stderr)
            return None, True
        except (requests.RequestException, ValueError, SystemExit) as e:
            state["down"] = True  # SystemExit: no SOLD_COMPS_KEY
            print(f"warning: sold-comps.com unavailable for final prices: "
                  f"{type(e).__name__}", file=sys.stderr)
            return None, False
    return look


def browse_source(now: datetime) -> Source:
    creds: list[tuple[str, str]] = []

    def look(row: dict) -> tuple[float | None, bool]:
        try:
            if not creds:
                client_id, client_secret, base_url = load_config()
                creds.append((get_token(client_id, client_secret, base_url), base_url))
            item, status = fetch_item_with_status(row["item_id"], *creds[0])
            if item is None:
                return None, status == 404
            return browse_price(item, row, now), True
        except (Exception, SystemExit) as e:  # noqa: BLE001 - never sinks the scan
            print(f"warning: Browse final price {row['item_id']} failed: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
            return None, False
    return look


def record_finals(rows: list[dict], now: datetime, *, max_lookups: int, dry_run: bool,
                  post: Callable[[list[dict]], Any], sold: Source | None = None,
                  browse: Source | None = None) -> dict[str, int]:
    """Look up and store final prices; returns this scan's counts.

    `final_known` prices were found and `ended_below_max` of them were under
    the alert's max bid. An exact tie is not under it: eBay gives a tie to the
    earlier bidder. `final_pending` auctions were waiting when the scan began,
    and `final_failed` lookups got no answer. `max_lookups` 0 uses Browse only;
    above 0 it turns paid lookups on for at most that many auctions.
    """
    counts = {"final_pending": 0, "final_known": 0, "ended_below_max": 0, "final_failed": 0}
    due = pending(rows, now)
    counts["final_pending"] = len(due)
    if due and any("final_checked_at" not in r for r in due):
        # An older server drops the fields, so every scan would pay again.
        print("warning: the comics server does not store final_price; deploy it. "
              "No final prices were looked up", file=sys.stderr)
        return counts
    if dry_run:
        return counts
    sold = sold or sold_source()
    browse = browse or browse_source(now)
    found = []
    for r in due[:min(max_lookups or MAX_CHECKS, MAX_CHECKS)]:
        price, sold_answered = sold(r) if max_lookups else (None, True)
        if price is None:
            price, browse_answered = browse(r)
            if price is None and not (sold_answered and browse_answered):
                counts["final_failed"] += 1
                continue
        found.append({"item_id": r["item_id"], "final_price": price,
                      "final_checked_at": now.isoformat()})
        if price is not None:
            counts["final_known"] += 1
            counts["ended_below_max"] += price < r["alerted_max_bid"]
    if found:
        post(found)
    return counts
