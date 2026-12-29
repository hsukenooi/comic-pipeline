"""Tests for slab_post.py (BUI-1680). Nothing here pushes."""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone

import pytest

import slab_post as sp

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
