"""BUI-1633: a wish saves its series and release date only when both are certain."""
from __future__ import annotations

import json

import pytest

from locg.bought_wishes import owned_snapshot, retire_bought_wishes
from locg.collection_cache import CollectionCache
from locg.collection_io import wish_rows_for_export
from locg.commands import (
    cmd_wish_list_add,
    cmd_wish_list_fill_details,
    cmd_wish_list_from_cache,
)
from locg.wish_details import SiteCatalog, missing_details, trusted_store_date

ASM1 = "The Amazing Spider-Man (Vol. 1) (1962 - 1998)"
ASM7 = "The Amazing Spider-Man (Vol. 7) (2025 - Present)"
FF1 = "Fantastic Four (Vol. 1) (1961 - 1996)"
VOID = "Void Rivals (2023 - Present)"


def site(title, series, released, **extra):
    return {"full_title": title, "series_name": series, "release_date": released,
            "source": "locg_export", "in_collection": 0, **extra}


ROWS = [
    site("The Amazing Spider-Man #28", ASM1, "1965-06-08"),
    site("The Amazing Spider-Man #28", ASM7, "2026-05-06"),
    site("The Amazing Spider-Man #40", ASM1, "1966-06-09"),
    site("Fantastic Four #400", FF1, "1995-03-14"),
    site("Void Rivals #1 10th Printing", VOID, "2024-09-18"),
    site("Thor Annual #2", "Thor (Vol. 1) (1966 - 1996)", "1966-06-30"),
    site("X-Men #21", "X-Men (Vol. 6) (2019 - 2021)", "2021-06-09"),
    site("X-Men #1", "X-Men (Vol. 7) (2021 - 2024)", "2021-07-07"),
]


def details(name, year=None, store_date=None, rows=ROWS, **saved):
    wish = {"name": name, **({"year": year} if year else {}), **saved}
    return missing_details(wish, SiteCatalog(rows), store_date)


@pytest.mark.parametrize("name,year,expected", [
    ("The Amazing Spider-Man #28", "1965", {"series_name": ASM1, "release_date": "1965-06-08"}),
    ("the amazing spider-man #30", "1965", {"series_name": ASM1}),
    ("Thor Annual #4", "1971", {"series_name": "Thor (Vol. 1) (1966 - 1996)"}),
    ("The Amazing Spider-Man #28", None, {}),  # no cover year
    ("Amazing Spider-Man #28", "1965", {}),  # not how the site spells it
    ("The Amazing Spider-Man #5", "2012", {}),  # a volume we have never seen
    ("Fantastic Four #1", "1996", {}),  # Vol. 2 began the year Vol. 1 ended
    ("X-Men #18", "2021", {}),  # two volumes ran that year
    ("X-Men #21", "2022", {}),  # on sale in 2021 or 2022: still either volume
    ("Good Devils Don't Play Fair with Evil", "2023", {}),
])
def test_series_comes_only_from_one_fitting_site_series(name, year, expected):
    assert details(name, year) == expected


def test_a_win_or_quarantined_row_is_not_evidence():
    win = {**ROWS[0], "source": "agent_win"}
    assert details("The Amazing Spider-Man #28", "1965", rows=[win]) == {}
    hidden = {**ROWS[0], "quarantined": {"reason": "wrong edition"}}
    assert details("The Amazing Spider-Man #28", "1965", rows=[hidden]) == {}


@pytest.mark.parametrize("title,year,store_date,trusted", [
    ("Void Rivals #2", "2023", "2023-07-19", True),
    ("Secret Wars #9", "2016", "2015-12-30", True),  # on sale the year before
    ("Spawn #224", "2012", "2012-10-01", False),  # "some day in October"
    ("The Amazing Spider-Man #392", "1994", "1994-07-12", False),  # before 2000
    ("Void Rivals #2", "2023", "2025-07-19", False),  # another book's date
    ("Void Rivals #2", None, "2023-07-19", False),
    ("Void Rivals #2 5th Printing", "2023", "2023-07-19", False),
    ("Void Rivals #2", "2023", "July 2023", False),
    ("Void Rivals #2", "2023", None, False),
])
def test_store_date_is_used_only_when_it_matches_the_sites(title, year, store_date, trusted):
    assert trusted_store_date(title, year, store_date) == (store_date if trusted else None)


def test_saved_values_are_never_replaced():
    assert details("The Amazing Spider-Man #28", "1965", series_name="X",
                   release_date="1965-01-01") == {}
    assert details("The Amazing Spider-Man #28", "1965", series_name=ASM7) == {}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCG_DATA_DIR", str(tmp_path))

    def seed(*wishes, rows=ROWS):
        (tmp_path / "collection.json").write_text(json.dumps(
            {"schema_version": 1, "series_name_index": {}, "comics": rows}))
        (tmp_path / "wish-list.json").write_text(json.dumps({"items": list(wishes)}))
        return tmp_path

    return seed


def test_new_wish_saves_both_and_leaves_when_bought(store, monkeypatch):
    path = store()
    added = cmd_wish_list_add("Void Rivals #2", year="2023", store_date="2023-07-19")["added"]
    assert (added["series_name"], added["release_date"], added["source"]) == (
        VOID, "2023-07-19", "local")

    monkeypatch.setenv("WISH_REMOVE_WHEN_BOUGHT", "1")
    before = owned_snapshot(ROWS, confirmed_only=True)
    bought = site("Void Rivals #2", VOID, "2023-07-19", in_collection=1)
    data = json.loads((path / "collection.json").read_text())
    data["comics"].append(bought)
    (path / "collection.json").write_text(json.dumps(data))
    result = retire_bought_wishes(before, CollectionCache(), trigger="import")
    assert [w["name"] for w in result["removed"]] == ["Void Rivals #2"]


def test_uncertain_or_unreadable_details_still_save_the_wish(store):
    path = store()
    entry = {"name": "Hawkeye #1", "id": None, "source": "local", "year": "2012"}
    assert cmd_wish_list_add("Hawkeye #1", year="2012")["added"] == entry
    (path / "collection.json").unlink()
    assert cmd_wish_list_add("Void Rivals #2", year="2023")["status"] == "ok"


def test_fill_previews_then_writes_only_blank_fields(store):
    asm = {"name": "The Amazing Spider-Man #28", "year": "1965", "tier": "want", "source": "local"}
    void = {"name": "Void Rivals #2", "year": "2023", "source": "local"}
    old = {"name": "The Amazing Spider-Man #30", "year": "1965", "source": "local"}
    done = {"name": "Void Rivals #1", "series_name": VOID, "release_date": "2023-06-14"}
    path = store(asm, void, old, done)
    dates = {"Void Rivals #2": "2023-07-19", "Void Rivals #1": "2020-01-08"}

    preview = cmd_wish_list_fill_details(dates)
    assert preview["status"] == "preview"
    assert cmd_wish_list_from_cache() == [asm, void, old, done]
    assert not (path / "import-history.jsonl").exists()

    result = cmd_wish_list_fill_details(dates, dry_run=False)
    assert result == {**preview, "status": "ok"}
    assert (result["total"], result["complete"], len(result["filled"])) == (4, 3, 3)
    assert result["still_missing"] == [
        {"name": old["name"], "year": "1965", "missing": ["release_date"]}]
    assert cmd_wish_list_from_cache() == [
        {**asm, "series_name": ASM1, "release_date": "1965-06-08"},
        {**void, "series_name": VOID, "release_date": "2023-07-19"},
        {**old, "series_name": ASM1},
        done,
    ]
    log = [json.loads(x) for x in (path / "import-history.jsonl").read_text().splitlines()]
    assert [r["details"]["before"] for r in log] == [asm, void, old]
    assert cmd_wish_list_fill_details(dates)["filled"] == []


def test_filling_a_wish_with_no_source_keeps_it_in_the_upload(store):
    void = {"name": "Void Rivals #2", "year": "2023"}
    asm = {"name": "The Amazing Spider-Man #28", "year": "1965", "series_name": ASM1}
    store(void, asm)
    before = [w["full_title"] for w in wish_rows_for_export({"comics": ROWS})]
    cmd_wish_list_fill_details(dry_run=False)
    assert [w["source"] for w in cmd_wish_list_from_cache()] == ["local", "export"]
    after = [w["full_title"] for w in wish_rows_for_export({"comics": ROWS})]
    assert before == after == ["Void Rivals #2"]


def test_a_store_date_for_a_name_on_two_wishes_is_ignored(store):
    twin = {"name": "Void Rivals #2", "year": "2023"}
    store(twin, {**twin, "tier": "want"})
    result = cmd_wish_list_fill_details({"Void Rivals #2": "2023-07-19"})
    assert [f["added"] for f in result["filled"]] == [{"series_name": VOID}] * 2


def test_fill_refused_without_an_explicit_store(monkeypatch):
    monkeypatch.delenv("LOCG_DATA_DIR", raising=False)
    assert cmd_wish_list_fill_details()["status"] == "explicit_store_required"
