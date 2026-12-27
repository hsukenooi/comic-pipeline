#!/usr/bin/env python3
"""ebay-shipping-check: is each planned bid worth its shipping?

`/comic:buy` Step 5 runs this on the rows file before the user approves the
batch. Sellers charge about the same shipping for one cheap book as for five,
so a cheap book has to share it. For each planned bid:

1. ALONE_MULTIPLE x its own shipping or more: keep.
2. Below that: keep only when there are GROUP_MIN_BIDS bids with that seller,
   totaling GROUP_MULTIPLE x the seller's highest shipping, and the seller
   combines shipping. A listing that doesn't say is CHECK, never a yes.
3. Unknown shipping: drop.
4. A Must-Have is always kept, with its total shown.

A bid below the auction's current price can't win, so it never counts toward a
group. Planned, it is DROP, or CHECK on a Must-Have (raise the bid or drop it).

Live snipes with the seller count toward the group. Copies that share a bid
group count once, at their lowest max bid, because only one can win.

Reads eBay's free Browse API and the comics server. It never bids or writes.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import slab_alerts as sa
from ebay_fetch import _cell, fetch_item_with_status, get_token, load_config, parse_item, usd_price
from slab_deals import _server_base
from slab_finals import _when

ALONE_MULTIPLE = 4
GROUP_MIN_BIDS = 3
GROUP_MULTIPLE = 5

_SHIP = r"(?:shipping|shipment|shipments|postage|ship|s\s?&\s?h)"
_COMBINE_RE = re.compile(
    rf"\bcombin(?:e|es|ed|ing)\b[^.!?]{{0,60}}\b{_SHIP}\b"
    rf"|\b{_SHIP}\b[^.!?]{{0,40}}\bcombin(?:e|es|ed|ing)\b", re.IGNORECASE)
_NEGATION_RE = re.compile(
    r"\b(?:no|not|never|cannot|unable|without|\w+n't)\b", re.IGNORECASE)
_REFUSAL_RE = re.compile(
    r"\b(?:no|not|never|cannot|unable to|(?:do|does|ca|wo)n't)\s+(?:be\s+|offer\s+)?combin"
    r"|\bcombin[^.!?]*\b(?:not|isn't)\s+(?:available|offered|possible|allowed)",
    re.IGNORECASE)
# One stated US price for any number of books, e.g. "USA: $6.99 for single comics
# with no limit" (BUI-1672). A price per book, or one that grows, is not that.
_FLAT_RE = re.compile(
    r"\b(?:USA|U\.S\.(?:A\.)?|United States|domestic|shipping|postage)(?!\w)[^$.!?]{0,20}"
    r"\$\d+(?:\.\d\d)?(?=[^$.!?]{0,80}\b(?:comics?|books?|issues?|items?)\b)[^$.!?]{0,60}?"
    r"\b(?:no limit|any (?:number|quantity|amount)|regardless of (?:quantity|how many)"
    r"|no matter how many)\b", re.IGNORECASE)
_NOT_FLAT_RE = re.compile(
    r"\b(?:per|each|every|additional|extra|not|except|up to|\w+n't)\b", re.IGNORECASE)


class CheckError(Exception):
    """The check could not run, so nothing may be shown as passing."""


def combining(text: str | None) -> tuple[str | None, str | None]:
    """Does the seller combine shipping? `(yes|no|None, their words)`. None
    means the text doesn't say, or says it in a way this can't read."""
    said: tuple[str | None, str | None] = (None, None)
    for sentence in re.split(r"(?<=[.!?])\s+", (text or "").replace("\u2019", "'")):
        flat = _FLAT_RE.search(sentence)
        m = _COMBINE_RE.search(sentence) or flat
        if not m:
            continue
        near = sentence[max(0, m.start() - 40):m.end() + 40].strip()
        if _REFUSAL_RE.search(near):
            return "no", near
        if said[0] is None:
            unclear = (_NOT_FLAT_RE if m is flat else _NEGATION_RE).search(near)
            said = (None if unclear else "yes"), near
    return said


def _dollars(value: float) -> str:
    return f"${value:,.2f}".removesuffix(".00")


def _amount(value: Any, what: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if isinstance(value, bool) or not math.isfinite(number) or number < 0:
        raise CheckError(f"{what} is not a dollar amount: {value!r}")
    return number


def _listing(fetch: Callable[[str], tuple[dict | None, int | None]], item_id: str) -> dict:
    """Seller, shipping, and combining text. {} for a listing eBay no longer
    has. Any other failure stops the check: an eBay outage must not read as
    "shipping unknown" on every book."""
    data, status = fetch(item_id)
    if data is None:
        if status == 404:
            return {}
        raise CheckError(f"could not read eBay listing {item_id} (HTTP {status})")
    item = parse_item(data, with_body=True)
    return {"seller": item["seller"], "shipping": item["shipping"], "price": usd_price(item),
            "combines": combining(item["description_text"])}


def _bid(row: dict, max_bid: Any, group: Any, listing: dict) -> dict:
    item_id = str(row["item_id"])
    max_bid, price = _amount(max_bid, f"max_bid of {item_id}"), listing.get("price")
    return {"item_id": item_id, "title": row.get("title"),
            "seller": str(listing.get("seller") or row.get("seller") or "").lower(),
            "max_bid": max_bid, "group": group or 0, "price": price,
            "outbid": price is not None and price > max_bid,
            "shipping": listing.get("shipping"),
            "combines": listing.get("combines", (None, None))}


def load_bids(rows: list[dict], working: list[dict], snipes: list[dict], now: datetime, *,
              fetch: Callable[[str], tuple[dict | None, int | None]],
              stated: dict[str, float]) -> tuple[list[dict], list[dict]]:
    """`(planned, live)` bids. `stated` is shipping the user read off a listing."""
    tiers = {str(w.get("item_id")): w.get("wish_tier") for w in working}
    planned = []
    for r in rows:
        item_id = str(r["item_id"])
        listing = _listing(fetch, item_id)
        if item_id in stated:
            listing["shipping"] = stated[item_id]
        planned.append({**_bid(r, r.get("max_bid"), r.get("group"), listing),
                        "must_have": tiers.get(item_id) == "must_have"})
    ids = {b["item_id"] for b in planned}
    sellers = {b["seller"] for b in planned} - {""}
    live = []
    for s in snipes:
        end = _when(s.get("end_date_iso"))
        seller = str(s.get("seller") or "").lower()
        if (str(s["item_id"]) in ids or s.get("removal_pending") or s.get("blocked_reason")
                or (end and end <= now) or (seller and seller not in sellers)):
            continue
        listing = _listing(fetch, str(s["item_id"]))
        if listing:
            bid = _bid(s, s.get("max_bid_numeric"), s.get("snipe_group"), listing)
            if bid["seller"] in sellers:
                live.append(bid)
    return planned, live


def judge(planned: list[dict], live: list[dict]) -> list[dict]:
    """Add `verdict` (KEEP, CHECK, DROP) and `why` to each planned bid."""
    return [{**b, **dict(zip(("verdict", "why"), _verdict(b, planned, live)))} for b in planned]


def _verdict(b: dict, planned: list[dict], live: list[dict]) -> tuple[str, str]:
    ship = b["shipping"]
    if b["outbid"]:
        why = f"already at {_dollars(b['price'])}, above its {_dollars(b['max_bid'])} max"
        return ("CHECK", f"Must-Have; {why}") if b["must_have"] else ("DROP", why)
    if b["must_have"]:
        return "KEEP", "Must-Have" + ("; shipping unknown" if ship is None else "")
    if ship is None:
        return "DROP", "shipping unknown"
    need = round(ALONE_MULTIPLE * ship, 2)
    if b["max_bid"] >= need:
        return "KEEP", f"covers {ALONE_MULTIPLE}x its shipping"
    short = f"below {_dollars(need)} ({ALONE_MULTIPLE}x shipping) on its own"

    # What could really be won from this seller. A planned book with unknown
    # shipping is dropped, so it can't help carry the others.
    listed = [p for p in planned + live if p["seller"] == b["seller"]]
    peers = [p for p in listed if not p["outbid"]
             and (p.get("must_have", True) or p["shipping"] is not None)]
    chances: dict[Any, float] = {}
    for p in peers:
        key = ("group", p["group"]) if p["group"] else p["item_id"]
        chances[key] = min(p["max_bid"], chances.get(key, math.inf))
    n, total = len(chances), sum(chances.values())
    top = max(p["shipping"] for p in peers if p["shipping"] is not None)
    group_need = round(GROUP_MULTIPLE * top, 2)
    size = f"{n} bid{'s' * (n != 1)} with this seller, {_dollars(total)} total"
    lost = sum(p["outbid"] for p in listed)
    if lost:
        size += f", not counting {lost} already above {'its' if lost == 1 else 'their'} max"
    if not b["seller"] or n < GROUP_MIN_BIDS or round(total, 2) < group_need:
        return "DROP", (f"{short}; {size} (needs {GROUP_MIN_BIDS} bids and "
                        f"{_dollars(group_need)})")

    said = [p["combines"] for p in listed]
    no = next((words for answer, words in said if answer == "no"), None)
    if no:
        return "DROP", f'{short}; seller doesn\'t combine shipping: "{no}"'
    doubts = []
    yes = next((words for answer, words in said if answer == "yes"), None)
    if not yes:
        unclear = next((words for _, words in said if words), None)
        doubts.append("combined shipping not confirmed"
                      + (f': "{unclear}"' if unclear else ""))
    if any(p["shipping"] is None for p in peers):
        doubts.append("another bid with this seller has unknown shipping")
    if doubts:
        return "CHECK", f"{size}; {'; '.join(doubts)}"
    return "KEEP", f'{size}; seller says: "{yes}"'


def render(judged: list[dict]) -> str:
    order = {"DROP": 0, "CHECK": 1, "KEEP": 2}
    lines = ["| Verdict | Book | Seller | Max Bid | Shipping | Total | Why |",
             "|---|---|---|---|---|---|---|"]
    for b in sorted(judged, key=lambda b: order[b["verdict"]]):
        ship = b["shipping"]
        name = _cell(b["title"] or b["item_id"]).replace("[", "(").replace("]", ")")
        cells = (f"[{name}](https://www.ebay.com/itm/{b['item_id']})", _cell(b["seller"]),
                 _dollars(b["max_bid"]), "unknown" if ship is None else _dollars(ship),
                 "unknown" if ship is None else _dollars(b["max_bid"] + ship), _cell(b["why"]))
        lines.append(f"| {b['verdict']} | {' | '.join(cells)} |")
    count = Counter(b["verdict"] for b in judged)
    lines.append(f"\n{count['KEEP']} keep, {count['CHECK']} check, {count['DROP']} drop")
    return "\n".join(lines)


def _read_rows(path: str) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CheckError(f"cannot read {path}: {e}") from e
    if not isinstance(data, list) or not all(
            isinstance(r, dict) and r.get("item_id") for r in data):
        raise CheckError(f"{path} must be a JSON list of objects with an item_id")
    return data


def _stated(pairs: list[str], rows: list[dict]) -> dict[str, float]:
    out = {}
    for pair in pairs:
        item_id, _, cost = pair.partition("=")
        if item_id not in {str(r["item_id"]) for r in rows}:
            raise CheckError(f"--shipping {pair}: {item_id} is not in the rows file")
        out[item_id] = _amount(cost, f"--shipping {pair}")
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ebay-shipping-check",
                                 description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("rows", help="the rows file `gixen build-batch` wrote")
    ap.add_argument("--working-list", required=True,
                    help="the /comic:buy working list, read for each book's wish_tier")
    ap.add_argument("--shipping", action="append", default=[], metavar="ITEM_ID=COST",
                    help="shipping in USD the user read off a listing (repeatable)")
    args = ap.parse_args(argv)
    try:
        rows, working = _read_rows(args.rows), _read_rows(args.working_list)
        stated = _stated(args.shipping, rows)
        base = _server_base()
        if not base:
            raise CheckError("COMICS_SERVER_URL is not set")
        snipes = sa._get(base, "/api/comics/snipes")
        client_id, client_secret, base_url = load_config()
        token = get_token(client_id, client_secret, base_url)
        planned, live = load_bids(
            rows, working, snipes, datetime.now(timezone.utc), stated=stated,
            fetch=lambda item_id: fetch_item_with_status(item_id, token, base_url))
    except (CheckError, sa.SlabAlertError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    print(render(judge(planned, live)))


if __name__ == "__main__":
    main()
