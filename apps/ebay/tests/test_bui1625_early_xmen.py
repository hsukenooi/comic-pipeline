"""BUI-1625: early X-Men issues that sellers call "Uncanny X-Men"."""
import json
from datetime import datetime, timezone

import pytest

import seller_scan
import wishlist_sellers
from comic_identity import classic_xmen_title, volume_check

XMEN = "The X-Men (Vol. 1) (1963 - 1981)"
ANNUAL = "X-Men Annual (1970 - 1991)"
# (title, wish, series, wish year). The first four are from the ticket, whose
# "..." stands for words it left out.
EARLY = [
    ("Uncanny X-Men #96 1975", "The X-Men #96", XMEN, "1975"),
    ("Uncanny X-Men #108 1977", "The X-Men #108", XMEN, "1977"),
    ("Uncanny x-men #127 1979", "The X-Men #127", XMEN, "1979"),
    ("Uncanny X-Men Annual #3 (1980)", "X-Men Annual #3", ANNUAL, "1979"),
    ("The Uncanny X-Men #1 VG", "The X-Men #1", XMEN, None),
    ("Uncanny X-Men Vol 1 #141", "The X-Men #141", None, None),
    ("Uncanny X-Men Annual #3 (1980)", "X-Men Annual #3", None, None),
]
OTHER = [
    ("Uncanny X-Men #1 (2013) NM", "The X-Men #1", XMEN, "1963"),
    ("Uncanny X-Men #1 2018 NM", "The X-Men #1", XMEN, "1963"),
    ("Uncanny X-Men Vol 3 #4 NM", "The X-Men #4", XMEN, "1964"),
    ("Uncanny X-Men v2 #4 NM", "The X-Men #4", XMEN, "1964"),
    ("Uncanny X-Men #142", "The X-Men #142", XMEN, "1981"),
    ("Uncanny X-Men #5", "X-Men #5", "X-Men (Vol. 2) (1991 - 2001)", "1992"),
    ("Uncanny X-Men #5", "X-Men #5", None, None),
    ("Uncanny X-Men Annual #16 1992", "X-Men Annual #16", ANNUAL, "1992"),
    ("X-Men #96 1975", "The X-Men #96", XMEN, "1975"),
    ("Uncanny X-Force #1", "The X-Men #1", XMEN, "1963"),
]


def _cand(case, item_id="1"):
    title, wish, series, year = case
    return {"item_id": item_id, "title": title, "wish_name": wish,
            "_series_name": series, "_release_year": year, "seller": "s", "score": 0.9}


@pytest.fixture
def model(monkeypatch):
    """Stands in for the AI check: rejects any listing that says "Uncanny"."""
    prompts = []

    def verify(prompt):
        prompts.append(prompt)
        listings = [ln for ln in prompt.splitlines() if ". Listing: " in ln]
        return json.dumps([
            {"id": i, "reason": "different series"}
            for i, line in enumerate(listings, 1) if "uncanny" in line.lower()
        ])

    monkeypatch.setattr(seller_scan.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(seller_scan, "_verify_via_claude_cli", verify)
    return prompts


@pytest.mark.parametrize("case", EARLY, ids=lambda c: c[0])
def test_early_issue_is_shown_under_its_own_series(case):
    shown = classic_xmen_title(*case)
    assert "uncanny" not in shown.lower()
    assert "x-men" in shown.lower()


@pytest.mark.parametrize("case", OTHER, ids=lambda c: f"{c[0]} / {c[1]}")
def test_relaunches_and_later_issues_are_left_alone(case):
    assert classic_xmen_title(*case) is None


def test_the_scan_keeps_the_four_and_still_rejects_a_relaunch(model):
    items = [{"name": w, "series_name": s, "release_date": f"{y}-01-01"} for _, w, s, y in EARLY[:4]]
    wishes = seller_scan.prepare_wish_items(items)
    for title, name, *_ in EARLY[:4]:
        assert seller_scan.match_listing_accepted(title, wishes)[0]["name"] == name

    cands = [_cand(c, str(i)) for i, c in enumerate([*EARLY[:4], OTHER[0]])]
    kept, dropped, filtered = seller_scan.verify_with_claude(cands)
    assert [k["title"] for k in kept] == [c[0] for c in EARLY[:4]]
    assert dropped == []
    assert [f["title"] for f in filtered] == [OTHER[0][0]]


def test_old_rejections_no_longer_hide_them(model):
    now = datetime.now(timezone.utc).isoformat()
    early, relaunch = _cand(EARLY[0], "1"), _cand(OTHER[0], "2")
    seller_scan._save_rejected_cache({
        seller_scan._rejected_cache_key(c["item_id"], c["wish_name"]): now
        for c in (early, relaunch)
    })
    stats = {}
    kept, _, _ = seller_scan.verify_with_claude(
        [early, relaunch], use_rejected_cache=True, stats=stats)
    assert (kept, stats["skipped"]) == ([early], 1)


def test_a_new_rejection_is_still_remembered(model, monkeypatch):
    monkeypatch.setattr(
        seller_scan, "_verify_via_claude_cli", lambda p: '[{"id": 1, "reason": "reprint"}]')
    stats = {}
    for _ in range(2):
        seller_scan.verify_with_claude(
            [_cand(EARLY[0])], use_rejected_cache=True, stats=stats)
    assert stats["skipped"] == 1


def test_wishlist_sellers_drops_its_old_verdict_too(model, tmp_path):
    db = tmp_path / "v.db"
    cand = _cand(EARLY[0])
    key = wishlist_sellers._title_key(cand["title"])
    wishlist_sellers.verdict_put(key, cand["wish_name"], False, db_path=db)
    assert wishlist_sellers.apply_verdict_cache([cand], db) == ([], [], [cand])
    wishlist_sellers._verify_uncached_matches([cand], db)
    assert wishlist_sellers.apply_verdict_cache([cand], db) == ([cand], [], [])


DD = "Daredevil (Vol. 1) (1964 - 1998)"


@pytest.mark.parametrize("title,series,year,aspects,wish,verdict", [
    ("Daredevil # 196 NM-", None, None, None, "Daredevil #196", "confirmed"),
    ("Daredevil # 160 NM-", DD, "1979", {}, "Daredevil #160", "confirmed"),
    # eBay's year is looked up first, and a clear mismatch still wins.
    ("Daredevil # 160 NM-", DD, "1979", None, "Daredevil #160", "unclear"),
    ("Daredevil # 160 NM-", DD, "1979", {"Publication Year": "2020"}, "Daredevil #160", "mismatch"),
    ("Daredevil #196 2019", None, None, None, "Daredevil #196", "unclear"),
    ("Daredevil #134 NM", None, None, None, "Daredevil #134", "unclear"),
    ("Daredevil #135 NM", None, None, None, "Daredevil #135", "confirmed"),
    ("Daredevil #500 NM", None, None, None, "Daredevil #500", "unclear"),
    ("Daredevil Annual #196", None, None, None, "Daredevil Annual #196", "unclear"),
    ("Batman #655 NM", None, None, None, "Batman #655", "unclear"),
])
def test_an_issue_number_only_one_volume_reached(title, series, year, aspects, wish, verdict):
    assert volume_check(title, series, year, aspects, wish)[0] == verdict
