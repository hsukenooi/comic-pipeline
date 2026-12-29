#!/usr/bin/env python3
"""The slab deals post in the Comics project (BUI-1680).

`ebay-slab-alerts` pushes one Markdown file per scan that found a deal,
`slab-deals/<date>_<time>.md`, to the `ticket-nightly-reports` branch of
claude-config. The Comics project's "Slab Deals Post" task posts new files as
written, daily at 5:15 PM Singapore time. Hsu Ken answers there in words, and a
session on the Mac Mini runs `ebay-slab-decide` (slab_decide.py).

The post is the whole record. A later session reads the eBay item ID from the
link and the max bid from the bold line, so neither may be reworded.
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from slab_deals import BEST_OFFER_ACCEPTED_RATIO

PROJECT = "slab-deals"
SGT = timezone(timedelta(hours=8), "Asia/Singapore")
PUBLISH_TIMEOUT = 240  # above project_report's own worst case for two tries
# claude-config owns the push (retries, and a read first so a push that landed
# without an answer is not repeated).
SHARED = Path.home() / ".claude" / "scripts" / "shared"
_PUBLISH = ("import sys; sys.path.insert(0, sys.argv[1]); import project_report as p; "
            "why = p.publish(sys.argv[2], sys.stdin.read().splitlines(), tries=2, pause=5, "
            "project=sys.argv[3]); sys.exit(why or 0)")


NOT_PUSHED = "slab post not pushed"


class PostError(Exception):
    """The post was not pushed."""


def usd(value: float) -> str:
    """Whole dollars bare, else with cents."""
    return f"${value:,.0f}" if value == int(value) else f"${value:,.2f}"


def _name(c: dict) -> str:
    return f"[{c['book']}](https://www.ebay.com/itm/{c['item_id']}), CGC {c['grade']:g}"


def _market(c: dict) -> str:
    """The market price and what it rests on, because the max bid depends on it."""
    n, basis = c.get("sales"), c.get("pricing_basis")
    if basis == "ladder":
        rests = ", estimated from sales at other grades"
    elif basis in ("direct", "lone_sale") and isinstance(n, int) and n > 0:
        rests = f", from {n} {'sale' if n == 1 else 'sales'} at this grade"
    else:
        rests = ""
    return f"Market price is about ${c['market']:,.0f}{rests}."


def deal(c: dict) -> list[str]:
    """One copy: the question in bold, then only what helps him answer it. The
    current bid, shipping, and tax are left out at his request (2026-12-29): most
    bids come at the end, and the max bid already allows for the other two."""
    facts = [_market(c)]
    if c["listing_type"] == "Auction":
        head = f"**Snipe {_name(c)}, up to ${c['max_bid']:,}?**"
        end = datetime.fromisoformat(c["end_date"].replace("Z", "+00:00")).astimezone(SGT)
        facts.append(f"It ends {end:%a, %b %-d at %-I:%M %p} Singapore time.")
        ask = "Say **snipe** or **skip**."
    else:
        if c.get("best_offer"):
            offer = int(round(c["price"] * BEST_OFFER_ACCEPTED_RATIO, 2))
            head = f"**Offer ${offer:,} on {_name(c)}?**"
            facts.append(f"The asking price is {usd(c['price'])}.")
        else:
            head = f"**Buy {_name(c)}, at {usd(c['price'])}?**"
        ask = "You buy it on eBay. Then say **bought** or **skip**."
    if "returns not accepted" in ((c.get("checks") or {}).get("flags") or []):
        facts.append("The seller takes no returns.")
    return [head, "", " ".join([*facts, ask])]


def render(copies: list[dict]) -> list[str]:
    """The post. Several copies are numbered, so he can answer "snipe 2"."""
    out: list[str] = []
    for n, c in enumerate(copies, 1):
        lines = deal(c)
        if len(copies) > 1:
            lines[0] = f"**{n}.** {lines[0]}"
        out += ([""] if out else []) + lines
    return out


def publish(lines: list[str], now: datetime, *, run=subprocess.run) -> str:
    """Push the post and return its file name. Raises PostError."""
    name = f"{now.astimezone(SGT):%Y-%m-%d_%H%M%S}"
    try:
        r: Any = run(["/usr/bin/python3", "-c", _PUBLISH, str(SHARED), name, PROJECT],
                     input="\n".join(lines), capture_output=True, text=True,
                     timeout=PUBLISH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PostError(f"{NOT_PUSHED}: {type(e).__name__}") from e
    if r.returncode != 0:
        why = (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1]
        raise PostError(f"{NOT_PUSHED}: {why[:200]}")
    return f"{PROJECT}/{name}.md"
