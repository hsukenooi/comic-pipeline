"""BUI-1623: rename one wish-list entry's series without losing its tier."""
from __future__ import annotations

import json

import pytest

from locg.commands import cmd_wish_list_from_cache, cmd_wish_list_rename_series

V3 = "The Mighty Thor (Vol. 3) (2015 - 2018)"
V2 = "The Mighty Thor (Vol. 2) (2015 - 2018)"
THOR = {
    "id": 5, "name": "The Mighty Thor #1", "series_name": V3,
    "release_date": "2015-11-18", "tier": "fill_in", "source": "export",
}
BATMAN = {"name": "Batman #227", "tier": "must_have"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCG_DATA_DIR", str(tmp_path))

    def seed(*items):
        (tmp_path / "wish-list.json").write_text(json.dumps({"items": list(items)}))
        return tmp_path

    return seed


def test_rename_changes_only_the_series_and_is_audited(store):
    path = store(THOR, BATMAN)
    renamed = {**THOR, "series_name": V2}

    preview = cmd_wish_list_rename_series(THOR["name"], V3, V2, dry_run=True)
    assert preview == {"status": "preview", "before": THOR, "after": renamed}
    assert cmd_wish_list_from_cache() == [THOR, BATMAN]
    assert not (path / "import-history.jsonl").exists()

    assert cmd_wish_list_rename_series(THOR["name"], V3, V2)["status"] == "ok"
    assert cmd_wish_list_from_cache() == [renamed, BATMAN]
    record = json.loads((path / "import-history.jsonl").read_text())
    assert record["details"] == {"before": THOR, "after": renamed}


@pytest.mark.parametrize("items,args,status", [
    ([THOR], ("The Mighty Thor #2", V3, V2), "not_found"),
    ([THOR], (THOR["name"], "The Mighty Thor", V2), "not_found"),
    ([THOR, THOR], (THOR["name"], V3, V2), "ambiguous"),
    ([THOR, {**THOR, "series_name": V2}], (THOR["name"], V3, V2), "already_exists"),
    ([THOR], (THOR["name"], V3, V3), "invalid_request"),
    ([THOR], (THOR["name"], V3, " "), "invalid_request"),
    ([THOR], (THOR["name"], "", V2), "invalid_request"),
])
def test_anything_but_one_exact_match_changes_nothing(store, items, args, status):
    store(*items)
    assert cmd_wish_list_rename_series(*args)["status"] == status
    assert cmd_wish_list_from_cache() == items


def test_refused_without_an_explicit_store(monkeypatch):
    monkeypatch.delenv("LOCG_DATA_DIR", raising=False)
    result = cmd_wish_list_rename_series(THOR["name"], V3, V2)
    assert result["status"] == "explicit_store_required"
