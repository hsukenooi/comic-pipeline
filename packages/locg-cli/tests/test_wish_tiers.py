"""BUI-1497: want tiers on wish-list entries."""
from __future__ import annotations

import json

import pytest

from locg.commands import (
    WISH_TIERS,
    cmd_wish_list_add,
    cmd_wish_list_from_cache,
    cmd_wish_list_set_tiers,
    wish_tier_for,
)

AVENGERS_1963 = "The Avengers (Vol. 1) (1963 - 1996)"
AVENGERS_2018 = "The Avengers (Vol. 8) (2018 - 2023)"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCG_DATA_DIR", str(tmp_path))

    def seed(items):
        (tmp_path / "wish-list.json").write_text(json.dumps({"items": items}))
        return tmp_path / "wish-list.json"

    return seed


def _tiers():
    return [i.get("tier") for i in cmd_wish_list_from_cache()]


def test_set_tiers_updates_named_entries_and_reports_the_rest(store):
    store([{"name": "Batman #227"}, {"name": "Thor #126", "year": "1966"}])
    result = cmd_wish_list_set_tiers([
        {"name": "Batman #227", "tier": "must_have"},
        {"name": "Nope #1", "tier": "want"},
    ])
    assert (result["updated"], result["not_found"], result["ambiguous"]) == (1, ["Nope #1"], [])
    assert _tiers() == ["must_have", None]


def test_shared_name_needs_a_series_name(store):
    store([
        {"name": "The Avengers #1", "series_name": AVENGERS_1963},
        {"name": "The Avengers #1", "series_name": AVENGERS_2018},
    ])
    assert cmd_wish_list_set_tiers(
        [{"name": "The Avengers #1", "tier": "must_have"}]
    )["ambiguous"] == ["The Avengers #1"]
    assert _tiers() == [None, None]
    cmd_wish_list_set_tiers(
        [{"name": "The Avengers #1", "tier": "must_have", "series_name": AVENGERS_1963}])
    assert _tiers() == ["must_have", None]


def test_bad_tier_writes_nothing(store):
    path = store([{"name": "Batman #227"}])
    before = path.read_text()
    assert "error" in cmd_wish_list_set_tiers([
        {"name": "Batman #227", "tier": "want"}, {"name": "Batman #227", "tier": "grail"}])
    assert path.read_text() == before


def test_add_stores_a_tier_only_when_given(store):
    store([])
    cmd_wish_list_add("Thor #1")
    cmd_wish_list_add("Thor #2", tier="want")
    assert "error" in cmd_wish_list_add("Thor #3", tier="grail")
    assert _tiers() == [None, "want"]


def _entry(name, tier=None, **extra):
    return {"name": name, **({"tier": tier} if tier else {}), **extra}


def test_lookup_defaults_and_misses():
    items = [_entry("Batman #227", "must_have"), _entry("Batman #228")]
    assert wish_tier_for("Batman", "227", items) == "must_have"
    assert wish_tier_for("Batman", "228", items) == "fill_in"
    assert wish_tier_for("Batman", "229", items) is None


def test_lookup_uses_masthead_aliases():
    items = [_entry("The X-Men #96", "want", release_date="1975-09-23")]
    assert wish_tier_for("Uncanny X-Men", "96", items, year="1975") == "want"


def test_lookup_separates_volumes_by_release_date_over_the_year_stamp():
    # The live 2018 entry carries a wrong 1963 year stamp.
    items = [
        _entry("The Avengers #1", "must_have", release_date="1963-07-02", year="1963"),
        _entry("The Avengers #1", "fill_in", release_date="2018-05-02", year="1963"),
    ]
    assert wish_tier_for("Avengers", "1", items, year="1963") == "must_have"
    assert wish_tier_for("Avengers", "1", items, year="2018") == "fill_in"
    assert wish_tier_for("Avengers", "1", items, year="2012") is None


def test_lookup_disagreement_takes_the_lowest_tier():
    items = [
        _entry("The Avengers #1", "must_have", release_date="1963-07-02"),
        _entry("The Avengers #1", "want", release_date="2018-05-02"),
    ]
    assert wish_tier_for("Avengers", "1", items) == "want"


def test_lookup_keeps_printings_apart():
    items = [_entry("Foo #1", "must_have")]
    assert wish_tier_for("Foo", "1", items, variant="2nd Printing") is None


def test_tier_order_is_lowest_first():
    assert WISH_TIERS == ("fill_in", "want", "must_have")
