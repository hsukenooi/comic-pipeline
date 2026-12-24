"""BUI-1621: the December 24 seller scan, replayed on its real titles.

The fixture holds every match from that scan: 33 a manual check removed, 91 it
kept, 2 the defect rule dropped wrongly, and 1 it dropped rightly.
"""
import json
from pathlib import Path

import pytest

import seller_scan
from comic_identity import should_reject, volume_check
from condition_defects import detect_condition_defects, grade_value, listing_defect_findings

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "bui1621_scan_cases.json").read_text()
)

# No year, volume or modern-variant evidence in the title: kept with a note.
UNCLEAR_TITLES = {
    "SUPERMAN # 204 - (VF-) -NEAL ADAMS COVER-WHY DO INTIALS MEAN DEATH FOR SUPERMAN",
    "Avengers #4 NM Gem wow",
    "Fantastic Four #18   NM Gem Wow",
    "Fantastic Four #20 NM Gem Wow",
    # The wish is the 2018 series, so a modern variant proves nothing.
    "Avengers #1 Rare 1:50 Cheung variant NM Gem wow",
    "Avengers #1 Rare 1:50 Chew virgin variant NM- Gem wow",
    "Avengers #1 Rare 1:25 Stegman variant NM Gem wow",
}


def _wish(case):
    return seller_scan.prepare_wish_items([case["wish"]])[0]


def _rejected(case):
    return seller_scan.match_listing_accepted(case["title"], [_wish(case)])[0] is None


def _match(case, item_id="1"):
    wish = _wish(case)
    return {
        "item_id": item_id, "title": case["title"], "wish_name": wish["name"],
        "_series_name": wish["_series_name"], "_release_year": wish["_release_year"],
    }


def _removed(*categories):
    return [
        pytest.param(c, id=c["title"][:50]) for c in CASES["removed"]
        if c["category"] in categories
    ]


@pytest.mark.parametrize("case", _removed("sw84", "modern avengers", "modern ff", "ace", "superman"))
def test_wrong_volume_is_dropped_or_noted(case):
    if case["title"] in UNCLEAR_TITLES:
        assert not _rejected(case)
        kept, filtered = seller_scan.apply_volume_gate([_match(case)], "tok", "http://x")
        assert filtered == []
        assert kept[0]["volume_note"].startswith("year not confirmed")
    else:
        assert _rejected(case)


@pytest.mark.parametrize("case", CASES["kept"] + CASES["restored"], ids=lambda c: c["title"][:50])
def test_correct_match_is_kept(case):
    assert not _rejected(case)
    kept, filtered = seller_scan.apply_volume_gate([_match(case)], "tok", "http://x")
    assert len(kept) == 1 and filtered == []


@pytest.mark.parametrize("case", CASES["restored"], ids=lambda c: c["title"][:24])
def test_grading_policy_is_not_a_defect(case):
    assert listing_defect_findings(title=case["title"], **case["texts"]) == []


def test_detached_staple_still_drops_despite_attached_boilerplate():
    [case] = CASES["correct_defect_drop"]
    assert "staples are attached" in case["texts"]["condition_description"]
    codes = {f["code"] for f in listing_defect_findings(title=case["title"], **case["texts"])}
    assert codes == {"loose_staple"}


@pytest.mark.parametrize("text", [
    "This book has defects such as water damage and tape",
    "Has a rusty staple. Assigned grades take into account defects such as chips, tears.",
    "Bottom staple is detached and defects such as tears will be noted",
    "Grade takes into account the water damage on the back cover",
    "Grade takes into account defects such as water damage on this copy",
    "Defects such as chips are graded. Cover has water damage.",
])
def test_real_defect_near_policy_words_still_drops(text):
    assert detect_condition_defects(text)[0]


def test_gvg_reads_as_good_very_good_and_fails_the_floor():
    [case] = [c for c in CASES["removed"] if c["category"] == "grade"]
    assert grade_value("GVG") == 3.0
    clean, dropped = seller_scan.apply_condition_defect_gate([_match(case)], "tok", "http://x")
    assert clean == []
    assert dropped[0]["condition_defects"][0]["code"] == "grade_floor"


def test_release_date_wins_over_a_stale_year():
    wish = {"name": "The Avengers #1", "release_date": "2018-05-02", "year": "1963"}
    assert seller_scan.prepare_wish_items([wish])[0]["_release_year"] == "2018"


@pytest.mark.parametrize("title,series,year,rejected", [
    # The 1984 series is fine for a 1984 wish, and the 2015 one for a 2015 wish.
    ("Marvel Super-Heroes Secret Wars #8 Newsstand", None, "1984", False),
    ("Secret Wars #8 NM", None, "2016", False),
    # A year away from the publisher, a media date, or a span proves nothing.
    ("Hulk #181 key, big in 2017", None, "1974", False),
    ("Hulk #181 Marvel 2017 movie", None, "1974", False),
    ("Fantastic Four #100 Marvel 1961-1996", None, "1970", False),
    # The year the volume began says nothing against the issue.
    ("Fantastic Four #100 Marvel 1961", "Fantastic Four (Vol. 1) (1961 - 1996)", "1970", False),
    ("Fantastic Four #100 Marvel 2005", "Fantastic Four (Vol. 1) (1961 - 1996)", "1970", True),
    # Vintage variants, and an unknown name, survive.
    ("Avengers #1 pence variant", None, "1963", False),
    ("Avengers #1 Smith variant", None, "1963", False),
    ("Avengers #1 Skottie Young variant", None, "2018", False),
])
def test_stated_volume_rules(title, series, year, rejected):
    name, issue = title.split(" #")[0], title.split("#")[1].split()[0]
    assert should_reject(title, name, issue, series, year) is rejected


FF = "Fantastic Four (Vol. 1) (1961 - 1996)"


@pytest.mark.parametrize("series,year,published,verdict", [
    (FF, "1963", "1963", "confirmed"),
    (FF, "1963", "2018", "mismatch"),
    (FF, "1963", "1961", "unclear"),   # the year the volume began
    (None, "2004", "1968", "unclear"),  # could be a volume start year
    (None, "1963", "2018", "mismatch"),
    (FF, "1963", "n/a", "unclear"),
])
def test_publication_year_settles_a_title_without_one(series, year, published, verdict):
    aspects = {"Publication Year": published}
    assert volume_check("Fantastic Four #18 NM", series, year, aspects)[0] == verdict


def test_gate_drops_on_publication_year_and_reports_it(monkeypatch, capsys):
    [case] = [c for c in CASES["removed"] if c["title"] == "Fantastic Four #20 NM Gem Wow"]
    monkeypatch.setattr(
        seller_scan, "get_item_aspects", lambda *a, **k: {"Publication Year": "2019"})
    kept, filtered = seller_scan.apply_volume_gate([_match(case, "9")], "tok", "http://x")
    assert kept == []
    assert filtered[0]["item_id"] == "9"
    assert "2019" in filtered[0]["reason"]
    assert "Filtered 1 wrong-volume match" in capsys.readouterr().err


def test_gate_makes_no_call_when_the_title_states_the_year(monkeypatch):
    def fail(*a, **k):
        raise AssertionError("no lookup needed")
    monkeypatch.setattr(seller_scan, "get_item_aspects", fail)
    kept, _ = seller_scan.apply_volume_gate([_match(CASES["restored"][0])], "tok", "http://x")
    assert kept[0]["volume_note"] is None


def test_wish_without_any_year_is_kept_with_a_note():
    match = {"item_id": "1", "title": "Avengers #1 NM", "wish_name": "The Avengers #1"}
    kept, _ = seller_scan.apply_volume_gate([match], "tok", "http://x")
    assert kept[0]["volume_note"] == "volume not confirmed: wish-list row has no year"
