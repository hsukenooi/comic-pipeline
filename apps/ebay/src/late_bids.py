#!/usr/bin/env python3
"""ebay-late-bids: save facts about running auctions that vanish at the end (BUI-1656).

`com.comics.late-bids` runs this every five minutes. It looks only at raw
auctions `comic-fmv` priced with a range that tops MIN_TOP or more, and appends
two kinds of row to ~/.comics-server/late-bids.jsonl:

- `copies`, once per auction: the other copies of that book for sale now.
- `bid`, once per mark in MARKS: the current bid and bidder count that long
  before the end. A mark the Mac slept through is skipped, not saved late.

Only eBay's free Browse API is called, at most four times per auction, and only
when a row is due. A run stops at the first eBay failure, so a used-up daily
allowance is left alone until the next run. Nothing here bids or changes a price.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import slab_alerts as sa
from ebay_fetch import fetch_item_with_status, get_token, load_config, search_by_keyword
from slab_deals import _server_base
from slab_finals import _when

MIN_TOP = 50
# Minutes before the end, each saved at the first run inside its window.
MARKS = {360: 60, 60: 15, 15: 0}
MAX_SEARCHES = 5  # per run; the rest wait for the next run
MAX_COPIES = 50
REPORT = "/api/comics/accuracy"


class EbayFailed(Exception):
    pass


def watched(report: dict, now: datetime) -> list[tuple[dict, datetime]]:
    """Running raw auctions with a range worth watching, soonest end first."""
    out = []
    for r in report["priced_auctions"]["rows"]:
        end = _when(r.get("end_date"))
        if (r["certifier"] == "none" and (r["high"] or 0) >= MIN_TOP
                and r["listing_type"] == "Auction" and r["final_status"] is None
                and end and end > now):
            out.append((r, end))
    return sorted(out, key=lambda p: p[1])


def due_mark(end: datetime, now: datetime) -> int | None:
    left = (end - now) / timedelta(minutes=1)
    return next((m for m, floor in MARKS.items() if floor < left <= m), None)


def saved(archive: Path) -> set[tuple]:
    """What is on file. A half-written last line is ignored and saved again."""
    out = set()
    try:
        lines = archive.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        try:
            r = json.loads(line)
            out.add((r["kind"], r["item_id"], r.get("mark")))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def run(report: dict, now: datetime, archive: Path, *,
        fetch: Callable[[str], tuple[dict | None, int | None]],
        search: Callable[[str], list[dict]]) -> dict[str, int]:
    done, counts = saved(archive), {"watched": 0, "bids": 0, "copies": 0}

    def save(kind: str, row: dict, **data: Any) -> None:
        archive.parent.mkdir(parents=True, exist_ok=True)
        with open(archive, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": kind, "item_id": row["item_id"],
                                 "seen_at": now.isoformat(), "low": row["low"],
                                 "high": row["high"], **data}) + "\n")

    rows = watched(report, now)
    counts["watched"] = len(rows)
    for r, end in rows:  # bids first: they are the ones that cannot wait
        mark = due_mark(end, now)
        if mark is None or ("bid", r["item_id"], mark) in done:
            continue
        item, status = fetch(r["item_id"])
        if item is None:
            if status == 404:
                continue
            raise EbayFailed(f"listing {r['item_id']}: HTTP {status}")
        save("bid", r, mark=mark, end_date=r["end_date"],
             **{k: item.get(k) for k in ("currentBidPrice", "bidCount", "uniqueBidderCount",
                                         "reservePriceMet")})
        counts["bids"] += 1
    for r, _ in rows:
        if counts["copies"] >= MAX_SEARCHES:
            break
        if ("copies", r["item_id"], None) in done or not r["title"]:
            continue
        found = search(f"{r['title']} {r['issue']}")
        save("copies", r, copies=[c for c in found if c.get("item_id") != r["item_id"]])
        counts["copies"] += 1
    return counts


def _ebay() -> tuple[Callable, Callable]:
    client_id, client_secret, base_url = load_config()
    token = get_token(client_id, client_secret, base_url)

    def search(words: str) -> list[dict]:
        errors: list[str] = []
        found = search_by_keyword(words, token, base_url, max_results=MAX_COPIES, retries=1,
                                  on_error=errors.append)
        if errors:  # a failed search must not be saved as "no other copies"
            raise EbayFailed(errors[0])
        return found
    return lambda item_id: fetch_item_with_status(item_id, token, base_url), search


def main(argv: list[str] | None = None) -> None:
    argparse.ArgumentParser(prog="ebay-late-bids", description=(__doc__ or "").split("\n\n")[0]
                            ).parse_args(argv)
    base = _server_base()
    archive = Path.home() / ".comics-server" / "late-bids.jsonl"
    try:
        if not base:
            raise sa.SlabAlertError("COMICS_SERVER_URL is not set")
        now = datetime.now(timezone.utc)
        report = sa._get(base, REPORT, {"include_rows": "true"})
        if not watched(report, now):
            return
        fetch, search = _ebay()
        counts = run(report, now, archive, fetch=fetch, search=search)
    except (sa.SlabAlertError, EbayFailed) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    if counts["bids"] or counts["copies"]:
        print(json.dumps({"at": now.isoformat(), **counts}))


if __name__ == "__main__":
    main()
