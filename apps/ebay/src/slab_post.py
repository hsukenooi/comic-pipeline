#!/usr/bin/env python3
"""The slab deals post in the Comics project (BUI-1680).

`ebay-slab-alerts` pushes one Markdown file per scan that found a deal,
`slab-deals/<date>_<time>.md`, to the `ticket-nightly-reports` branch of
claude-config. That push starts a thread in the Comics project, which posts the
file as written. Hsu Ken answers there in words, and a session on the Mac Mini
runs `ebay-slab-decide` (slab_buttons.py).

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


def _extras(c: dict, cfg: dict) -> str:
    """What the all-in price adds to the item price."""
    tax = f"{cfg['tax_rate']:.0%} tax"
    if not c["ship_used"]:
        return f"With free shipping and {tax}"
    about = "" if c.get("shipping") is not None else "about "
    return f"With {about}{usd(c['ship_used'])} shipping and {tax}"


def deal(c: dict, cfg: dict) -> list[str]:
    """One copy: the verdict in bold, why, and what to say back."""
    market = f"${c['market']:,.0f}"
    no_returns = ("The seller takes no returns."
                  if "returns not accepted" in ((c.get("checks") or {}).get("flags") or []) else "")
    if c["listing_type"] == "Auction":
        at_max = (c["max_bid"] + c["ship_used"]) * (1 + cfg["tax_rate"])
        end = datetime.fromisoformat(c["end_date"].replace("Z", "+00:00")).astimezone(SGT)
        head = f"**Worth a snipe up to ${c['max_bid']:,}: {_name(c)}**"
        why = (f"{_extras(c, cfg)}, a win at that max costs ${at_max:,.0f}, "
               f"{1 - at_max / c['market']:.0%} under the {market} market price. "
               f"The bid is {usd(c['price'])} now.")
        when = f"It ends {end:%a, %b %-d at %-I:%M %p} Singapore time."
        ask = "Say **snipe** or **skip**."
    else:
        when = ""
        if c.get("best_offer"):
            offer = int(round(c["price"] * BEST_OFFER_ACCEPTED_RATIO, 2))
            head = f"**Worth an offer of ${offer:,}: {_name(c)}**"
            when = f"The asking price is {usd(c['price'])}."
        else:
            head = f"**Worth buying now at {usd(c['price'])}: {_name(c)}**"
        why = (f"{_extras(c, cfg)}, that is ${c['expected']:,.0f}, "
               f"{c['discount']:.0%} under the {market} market price.")
        ask = "You buy it on eBay. Then say **bought** or **skip**."
    return [head, "", " ".join(x for x in (why, when, no_returns, ask) if x)]


def render(copies: list[dict], cfg: dict) -> list[str]:
    """The post. Several copies are numbered, so he can answer "snipe 2"."""
    out: list[str] = []
    for n, c in enumerate(copies, 1):
        lines = deal(c, cfg)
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
