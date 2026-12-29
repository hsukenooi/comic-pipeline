"""ebay-purchases-mail: read eBay purchases out of the order emails (BUI-1482).

The replacement for `ebay-purchases-pull` once eBay retires the Trading API on
2027-06-30. It reads eBay's own "order confirmed", "refund issued", "order was
canceled", and shipping-update mail through `gws` (read-only, the same access
`ezship-bound` uses) and builds the same purchase rows. It runs beside the
Trading pull until the two agree; nothing schedules it yet, and it never pings
the Trading job's heartbeat.

Dry run by default: prints every row and how it differs from the rows already
recorded, and writes nothing. `--against FILE` compares with the output of
`ebay-purchases-pull --json` instead of the comics server.

Rules:

* A purchase is matched to a recorded one on order number plus item id. eBay's
  mail gives a transaction id for one item per order only, so the server key
  (`<item id>-<transaction id>`) cannot be rebuilt for the rest. A matched row
  keeps every recorded value; mail only ever adds a refund or a cancellation.
  A new row with no transaction id is keyed `<item id>-<order number>`.
* Mail gives one shipping (and tax) figure per order. It is split across the
  items by price, in cents, the last item taking the rounding remainder: the
  rule `ebay-purchases-pull` uses. A split figure sets `shipping_estimated`.
* One confirmation can cover several orders. From one seller, the shipping is
  split across all of them, so the seller's total is right. From several
  sellers (two confirmations in 2026), nobody's share is knowable: no other
  email reliably gives it (shipping updates and "You won" mail show no figure,
  and only some sellers send an invoice). The email is reported and its rows
  carry `shipping` and `tax` of None, which means unknown. Free shipping is 0.0.
* An order whose parts do not add up to the total charged is reported.
* **eBay lists at most 10 items per confirmation.** Later items are named from
  the shipping updates, which carry no price. One missing item is priced by
  subtraction; with more, the order is reported with the money left over and
  only the listed items are recorded.
* `purchased_at` is when the confirmation was sent (payment), not when the
  auction ended.

Exit codes: 0 ok; 1 Gmail or server failure; 2 usage; 3 ran, but an email could
not be read or an order is incomplete or does not add up (each is printed).
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from email.utils import parseaddr
from html.parser import HTMLParser
from urllib.parse import unquote

import requests

from purchases_pull import HTTP_TIMEOUT_S, _allocate, post_purchases, render, server_base
from shipped_orders import ShippedOrdersError, _message_date, decode_body, fetch_messages, headers_of

EXIT_OK, EXIT_FAILURE, EXIT_USAGE, EXIT_INCOMPLETE = 0, 1, 2, 3
DEFAULT_DAYS, MAX_DAYS, MAX_MESSAGES = 30, 365, 2000
EBAY_SENDER = "ebay@ebay.com"
QUERY = (f'from:{EBAY_SENDER} subject:(confirmed OR refund OR canceled OR cancelled OR '
         '"update on your order" OR "now with its carrier") newer_than:%dd')
# Subjects that promise a purchase, refund, or cancellation. One of these that
# parses to nothing means eBay changed its layout, never "nothing bought".
MUST_READ = re.compile(r"confirmed|refund issued|order was cancell?ed", re.I)
COMPARED = ("price", "shipping", "tax", "total", "quantity", "refunded", "cancelled")

_ITEM_LINK = re.compile(r"ebay\.com/itm/(\d{6,20})")
_ORDER_LINK = re.compile(r"[?&]itemId=(\d+)&transactionId=(\d+)")
_AMOUNT = re.compile(r"^(-?)\s*([A-Z]{0,3})\s*([$£€])\s*([\d,]+\.\d{2})$")
_SELLER_LINK = re.compile(r"ebay\.com/(?:ulk/)?usr/([^?/#]+)")
_COUNT = re.compile(r"\((\d+) items?\)")
_INVISIBLE = re.compile("[\u034f\u200b-\u200d\u2060\ufeff]")
_LABELS = {"Price:": "price", "Item ID:": "item_id", "Order number:": "order_id",
           "Seller:": "seller", "Seller ID:": "seller"}


class MailError(ValueError):
    """An eBay email this parser cannot read with confidence."""


class _Tokens(HTMLParser):
    """The mail as ('link', href) and ('text', str) in reading order."""

    def __init__(self):
        super().__init__()
        self.out, self._hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self._hidden += 1
        elif tag == "a":
            self.out.append(("link", dict(attrs).get("href") or ""))

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self._hidden = max(0, self._hidden - 1)

    def handle_data(self, data):
        text = " ".join(_INVISIBLE.sub("", data).split())
        if text and not self._hidden:
            self.out.append(("text", text))


def _html(payload):
    """The text/html part; a multipart mail also carries a plain-text copy,
    which would list every item twice."""
    if payload.get("mimeType") == "text/html" and (payload.get("body") or {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"] + "==").decode("utf-8", "replace")
    for part in payload.get("parts") or []:
        found = _html(part)
        if found:
            return found
    return ""


def _amount(text):
    """Dollars as a float, None if `text` is not money. Not USD: refuse."""
    if text.lower() == "free":
        return 0.0
    m = _AMOUNT.match(text)
    if not m:
        return None
    sign, prefix, symbol, digits = m.groups()
    if symbol != "$" or prefix not in ("", "US"):
        raise MailError(f"amount not in US dollars: {text}")
    return float(sign + digits.replace(",", ""))


def _items(tokens):
    """The labelled item blocks: item id, title, order number, seller, price.
    A block needs an order number, which "Similar items" ads never have."""
    blocks, cur, linked, pending = [], None, None, None
    for kind, value in tokens:
        if kind == "link":
            m = _ITEM_LINK.search(value)
            if m:
                linked = m.group(1)
                if cur is None or cur["item_id"] != linked or cur.get("order_id"):
                    cur = {"item_id": linked, "title": None}
                    blocks.append(cur)
            elif pending == "seller" and cur is not None and (m := _SELLER_LINK.search(value)):
                cur["seller"], pending = unquote(m.group(1)), None  # the text shortens long names
            continue
        if value in _LABELS:
            pending, linked = _LABELS[value], None
        elif pending:
            if cur is not None and pending not in cur:
                cur[pending] = _amount(value) if pending == "price" else value
            elif cur is not None and pending == "item_id" and cur["item_id"] != value:
                raise MailError(f"item link {cur['item_id']} does not match item id {value}")
            pending = None
        elif linked and cur is not None and not cur.get("order_id"):
            cur["title"] = f"{cur['title']} {value}" if cur["title"] else value
    return [b for b in blocks if b.get("order_id")]


def _amounts(texts, start, stop):
    """[(label, dollars)] from the `start` heading through the `stop` line."""
    try:
        rest = texts[texts.index(start) + 1:]
    except ValueError:
        return []
    out, label = [], []
    for text in rest:
        amount = _amount(text)
        if amount is None:
            label.append(text)
            continue
        out.append((" ".join(label), amount))
        if out[-1][0].startswith(stop):
            return out
        label = []
    raise MailError(f"no '{stop}' amount after '{start}'")


def parse_mail(html):
    """One of {"kind": "order" | "refund" | "cancel" | "update", ...} or None."""
    parser = _Tokens()
    parser.feed(html)
    parser.close()
    texts = [v for k, v in parser.out if k == "text"]
    items = _items(parser.out)
    charged = _amounts(texts, "Order total:", "Total charged")
    if charged:
        if not items or any(i.get("price") is None for i in items):
            raise MailError("order confirmation with no readable item or price")
        parts = {"subtotal": None, "shipping": None, "tax": None, "other": 0.0, "count": None}
        for label, amount in charged[:-1]:
            low = label.lower()
            if low.startswith("subtotal"):
                parts["subtotal"] = amount
                m = _COUNT.search(label)
                parts["count"] = int(m.group(1)) if m else None
            elif low.startswith(("shipping", "delivery")):
                parts["shipping"] = round((parts["shipping"] or 0.0) + amount, 2)
            elif "tax" in low:
                parts["tax"] = round((parts["tax"] or 0.0) + amount, 2)
            else:
                parts["other"] = round(parts["other"] + amount, 2)
        if parts["subtotal"] is None:
            raise MailError("order confirmation with no subtotal")
        links = [m.groups() for k, v in parser.out if k == "link" and (m := _ORDER_LINK.search(v))]
        return {"kind": "order", "items": items, "txns": dict(links), "charged": charged[-1][1],
                "truncated": any("more than 10 items" in t for t in texts), **parts}
    refunded = _amounts(texts, "Refund summary", "Total refund")
    if refunded:
        if not items:
            raise MailError("refund with no order number")
        return {"kind": "refund", "items": items, "amount": refunded[-1][1]}
    if items:
        return {"kind": "cancel" if "Cancel ID:" in texts else "update", "items": items}
    return None


def _order_rows(mail, sent_at, named, confirmed, problems):
    """Purchase rows for one confirmation. `named` holds the item list of each
    shipping update. Eleventh and later items can sit under an order number the
    confirmation never shows, so an update sharing any order with it counts."""
    lines = {}
    for i in mail["items"]:
        key = (i["order_id"], i["item_id"])
        if key in lines:
            lines[key]["price"] = round(lines[key]["price"] + i["price"], 2)
            lines[key]["quantity"] += 1
        else:
            lines[key] = {**i, "quantity": 1}
    lines = list(lines.values())
    orders = {x["order_id"] for x in lines}
    count = mail["count"] or len(mail["items"])
    if len(lines) == 1 and not mail["truncated"]:
        lines[0]["price"], lines[0]["quantity"] = mail["subtotal"], count
    left = round(mail["subtotal"] - sum(x["price"] for x in lines), 2)
    listed = {x["item_id"] for x in lines}
    missing = list({(i["order_id"], i["item_id"]): i for items in named
                    if orders & {i["order_id"] for i in items} for i in items
                    if i["item_id"] not in listed
                    and (i["order_id"], i["item_id"]) not in confirmed}.values())
    if mail["truncated"] and count == len(mail["items"]) + 1 and len(missing) == 1 and left > 0:
        lines.append({**missing[0], "price": left, "quantity": 1})
        left, missing = 0.0, []

    orders |= {i["order_id"] for i in missing} | {x["order_id"] for x in lines}
    order = " + ".join(sorted(orders))
    sellers = sorted({x.get("seller") or "?" for x in lines + missing})
    ship_total, tax_total = mail["shipping"], mail["tax"]
    if len(sellers) > 1 and (ship_total or tax_total):
        problems.append((orders, f"order {order}: one email covers {len(sellers)} sellers "
                                 f"({', '.join(sellers)}); ${ship_total or 0:.2f} shipping and "
                                 f"${tax_total or 0:.2f} tax cannot be split by seller, so neither "
                                 "is recorded", None))
        ship_total = tax_total = None
    weights = [x["price"] for x in lines] + ([left] if left > 0 else [])
    split = lambda amount: (_allocate(amount, weights) if amount is not None  # noqa: E731
                            else [None] * len(weights))
    shipping, tax = split(ship_total), split(tax_total)
    rows = []
    for x, ship, t in zip(lines, shipping, tax):
        txn = mail["txns"].get(x["item_id"])
        rows.append({
            "order_line_item_id": f"{x['item_id']}-{txn or x['order_id']}",
            "order_id": x["order_id"], "item_id": x["item_id"], "transaction_id": txn,
            "title": x["title"], "seller": x.get("seller"), "purchased_at": sent_at,
            "quantity": x["quantity"], "price": x["price"], "shipping": ship, "tax": t,
            "total": round(x["price"] + (ship or 0.0) + (t or 0.0), 2), "currency": "USD",
            "purchase_type": "unknown", "cancelled": False, "refunded": 0.0,
            "shipping_estimated": len(weights) > 1 or ship is None,
        })

    if mail["shipping"] is None:
        problems.append((orders, f"order {order}: no shipping line; spend may understate it", None))
    parts = round(mail["subtotal"] + (mail["shipping"] or 0.0) + (mail["tax"] or 0.0), 2)
    if abs(parts - mail["charged"]) > 0.01:
        problems.append((orders, f"order {order}: item, shipping, and tax lines come to {parts:.2f} "
                                f"but {mail['charged']:.2f} was charged", None))
    if abs(left) > 0.01 or count > sum(x["quantity"] for x in lines):
        names = "; ".join(f"{i['item_id']} {i['title']}" for i in missing) or "not named in any email"
        problems.append((orders, f"order {order}: {count} item(s) bought, {len(lines)} priced in the "
                                f"email; ${left:.2f} before shipping is not recorded. Missing: {names}", count))
    return rows


def read_messages(messages):
    """(rows, refunds, cancelled, problems) from Gmail messages. `refunds` maps
    order number to dollars; `cancelled` holds (order number, item id);
    `problems` holds (order numbers, text, item count or None); a count
    marks an incomplete order, settled if the server already holds that many."""
    orders, refunds, cancelled, named, problems = [], {}, set(), [], []
    for message in messages:
        headers = headers_of(message)
        if parseaddr(headers.get("From", ""))[1].lower() != EBAY_SENDER:
            continue
        subject = headers.get("Subject", "")
        payload = message.get("payload") or {}
        try:
            mail = parse_mail(_html(payload) or decode_body(payload))
            sent_at = _message_date(message, headers)
            if mail is None and MUST_READ.search(subject):
                raise MailError("layout not recognised")
            if mail and mail["kind"] == "order" and not sent_at:
                raise MailError("no date")
        except MailError as exc:
            problems.append((set(), f"unreadable email {message.get('id')}: {exc}", None))
            continue
        if mail is None:
            continue
        if mail["kind"] == "order":
            orders.append((sent_at, mail))
        elif mail["kind"] == "refund":
            order = mail["items"][0]["order_id"]
            refunds[order] = round(refunds.get(order, 0.0) + mail["amount"], 2)
        elif mail["kind"] == "cancel":
            cancelled |= {(i["order_id"], i["item_id"]) for i in mail["items"]}
        else:
            named.append(mail["items"])
    confirmed = {(i["order_id"], i["item_id"]) for _, mail in orders for i in mail["items"]}
    rows = {}
    for sent_at, mail in sorted(orders, key=lambda o: o[0]):
        for r in _order_rows(mail, sent_at, named, confirmed, problems):
            rows.setdefault((r["order_id"], r["item_id"]), r)
    return list(rows.values()), refunds, cancelled, problems


def reconcile(rows, refunds, cancelled, problems, recorded):
    """Match mail against `recorded` rows on order number plus item id.
    Returns (rows to write, report lines, problems still standing)."""
    known, by_order = {}, {}
    by_key = {r["order_line_item_id"]: [r] for r in recorded}
    for r in recorded:
        known.setdefault((r["order_id"], r["item_id"]), []).append(r)
        by_order.setdefault(r["order_id"], []).append(r)
    writes, report, new, diffs = {}, [], 0, 0
    for r in rows:
        match = known.get((r["order_id"], r["item_id"])) or by_key.get(r["order_line_item_id"])
        if not match:
            new += 1
            writes[r["order_line_item_id"]] = r
            by_order.setdefault(r["order_id"], []).append(r)
            continue
        if len(match) > 1:
            continue  # bought twice in one order; the recorded lines are the finer view
        diff = [f"{f} {match[0].get(f)} recorded, {r[f]} in mail" for f in COMPARED[:5]
                if abs((match[0].get(f) or 0) - (r[f] or 0)) > 0.005]
        if diff:
            diffs += 1
            report.append(f"differs {r['order_id']} {r['item_id']}: " + "; ".join(diff))

    def change(row, **fields):
        # The server refines purchase_type on read; "unknown" keeps what it stored.
        base = writes.get(row["order_line_item_id"]) or {**row, "purchase_type": "unknown"}
        writes[row["order_line_item_id"]] = {**base, **fields}

    for order, amount in refunds.items():
        lines = by_order.get(order)
        if not lines:
            problems = problems + [
                ({order}, f"refund of ${amount:.2f} on order {order}, which is not recorded", None)]
            continue
        total = round(sum(r["total"] for r in lines), 2)
        if amount > total + 0.005:
            problems = problems + [({order}, f"order {order}: refund {amount:.2f} exceeds the recorded "
                                          f"lines ({total:.2f}); capped", None)]
        if amount <= sum(r.get("refunded") or 0.0 for r in lines) + 0.01:
            continue  # already recorded
        report.append(f"refund {order}: ${amount:.2f}")
        for r, share in zip(lines, _allocate(min(amount, total), [r["total"] for r in lines])):
            change(r, refunded=round(min(share, r["total"]), 2))
    for order, item in sorted(cancelled):
        for r in by_order.get(order, []):
            if r["item_id"] == item and not r.get("cancelled"):
                report.append(f"cancelled {order} {item}")
                change(r, cancelled=True)

    held = {}
    for r in recorded:
        held[r["order_id"]] = held.get(r["order_id"], 0) + (r.get("quantity") or 1)
    standing = [text for orders, text, count in problems
                if count is None or sum(held.get(o, 0) for o in orders) < count]
    if rows:
        first = min(r["purchased_at"] for r in rows)[:10]
        seen = {(r["order_id"], r["item_id"]) for r in rows}
        for (order, item), match in known.items():
            if (order, item) not in seen and (match[0]["purchased_at"] or "")[:10] > first:
                report.append(f"no email {order} {item}: ${match[0]['total']:.2f} recorded"
                              + (" (cancelled)" if match[0].get("cancelled") else ""))
    report.insert(0, f"{len(rows) - new} already recorded ({diffs} with differences), {new} new")
    return list(writes.values()), report, standing


def load_recorded(base, against):
    if against:
        with open(against, encoding="utf-8") as fh:
            return json.load(fh)["purchases"]
    resp = requests.get(f"{base}/api/comics/purchases", timeout=HTTP_TIMEOUT_S)
    resp.raise_for_status()
    return resp.json()["purchases"]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ebay-purchases-mail", description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS,
                    help=f"how far back to read mail (1-{MAX_DAYS}, default {DEFAULT_DAYS})")
    ap.add_argument("--against", metavar="FILE",
                    help="compare with `ebay-purchases-pull --json` output, not the server")
    ap.add_argument("--apply", action="store_true", help="POST to the comics server (default: dry run)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    args = ap.parse_args(argv)
    base = server_base()
    usage = (f"--days must be 1-{MAX_DAYS}" if not 1 <= args.days <= MAX_DAYS
             else "--apply cannot be used with --against" if args.apply and args.against
             else "COMICS_SERVER_URL is not set; matching needs the recorded purchases"
             if not base and not args.against else None)
    if usage:
        print(f"error: {usage}", file=sys.stderr)
        return EXIT_USAGE
    try:
        recorded = load_recorded(base, args.against)
        fetched = fetch_messages(QUERY % args.days, MAX_MESSAGES)
        if fetched.truncated:
            raise ShippedOrdersError(f"more than {MAX_MESSAGES} emails matched; refusing a partial window")
    except (ShippedOrdersError, requests.RequestException, OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    rows, refunds, cancelled, problems = read_messages(fetched.messages)
    writes, report, standing = reconcile(rows, refunds, cancelled, problems, recorded)
    if args.json:
        print(json.dumps({"dry_run": not args.apply, "purchases": rows, "writes": writes,
                          "report": report, "warnings": standing}, indent=2))
    else:
        print(render(rows, standing, dry_run=not args.apply))
        print("\n".join(f"  {line}" for line in report))
    if args.apply:
        try:
            result = post_purchases(base, writes)
        except (requests.RequestException, ValueError, KeyError) as exc:
            print(f"error: posting purchases to {base} failed: {exc}", file=sys.stderr)
            return EXIT_FAILURE
        print(f"recorded: {result['inserted']} new, {result['updated']} refreshed", file=sys.stderr)
    return EXIT_INCOMPLETE if standing else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
