"""BUI-1624: take a book off the wish list when it is bought."""
from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock

import openpyxl
import pytest

from locg import bought_wishes, commands
from locg.bought_wishes import SETTING, owned_snapshot, retire_bought_wishes
from locg.collection_cache import CollectionCache
from locg.collection_io import LOCG_XLSX_HEADERS

SERIES = "Batman (1940 - 2011)"
WISH = {
    "id": 7, "name": "Batman #227", "series_name": SERIES, "publisher_name": "DC Comics",
    "release_date": "1970-10-01", "tier": "must_have", "source": "export",
}
OTHER = {"name": "Batman #228", "series_name": SERIES, "release_date": "1971-01-01", "tier": "want"}
BOUGHT = {
    "publisher_name": "DC Comics", "series_name": SERIES, "full_title": "Batman #227",
    "release_date": "1970-10-01", "in_collection": 1, "source": "locg_export",
}

NEWSSTAND = {"full_title": "Batman #227 Newsstand Edition"}
UNDATED = {"release_date": None, "year": "1971"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCG_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(SETTING, "true")
    return tmp_path


def _wish(store, *items):
    (store / "wish-list.json").write_text(json.dumps({"items": list(items)}))


def _wishes():
    return commands.cmd_wish_list_from_cache()


def _own(*rows, **payload):
    def write(data):
        data["comics"] = [dict(row) for row in rows]
        data.update(payload)
    cache = CollectionCache()
    cache.apply(write, command="seed")
    return cache


def _buy(*rows, owned=()):
    return retire_bought_wishes(owned_snapshot(owned), _own(*owned, *rows), trigger="test")


def _audit(store, kind):
    path = store / "import-history.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [r for r in records if r.get("type") == kind]


@pytest.mark.parametrize("row", [
    {},
    {"series_name": "Batman (Vol. 1) (1940 - 2011)"},
    {"series_name": "Batman (1940 - Present)"},
    {"publisher_name": None},
])
def test_exact_match_removes_only_that_wish_and_logs_it(store, row):
    _wish(store, WISH, OTHER)
    result = _buy({**BOUGHT, **row})
    assert result == {"enabled": True, "removed": [WISH], "would_remove": [], "review": []}
    assert _wishes() == [OTHER]
    [record] = _audit(store, "wish_removed_bought")
    assert record["details"]["wish"] == WISH
    assert record["details"]["bought"]["full_title"] == "Batman #227"


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "maybe"])
def test_while_off_it_only_reports(store, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(SETTING)
    else:
        monkeypatch.setenv(SETTING, value)
    _wish(store, WISH, OTHER)
    result = _buy(BOUGHT)
    assert result == {"enabled": False, "removed": [], "would_remove": [WISH], "review": []}
    assert _wishes() == [WISH, OTHER]
    assert not _audit(store, "wish_removed_bought")


@pytest.mark.parametrize("wish,row,reason", [
    ({"release_date": None}, {}, "no release date or cover year"),
    (UNDATED, {"release_date": "1972-01-01"}, "cover year doesn't fit"),
    (UNDATED, {"release_date": "1969-10-01"}, "cover year doesn't fit"),
    (UNDATED, {"release_date": None}, "no confirmed"),
    # A placeholder date, on a win already uploaded to the site.
    (UNDATED, {"release_date": "1971-01-01", "source": "agent_win", "metron_id": None,
               "pushed_to_locg_at": "2026-12-24"}, "no confirmed"),
    (UNDATED, {"source": "agent_win"}, "no confirmed"),
    ({**UNDATED, "series_name": None}, {}, "no series"),
    ({**UNDATED, "series_name": "Batman (2011 - 2016)"}, {}, "another volume"),
    ({**UNDATED, "name": "Batman #227 2nd Printing"}, {}, "title differs"),
    ({**UNDATED, "publisher_name": "Panini"}, {}, "publisher differs"),
    ({**UNDATED, "forced": True}, {}, "on purpose"),
    ({"series_name": None}, {}, "no series"),
    ({"name": "Batman #227 2nd Printing"}, {}, "title differs"),
    ({}, {"full_title": "Batman #227 Direct Edition"}, "title differs"),
    ({}, {"full_title": "Batman #227 Newsstand Foil Edition"}, "title differs"),
    ({"name": "Batman #227 Newsstand Edition"}, {}, "title differs"),
    ({"name": "Batman #227 2nd Printing"}, NEWSSTAND, "title differs"),
    ({"release_date": None}, NEWSSTAND, "no release date"),
    ({"release_date": "1970-04-01"}, NEWSSTAND, "release date"),  # too long before
    ({"release_date": "1970-10-02"}, NEWSSTAND, "release date"),  # after it
    ({"series_name": "Batman (2011 - 2016)"}, NEWSSTAND, "another volume"),
    ({}, {**NEWSSTAND, "source": "agent_win"}, "no confirmed"),
    ({"forced": True}, NEWSSTAND, "on purpose"),
    ({"series_name": "Batman (2011 - 2016)", "release_date": "2013-10-01"}, {}, "another volume"),
    ({"release_date": "1970-09-01"}, {}, "another volume or release date"),
    ({"series_name": "Batman (2011 - 2016)"}, {}, "another volume"),
    ({"publisher_name": "Panini"}, {}, "publisher differs"),
    ({"release_date": "1970-01-01"},
     {"release_date": "1970-01-01", "source": "agent_win", "metron_id": None}, "no confirmed"),
    ({"forced": True}, {}, "on purpose"),
])
def test_looser_matches_are_listed_and_kept(store, wish, row, reason):
    wish = {**WISH, **wish}
    _wish(store, wish, OTHER)
    result = _buy({**BOUGHT, **row})
    assert result["removed"] == []
    [entry] = result["review"]
    assert entry["wish"] == wish["name"]
    assert reason in entry["reason"]
    assert _wishes() == [wish, OTHER]


@pytest.mark.parametrize("released", ["1970-10-01", "1971-01-01"])
def test_a_newsstand_copy_settles_the_regular_edition(store, released):
    reprint = {**WISH, "name": "Batman #227 2nd Printing"}
    newsstand = {**WISH, "name": NEWSSTAND["full_title"], "release_date": released}
    _wish(store, WISH, reprint, newsstand)
    result = _buy({**BOUGHT, **NEWSSTAND, "release_date": released})
    assert result["removed"] == [WISH, newsstand]
    assert _wishes() == [reprint]
    assert commands.cmd_wish_list_restore("Batman #227")["restored"] == WISH


@pytest.mark.parametrize("bought", [
    {}, {"release_date": "1971-02-01"}, NEWSSTAND, {**NEWSSTAND, "release_date": "1971-02-01"},
])
def test_a_wish_without_a_date_is_settled_by_title_and_series(store, bought):
    wish = {k: v for k, v in WISH.items() if k != "release_date"} | {"year": "1971"}
    _wish(store, wish, OTHER)
    assert _buy({**BOUGHT, **bought})["removed"] == [wish]
    assert _wishes() == [OTHER]
    assert commands.cmd_wish_list_restore("Batman #227")["restored"] == wish


@pytest.mark.parametrize("bought", [{}, NEWSSTAND])
@pytest.mark.parametrize("extra", [{}, {"quarantined": {"reason": "wrong edition"}}])
def test_a_second_site_date_holds_a_wish_without_one(store, bought, extra):
    wish = {**WISH, **UNDATED}
    _wish(store, wish)
    first = {**BOUGHT, "in_collection": 0}
    second = {**first, "release_date": "1971-02-01", **extra}
    result = _buy({**BOUGHT, **bought}, owned=[first, second])
    assert result["removed"] == []
    assert "more than one" in result["review"][0]["reason"]
    assert _wishes() == [wish]


OLD = {**BOUGHT, "release_date": "1970-10-22", "in_collection": 0,
       "last_seen_in_export_at": "2026-07-19"}
NOW = {"last_seen_in_export_at": "2026-12-24"}


@pytest.mark.parametrize("wish", [{"release_date": "1970-10-22"}, UNDATED])
def test_a_date_the_site_replaced_is_the_same_book(store, wish):
    _wish(store, {**WISH, **wish})
    assert _buy({**BOUGHT, **NOW}, owned=[OLD])["removed"] == [{**WISH, **wish}]


@pytest.mark.parametrize("old,wish", [
    ({}, {"release_date": "1970-10-08"}),  # never a date the site gave
    ({"last_seen_in_export_at": "2026-12-24"}, {"release_date": "1970-10-22"}),  # still listed
    ({"release_date": "1975-01-01"}, {"release_date": "1975-01-01"}),  # too far to be a move
    ({"series_name": "Batman (2011 - 2016)"}, {"release_date": "1970-10-22"}),
])
def test_any_other_second_date_is_held(store, old, wish):
    _wish(store, {**WISH, **wish})
    result = _buy({**BOUGHT, **NOW}, owned=[{**OLD, **old}])
    assert result["removed"] == []
    assert "release date" in result["review"][0]["reason"]


def test_two_equal_wishes_are_both_kept(store):
    _wish(store, WISH, {**WISH, "tier": "want"})
    result = _buy(BOUGHT)
    assert result["removed"] == []
    assert [e["reason"] for e in result["review"]] == ["more than one wish matches"] * 2


def test_books_owned_earlier_are_never_swept(store):
    _wish(store, WISH)
    other_book = {**BOUGHT, "full_title": "Batman #1", "release_date": "1940-04-01"}
    assert _buy(other_book, owned=[BOUGHT])["review"] == []
    # An import that corrects an owned book's date is not a purchase either.
    before = owned_snapshot([{**BOUGHT, "release_date": "1970-12-01"}])
    result = retire_bought_wishes(before, _own(BOUGHT), trigger="import")
    assert result["removed"] == []
    assert "already owned" in result["review"][0]["reason"]
    assert _wishes() == [WISH]


def test_a_quarantined_row_is_not_a_purchase(store, monkeypatch):
    monkeypatch.setattr(bought_wishes, "is_quarantined", lambda row: True)
    _wish(store, WISH)
    assert _buy(BOUGHT)["removed"] == []


def test_a_failure_is_reported_and_removes_nothing(store, monkeypatch):
    _wish(store, WISH)
    cache = _own(BOUGHT)
    monkeypatch.setattr(cache, "append_audit", MagicMock(side_effect=OSError("disk full")))
    result = retire_bought_wishes(owned_snapshot([]), cache, trigger="test")
    assert "disk full" in result["error"]
    assert result["removed"] == []
    assert _wishes() == [WISH]


def test_forced_adds_are_marked(store):
    _wish(store)
    commands.cmd_wish_list_add("Batman #1", force=True)
    commands.cmd_wish_list_add("Batman #2")
    assert [w.get("forced") for w in _wishes()] == [True, None]


def test_wish_edits_wait_for_the_cleanup(store):
    _wish(store, WISH)
    worker = threading.Thread(target=commands.cmd_wish_list_add, args=("Batman #1",))
    with commands.WISH_WRITE_LOCK:
        worker.start()
        worker.join(0.2)
        assert worker.is_alive()
        assert _wishes() == [WISH]
    worker.join(5)
    assert len(_wishes()) == 2


def test_restore_puts_the_whole_entry_back_once(store):
    _wish(store, WISH, OTHER)
    _buy(BOUGHT)
    assert commands.cmd_wish_list_restore("Batman #1")["status"] == "not_found"
    assert commands.cmd_wish_list_restore(" ")["status"] == "invalid_request"
    assert commands.cmd_wish_list_restore("Batman #227")["restored"] == WISH
    assert _wishes() == [OTHER, WISH]
    assert commands.cmd_wish_list_restore("Batman #227")["status"] == "already_exists"


def test_restore_needs_the_series_when_two_were_removed(store):
    newer = {**WISH, "series_name": "Batman (2011 - 2016)", "release_date": "2013-10-01"}
    _wish(store, WISH, newer)
    _buy(BOUGHT, {**BOUGHT, "series_name": newer["series_name"], "release_date": "2013-10-01"})
    assert _wishes() == []
    assert commands.cmd_wish_list_restore("Batman #227")["status"] == "ambiguous"
    assert commands.cmd_wish_list_restore("Batman #227", SERIES)["restored"] == WISH


def _record(metron):
    return commands.cmd_collection_record_win([{
        "item_id": "123456789012", "current_bid": "42.00 USD", "resolved_grade": "5.0",
        "end_date_iso": "2026-12-20",
        "identify_data": {"series": "Batman", "issue": "227", "year": "1970"},
    }], cache=CollectionCache(), metron=metron)


def _metron(hit):
    metron = MagicMock()
    metron.degraded = False
    metron.lookup_issue.return_value = {
        "metron_id": 9, "cover_date": "1970-12-01", "store_date": "1970-10-01",
        "series_year_began": 1940, "series_year_end": 2011,
        "series_name": "Batman", "series_id": 4,
    } if hit else None
    metron.format_series_name.return_value = SERIES
    metron.lookup_issue_detail.return_value = {
        "variants": [], "credits": [], "publisher": "DC Comics"}
    return metron


def test_recording_a_wished_win_removes_only_that_wish(store):
    _wish(store, WISH, OTHER)
    _own({**BOUGHT, "full_title": "Batman #1", "release_date": "1940-04-01"})
    result = _record(_metron(hit=True))
    assert result["rows_written"] == 1
    assert result["wish_cleanup"]["removed"] == [WISH]
    assert _wishes() == [OTHER]


def _import(tmp_path, *titles):
    book = openpyxl.Workbook()
    book.active.append(list(LOCG_XLSX_HEADERS))
    for title, released in titles:
        values = {"Publisher Name": "DC Comics", "Series Name": SERIES, "Full Title": title,
                  "Release Date": released, "In Collection": 1}
        book.active.append([values.get(column) for column in LOCG_XLSX_HEADERS])
    path = tmp_path / "export.xlsx"
    book.save(path)
    return commands.cmd_collection_import(str(path), cache=CollectionCache())


def test_an_undated_win_is_matched_when_the_import_confirms_it(store):
    owned = {**BOUGHT, "full_title": "Batman #1", "release_date": "1940-04-01",
             "pushed_to_locg_at": "2026-01-01T00:00:00Z"}
    _wish(store, WISH, OTHER)
    _own(owned, last_full_import="2026-01-01T00:00:00Z")
    recorded = _record(_metron(hit=False))["wish_cleanup"]
    assert (recorded["removed"], len(recorded["review"])) == ([], 1)

    export = [("Batman #1", "1940-04-01"), ("Batman #227", "1970-10-01")]
    assert _import(store, *export)["wish_cleanup"]["removed"] == [WISH]
    assert _wishes() == [OTHER]
    # Wished again on purpose: a later import leaves it alone.
    _wish(store, WISH)
    assert _import(store, *export)["wish_cleanup"] == {
        "enabled": True, "removed": [], "would_remove": [], "review": []}


def test_a_first_import_touches_no_wish(store):
    _wish(store, WISH)
    assert "wish_cleanup" not in _import(store, ("Batman #227", "1970-10-01"))
    assert _wishes() == [WISH]
