#!/usr/bin/env python3
"""ebay-slab-alerts: Telegram alerts for CGC slabs worth buying (BUI-1419).

One scan, run once a day by `com.comics.slab-alerts`:

  1. Button presses are not read here (BUI-1562). `ebay-slab-buttons`
     (slab_buttons.py) runs every five minutes and alone calls `getUpdates`.
  2. Hunt list. `GET /api/comics/slab-watch` items with both `min_grade` and
     `ceiling` set whose wish-list tier is Must-Have. The other books are not
     searched or priced; the summary counts them as `not_must_have`. A server
     too old to send `wish_tier`, or no Must-Have book at all, fails the scan.
  3. Search. One eBay Browse search per book, screened by
     `slab_deals.screen_listings` (CGC blue label, the right book).
  4. Price. Every copy is priced all-in: item + shipping, plus tax at
     SLAB_ALERT_TAX_RATE on both. A Best Offer copy's item price is 0.89 x
     the ask (`slab_deals.BEST_OFFER_ACCEPTED_RATIO`). An auction uses its
     current bid. The max bid is the whole dollar, rounded down, that keeps
     the all-in price at or under min(threshold, ceiling), where threshold =
     (1 - SLAB_ALERT_MARGIN) x market.
  5. Seen-set. A copy alerted before comes back only when its expected price
     dropped, a Best Offer appeared, or an auction entered its last day.
  6. Market. `comic-fmv --batch` graded mode prices each remaining copy at its
     grade. The market price is the band median; only MEDIUM, MEDIUM-HIGH, or
     HIGH confidence can alert. A failed or missing price never alerts.
  7. Gate. grade >= min_grade, and then by listing type (BUI-1561):
     - Buy It Now is a deal: expected <= ceiling and expected <= threshold.
     - An auction is a snipe candidate, not a deal (its current bid says
       nothing about the final price): last day, and current bid < max bid.
  8. Checks. The vintage price floor (BUI-1437: pre-1975, CGC 9.6+, under
     half of market) drops Buy It Now copies only (BUI-1592): an auction's
     price is just its current bid. `slab_checks.check_listing` runs on the
     full item. A copy whose eBay "Variant Type" field names another printing
     than the hunted book is dropped (`edition_dropped.printing`). A weak seller drops the copy; no returns is shown in the
     alert, never dropped.
  9. Send. One Telegram message (HTML) per copy: Buy It Now first, largest
     discount first, then auctions by end time. The book name links to eBay.
     Buttons: auction "Snipe $N" / "Skip", Buy It Now "Open on eBay" / "Skip".
     This scan never bids: `ebay-slab-buttons` adds the snipe for a tap, at the
     `alerted_max_bid` this scan stores when it stamps the alert. At most MAX_PER_SCAN copies
     per scan, auctions picked first because they cannot wait; the rest alert
     next scan (`deferred` in the summary). No message when nothing qualifies.

  10. Drop memory (BUI-1449). A copy dropped after getItem (edition or
     vintage-price reason, a slab_checks drop, grade_mismatch, or the
     shipping re-gate) is stamped on the server (`dropped_reason`,
     `dropped_at`, `dropped_price`). Later scans keep observing it but do not
     send it to comic-fmv or getItem again until its price changes or
     SLAB_ALERT_DROP_TTL_DAYS pass (market, ceiling, and seller terms can
     change without a price change). A failed
     getItem is transient and is never stamped.

  11. Final prices (BUI-1563). After the alerts, `slab_finals.record_finals`
     stores what each alerted auction that has ended sold for,
     from Browse, or first from sold-comps.com when paid lookups are
     turned on. At most 10 auctions per scan. The summary counts
     `final_known` and `ended_below_max`. It never changes an alert, and a
     failure here is a stderr warning, not a failed scan.

  12. Priced auctions (BUI-1638). `priced_finals.collect` stores the end time
     and final price of every auction `comic-fmv` priced, raw books included,
     from free eBay lookups. It runs here because this scan is daily and
     already holds the eBay credentials. A failure is a stderr warning.

Every copy seen is logged on the server (`POST /api/comics/slab-alerts`):
first and last seen, and ended when a complete search no longer finds it.
A copy's alert state is written only after Telegram accepts its message, so
a failed send retries next scan rather than going silent, and the copies
already sent are not sent again.

Before the first search, `ebay-sold-comps --check-key` must pass (BUI-1657):
without the sold-price key no copy can be priced, so the scan fails there
instead of spending the day's eBay calls first.

A failed scan (exit 1) or a partial one (exit 2: a search, getItem, or
comic-fmv row failed) sends a short Telegram notice with the counts, so a
broken scan never reads as a quiet one. If Telegram is the failure, the
notice goes to stderr (the launchd log).

A clean scan pings the `slab-alerts` heartbeat, quiet or not; a failed or
partial one posts its failure (BUI-1664), so a scan that stops running shows
up too. A clean `--max-books` scan does not ping: it covers part of the list.

`--dry-run` prints the messages and writes nothing: no server writes, no
heartbeat, no Telegram calls, and `comic-fmv --probe`.

Delivery (BUI-1680): SLAB_ALERT_DELIVERY says where the deals go. `project`
pushes one post per scan (slab_post.py) that opens a thread in the Comics
project, and sends nothing to Telegram: a failed scan is then heard through the
heartbeat and the exit code, which failure-watch turns into a thread in the
Automations project. `both` does that and Telegram too. There, a post that was
not pushed makes the scan partial, and the Telegram alerts still go.

Env:
    SLAB_ALERT_DELIVERY          default telegram. telegram, both, or project
    SLAB_ALERT_MARGIN            default 0.10 (alert at <= 90% of market)
    SLAB_ALERT_TAX_RATE          default 0.08 (no tax estimate existed before)
    SLAB_ALERT_DEFAULT_SHIPPING  default 15.0 (used when the listing shows none)
    SLAB_ALERT_MAX_BOOKS         default 0 = every hunt-list book
    SLAB_ALERT_MAX_ITEM_FETCHES  default 40 (Browse getItem calls per scan)
    SLAB_ALERT_DROP_TTL_DAYS     default 7 (how long a remembered drop skips the
                                 copy at an unchanged price)
    SLAB_ALERT_MAX_FINAL_LOOKUPS default 0 = no paid lookups, Browse only. 1-10
                                 looks up that many ended auctions per scan on
                                 sold-comps.com first, one PAID request each
    SLAB_ALERT_STATE_FILE        default ~/.comics-server/slab-alerts-state.json
    SLAB_ALERT_READ_BUTTONS      default 1. 0 = send-only: no act/pass
                                 buttons, and `ebay-slab-buttons` reads nothing
                                 (getUpdates would consume another job's updates
                                 on a shared bot). Set it for both jobs
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  (else read from
                                 ~/.config/tasks-to-linear.env, those two lines only)
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

import priced_finals
import slab_checks
import slab_deals
import slab_finals
import slab_post
from comic_identity import slab_edition_reason, slab_printing_reason
from seller_scan import _server_base
from shipped_submit import ping_heartbeat

DEFAULT_MARGIN = 0.10
DEFAULT_TAX_RATE = 0.08
DEFAULT_SHIPPING = 15.0
DEFAULT_MAX_ITEM_FETCHES = 40
DEFAULT_DROP_TTL_DAYS = 7.0
DEFAULT_MAX_FINAL_LOOKUPS = 0  # paid sold-comps.com lookups are opt-in
MAX_PER_SCAN = 15  # one message per copy
LAST_DAY = timedelta(hours=24)
ALERT_CONFIDENCE = {"MEDIUM", "MEDIUM-HIGH", "HIGH"}
# comic-fmv's BUI-663 ledger-advisory row (fmv_runner.SOURCE_LEDGER_ADVISORY):
# a failed live fetch priced from stored comps, with `max_bid` withheld.
ADVISORY_SOURCES = {"ledger-advisory", "ledger_advisory"}
TELEGRAM_ENV_FILE = Path.home() / ".config" / "tasks-to-linear.env"
FMV_TIMEOUT = 3600
HEARTBEAT_PATH = "/api/heartbeat/slab-alerts"
_READ_TIMEOUT = 30


class SlabAlertError(Exception):
    """A hard failure: the scan stops and sends nothing."""


# --- Config -----------------------------------------------------------------


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
    except ValueError:
        raise SlabAlertError(f"{name}={raw!r} is not a number") from None
    if not lo <= val <= hi:
        raise SlabAlertError(f"{name}={raw!r} is outside {lo}-{hi}")
    return val


def read_buttons() -> bool:
    """SLAB_ALERT_READ_BUTTONS: 1 (default) sends and reads buttons; 0 is send-only."""
    raw = os.environ.get("SLAB_ALERT_READ_BUTTONS", "1").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise SlabAlertError(f"SLAB_ALERT_READ_BUTTONS={raw!r} is not 0 or 1")


def delivery() -> str:
    """SLAB_ALERT_DELIVERY: telegram (default), both, or project."""
    raw = os.environ.get("SLAB_ALERT_DELIVERY", "").strip().lower() or "telegram"
    if raw not in ("telegram", "both", "project"):
        raise SlabAlertError(f"SLAB_ALERT_DELIVERY={raw!r} is not telegram, both, or project")
    return raw


def config() -> dict[str, float]:
    return {
        "margin": _env_float("SLAB_ALERT_MARGIN", DEFAULT_MARGIN, 0.0, 0.9),
        "tax_rate": _env_float("SLAB_ALERT_TAX_RATE", DEFAULT_TAX_RATE, 0.0, 0.3),
        "default_shipping": _env_float("SLAB_ALERT_DEFAULT_SHIPPING", DEFAULT_SHIPPING,
                                       0.0, 500.0),
        "max_books": int(_env_float("SLAB_ALERT_MAX_BOOKS", 0, 0, 10000)),
        "max_item_fetches": int(_env_float("SLAB_ALERT_MAX_ITEM_FETCHES",
                                           DEFAULT_MAX_ITEM_FETCHES, 0, 10000)),
        "drop_ttl_days": _env_float("SLAB_ALERT_DROP_TTL_DAYS", DEFAULT_DROP_TTL_DAYS,
                                    0.0, 365.0),
        "max_final_lookups": int(_env_float("SLAB_ALERT_MAX_FINAL_LOOKUPS",
                                            DEFAULT_MAX_FINAL_LOOKUPS, 0,
                                            slab_finals.MAX_CHECKS)),
    }


def drop_remembered(prev: dict | None, price: float, cfg: dict, now: datetime) -> bool:
    """True when `prev` holds a drop at this price younger than the TTL.
    Missing or unparseable `dropped_at` means no skip (an old server's rows
    carry none of the drop keys)."""
    if not prev or not prev.get("dropped_reason") or prev.get("dropped_price") is None:
        return False
    try:
        if abs(float(prev["dropped_price"]) - price) >= 0.005:
            return False
        at = datetime.fromisoformat(str(prev.get("dropped_at")).replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    ttl = cfg.get("drop_ttl_days", DEFAULT_DROP_TTL_DAYS)
    return timedelta(0) <= now - at < timedelta(days=ttl)


def _state_file() -> Path:
    raw = os.environ.get("SLAB_ALERT_STATE_FILE")
    return Path(raw) if raw else Path.home() / ".comics-server" / "slab-alerts-state.json"


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise SlabAlertError(f"state file {path} is unreadable: {e}") from e
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict) -> None:
    """Atomic: a crash mid-write leaves the old file, never a torn one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".slab-alerts-")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())  # ebay-slab-buttons relies on this before it bids
    os.replace(tmp, path)


_LOCK_HANDLE = None


def try_lock(state_path: Path):
    """The open handle of an exclusive lock beside `state_path`, or None when
    another process holds it. Closing the handle (or exiting) releases it."""
    import fcntl
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(state_path.with_suffix(".lock"), "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _lock(state_path: Path) -> None:
    """One live scan at a time (launchd plus a manual run would double-alert).
    The lock is held until the process exits."""
    global _LOCK_HANDLE
    fh = try_lock(state_path)
    if fh is None:
        raise SlabAlertError("another ebay-slab-alerts scan is running")
    _LOCK_HANDLE = fh


def telegram_creds(env_file: Path = TELEGRAM_ENV_FILE) -> tuple[str, str]:
    """TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from the environment, else the
    two matching lines of the env file (nothing else in it is read)."""
    vals = {k: os.environ.get(k) for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}
    if not all(vals.values()) and env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            key, sep, val = line.partition("=")
            if sep and key in vals and not vals[key]:
                vals[key] = val.strip().strip('"').strip("'")
    if not all(vals.values()):
        raise SlabAlertError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
    return vals["TELEGRAM_BOT_TOKEN"], vals["TELEGRAM_CHAT_ID"]


# --- Telegram ---------------------------------------------------------------


def telegram_call(token: str, method: str, payload: dict, *, retries: int = 3,
                  sleep=time.sleep) -> Any:
    """POST one Bot API method. Honors a 429 `retry_after` up to 60 s, then
    gives up. Errors never carry the token (it is in the URL)."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    for attempt in range(retries):
        try:
            resp = requests.post(url, json=payload, timeout=_READ_TIMEOUT)
        except requests.exceptions.RequestException as e:
            raise SlabAlertError(
                f"telegram {method} failed: {str(e).replace(token, '<token>')}") from None
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code == 429 and attempt < retries - 1:
            params = data.get("parameters") if isinstance(data, dict) else None
            wait = (params or {}).get("retry_after", 5)
            if not isinstance(wait, (int, float)) or wait > 60:
                raise SlabAlertError(f"telegram {method} rate-limited ({wait}s)")
            sleep(wait)
            continue
        if not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description") if isinstance(data, dict) else None
            raise SlabAlertError(
                f"telegram {method} HTTP {resp.status_code}: {desc or 'no description'}")
        return data.get("result")
    raise SlabAlertError(f"telegram {method} still rate-limited after {retries} tries")


# --- Comics server ----------------------------------------------------------


def _get(base: str, path: str, params: dict | None = None) -> Any:
    try:
        resp = requests.get(f"{base}{path}", params=params, timeout=_READ_TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise SlabAlertError(f"GET {path} failed: {e}") from e
    if resp.status_code != 200:
        raise SlabAlertError(f"GET {path} HTTP {resp.status_code}: {resp.text[:160]}")
    return resp.json()


def _post(base: str, path: str, body: dict) -> Any:
    try:
        resp = requests.post(f"{base}{path}", json=body, timeout=_READ_TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise SlabAlertError(f"POST {path} failed: {e}") from e
    if resp.status_code != 200:
        raise SlabAlertError(f"POST {path} HTTP {resp.status_code}: {resp.text[:160]}")
    return resp.json()


def hunt_list(base: str) -> list[dict]:
    data = _get(base, "/api/comics/slab-watch")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise SlabAlertError("slab-watch returned no items list")
    return [i for i in items if isinstance(i, dict) and i.get("comic_id")
            and i.get("title") and i.get("issue") is not None
            and i.get("min_grade") is not None and i.get("ceiling") is not None]


def must_haves(books: list[dict]) -> list[dict]:
    """The hunt-list books tiered Must-Have on the wish list. Fails rather
    than returning none: an empty scan would read as a quiet day."""
    if any("wish_tier" not in b for b in books):
        raise SlabAlertError("the comics server does not send wish_tier; deploy it first")
    kept = [b for b in books if b["wish_tier"] == "must_have"]
    if books and not kept:
        raise SlabAlertError(f"none of the {len(books)} hunt-list books is a Must-Have")
    return kept


# --- Pricing and gates ------------------------------------------------------


def expected_price(copy: dict, cfg: dict) -> tuple[float, float]:
    """(expected all-in, shipping used). Best Offer item price is 0.89 x ask."""
    ship = copy.get("shipping")
    ship = cfg["default_shipping"] if ship is None else float(ship)
    item = copy["price"]
    if copy.get("best_offer") and copy.get("listing_type") != "Auction":
        item = item * slab_deals.BEST_OFFER_ACCEPTED_RATIO
    return round((item + ship) * (1 + cfg["tax_rate"]), 2), ship


def item_cap(all_in_cap: float, ship: float, cfg: dict) -> float:
    """Item price (bid or offer) that keeps the all-in price at `all_in_cap`."""
    return max(round(all_in_cap / (1 + cfg["tax_rate"]) - ship, 2), 0.0)


def _end(copy: dict) -> datetime | None:
    raw = copy.get("end_date")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def in_last_day(copy: dict, now: datetime) -> bool:
    end = _end(copy)
    return copy.get("listing_type") == "Auction" and end is not None and end - now <= LAST_DAY


def needs_alert(copy: dict, prev: dict | None, now: datetime) -> bool:
    """The seen-set rule: alert a copy once, then again only on a price drop,
    a new Best Offer, or an auction entering its last day."""
    if not prev or not prev.get("last_alerted_at"):
        return True
    alerted = prev.get("alerted_expected")
    # A drop must be real money (1% or $1, whichever is more), so a shuffled
    # shipping option or rounding never re-sends the same copy.
    if alerted is None or copy["expected"] <= float(alerted) - max(1.0, 0.01 * float(alerted)):
        return True
    if copy.get("best_offer") and not prev.get("alerted_best_offer"):
        return True
    return in_last_day(copy, now) and not prev.get("alerted_last_day")


def run_fmv(rows: list[dict], *, probe: bool) -> dict[str, dict]:
    """comic-fmv --batch graded mode -> {item_id: fmv dict}. Hard-fails on any
    error: a failed price must never read as a cheap copy."""
    if not rows:
        return {}
    with tempfile.TemporaryDirectory(prefix="slab-alerts-") as d:
        batch, out = Path(d) / "batch.json", Path(d) / "out.json"
        batch.write_text(json.dumps(rows))
        cmd = ["comic-fmv", "--batch", str(batch), "--out", str(out), "--quiet"]
        if probe:
            cmd.append("--probe")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=FMV_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SlabAlertError(f"comic-fmv failed to run: {e}") from e
        if proc.returncode != 0:
            raise SlabAlertError(
                f"comic-fmv exited {proc.returncode}: {proc.stderr.strip()[-300:]}")
        try:
            results = json.loads(out.read_text())
        except (OSError, ValueError) as e:
            raise SlabAlertError(f"comic-fmv output unreadable: {e}") from e
    by_item: dict[str, dict] = {}
    for r in results if isinstance(results, list) else []:
        if not isinstance(r, dict):
            continue
        item_id = (r.get("input") or {}).get("item_id")
        if item_id:
            by_item[str(item_id)] = fmv_of_row(r)
    return by_item


def check_price_key() -> None:
    """Fail before the first eBay search when no copy could be priced anyway
    (BUI-1657). Runs the same PATH command comic-fmv does, because a bad
    install breaks that one. Free: no paid lookup, and no key is printed."""
    try:
        proc = subprocess.run(["ebay-sold-comps", "--check-key"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SlabAlertError(f"ebay-sold-comps failed to run: {e}") from e
    if proc.returncode != 0:
        raise SlabAlertError("price key check failed before any eBay search: "
                             f"{proc.stderr.strip()[-300:]}")


def fmv_of_row(row: dict) -> dict:
    """The fmv dict of one comic-fmv batch row. A degraded row (`error` set,
    or a BUI-663 ledger-advisory band) exits 0 yet is not a live price, so it
    is tagged `fmv_failed` and `market_of` never prices from it."""
    fmv = row.get("fmv") if isinstance(row.get("fmv"), dict) else {}
    if row.get("error") or row.get("source") in ADVISORY_SOURCES:
        why = "ledger advisory" if row.get("source") in ADVISORY_SOURCES else "error"
        return {**fmv, "fmv_failed": f"comic-fmv {why}: {str(row.get('error') or '')[:120]}"}
    return fmv


def market_of(fmv: dict) -> tuple[float | None, str | None, str | None]:
    """(market, confidence, skip reason). Market is the band median; a
    failed, advisory, refused, uncapped (auction only), or below-MEDIUM row
    has no usable market."""
    conf = str(fmv.get("confidence") or "").upper() or None
    if fmv.get("fmv_failed"):
        return None, conf, str(fmv["fmv_failed"])
    if fmv.get("ledger_advisory"):
        return None, conf, "ledger advisory band"
    if fmv.get("flag_reason"):
        return None, conf, f"fmv refused ({fmv['flag_reason']})"
    if conf not in ALERT_CONFIDENCE:
        return None, conf, f"confidence {conf or 'none'}"
    med = fmv.get("median")
    if not isinstance(med, (int, float)) or isinstance(med, bool) or med <= 0:
        return None, conf, "no median"
    # comic-fmv withholds a cap it will not stand behind. A Buy It Now row is
    # the exception: R34 nulls its max_bid by design and tags it `bin_listing`
    # (there is no auction to snipe), and its band still stands (BUI-1423).
    if fmv.get("max_bid") is None and not fmv.get("bin_listing"):
        return None, conf, "no max bid"
    return float(med), conf, None


# --- Scan -------------------------------------------------------------------


def _keyword(title: str, issue: str) -> str:
    return f"{slab_deals._LEADING_ARTICLE_RE.sub('', title)} #{issue} CGC"


_EDITION_RULES = {"signature", "marker", "lot", "mmyy", "pubyear", "vintage_price",
                  "printing"}
# BUI-1437: a pre-1975 CGC 9.6+ listed under this fraction of market is
# treated as a wrong edition (rule 8 price floor). Not for auctions (BUI-1592):
# their price is only the current bid.
VINTAGE_PRICE_FLOOR_FRACTION = 0.5


def _unarticled(title: str) -> str:
    return slab_deals._LEADING_ARTICLE_RE.sub("", title)


def _log_drop(item_id: str, book: str, reason: str, stats: dict | None) -> None:
    """Log a slab-edition drop to stderr and tally it by rule in
    stats["edition_dropped"]: signature, marker, lot, mmyy, pubyear,
    vintage_price, printing, or adjacency (any series/issue-adjacency reason)."""
    print(f"edition drop: {item_id} {book}: {reason}", file=sys.stderr)
    if stats is not None:
        by = stats.setdefault("edition_dropped", {})
        key = re.split(r"[:\s]", reason.strip(), maxsplit=1)[0]
        if key not in _EDITION_RULES:
            key = "adjacency"
        by[key] = by.get(key, 0) + 1


def _specifics(item: dict) -> dict[str, str]:
    """The item's localizedAspects as {name: value} (the checker reads "Publication Year")."""
    raw = item.get("localizedAspects")
    out: dict[str, str] = {}
    for a in raw if isinstance(raw, list) else []:
        if isinstance(a, dict) and a.get("name") and a.get("value") not in (None, ""):
            out[str(a["name"]).strip()] = str(a["value"]).strip()
    return out


def scan_book(book: dict, cfg: dict, prev_rows: dict[str, dict], now: datetime,
              search=slab_deals.search_listings,
              stats: dict | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """(observations, eligible copies, ended observations) for one book.
    A copy whose title fails the slab edition checker is logged, counted in
    `stats`, and not observed. An auction with more than LAST_DAY left, or no
    end date, is observed but held out of `eligible` (counted `auction_held`)."""
    title, issue = book["title"], str(book["issue"])
    try:
        year = int(book["year"]) if book.get("year") not in (None, "") else None
    except (TypeError, ValueError):
        year = None
    raw = search(_keyword(title, issue), max_results=slab_deals.DEFAULT_MAX_RESULTS)
    by_id = {str(i.get("item_id")): i for i in raw if isinstance(i, dict)}
    kept, _dropped = slab_deals.screen_listings(raw, title=title, issue=issue, year=year)
    stamp = now.isoformat()
    observations, eligible = [], []
    seen: set[str] = set()
    for c in kept:
        item_id = str(c.get("item_id") or "")
        if not item_id or c.get("grade") is None:
            continue
        reason = slab_edition_reason(
            c.get("title") or "", {"title": _unarticled(title), "issue": issue, "year": year})
        seen.add(item_id)  # a live drop is not an ended listing
        if reason:
            _log_drop(item_id, f"{title} #{issue}", reason, stats)
            continue
        src = by_id.get(item_id, {})
        copy = {
            "item_id": item_id, "comic_id": book["comic_id"], "book": f"{title} #{issue}",
            "title": (c.get("title") or "")[:300], "grade": float(c["grade"]),
            "listing_type": c.get("listing_type"), "best_offer": bool(src.get("best_offer")),
            "price": float(c["price"]), "shipping": src.get("shipping"),
            "end_date": c.get("end_date_iso"), "url": c.get("url"),
            "page_quality": c.get("page_quality") or "unknown",
            "min_grade": float(book["min_grade"]), "ceiling": float(book["ceiling"]),
            "year": year, "issue": issue, "series": title, "variant": book.get("variant"),
        }
        copy["expected"], copy["ship_used"] = expected_price(copy, cfg)
        obs = {k: copy[k] for k in ("item_id", "comic_id", "title", "grade", "listing_type",
                                    "best_offer", "price", "shipping", "expected", "end_date")}
        obs["last_seen_at"] = stamp
        prev = prev_rows.get(item_id)
        if prev is None:
            obs["first_seen_at"] = stamp
        elif prev.get("ended_at"):
            obs["ended_at"] = None  # seen again: a search missed it once
        observations.append(obs)
        # Old/new skew: an old server returns rows without the drop keys, and
        # .get() reads that as "no drop".
        # BUI-1592: an auction stamped by the old price floor is not held back.
        floored_auction = (copy["listing_type"] == "Auction"
                           and str((prev or {}).get("dropped_reason")).startswith("vintage_price"))
        if not floored_auction and drop_remembered(prev, copy["price"], cfg, now):
            if stats is not None:  # dropped before at this price: skip the refetch
                stats["drop_remembered"] = stats.get("drop_remembered", 0) + 1
            continue
        if (copy["grade"] >= copy["min_grade"] and copy["expected"] <= copy["ceiling"]
                and needs_alert(copy, prev, now)):
            if copy["listing_type"] == "Auction" and not in_last_day(copy, now):
                if stats is not None:  # held until its last day
                    stats["auction_held"] = stats.get("auction_held", 0) + 1
                continue
            eligible.append(copy)
    ended = []
    if len(raw) < slab_deals.DEFAULT_MAX_RESULTS:  # a capped search proves nothing
        for item_id, prev in prev_rows.items():
            if (prev.get("comic_id") == book["comic_id"] and not prev.get("ended_at")
                    and item_id not in seen):
                ended.append({"item_id": item_id, "ended_at": stamp})
    return observations, eligible, ended


def fmv_rows(copies: list[dict]) -> list[dict]:
    rows = []
    for c in copies:
        (row,) = slab_deals.fmv_batch([c], title=c["series"], issue=c["issue"],
                                      year=c["year"], publisher=None)
        rows.append(row)
    return rows


def price_gate(c: dict, cfg: dict) -> bool:
    """Set the copy's `max_bid` and `discount`, and say whether its price
    alerts. `max_bid` is computed only here, as whole dollars rounded down, so
    the text, the button, and any later bid are one value that never exceeds
    the cap. Call again after `expected` or `ship_used` changes."""
    cap = min(c["threshold"], c["ceiling"])
    c["max_bid"] = math.floor(item_cap(cap, c["ship_used"], cfg))
    c["discount"] = round(1 - c["expected"] / c["market"], 4)
    if c.get("listing_type") == "Auction":
        return c["price"] < c["max_bid"]
    return c["expected"] <= cap


def gate(copies: list[dict], fmvs: dict[str, dict], cfg: dict) -> list[dict]:
    """Copies that clear the confidence and price gates, with market added."""
    out = []
    for c in copies:
        row = fmvs.get(c["item_id"])
        market, conf, skip = market_of(row or {"fmv_failed": "no comic-fmv row"})
        c["confidence"] = conf
        if market is None:
            c["unpriced"] = skip
            c["fmv_failed"] = not row or bool(row.get("fmv_failed"))
            continue
        c["market"] = market
        c["sales"], c["pricing_basis"] = row.get("n"), row.get("pricing_basis")
        c["threshold"] = round((1 - cfg["margin"]) * market, 2)
        if price_gate(c, cfg):
            out.append(c)
    return out


_GRADE_NUM_RE = re.compile(r"(?<![\d.])(10(?:\.0)?|\d\.\d|\d)(?![\d.])")


def aspect_grade(raw: Any) -> float | None:
    """The numeric grade in a Grade aspect ("9.8", "NM/M 9.8"), or None when
    it holds no single 0.5-10 number."""
    nums = {float(m) for m in _GRADE_NUM_RE.findall(str(raw or ""))}
    nums = {n for n in nums if 0.5 <= n <= 10.0}
    return nums.pop() if len(nums) == 1 else None


def _send_order(c: dict) -> tuple:
    """Buy It Now first, largest discount first, then auctions by end time."""
    if c.get("listing_type") != "Auction":
        return (0, -c["discount"])
    end = _end(c)
    return (1, end.timestamp() if end else math.inf)


def _urgency_order(c: dict) -> tuple:
    """Who gets a capped slot: auctions cannot wait for the next scan."""
    kind, rank = _send_order(c)
    return (-kind, rank)


def check_copies(copies: list[dict], cfg: dict, fetch,
                 prev_rows: dict[str, dict] | None = None,
                 now: datetime | None = None,
                 stats: dict[str, int] | None = None) -> list[dict]:
    """Pre-alert checks on the full item, auctions first, up to
    SLAB_ALERT_MAX_ITEM_FETCHES; the result is in send order. A failed fetch never alerts (`fetch_failed`).
    A Grade aspect that disagrees with the title grade the copy was priced
    at skips it (`grade_mismatch`). When the item shows shipping the
    summary did not, the copy is re-priced and re-gated, including the
    seen-set rule (else a default-shipping estimate below the real cost
    would read as a price drop every scan)."""
    prev_rows = prev_rows or {}
    now = now or datetime.now(timezone.utc)
    stats = stats if stats is not None else {}
    for k in ("fetch_failed", "grade_mismatch"):
        stats.setdefault(k, 0)
    drops: list[dict] = stats.setdefault("drops", [])  # BUI-1449 stamps for scan()

    def drop(c: dict, why: str) -> None:
        drops.append({"item_id": c["item_id"], "dropped_reason": why[:40],
                      "dropped_at": now.isoformat(), "dropped_price": c["price"]})
    out = []
    for c in sorted(copies, key=_urgency_order)[:cfg["max_item_fetches"]]:
        try:
            item = fetch(c["item_id"])
        except Exception as e:  # noqa: BLE001 - one bad getItem must not sink the scan
            print(f"warning: getItem {c['item_id']} failed: {e}", file=sys.stderr)
            item = None
        if not isinstance(item, dict):
            stats["fetch_failed"] += 1
            continue
        vintage = ({"grade": c["grade"], "price": c["price"], "price_floor": VINTAGE_PRICE_FLOOR_FRACTION * c["market"]}
                   if c.get("listing_type") != "Auction"
                   and c.get("year") is not None and c["year"] < 1975
                   and c.get("market") is not None else {})
        reason = slab_edition_reason(
            c.get("title") or "",
            {"title": _unarticled(c["series"]), "issue": c["issue"], "year": c["year"]},
            _specifics(item), **vintage) or slab_printing_reason(
                c.get("title"), _specifics(item), c.get("variant"))
        if reason:
            _log_drop(c["item_id"], c["book"], reason, stats)
            drop(c, reason)
            continue
        verdict = slab_checks.check_listing(item)
        if verdict["verdict"] == "drop":
            drop(c, "slab_checks")
            continue
        cert_grade = aspect_grade(verdict["cert"].get("grade"))
        if cert_grade is not None and abs(cert_grade - c["grade"]) > 0.01:
            stats["grade_mismatch"] += 1
            drop(c, "grade_mismatch")
            continue
        if c.get("shipping") is None:
            from ebay_fetch import summary_shipping_usd
            ship = summary_shipping_usd(item)
            if ship is not None:
                c["shipping"] = ship
                c["expected"], c["ship_used"] = expected_price(c, cfg)
                if not price_gate(c, cfg):
                    drop(c, "shipping")  # price-driven only; an already-alerted skip is not stamped
                    continue
                if not needs_alert(c, prev_rows.get(c["item_id"]), now):
                    continue
        c["checks"] = verdict
        out.append(c)
    out.sort(key=_send_order)
    return out


_usd = slab_post.usd


def _message_text(c: dict, now: datetime) -> str:
    """The two HTML lines of one copy's alert."""
    name = html.escape(c["book"])
    if c.get("url"):
        name = f'<a href="{html.escape(c["url"])}">{name}</a>'
    head = [name, f"CGC {c['grade']:g}"]
    market = f"market ${c['market']:,.0f}"
    if c["listing_type"] == "Auction":
        end = _end(c)
        hours = int((end - now).total_seconds() // 3600) if end else None
        head.append("auction" if hours is None else
                    f"auction ends in {f'{hours}h' if hours >= 1 else 'under 1h'}")
        body = [f"Snipe up to ${c['max_bid']:,}", market, f"current bid {_usd(c['price'])}"]
    else:
        head.append("Buy It Now")
        body = [f"${c['expected']:,.0f} all-in", market, f"{c['discount']:.0%} under"]
        if c.get("best_offer"):
            # The all-in figure assumes an accepted offer, not the ask.
            offer = math.floor(round(c["price"] * slab_deals.BEST_OFFER_ACCEPTED_RATIO, 2))
            body[0] = f"Offer ${offer:,} (ask {_usd(c['price'])}) · about {body[0]}"
    if "returns not accepted" in (c["checks"].get("flags") or []):
        body.append("No returns")
    return f"{' · '.join(head)}\n{' · '.join(body)}"


def _keyboard(c: dict, buttons: bool) -> list[dict]:
    """One row of buttons. `buttons` False (send-only) leaves no callbacks."""
    skip = {"text": "Skip", "callback_data": f"sa:pass:{c['item_id']}"}
    if c["listing_type"] == "Auction":
        snipe = {"text": f"Snipe ${c['max_bid']:,}",
                 "callback_data": f"sa:act:{c['item_id']}"}
        return [snipe, skip] if buttons else []
    row = [{"text": "Open on eBay", "url": c["url"]}] if c.get("url") else []
    return row + [skip] if buttons else row


def render(alerts: list[dict], now: datetime, *,
           buttons: bool = True) -> list[tuple[dict, dict]]:
    """[(copy, sendMessage payload without chat_id)] in send order, at most
    MAX_PER_SCAN. A copy left out is not marked alerted: it alerts next scan."""
    picked = sorted(alerts, key=_urgency_order)[:MAX_PER_SCAN]
    messages = []
    for c in sorted(picked, key=_send_order):
        payload: dict[str, Any] = {"text": _message_text(c, now), "parse_mode": "HTML",
                                   "disable_web_page_preview": True}
        row = _keyboard(c, buttons)
        if row:
            payload["reply_markup"] = {"inline_keyboard": [row]}
        messages.append((c, payload))
    return messages


def _default_fetch():
    from ebay_fetch import fetch_item, get_token, load_config
    client_id, client_secret, base_url = load_config()
    token = get_token(client_id, client_secret, base_url)
    return lambda item_id: fetch_item(item_id, token, base_url)


def _finals(base: str, prev_rows: dict[str, dict], now: datetime, cfg: dict,
            *, dry_run: bool) -> dict[str, int]:
    """Step 11. The alerts are out already, so nothing here may fail the scan."""
    try:
        return slab_finals.record_finals(
            list(prev_rows.values()), now, max_lookups=cfg["max_final_lookups"],
            dry_run=dry_run,
            post=lambda copies: _post(base, "/api/comics/slab-alerts", {"copies": copies}))
    except Exception as e:  # noqa: BLE001
        print(f"warning: final prices not recorded: {type(e).__name__}: {e}", file=sys.stderr)
        return {"final_known": 0, "ended_below_max": 0}


def _priced_finals(base: str, now: datetime) -> dict[str, int]:
    """Step 12. Like `_finals`, it may never fail the scan."""
    try:
        return priced_finals.collect(lambda path: _get(base, path),
                                     lambda path, body: _post(base, path, body), now,
                                     archive=_state_file().with_name("priced-listings.jsonl"))
    except (Exception, SystemExit) as e:  # noqa: BLE001 - load_config exits on no creds
        print(f"warning: priced auctions not checked: {type(e).__name__}: {e}",
              file=sys.stderr)
        return {}


def scan(*, dry_run: bool, max_books: int | None = None, now: datetime | None = None,
         search=slab_deals.search_listings, fetch=None, fmv=run_fmv,
         out=print) -> dict:
    now = now or datetime.now(timezone.utc)
    cfg = config()
    if max_books is not None:
        cfg["max_books"] = max_books
    base = _server_base()
    if not base:
        raise SlabAlertError("COMICS_SERVER_URL is not set")
    try:
        slab_deals._health_gate(base)
    except slab_deals.SlabDealsError as e:
        raise SlabAlertError(str(e)) from e
    check_price_key()
    warnings: list[str] = []
    buttons = read_buttons()
    where = delivery()
    if not dry_run:
        _lock(_state_file())
    hunted = hunt_list(base)
    books = must_haves(hunted)
    not_must_have = len(hunted) - len(books)
    if cfg["max_books"]:
        books = books[:cfg["max_books"]]
    listed = _get(base, "/api/comics/slab-alerts")
    prev_rows = {str(r["item_id"]): r for r in (listed.get("copies") or [])
                 if isinstance(r, dict) and r.get("item_id")}
    if buttons and any("alerted_max_bid" not in r for r in prev_rows.values()):
        # An older server ignores the field, so a Snipe tap would find no price.
        warnings.append("the comics server does not store alerted_max_bid; deploy it, "
                        "or Snipe taps will add nothing")
        print(f"warning: {warnings[-1]}", file=sys.stderr)
    observations, eligible, errors = [], [], []
    stats: dict[str, Any] = {"fetch_failed": 0, "grade_mismatch": 0,
                             "auction_held": 0, "drop_remembered": 0,
                             "edition_dropped": {}}
    for book in books:
        try:
            obs, elig, ended = scan_book(book, cfg, prev_rows, now, search=search,
                                         stats=stats)
        except slab_deals.SlabDealsError as e:
            errors.append(f"{book.get('title')} #{book.get('issue')}: {e}")
            continue
        observations += obs + ended
        have = {e["item_id"] for e in eligible}
        eligible += [e for e in elig if e["item_id"] not in have]
    fmvs = fmv(fmv_rows(eligible), probe=dry_run)
    passed = gate(eligible, fmvs, cfg)
    for o in observations:  # log the market seen, alerted or not
        c = next((e for e in eligible if e["item_id"] == o["item_id"]), None)
        if c and c.get("market"):
            o["market"], o["confidence"] = c["market"], c["confidence"]
    alerts = (check_copies(passed, cfg, fetch or _default_fetch(), prev_rows, now, stats)
              if passed else [])
    drops = stats.pop("drops", [])
    messages = render(alerts, now, buttons=buttons)
    post = slab_post.render([c for c, _ in messages]) if where != "telegram" else []
    summary = {"books": len(books), "not_must_have": not_must_have,
               "copies": len(observations), "eligible": len(eligible),
               "unpriced": sum(1 for c in eligible if c.get("unpriced")),
               "fmv_failed": sum(1 for c in eligible if c.get("fmv_failed")),
               "priced_pass": len(passed), **stats, "alerts": len(messages),
               "deferred": len(alerts) - len(messages),
               "errors": errors, "warnings": warnings}
    if dry_run:
        texts = [m["text"] for _, m in messages] if where != "project" else []
        out("\n\n".join([*texts, *(["\n".join(post)] if post else [])])
            or "No copies qualify; no message would be sent.")
        summary.update(_finals(base, prev_rows, now, cfg, dry_run=True))
        out(json.dumps(summary))
        return summary
    if observations:
        _post(base, "/api/comics/slab-alerts", {"copies": observations})
    sent: set[str] = set()
    try:
        if post:
            try:
                summary["post"] = slab_post.publish(post, now)
            except slab_post.PostError as e:
                if where == "project":  # nothing told him, so nothing is stamped
                    raise SlabAlertError(str(e)) from e
                errors.append(str(e))
        if messages:
            if where != "project":
                token, chat_id = telegram_creds()
            for c, message in messages:
                if where != "project":
                    telegram_call(token, "sendMessage", {"chat_id": chat_id, **message})
                # Stamped per copy, so a later failure never re-sends this one.
                _post(base, "/api/comics/slab-alerts", {"copies": [
                    {"item_id": c["item_id"], "last_alerted_at": now.isoformat(),
                     "alerted_expected": c["expected"],
                     "alerted_best_offer": c["best_offer"],
                     "alerted_last_day": in_last_day(c, now),
                     # The price a Snipe tap (BUI-1562) or ebay-slab-decide bids:
                     # what the button and the post say.
                     "alerted_max_bid": (c["max_bid"] if c["listing_type"] == "Auction"
                                         else None),
                     "dropped_reason": None, "dropped_at": None, "dropped_price": None}]})
                sent.add(c["item_id"])
    finally:  # after the sends, so bookkeeping never delays an alert
        drops = [d for d in drops if d["item_id"] not in sent]
        if drops:
            _post(base, "/api/comics/slab-alerts", {"copies": drops})
    summary.update(_finals(base, prev_rows, now, cfg, dry_run=False))
    summary.update(_priced_finals(base, now))
    out(json.dumps(summary))
    return summary


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="ebay-slab-alerts",
        description="Scan the Must-Have books on the slab hunt list and send one "
                    "Telegram alert per CGC copy: "
                    "Buy It Now at or under the margin below market, or an auction in "
                    "its last day still under its max bid. Never bids or buys.",
        epilog="Env: SLAB_ALERT_MARGIN (0.10), SLAB_ALERT_TAX_RATE (0.08), "
               "SLAB_ALERT_DEFAULT_SHIPPING (15), SLAB_ALERT_MAX_BOOKS (0 = all), "
               "SLAB_ALERT_MAX_ITEM_FETCHES (40), SLAB_ALERT_DROP_TTL_DAYS (7), "
               "SLAB_ALERT_MAX_FINAL_LOOKUPS (0 = no paid lookups), "
               "SLAB_ALERT_STATE_FILE, "
               "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.")
    p.add_argument("--dry-run", action="store_true",
                   help="Print the messages; write nothing and call no Telegram API "
                        "(comic-fmv runs with --probe)")
    p.add_argument("--max-books", type=int, default=None,
                   help="Scan only the first N hunt-list books (overrides SLAB_ALERT_MAX_BOOKS)")
    args = p.parse_args(argv)
    try:
        summary = scan(dry_run=args.dry_run, max_books=args.max_books)
    except SystemExit as e:  # ebay_fetch.load_config exits on missing eBay creds
        if e.code in (0, None):
            raise
        _fail(f"Error: exited {e.code} (see log)", dry_run=args.dry_run, code=1)
    except Exception as e:  # noqa: BLE001 - every failure must be heard
        msg = str(e) if isinstance(e, SlabAlertError) else f"{type(e).__name__}: {e}"
        _fail(f"Error: {msg}", dry_run=args.dry_run, code=1)
    problems = partial_problems(summary)
    if problems:
        _fail("Incomplete: " + "; ".join(problems), dry_run=args.dry_run, code=2)
    if not args.dry_run and args.max_books is None:  # a hand-limited scan is no proof
        ping_heartbeat(_server_base(), True, f"{summary.get('alerts', 0)} alerts sent",
                       path=HEARTBEAT_PATH)


def partial_problems(summary: dict) -> list[str]:
    """What made a finished scan incomplete, or [] for a clean (maybe quiet) one.
    Search errors, getItem failures, and failed comic-fmv rows each could hide
    a deal; `unpriced`, `grade_mismatch`, and warnings ride along as context."""
    errors = summary.get("errors") or []
    if not (errors or summary.get("fetch_failed") or summary.get("fmv_failed")):
        return []
    out = []
    if errors:
        searches = [e for e in errors if not e.startswith(slab_post.NOT_PUSHED)]
        if searches:
            out.append(f"{len(searches)} of {summary.get('books', '?')} searches failed "
                       f"({'; '.join(searches)[:300]})")
        out += [e for e in errors if e.startswith(slab_post.NOT_PUSHED)]
    for key, label in (("fetch_failed", "getItem failed"),
                       ("fmv_failed", "comic-fmv failed (error or advisory)"),
                       ("unpriced", "unpriced"), ("grade_mismatch", "grade mismatch")):
        if summary.get(key):
            out.append(f"{summary[key]} {label}")
    out += summary.get("warnings") or []
    out.append(f"{summary.get('alerts', 0)} alerts sent")
    return out


def notify_failure(text: str) -> bool:
    """One short Telegram notice that the scan failed or ran partial, so a
    broken scan never reads as a quiet one. A Telegram failure goes to
    stderr (the launchd log) instead. True when Telegram accepted it."""
    try:
        token, chat_id = telegram_creds()
        telegram_call(token, "sendMessage",
                      {"chat_id": chat_id, "text": text[:1000],
                       "disable_web_page_preview": True}, retries=2)
        return True
    except SlabAlertError as e:
        print(f"failure notice not sent: {e}", file=sys.stderr)
        return False


def _fail(msg: str, *, dry_run: bool, code: int) -> None:
    print(msg, file=sys.stderr)
    if not dry_run:
        ping_heartbeat(_server_base(), False, msg, path=HEARTBEAT_PATH)
        if os.environ.get("SLAB_ALERT_DELIVERY", "").strip().lower() != "project":
            notify_failure(f"Slab alerts scan {'failed' if code == 1 else 'ran partial'}. {msg}")
    sys.exit(code)


if __name__ == "__main__":
    main()
