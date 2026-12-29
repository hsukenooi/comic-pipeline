"""Tests for slab_post.py and the delivery switch (BUI-1680). Nothing here pushes."""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone

import pytest

import slab_alerts as sa
import slab_post as sp
from .test_slab_alerts import _scan, server  # noqa: F401 - the fixture

NOW = datetime(2026, 12, 26, 8, 41, tzinfo=timezone.utc)


def copy(**kw):
    return {"item_id": "327516765913", "book": "Invincible #120", "grade": 9.8,
            "listing_type": "Auction", "price": 315.0, "shipping": 19.99, "ship_used": 19.99,
            "expected": 361.79, "market": 500.0, "discount": 0.2764, "max_bid": 396,
            "end_date": "2026-12-27T01:26:09.000Z", "checks": {"flags": []}, **kw}


def test_auction_post_asks_one_question_and_leaves_out_the_noise():
    assert sp.render([copy(sales=12, pricing_basis="direct")]) == [
        "**Snipe [Invincible #120](https://www.ebay.com/itm/327516765913), CGC 9.8, up to $396?**",
        "", "Market price is about $500, from 12 sales at this grade. It ends Sun, Dec 27 at "
        "9:26 AM Singapore time. Say **snipe** or **skip**."]


def test_buy_it_now_and_offer_posts_never_say_snipe():
    bin_ = copy(listing_type="BIN", price=580.0, market=675.0, end_date=None,
                checks={"flags": ["returns not accepted"]})
    head, _, body = sp.render([bin_])
    assert head.startswith("**Buy [Invincible") and head.endswith("at $580?**")
    assert "takes no returns" in body
    offer = "\n".join(sp.render([{**bin_, "best_offer": True, "price": 100.0}]))
    assert offer.startswith("**Offer $89 on [") and "asking price is $100" in offer
    assert "nipe" not in head + body + offer and "**bought**" in offer


@pytest.mark.parametrize("kw, text", [
    ({"sales": 1, "pricing_basis": "lone_sale"}, "$500, from 1 sale at this grade."),
    ({"sales": 9, "pricing_basis": "ladder"}, "$500, estimated from sales at other grades."),
    ({}, "about $500. It ends")])
def test_market_says_what_it_rests_on(kw, text):
    assert text in sp.render([copy(**kw)])[2]


def test_several_copies_are_numbered():
    lines = sp.render([copy(), copy()])
    assert lines[0].startswith("**1.** **Snipe") and lines[4].startswith("**2.** ")


def test_publish_names_the_file_in_singapore_time_and_reports_the_reason():
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, text=kw["input"])
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert sp.publish(["a", "b"], NOW, run=run) == "slab-deals/2026-12-26_164100.md"
    assert seen["argv"][-2:] == ["2026-12-26_164100", "slab-deals"] and seen["text"] == "a\nb"
    with pytest.raises(sp.PostError, match="gh exit 4"):
        sp.publish(["a"], NOW, run=lambda a, **k: subprocess.CompletedProcess(a, 1, "", "gh exit 4\n"))


def test_publish_script_calls_project_report(tmp_path, monkeypatch):
    """The real child process, against a stand-in for claude-config's module."""
    (tmp_path / "project_report.py").write_text(
        "import json\n"
        "def publish(name, lines, **kw):\n"
        f"    open({str(tmp_path / 'got')!r}, 'w').write(json.dumps([name, lines, kw['project']]))\n"
        "    return '' if lines == ['ok'] else 'HTTP 500'\n")
    monkeypatch.setattr(sp, "SHARED", tmp_path)
    assert sp.publish(["ok"], NOW).startswith("slab-deals/")
    assert (tmp_path / "got").read_text() == '["2026-12-26_164100", ["ok"], "slab-deals"]'
    with pytest.raises(sp.PostError, match="HTTP 500"):
        sp.publish(["bad"], NOW)


# --- the switch -------------------------------------------------------------


@pytest.fixture
def posts(monkeypatch):
    out = []
    monkeypatch.setattr(sp, "publish", lambda lines, now: out.append(lines) or "slab-deals/x.md")
    return out


def stamped(rec):
    return [c for _, b in rec["posts"] for c in b["copies"] if "last_alerted_at" in c]


def test_default_sends_only_to_telegram(server, posts):  # noqa: F811
    _scan(server)
    assert len(server["tg"]) == 1 and posts == []


def test_both_sends_to_both(server, posts, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SLAB_ALERT_DELIVERY", "both")
    s, _ = _scan(server)
    assert len(server["tg"]) == len(posts) == len(stamped(server)) == 1
    assert s["post"] == "slab-deals/x.md" and sa.partial_problems(s) == []


def test_project_needs_no_telegram_and_a_quiet_scan_posts_nothing(server, posts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sa, "_lock", lambda path: None)  # held until exit; two scans here
    monkeypatch.setenv("SLAB_ALERT_DELIVERY", "project")
    monkeypatch.setattr(sa, "telegram_creds", lambda: pytest.fail("read Telegram creds"))
    _scan(server)
    assert server["tg"] == [] and len(posts) == len(stamped(server)) == 1
    _scan(server, fmv_fn=lambda rows, probe: {})
    assert len(posts) == 1


def test_failed_push_is_partial_with_telegram_and_fails_without(server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sa, "_lock", lambda path: None)

    def boom(lines, now):
        raise sp.PostError(f"{sp.NOT_PUSHED}: HTTP 500")
    monkeypatch.setattr(sp, "publish", boom)
    monkeypatch.setenv("SLAB_ALERT_DELIVERY", "both")
    s, _ = _scan(server)
    assert len(server["tg"]) == 1 and len(stamped(server)) == 1
    assert sa.partial_problems(s)[0] == "slab post not pushed: HTTP 500"
    server["posts"].clear()
    monkeypatch.setenv("SLAB_ALERT_DELIVERY", "project")
    with pytest.raises(sa.SlabAlertError, match="not pushed"):
        _scan(server)
    assert stamped(server) == []  # it comes back next scan


def test_dry_run_prints_the_post_and_pushes_nothing(server, posts, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SLAB_ALERT_DELIVERY", "project")
    _, out = _scan(server, dry_run=True)
    assert "**Buy [" in out[0] and posts == []


def test_bad_setting_is_an_error_and_project_failures_skip_telegram(monkeypatch):
    sent = []
    monkeypatch.setattr(sa, "ping_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(sa, "notify_failure", sent.append)
    for value, count in (("project", 0), ("both", 1)):
        monkeypatch.setenv("SLAB_ALERT_DELIVERY", value)
        with pytest.raises(SystemExit):
            sa._fail("x", dry_run=False, code=1)
        assert len(sent) == count
    monkeypatch.setenv("SLAB_ALERT_DELIVERY", "slack")
    with pytest.raises(sa.SlabAlertError):
        sa.delivery()
