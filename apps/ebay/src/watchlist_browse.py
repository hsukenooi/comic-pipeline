"""Fill in watched listings from the Browse API (BUI-1482).

The My eBay watchlist page is only trusted for which items are watched. Type,
end time, price, bids, and seller come from the Browse API, which `ebay-fetch`
already uses, so a change to the page's layout can't misreport a price or an end
time. Rows keep the shape the Trading API reader returned.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from ebay_fetch import fetch_item_with_status, get_token, load_config

MAX_WORKERS = 8
# eBay's answers for a listing it no longer serves (404) or one with variations,
# which has no single price (400). Every other failure stops the read.
NO_DETAIL_STATUSES = {400, 404}


class BrowseError(Exception):
    """A listing could not be read, so the watchlist would be incomplete."""


def to_row(item_id, data):
    auction = "AUCTION" in (data.get("buyingOptions") or [])
    money = (data.get("currentBidPrice") if auction else None) or data.get("price") or {}
    return {
        "item_id": item_id,
        "title": data.get("title"),
        "listing_type": "Auction" if auction else "FixedPriceItem",
        "end_time": data.get("itemEndDate"),
        "current_price": money.get("value"),
        "bid_count": data.get("bidCount") if auction else None,
        "seller": (data.get("seller") or {}).get("username"),
        "url": f"https://www.ebay.com/itm/{item_id}",
    }


def fetch_rows(item_ids):
    """Return (rows in request order, item ids eBay gave no details for).

    Raises BrowseError if any other lookup fails: a short list would read as
    "not watched"."""
    ids = list(dict.fromkeys(item_ids))
    if not ids:
        return [], []
    client_id, client_secret, base = load_config()

    def fetch_all(todo, token):
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            return dict(zip(todo, pool.map(lambda i: fetch_item_with_status(i, token, base), todo)))

    got = fetch_all(ids, get_token(client_id, client_secret, base))
    refused = [i for i in ids if got[i][1] == 401]
    if refused:  # the cached app token was revoked early: one fresh token, one retry
        got.update(fetch_all(refused, get_token(client_id, client_secret, base, force_refresh=True)))

    rows, missing, failed = [], [], []
    for i in ids:
        data, status = got[i]
        if data is not None:
            rows.append(to_row(i, data))
        elif status in NO_DETAIL_STATUSES:
            missing.append(i)
        else:
            failed.append(f"{i} ({status or 'network error'})")
    if failed:
        raise BrowseError(f"could not read {len(failed)} of {len(ids)} watched listings: "
                          + ", ".join(failed[:5]))
    return rows, missing
