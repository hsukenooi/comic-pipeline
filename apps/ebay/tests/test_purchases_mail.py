"""BUI-1482: purchases read from eBay's order emails.

The HTML mirrors the block order, labels, duplicated values, and "Similar
Items" ads of live mail read 2026-12-29. Every name, number, and price here is
invented.
"""
from __future__ import annotations

import base64
import json

import pytest

import purchases_mail as pm
from shipped_orders import Fetched

ORDER = "00-00000-00001"
MS = 1_795_000_000_000


def block(item, price=None, order=ORDER, title=None, seller="seller_a"):
    link = f'<a href="https://www.ebay.com/itm/{item}?mkevt=1">'
    twice = lambda v: f"<td>{v}</td><td>{v}</td>"  # noqa: E731
    return (f"{link}<h3>{title or 'Book &amp; Co #' + item[-2:]}</h3></a>{link}<img></a><table>"
            + (f"<tr><h4>Price:</h4>{twice(price)}</tr>" if price else "")
            + f"<tr><h4>Item ID:</h4>{twice(item)}</tr><tr><h4>Order number:</h4>{twice(order)}</tr>"
            f'<tr><h4>Seller:</h4><a href="https://www.ebay.com/ulk/usr/{seller}?mkevt=1">{seller[:6]}…</a>'
            f'<a href="https://www.ebay.com/ulk/usr/{seller}?mkevt=1">{seller[:6]}…</a></tr></table>')


def confirmation(items, *, subtotal, shipping="$6.00", total, txn="900", count=None, extra="", more=False):
    first = items[0][0]
    details = f'<a href="https://www.ebay.com/vod/FetchOrderDetails?itemId={first}&amp;transactionId={txn}&amp;x=1">View order details</a>'
    label = f"Subtotal ({count} items)" if count else "Subtotal"
    ship = f"<td>Shipping</td><td>{shipping}</td>" if shipping else ""
    return ("<style>Price: $1.00</style><p>1 Example Street</p>" + details
            + "".join(block(*i) for i in items) + details
            + ("<p>Your order contained more than 10 items. Please view order details in</p>" if more else "")
            + f"<h3>Order total:</h3><td>{label}</td><td>{subtotal}</td>{ship}{extra}"
            f"<td>Total charged to<img alt='visa'> x -0000</td><td>{total}</td>")


def refund(amount, order=ORDER, item="100000000001"):
    return (f"<h3>Refund summary</h3><td>Subtotal</td><td>{amount}</td><td>Total refund</td><td>{amount}</td>"
            f'<a href="https://www.ebay.com/itm/{item}">A Book</a><h4>Order number:</h4><p>{order}</p>'
            "<h4>Seller ID:</h4><p>seller_a</p>")


def cancel(order=ORDER, item="100000000001"):
    return (f'<a href="https://www.ebay.com/itm/{item}">A Book</a><h4>Order number:</h4>'
            f'<a href="https://www.ebay.com/vod/x">{order}</a><h4>Seller ID:</h4><p>s</p>'
            "<h4>Cancel ID:</h4><p>5</p><h2>Similar Items</h2>"
            '<a href="https://www.ebay.com/itm/999999999999">An Ad</a><p>$9.00</p>')


def mail(html, subject="Your order is confirmed", n=0, sender="eBay <ebay@ebay.com>"):
    data = lambda s: {"data": base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")}  # noqa: E731
    return {"id": f"m{n}", "internalDate": str(MS + n * 1000), "payload": {
        "mimeType": "multipart/alternative",
        "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
        "parts": [{"mimeType": "text/plain", "body": data("plain copy")},
                  {"mimeType": "text/html", "body": data(html)}]}}


TWO = confirmation([("100000000001", "$30.00"), ("100000000002", "$10.00")],
                   subtotal="$40.00", total="$46.00", count=2)


def run(*messages, recorded=()):
    rows, refunds, cancelled, problems = pm.read_messages(messages)
    return (rows, *pm.reconcile(rows, refunds, cancelled, problems, list(recorded)))


def test_order_becomes_rows_with_shipping_split_by_price():
    rows, writes, _report, problems = run(mail(TWO))
    a, b = rows
    assert (a["title"], a["seller"], a["order_id"]) == ("Book & Co #01", "seller_a", ORDER)
    assert (a["price"], a["shipping"], a["total"]) == (30.0, 4.5, 34.5)
    assert (b["price"], b["shipping"], b["total"]) == (10.0, 1.5, 11.5)
    assert a["shipping_estimated"] and b["shipping_estimated"]
    # Only the first item carries a transaction id.
    assert (a["order_line_item_id"], a["transaction_id"]) == ("100000000001-900", "900")
    assert (b["order_line_item_id"], b["transaction_id"]) == (f"100000000002-{ORDER}", None)
    assert writes == rows and problems == []


def test_split_takes_the_rounding_remainder_on_the_last_item():
    rows, *_ = run(mail(confirmation([(f"10000000000{i}", "$5.00") for i in range(3)],
                                     subtotal="$15.00", shipping="$10.00", total="$25.00", count=3)))
    assert [r["shipping"] for r in rows] == [3.33, 3.33, 3.34]


def test_single_item_shipping_is_exact_and_free_shipping_is_zero():
    rows, _w, _r, problems = run(mail(confirmation([("100000000001", "$1,250.00")], subtotal="$1,250.00",
                                                   shipping="Free", total="$1,250.00")))
    assert (rows[0]["total"], rows[0]["shipping"], rows[0]["shipping_estimated"]) == (1250.0, 0.0, False)
    assert problems == []


def test_several_copies_of_one_item():
    rows, _w, _r, problems = run(mail(confirmation([("100000000001", "$5.00")], subtotal="$10.00",
                                                   total="$16.00", count=2)))
    assert (rows[0]["quantity"], rows[0]["price"], problems) == (2, 10.0, [])


def test_tax_line_is_split_and_counted():
    rows, _w, _r, problems = run(mail(confirmation(
        [("100000000001", "$30.00"), ("100000000002", "$10.00")], subtotal="$40.00", total="$50.00",
        count=2, extra="<td>Sales tax</td><td>$4.00</td>")))
    assert [r["tax"] for r in rows] == [3.0, 1.0] and problems == []


def test_unexplained_total_is_flagged():
    _rows, _w, _r, problems = run(mail(confirmation(
        [("100000000001", "$30.00")], subtotal="$30.00", total="$33.00",
        extra="<td>Coupon</td><td>-$3.00</td>")))
    assert len(problems) == 1 and "36.00" in problems[0] and "33.00 was charged" in problems[0]


def eleven_plus(extra):
    items = [(f"1000000000{i:02d}", "$5.00") for i in range(10)]
    return mail(confirmation(items, subtotal=f"${50 + 7 * extra}.00", shipping="$5.70",
                             total=f"${55 + 7 * extra}.70", count=10 + extra, more=True))


def update(*items, n=5):
    return mail("".join(block(i) for i in items), subject="An update on your order", n=n)


def test_one_item_past_the_ten_shown_is_priced_by_subtraction():
    rows, _w, _r, problems = run(eleven_plus(1), update("100000000000", "100000000077"))
    assert len(rows) == 11 and problems == []
    assert (rows[-1]["item_id"], rows[-1]["price"]) == ("100000000077", 7.0)
    assert round(sum(r["total"] for r in rows), 2) == 62.70


def test_several_items_past_ten_are_reported_and_never_priced():
    rows, _w, _r, problems = run(eleven_plus(2), update("100000000077", "100000000088"))
    assert len(rows) == 10 and len(problems) == 1
    assert "$14.00" in problems[0] and "100000000077" in problems[0] and "100000000088" in problems[0]
    # The missing items' share of shipping is not pushed onto the ten shown.
    assert sum(r["shipping"] for r in rows) == pytest.approx(5.70 * 50 / 64, abs=0.06)


def test_incomplete_mail_is_settled_when_the_server_holds_the_whole_order():
    recorded = [recorded_row(f"1000000000{i:02d}", str(i)) for i in range(12)]
    *_, problems = run(eleven_plus(2), recorded=recorded)
    assert problems == []


def test_item_hidden_past_ten_under_a_second_order_number_is_found():
    other = "00-00000-00002"
    msg = mail(block("100000000000") + block("100000000077", order=other), subject="An update on your order", n=5)
    rows, _w, _r, problems = run(eleven_plus(1), msg)
    assert problems == []
    assert (rows[-1]["order_id"], rows[-1]["price"]) == (other, 7.0)


def two_orders(seller):
    return mail(confirmation([("100000000001", "$30.00"),
                              ("100000000002", "$10.00", "00-00000-00002", None, seller)],
                             subtotal="$40.00", total="$46.00", count=2))


def test_two_orders_from_one_seller_share_the_shipping():
    rows, _w, _r, problems = run(two_orders("seller_a"))
    assert [(r["order_id"][-1], r["shipping"], r["shipping_estimated"]) for r in rows] == [
        ("1", 4.5, True), ("2", 1.5, True)]
    assert problems == []


def test_shipping_is_never_split_between_sellers():
    rows, _w, _r, problems = run(two_orders("seller_b"))
    assert [(r["seller"], r["shipping"], r["total"], r["shipping_estimated"]) for r in rows] == [
        ("seller_a", None, 30.0, True), ("seller_b", None, 10.0, True)]
    assert len(problems) == 1 and "2 sellers (seller_a, seller_b); $6.00 shipping" in problems[0]
    assert "00-00000-00001 + 00-00000-00002" in problems[0]


def recorded_row(item, txn, order=ORDER, **kw):
    return {"order_line_item_id": f"{item}-{txn}", "order_id": order, "item_id": item,
            "transaction_id": txn, "title": "t", "seller": "s", "purchased_at": "2026-11-18T00:00:00Z",
            "quantity": 1, "price": 30.0, "shipping": 4.0, "tax": None, "total": 34.0, "currency": "USD",
            "purchase_type": "auction", "cancelled": False, "refunded": 0.0,
            "shipping_estimated": False, **kw}


def test_recorded_purchase_is_matched_on_order_and_item_and_left_alone():
    recorded = [recorded_row("100000000002", "777", price=10.0, shipping=1.5, total=11.5),
                recorded_row("100000000001", "900")]
    _rows, writes, report, _p = run(mail(TWO), recorded=recorded)
    assert writes == []
    assert "2 already recorded (1 with differences), 0 new" in report[0]
    assert any("shipping 4.0 recorded, 4.5 in mail" in line for line in report)


def test_same_item_in_another_order_is_a_new_purchase():
    _rows, writes, _r, _p = run(mail(TWO), recorded=[recorded_row("100000000002", "1", order="00-00000-00009")])
    assert len(writes) == 2


def test_refund_updates_the_recorded_row_and_keeps_its_values():
    recorded = [recorded_row("100000000001", "900")]
    msg = mail(refund("$4.74"), subject=f"Refund issued for order {ORDER}")
    _rows, writes, *_ = run(msg, recorded=recorded)
    assert [(w["order_line_item_id"], w["refunded"], w["total"], w["purchase_type"]) for w in writes] == [
        ("100000000001-900", 4.74, 34.0, "unknown")]
    recorded[0]["refunded"] = 4.74
    assert run(msg, recorded=recorded)[1] == []


def test_refund_is_spread_over_the_order_and_capped():
    msgs = [mail(TWO), mail(refund("$4.60"), subject="Refund issued", n=1)]
    assert [w["refunded"] for w in run(*msgs)[1]] == [3.45, 1.15]
    msgs.append(mail(refund("$50.00"), subject="Refund issued", n=2))
    _r, writes, _rep, problems = run(*msgs)
    assert [w["refunded"] for w in writes] == [34.5, 11.5] and "capped" in problems[0]


def test_refund_on_an_unrecorded_order_is_flagged():
    *_, problems = run(mail(refund("$4.74"), subject="Refund issued"))
    assert "not recorded" in problems[0]


def test_cancellation_marks_only_the_named_item_and_ignores_ads():
    msg = mail(cancel(), subject="Your order was canceled", n=1)
    assert [w["cancelled"] for w in run(mail(TWO), msg)[1]] == [True, False]
    # An unpaid order never had a confirmation: nothing to record, nothing wrong.
    assert run(msg)[1:] == ([], ["0 already recorded (0 with differences), 0 new"], [])


@pytest.mark.parametrize("html", [
    "<p>brand new layout</p>",
    TWO.replace("Total charged", "Paid"),
    TWO.replace("$30.00", "£30.00"),
    TWO.replace("Price:", "Cost:"),
])
def test_unreadable_confirmation_is_reported_not_dropped(html):
    rows, _w, _r, problems = run(mail(html))
    assert rows == [] and "unreadable email m0" in problems[0]


def test_other_senders_are_ignored():
    assert run(mail(TWO, sender="eBay <ebay@example.com>"))[0] == []


@pytest.fixture
def cli(monkeypatch, tmp_path):
    monkeypatch.setenv("COMICS_SERVER_URL", "http://server.test")
    state = {"messages": [mail(TWO)], "truncated": False, "posted": []}
    monkeypatch.setattr(pm, "fetch_messages",
                        lambda q, n: Fetched(state["messages"], state["truncated"], len(state["messages"])))
    monkeypatch.setattr(pm, "post_purchases",
                        lambda base, rows: state["posted"].append(rows) or {"inserted": len(rows), "updated": 0})
    state["file"] = tmp_path / "pull.json"
    state["file"].write_text(json.dumps({"purchases": []}))
    monkeypatch.setattr(pm.requests, "get", lambda *a, **k: pytest.fail("unexpected server read"))
    return state


def test_against_a_file_writes_nothing_and_needs_no_server(cli, monkeypatch, capsys):
    monkeypatch.delenv("COMICS_SERVER_URL")
    monkeypatch.delenv("GIXEN_SERVER_URL", raising=False)
    assert pm.main(["--against", str(cli["file"])]) == pm.EXIT_OK
    assert cli["posted"] == [] and "2 new" in capsys.readouterr().out
    assert pm.main([]) == pm.EXIT_USAGE
    assert pm.main(["--apply", "--against", str(cli["file"])]) == pm.EXIT_USAGE


def test_apply_posts_and_a_truncated_search_fails(cli, monkeypatch):
    monkeypatch.setattr(pm, "load_recorded", lambda base, against: [])
    assert pm.main(["--apply"]) == pm.EXIT_OK and len(cli["posted"][0]) == 2
    cli["truncated"] = True
    assert pm.main(["--apply"]) == pm.EXIT_FAILURE and len(cli["posted"]) == 1


def test_incomplete_order_exits_3(cli):
    cli["messages"] = [eleven_plus(2)]
    assert pm.main(["--against", str(cli["file"])]) == pm.EXIT_INCOMPLETE
