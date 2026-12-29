#!/usr/bin/env python3
"""ebay-leftovers: cancel the snipes that losses leave stranded (BUI-1686).

`/comic:buy` bids on a group of cheap books so they share one shipping charge.
When losses break the group up, a cheap book left behind can win alone and cost
more to ship than to buy. `com.comics.late-bids` runs this every five minutes.
After a loss, it runs `ebay-shipping-check`'s rule again on what is left with
that seller, and cancels what no longer passes.

It only cancels. It has no code that adds a snipe or changes a bid.

What it may cancel: a snipe `/comic:buy` added and registered here
(`--register`), that passed the shipping check then, and that nobody has changed
since. A book the user kept against a DROP is theirs, and so is a snipe that was
added by hand, edited, or removed and added again. A Must-Have is never canceled.

When it cancels nothing for a seller:
- a book has been won from them since the bids were placed, or in the WIN_DAYS
  before: it can share that box
- nothing has been lost to them since the bids were placed
- a result, a listing, or a book's shipping or tier can't be read
- the auction ends within TOO_LATE

An eBay or comics server failure stops the run (exit 1) with nothing canceled.

DRY RUN BY DEFAULT. Without `--live` or LEFTOVERS_LIVE=1 it only records what it
would cancel. Each cancel, real or not, is one line in ~/.comics-server/
leftovers.jsonl, with the reason. The Comics morning report reads that file.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

import shipping_check as sc
import slab_alerts as sa
from autosnipe_pilot import bid_state
from ebay_fetch import fetch_item_with_status, get_token, load_config
from slab_deals import _server_base
from slab_finals import _when

HOME = Path.home() / ".comics-server"
PLAN, LOG = HOME / "leftovers-plan.json", HOME / "leftovers.jsonl"
WIN_DAYS = timedelta(days=7)
TOO_LATE = timedelta(minutes=2)
KEEP_PLAN = timedelta(days=30)
# A Gixen cancel can take a minute (GIXEN_CLIENT_TIMEOUT is 60 s a request).
CANCEL_TIMEOUT = 180

Fetch = Callable[[str], tuple[dict | None, int | None]]


def read_plan(path: Path) -> dict[str, dict]:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise sc.CheckError(f"cannot read {path}: {e}") from e
    if not isinstance(plan, dict):
        raise sc.CheckError(f"{path} is not a JSON object")
    return plan


def register(judged: list[dict], results: dict, bids: list[dict], plan: dict[str, dict],
             now: datetime) -> tuple[dict[str, dict], int]:
    """`(the new plan, how many were added)`. Only a snipe this batch created at
    the checked max bid goes in. One that was already live may be the user's."""
    created = {str(r["item_id"]) for r in results["rows"]
               if r["status"] == "added" and r.get("created")}
    out = {i: p for i, p in plan.items() if now - _when(p["at"]) < KEEP_PLAN}
    n = 0
    for b in judged:
        row = _live_row(bids, b["item_id"])
        if b["item_id"] in created and row and _same(row["max_bid"], b["max_bid"]):
            out[b["item_id"]] = {
                **{k: b[k] for k in ("item_id", "title", "seller", "max_bid", "shipping", "fmv",
                                     "must_have", "tier_known", "verdict")},
                "group": row["snipe_group"] or 0, "bid_id": row["id"], "at": now.isoformat()}
            n += 1
    return out, n


def _live_row(bids: list[dict], item_id: str) -> dict | None:
    return next((r for r in bids if str(r["item_id"]) == item_id and r["status"] == "PENDING"), None)


def _same(a: Any, b: Any) -> bool:
    return abs(float(a) - float(b)) < 0.005


def ours(plan: dict[str, dict], bids: list[dict], now: datetime) -> dict[str, dict]:
    """Plan entries whose snipe is still live and exactly as registered."""
    out = {}
    for item_id, p in plan.items():
        row = _live_row(bids, item_id)
        end = _when(row["end_date_iso"]) if row else None
        if (row and row["id"] == p["bid_id"] and _same(row["max_bid"], p["max_bid"])
                and (row["snipe_group"] or 0) == p["group"] and end and end > now):
            out[item_id] = {**p, "end": end}
    return out


def may_cancel(p: dict) -> bool:
    return p["verdict"] in ("KEEP", "CHECK") and p["tier_known"] and not p["must_have"]


def blocker(seller: str, since: datetime, plan: dict[str, dict], bids: list[dict],
            now: datetime, seller_of: Callable[[dict], str | None]) -> str | None:
    """Why nothing may be canceled with this seller, or None. `since` is when
    the oldest of our live bids with them was placed."""
    lost = False
    for r in bids:
        state = bid_state(r)
        if state == "REMOVED":
            continue
        end = _when(r["end_date_iso"])
        if state == "PENDING" and end and end > now:
            continue
        # A row with no end date is dated by when it was added.
        at = end or _when(r["added_at"])
        if at and at < since - WIN_DAYS and state != "PENDING":
            continue
        known = plan.get(str(r["item_id"]), {}).get("seller") or str(r["seller"] or "").lower()
        if known and known != seller:
            continue
        if state == "LOST":
            lost = lost or bool(known and at and at > since)
            continue
        who = known or seller_of(r)
        if who and who != seller:
            continue
        if state == "WON" and who:
            return "a book was won from them"
        return f"the result of {r['item_id']} can't be read"
    return None if lost else "nothing lost yet"


def decide(plan: dict[str, dict], bids: list[dict], snipes: list[dict], now: datetime, *,
           fetch: Fetch) -> list[dict]:
    """The plan entries to cancel now, each with its `why`."""
    live = ours(plan, bids, now)
    active = {str(s["item_id"]) for s in snipes
              if not s.get("removal_pending") and not s.get("blocked_reason")}
    live = {i: p for i, p in live.items() if i in active}

    def seller_of(row: dict) -> str | None:
        return str(sc._listing(fetch, str(row["item_id"])).get("seller") or "").lower() or None

    out = []
    for seller in sorted({p["seller"] for p in live.values() if may_cancel(p)} - {""}):
        mine = [p for p in live.values() if p["seller"] == seller]
        since = min(_when(p["at"]) for p in mine)
        if blocker(seller, since, plan, bids, now, seller_of):
            continue
        if any(p["shipping"] is None or not p["tier_known"] for p in mine):
            continue
        planned, others = sc.load_bids(
            mine, [{"item_id": p["item_id"], "wish_tier": "must_have" if p["must_have"] else None}
                   for p in mine], snipes, now, fetch=fetch,
            stated={p["item_id"]: p["shipping"] for p in mine},
            fmv={p["item_id"]: p["fmv"] for p in mine if p["fmv"] is not None})
        # No price means eBay no longer has the listing, or it wasn't read properly.
        if any(b["price"] is None or b["seller"] != seller for b in planned):
            continue
        for b in sc.judge(planned, others):
            p = live[b["item_id"]]
            # An outbid snipe can't win, so there is nothing to save.
            if (b["verdict"] == "DROP" and not b["outbid"] and may_cancel(p)
                    and p["end"] - now > TOO_LATE):
                out.append({**p, "why": b["why"]})
    return out


def logged(log: Path) -> set[tuple]:
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    out = set()
    for line in lines:
        try:
            r = json.loads(line)
            out.add((r["bid_id"], r["action"]))
        except (ValueError, KeyError, TypeError):  # a half-written last line
            continue
    return out


def cancel(base: str, item_id: str) -> tuple[str, str]:
    """`(action, detail)`. `pending` means the comics server owns the retry."""
    try:
        resp = requests.delete(f"{base}/api/bids/{item_id}", timeout=CANCEL_TIMEOUT)
        body = resp.json() if resp.status_code in (200, 202) else {}
    except (requests.exceptions.RequestException, ValueError) as e:
        return "failed", f"no clear answer: {type(e).__name__}"
    if resp.status_code == 200 and body.get("status") == "REMOVED":
        return "canceled", ""
    if resp.status_code == 202:
        return "pending", "Gixen hasn't confirmed it yet"
    return "failed", f"HTTP {resp.status_code}"


def run(plan: dict[str, dict], log: Path, *, live: bool, get: Callable[[str], Any], fetch: Fetch,
        remove: Callable[[str], tuple[str, str]], clock: Callable[[], datetime]) -> list[dict]:
    """One pass. Returns the new log lines, and any repeated failure."""
    now, bids = clock(), get("/api/bids")
    if not any(may_cancel(p) for p in ours(plan, bids, now).values()):
        return []
    # This one asks Gixen for fresh results first, so read the rows again after.
    snipes = get("/api/comics/snipes")
    bids = get("/api/bids")
    done, out = logged(log), []
    for c in decide(plan, bids, snipes, now, fetch=fetch):
        action, detail = "would_cancel", ""
        if live:
            # eBay lookups and earlier cancels take time: a win or an edit since
            # then stops this one.
            again = {d["item_id"] for d in decide(plan, get("/api/bids"), snipes, clock(),
                                                  fetch=fetch)}
            if c["item_id"] not in again:
                continue
            action, detail = remove(c["item_id"])
        line = {"at": clock().isoformat(), "action": action, "detail": detail, "why": c["why"],
                "end": c["end"].isoformat(),
                **{k: c[k] for k in ("item_id", "bid_id", "title", "seller", "max_bid",
                                     "shipping")}}
        if (c["bid_id"], action) not in done:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line) + "\n")
            out.append(line)
        elif action == "failed":  # logged once, but every failing run exits 1
            out.append(line)
    return out


def _fetcher() -> Fetch:
    """eBay lookups, one per listing per run. The token waits for the first."""
    seen: dict[str, tuple[dict | None, int | None]] = {}
    auth: list[Any] = []

    def fetch(item_id: str) -> tuple[dict | None, int | None]:
        if item_id not in seen:
            if not auth:
                client_id, client_secret, base_url = load_config()
                auth.extend((get_token(client_id, client_secret, base_url), base_url))
            seen[item_id] = fetch_item_with_status(item_id, *auth)
        return seen[item_id]
    return fetch


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ebay-leftovers",
                                 description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--register", metavar="PLAN",
                    help="the file `ebay-shipping-check --plan-out` wrote; needs --results")
    ap.add_argument("--results", help="the file `gixen add-batch --json-out` wrote")
    ap.add_argument("--live", action="store_true", help="cancel, not only record")
    args = ap.parse_args(argv)
    if bool(args.register) != bool(args.results):
        ap.error("--register and --results go together")
    base = _server_base()
    try:
        if not base:
            raise sc.CheckError("COMICS_SERVER_URL is not set")
        plan = read_plan(PLAN)
        if args.register:
            judged = sc._read_rows(args.register)
            results = json.loads(Path(args.results).read_text(encoding="utf-8"))
            plan, n = register(judged, results, sa._get(base, "/api/bids"), plan,
                               datetime.now(timezone.utc))
            PLAN.parent.mkdir(parents=True, exist_ok=True)
            tmp = PLAN.with_suffix(".tmp")
            tmp.write_text(json.dumps(plan, indent=1), encoding="utf-8")
            tmp.replace(PLAN)
            print(f"registered {n} of {len(judged)} checked bids")
            return
        live = args.live or os.environ.get("LEFTOVERS_LIVE") == "1"
        lines = run(plan, LOG, live=live, get=lambda path: sa._get(base, path), fetch=_fetcher(),
                    remove=lambda item_id: cancel(base, item_id),
                    clock=lambda: datetime.now(timezone.utc))
    except (sc.CheckError, sa.SlabAlertError, OSError, ValueError, KeyError) as e:
        print(f"error: {e!r}", file=sys.stderr)
        sys.exit(1)
    for line in lines:
        print(json.dumps(line))
    if any(line["action"] == "failed" for line in lines):
        sys.exit(1)


if __name__ == "__main__":
    main()
