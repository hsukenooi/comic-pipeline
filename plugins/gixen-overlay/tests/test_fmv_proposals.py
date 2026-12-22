"""BUI-1569: the proposal log, and `comic-fmv --record-decisions` against the
real server.

The end-to-end half runs apps/fmv's own code against the real routes and a
temporary database. A mock at the contract boundary cannot test the contract
(BUI-673), and here a mismatch would either lose an approved price or put it on
the wrong row.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from add_batch import AddBatchError, build_batch_rows

from .conftest import _seeded_client

FMV_SRC = Path(__file__).resolve().parents[3] / "apps" / "fmv" / "src"
URL = "/api/comics/fmv-proposals"


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    with _seeded_client(tmp_path, monkeypatch, store) as c:
        c.db_file = tmp_path / "test.db"
        yield c


def _row(**kw):
    return {"item_id": "111", "comic_id": 1, "fmv_id": 2, "grade": 6.0,
            "certifier": "none", "label": "universal",
            "flag_reason": "one_sided", "path": "ceiling_cap", "source": "tool",
            "proposed_max_bid": 60, "final_max_bid": 60,
            "decision": "approve", "evidence": "why", **kw}


SKIP = {"path": "skip", "proposed_max_bid": None, "final_max_bid": None}


def _post(client, *rows):
    return client.post(URL, json={"proposals": list(rows)})


def _get(client, **params):
    return client.get(URL, params=params).json()["proposals"]


# ─── The log ──────────────────────────────────────────────────────────────────

def test_round_trip_keeps_every_field(client):
    assert _post(client, _row()).json() == {
        "logged": 1, "duplicates": 0, "saved": [], "restored": []}
    (got,) = _get(client)
    for key, value in _row().items():
        assert got[key] == value
    assert got["created_at"]
    assert got["final_price"] is None and got["final_price_source"] is None
    assert got["final_price_tried"] == ["bids", "comps"]


def test_a_repeat_is_not_appended_but_a_changed_mind_is(client):
    a, b = _row(), _row(decision="change", final_max_bid=75)
    _post(client, a)
    assert _post(client, a).json() == {"logged": 0, "duplicates": 1, "saved": [], "restored": []}
    _post(client, b)
    assert _post(client, a).json() == {"logged": 1, "duplicates": 0, "saved": [], "restored": []}
    assert [r["final_max_bid"] for r in _get(client)] == [60, 75, 60]


@pytest.mark.parametrize("bad", [
    {"path": "guess"},
    {"source": "guess"},
    {"decision": "maybe"},
    {"flag_reason": "nope"},
    {"path": "skip"},                                     # a skip with a number
    {"proposed_max_bid": None, "final_max_bid": None},    # a cap without one
    {"final_max_bid": 75},                                # approve != proposed
    {"decision": "skip"},                                 # skip with a number
    {"decision": "change", "final_max_bid": None},
    {"proposed_max_bid": 0, "final_max_bid": 0},
])
def test_a_contradictory_row_rejects_the_whole_call(client, bad):
    assert _post(client, _row(item_id="1"), _row(**bad)).status_code == 422
    assert _get(client) == []


def _db(client):
    """A second connection: the server's own is bound to its thread."""
    conn = sqlite3.connect(client.db_file)
    conn.row_factory = sqlite3.Row
    return conn


def _bid(client, item_id, status, price, prior_status=None):
    with _db(client) as conn:
        conn.execute(
            "INSERT INTO bids (item_id, max_bid, status, winning_bid, "
            "prior_status) VALUES (?, 50, ?, ?, ?)",
            (item_id, status, price, prior_status))


def _comp(client, product_id, price, best_offer=None):
    client.post("/api/comics/comps", json={"comic_id": None, "comps": [{
        "product_id": product_id, "price": price, "title": "t",
        "provider": "sold-comps", "pool": "raw", "provenance": "live",
        "best_offer": best_offer}]}).raise_for_status()


def test_final_price_comes_from_bids_then_the_comps_ledger(client):
    _bid(client, "1", "LOST", 88.0)
    _comp(client, "1", 80.0)
    _bid(client, "2", "REMOVED", 99.0, "PENDING")   # cancelled, never resolved
    _comp(client, "3", 45.0)                # skipped, so only the ledger has it
    _comp(client, "4", 45.0, best_offer=1)  # list price, not a sale price
    _bid(client, "5", "PENDING", None)
    # Swept after it ended: `prior_status` keeps what it resolved as.
    _bid(client, "6", "REMOVED", 77.0, "LOST")
    _bid(client, "7", "REMOVED", 66.0)      # swept before prior_status existed
    _post(client, _row(item_id="1"), *(
        _row(item_id=i, decision="skip", **SKIP) for i in "234567"))
    got = {r["item_id"]: (r["final_price"], r["final_price_source"],
                          r["final_price_tried"]) for r in _get(client)}
    both = ["bids", "comps"]
    assert got == {"1": (88.0, "bids", ["bids"]), "2": (None, None, both),
                   "3": (45.0, "comps", both), "4": (None, None, both),
                   "5": (None, None, both), "6": (77.0, "bids", ["bids"]),
                   "7": (None, None, both)}


def test_item_filter_and_limit(client):
    _post(client, _row(item_id="1"), _row(item_id="2"))
    assert [r["item_id"] for r in _get(client, item_id="1")] == ["1"]
    assert [r["item_id"] for r in _get(client, limit=1)] == ["2"]
    assert client.get(URL, params={"limit": 0}).status_code == 422


# ─── comic-fmv against the real server ────────────────────────────────────────

@pytest.fixture
def fmv(client, monkeypatch):
    """apps/fmv's runner, its HTTP calls sent to `client`, no provider calls."""
    if not FMV_SRC.exists():
        pytest.skip("apps/fmv not present; cross-package test skipped")
    monkeypatch.syspath_prepend(str(FMV_SRC))
    import requests
    for name in ("fmv_runner", "record_decisions", "fmv_math", "pricecharting"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    import fmv_runner
    import record_decisions

    def send(method):
        def call(url, *, params=None, json=None, timeout=None):
            # `requests` drops a None parameter; the test client sends it empty.
            params = {k: v for k, v in (params or {}).items() if v is not None}
            got = client.request(method, url.removeprefix("http://s"),
                                 params=params, json=json)
            resp = requests.Response()
            resp.status_code, resp._content, resp.url = (
                got.status_code, got.content, url)
            return resp
        return call
    monkeypatch.setattr(requests, "get", send("GET"))
    monkeypatch.setattr(requests, "post", send("POST"))
    monkeypatch.delenv("FMV_CEILING_CAP", raising=False)
    monkeypatch.setattr(fmv_runner, "_maybe_attach_active_ask_ceiling",
                        lambda row: None)
    monkeypatch.setattr(fmv_runner, "_apply_cgc_proxy_rescue",
                        lambda *a, **k: None)
    monkeypatch.setattr(fmv_runner, "_apply_cgc_cross_check",
                        lambda *a, **k: None)
    yield fmv_runner, record_decisions
    for name in ("fmv_runner", "record_decisions", "fmv_math", "pricecharting"):
        sys.modules.pop(name, None)


ABOVE = [(100, 7.0), (120, 7.0), (200, 8.0)]   # one_sided at 6.0: cap $60


def _price(fmv_runner, monkeypatch, tmp_path, books, comps=None,
           out="results.json", force=False, **kw):
    comps = ABOVE if comps is None else comps

    def fetch(to_fetch, **_):
        return [{"input": {"item_id": b.get("item_id"), "grade": b["grade"],
                           "_req_id": b["_idx"]},
                 "queries_used": [{"query": "q"}],
                 "slab_comps": [],
                 "comps": [] if b.get("certifier") else [
                     {"product_id": f"{b['_idx']}-{n}", "title": "x",
                      "provider": "sold-comps", "price": p, "grade": g, "sold_date": "",
                      "buying_format": ""}
                     for n, (p, g) in enumerate(comps)]}
                for b in to_fetch]
    monkeypatch.setattr(fmv_runner, "_fetch_comps", fetch)
    out = tmp_path / out
    fmv_runner.run(batch_path=None, out_path=str(out), max_age_days=7,
                   force=force, quiet=False, server_url="http://s",
                   books=books, **kw)
    return json.loads(out.read_text())


def _record(record_decisions, tmp_path, decisions, probe=False,
            results="results.json"):
    (tmp_path / "d.json").write_text(json.dumps(decisions))
    overrides = tmp_path / "overrides.json"
    code = record_decisions.run_record_decisions(
        results_path=str(tmp_path / results),
        decisions_path=str(tmp_path / "d.json"),
        overrides_path=str(overrides), server_url="http://s", probe=probe)
    return code, json.loads(overrides.read_text()) if overrides.exists() else None


def _fmv_rows(client):
    return [dict(r) for r in _db(client).execute(
        "SELECT * FROM fmv ORDER BY id").fetchall()]


BOOK = {"item_id": "111", "title": "Fantastic Four", "issue": "63",
        "year": 1967, "variant": "Newsstand", "grade": 6.0}


def test_an_approved_cap_is_saved_logged_and_survives_a_rerun(
        client, fmv, monkeypatch, tmp_path, capsys):
    runner, rec = fmv
    # A base-cover sibling, so a save that dropped the variant would miss.
    base = {**BOOK, "item_id": "222", "variant": None}
    rows = _price(runner, monkeypatch, tmp_path, [BOOK, base])
    assert rows[0]["proposal"]["path"] == "ceiling_cap"
    assert rows[0]["proposal"]["max_bid"] == 60
    before = _fmv_rows(client)

    code, overrides = _record(rec, tmp_path, [
        {"item_id": "111", "decision": "approve", "max_bid": 60},
        {"item_id": "222", "decision": "skip"}])
    assert code == 0
    assert overrides == {"111": {"max_bid": 60}, "222": {"skip": True}}

    after = _fmv_rows(client)
    assert [r["id"] for r in after] == [r["id"] for r in before]
    saved = next(r for r in after if r["id"] == rows[0]["fmv_id"])
    assert (saved["provenance"], saved["ceiling_cap"], saved["pricing_basis"],
            saved["flag_reason"]) == ("hand", 60, "ceiling", "one_sided")
    assert saved["low"] is None and saved["high"] is None
    assert saved["notes"].startswith(
        "curated (BUI-1569): ceiling cap $60 accepted as proposed | ")
    other = next(r for r in after if r["id"] == rows[1]["fmv_id"])
    assert other["provenance"] == "machine"
    assert {r["item_id"]: r["decision"] for r in _get(client)} == {
        "111": "approve", "222": "skip"}

    # The re-run: different comps, and the curated cap still stands.
    capsys.readouterr()
    (again,) = _price(runner, monkeypatch, tmp_path,
                      [{**BOOK, "item_id": "333"}], [(900, 7.0), (900, 7.0)])
    brief = runner._brief_row(again)
    assert again["source"] == "skipped_hand_priced"
    assert brief["max_bid"] == 60 and brief["flag_reason"] == "one_sided"
    assert brief["fmv_low"] is None and brief["fmv_high"] is None
    assert brief["fmv_id"] == saved["id"]
    assert brief["proposal"]["curated"] is True
    assert brief["proposal"]["max_bid"] == 60
    line = next(ln for ln in capsys.readouterr().out.splitlines()
                if "Fantastic Four #63" in ln)
    assert "curated ceiling cap $60" in line and "$60 cap" in line

    # Approving it again logs the new auction and leaves the saved row alone.
    code, overrides = _record(rec, tmp_path, [
        {"item_id": "333", "decision": "approve", "max_bid": 60}])
    assert code == 0 and overrides == {"333": {"max_bid": 60}}
    # build-batch bids it with that approval and refuses it without one.
    working = [{"item_id": "333", "grade": 6.0}]
    (built,) = build_batch_rows([brief], working, overrides).rows
    assert (built["max_bid"], built["comic_id"]) == (60, brief["comic_id"])
    with pytest.raises(AddBatchError):
        build_batch_rows([brief], working)
    assert next(r for r in _fmv_rows(client)
                if r["id"] == saved["id"]) == saved
    # Changing it does save, on the same row.
    code, overrides = _record(rec, tmp_path, [
        {"item_id": "333", "decision": "change", "max_bid": 85}])
    assert code == 0 and overrides == {"333": {"max_bid": 85}}
    changed = next(r for r in _fmv_rows(client) if r["id"] == saved["id"])
    assert changed["ceiling_cap"] == 85
    assert "changed by the user from $60 to $85" in changed["notes"]
    assert len(_fmv_rows(client)) == len(after)


def test_a_typed_number_on_a_slab_refusal_lands_on_the_slab_row(
        client, fmv, monkeypatch, tmp_path, capsys):
    runner, rec = fmv
    slab = {**BOOK, "certifier": "cgc", "label": "signature_series",
            "variant": None}
    raw = {**BOOK, "item_id": "222", "variant": None}
    # The certifier probe needs one stored row to read the schema from.
    _price(runner, monkeypatch, tmp_path, [raw])
    rows = _price(runner, monkeypatch, tmp_path, [slab, raw])
    assert rows[0]["proposal"]["path"] == "skip"
    code, overrides = _record(rec, tmp_path, [
        {"item_id": "111", "decision": "change", "max_bid": 400},
        {"item_id": "222", "decision": "approve", "max_bid": 60}])
    assert code == 0
    assert overrides == {"111": {"max_bid": 400}, "222": {"max_bid": 60}}
    saved = {r["id"]: r for r in _fmv_rows(client)}
    assert len(saved) == 2
    got = saved[rows[0]["fmv_id"]]
    assert (got["certifier"], got["label"], got["ceiling_cap"]) == (
        "cgc", "signature_series", 400)
    assert "set by the user; the tool proposed Skip" in got["notes"]
    assert saved[rows[1]["fmv_id"]]["ceiling_cap"] == 60

    (again,) = _price(runner, monkeypatch, tmp_path, [slab])
    assert again["fmv"]["max_bid"] == 400
    assert again["proposal"]["max_bid"] == 400
    # As a Buy It Now listing the cap is shown, never offered as a bid (R34).
    capsys.readouterr()
    (bin_row,) = _price(runner, monkeypatch, tmp_path,
                        [{**slab, "listing_type": "BIN"}])
    assert bin_row["fmv"]["max_bid"] is None
    assert bin_row["proposal"]["path"] == "skip"
    out = capsys.readouterr().out
    assert "curated ceiling cap $400" in out and "$None" not in out


def test_a_stale_results_file_cannot_wipe_a_newer_price(
        client, fmv, monkeypatch, tmp_path, capsys):
    runner, rec = fmv
    _price(runner, monkeypatch, tmp_path, [BOOK])
    client.post("/api/comics", json={
        **{k: BOOK[k] for k in ("title", "issue", "year", "variant", "grade")},
        "fmv_low": 90, "fmv_high": 110, "fmv_comps": 6}).raise_for_status()
    code, overrides = _record(rec, tmp_path, [
        {"item_id": "111", "decision": "approve", "max_bid": 60}])
    assert code == 1 and overrides is None
    assert "out of date" in capsys.readouterr().err
    assert _fmv_rows(client)[0]["high"] == 110
    assert _get(client) == []


FF98 = {"item_id": "98", "title": "Fantastic Four", "issue": "1",
        "year": 1998, "grade": 6.0}
FF61 = {**FF98, "item_id": "61", "year": 1961}


def _change(item_id, number):
    return {"item_id": item_id, "decision": "change", "max_bid": number}


def _approve(item_id, number=60):
    return {"item_id": item_id, "decision": "approve", "max_bid": number}


def _skip(item_id):
    return {"item_id": item_id, "decision": "skip"}


def _cap(client, fmv_id):
    row = next(r for r in _fmv_rows(client) if r["id"] == fmv_id)
    return row["provenance"], row["ceiling_cap"]


@pytest.mark.parametrize("year", [1961, "1961"])
def test_a_curated_cap_never_reaches_another_volume(
        client, fmv, monkeypatch, tmp_path, year):
    runner, rec = fmv
    (old,) = _price(runner, monkeypatch, tmp_path, [FF98])
    assert _record(rec, tmp_path, [_change("98", 6)])[0] == 0
    curated = next(r for r in _fmv_rows(client) if r["id"] == old["fmv_id"])

    (new,) = _price(runner, monkeypatch, tmp_path, [{**FF61, "year": year}])
    assert new["source"] == "fresh"
    assert new["proposal"]["curated"] is False
    assert new["proposal"]["max_bid"] == 60
    assert new["fmv_id"] != old["fmv_id"]
    assert _record(rec, tmp_path, [_change("61", 9000)])[0] == 0
    assert _cap(client, new["fmv_id"]) == ("hand", 9000)
    assert next(r for r in _fmv_rows(client)
                if r["id"] == old["fmv_id"]) == curated
    # Both volumes have a row now, and each still finds its own.
    rows = _price(runner, monkeypatch, tmp_path, [FF98, FF61])
    assert [(r["fmv_id"] if "fmv_id" in r else r["db_row"]["fmv_id"],
             r["proposal"]["max_bid"]) for r in rows] == [
        (old["fmv_id"], 6), (new["fmv_id"], 9000)]


def test_curating_one_of_two_volumes_leaves_the_other_priceable(
        client, fmv, monkeypatch, tmp_path):
    runner, rec = fmv
    _price(runner, monkeypatch, tmp_path, [FF98, FF61])
    assert _record(rec, tmp_path, [_change("98", 6), _skip("61")])[0] == 0
    rows = _price(runner, monkeypatch, tmp_path, [FF98, FF61])
    assert [r["source"] for r in rows] == ["skipped_hand_priced", "fresh"]
    # With no year there is no telling them apart: still no price at all.
    (blind,) = _price(runner, monkeypatch, tmp_path, [{**FF98, "year": None}])
    assert blind["source"] == "skipped_lookup_error"


def test_a_priced_curated_row_is_not_reused_for_another_volume_by_locg_id(
        client, fmv, monkeypatch, tmp_path):
    runner, _ = fmv
    client.post("/api/comics", json={
        **{k: FF98[k] for k in ("title", "issue", "year", "grade")},
        "locg_id": 5, "fmv_low": 4, "fmv_high": 6, "fmv_comps": 6,
        "fmv_provenance": "hand"}).raise_for_status()
    (row,) = _price(runner, monkeypatch, tmp_path, [{**FF61, "locg_id": 5}])
    assert row["source"] == "fresh"
    (row,) = _price(runner, monkeypatch, tmp_path, [{**FF98, "locg_id": 5}])
    assert row["fmv"]["fmv_high"] == 6


@pytest.mark.parametrize("stored,book,words", [
    (None, 1961, "saved with no year"),
    (1998, None, "saved for the 1998 book"),
])
def test_a_missing_year_keeps_the_curated_row_and_says_so(
        client, fmv, monkeypatch, tmp_path, stored, book, words):
    """A write with either year missing can land on the row, so it is still
    protected, and a save goes back to that same row."""
    runner, rec = fmv
    (first,) = _price(runner, monkeypatch, tmp_path, [{**FF98, "year": stored}])
    assert _record(rec, tmp_path, [_change("98", 6)])[0] == 0
    # A sibling volume with no price at this grade. Writing by title and year
    # would move the save onto it.
    with _db(client) as conn:
        conn.execute("INSERT INTO comics (title, issue, year) "
                     "VALUES ('Fantastic Four', '1', 2018)")
    (row,) = _price(runner, monkeypatch, tmp_path, [{**FF98, "year": book}])
    assert row["source"] == "skipped_hand_priced"
    assert words in row["proposal"]["evidence"]
    assert row["proposal"]["max_bid"] is None
    assert _record(rec, tmp_path, [_change("98", 7)])[0] == 0
    assert [(r["id"], r["ceiling_cap"]) for r in _fmv_rows(client)] == [
        (first["fmv_id"], 7)]


@pytest.mark.parametrize("comps,cap", [
    (None, 60),                       # the machine cap comes back
    ([(100, 4.0), (120, 4.0)], None),  # a plain refusal comes back
])
def test_the_stored_row_follows_the_last_decision(
        client, fmv, monkeypatch, tmp_path, comps, cap):
    runner, rec = fmv
    (row,) = _price(runner, monkeypatch, tmp_path, [BOOK], comps)
    assert row["proposal"]["max_bid"] == cap
    before = _fmv_rows(client)
    for number in (6000, 500):
        code, overrides = _record(rec, tmp_path, [_change("111", number)])
        assert code == 0 and overrides == {"111": {"max_bid": number}}
        assert _cap(client, row["fmv_id"]) == ("hand", number)
    assert _record(rec, tmp_path, [_skip("111")]) == (0, {"111": {"skip": True}})
    assert _fmv_rows(client) == before
    assert before[0]["provenance"] == "machine"
    # Skipping twice, then changing back, both still work.
    assert _record(rec, tmp_path, [_skip("111")])[0] == 0
    assert _record(rec, tmp_path, [_change("111", 70)])[0] == 0
    assert _cap(client, row["fmv_id"]) == ("hand", 70)
    assert [r["decision"] for r in _get(client)] == [
        "change", "skip", "change", "change"]


def test_a_skip_or_approve_goes_back_to_the_earlier_curated_cap(
        client, fmv, monkeypatch, tmp_path):
    runner, rec = fmv
    (row,) = _price(runner, monkeypatch, tmp_path, [BOOK])
    assert _record(rec, tmp_path, [_change("111", 80)])[0] == 0
    before = _fmv_rows(client)
    _price(runner, monkeypatch, tmp_path, [BOOK], out="later.json")
    _price(runner, monkeypatch, tmp_path, [BOOK], out="twin.json")
    for undo in (_skip("111"), _approve("111", 80)):
        # A skip with nothing saved from this file leaves the cap alone.
        assert _record(rec, tmp_path, [undo], results="later.json")[0] == 0
        assert _fmv_rows(client) == before
        assert _record(rec, tmp_path, [_change("111", 900)],
                       results="later.json")[0] == 0
        assert _cap(client, row["fmv_id"]) == ("hand", 900)
        # Another run that saw the same stored row does not own this save.
        assert _record(rec, tmp_path, [_skip("111")],
                       results="twin.json")[0] == 0
        assert _cap(client, row["fmv_id"]) == ("hand", 900)
        assert _record(rec, tmp_path, [undo], results="later.json")[0] == 0
        assert _fmv_rows(client) == before


@pytest.mark.parametrize("decision", [
    _change("111", 60), _change("111", 6000), _approve("111")])
def test_an_older_results_file_cannot_replace_a_newer_curated_cap(
        client, fmv, monkeypatch, tmp_path, capsys, decision):
    runner, rec = fmv
    _price(runner, monkeypatch, tmp_path, [BOOK], out="old.json")
    _price(runner, monkeypatch, tmp_path, [BOOK])
    assert _record(rec, tmp_path, [_change("111", 45)])[0] == 0
    before = _fmv_rows(client)
    logged = len(_get(client))
    code, overrides = _record(rec, tmp_path, [decision], results="old.json")
    assert code == 1 and overrides is None
    assert "changed since" in capsys.readouterr().err
    assert _fmv_rows(client) == before and len(_get(client)) == logged


def test_one_refused_save_saves_and_logs_nothing(
        client, fmv, monkeypatch, tmp_path):
    runner, rec = fmv
    other = {**BOOK, "item_id": "222", "issue": "64"}
    rows = _price(runner, monkeypatch, tmp_path, [BOOK, other], out="old.json")
    _price(runner, monkeypatch, tmp_path, [other])
    assert _record(rec, tmp_path, [_change("222", 45)])[0] == 0
    logged = len(_get(client))
    code, overrides = _record(
        rec, tmp_path, [_change("111", 70), _change("222", 90)],
        results="old.json")
    assert code == 1 and overrides is None
    assert _cap(client, rows[0]["fmv_id"]) == ("machine", 60)
    assert _cap(client, rows[1]["fmv_id"]) == ("hand", 45)
    assert len(_get(client)) == logged


def test_two_auctions_of_one_book_store_the_lowest_approved_number(
        client, fmv, monkeypatch, tmp_path, capsys):
    runner, rec = fmv
    twin = {**BOOK, "item_id": "222"}
    rows = _price(runner, monkeypatch, tmp_path, [BOOK, twin])
    fmv_id = rows[0]["fmv_id"]
    assert rows[1]["fmv_id"] == fmv_id
    before = _fmv_rows(client)
    for pair in ((85, 60), (60, 85)):
        code, overrides = _record(rec, tmp_path, [
            _change("111", pair[0]), _change("222", pair[1])])
        assert code == 0
        assert overrides == {"111": {"max_bid": pair[0]},
                             "222": {"max_bid": pair[1]}}
        assert _cap(client, fmv_id) == ("hand", 60)
        out = capsys.readouterr().out
        assert "lowest" in out and "$60" in out and "$85" in out
    for pair in ([_change("111", 85), _skip("222")],
                 [_skip("111"), _change("222", 85)]):
        assert _record(rec, tmp_path, pair)[0] == 0
        assert _cap(client, fmv_id) == ("hand", 85)
    assert _record(rec, tmp_path, [_skip("111"), _skip("222")])[0] == 0
    assert _fmv_rows(client) == before


def test_an_old_cap_is_marked_and_force_prices_it_again(
        client, fmv, monkeypatch, tmp_path):
    runner, rec = fmv
    (first,) = _price(runner, monkeypatch, tmp_path, [BOOK])
    assert _record(rec, tmp_path, [_change("111", 500)])[0] == 0
    (row,) = _price(runner, monkeypatch, tmp_path, [BOOK])
    assert row["proposal"]["old_cap"] is False
    assert "saved today" in row["proposal"]["evidence"]
    for days, old in ((30, False), (31, True)):
        when = datetime.now(timezone.utc) - timedelta(days=days, minutes=1)
        with _db(client) as conn:
            conn.execute("UPDATE fmv SET updated_at=?", (when.isoformat(),))
            conn.execute("UPDATE fmv_curations SET saved_at=?",
                         (when.isoformat(),))
        (row,) = _price(runner, monkeypatch, tmp_path, [BOOK])
        assert row["proposal"]["old_cap"] is old
        assert f"saved {days} days ago" in row["proposal"]["evidence"]
        assert ("--force" in row["proposal"]["evidence"]) is old
        assert row["proposal"]["max_bid"] == 500    # kept until he says so

    (forced,) = _price(runner, monkeypatch, tmp_path, [BOOK],
                       [(200, 7.0), (200, 7.0), (300, 8.0)], force=True)
    assert forced["source"] == "fresh"
    assert (forced["proposal"]["max_bid"], forced["proposal"]["curated"],
            forced["proposal"]["old_cap"]) == (120, False, False)
    assert _cap(client, first["fmv_id"]) == ("machine", 120)
    # The next normal run prices it like any other book.
    (again,) = _price(runner, monkeypatch, tmp_path, [BOOK])
    assert again["proposal"]["max_bid"] == 60
    # Also when the fresh fetch finds no sales at all.
    assert _record(rec, tmp_path, [_change("111", 500)])[0] == 0
    (forced,) = _price(runner, monkeypatch, tmp_path, [BOOK], [], force=True)
    assert forced["proposal"]["path"] == "skip"
    assert _cap(client, first["fmv_id"]) == ("machine", None)


def test_the_log_says_whether_a_number_was_curated(
        client, fmv, monkeypatch, tmp_path):
    runner, rec = fmv
    _price(runner, monkeypatch, tmp_path, [BOOK])
    assert _record(rec, tmp_path, [_approve("111")])[0] == 0
    _price(runner, monkeypatch, tmp_path, [{**BOOK, "item_id": "222"}])
    assert _record(rec, tmp_path, [_approve("222")])[0] == 0
    assert {r["item_id"]: r["source"] for r in _get(client)} == {
        "111": "tool", "222": "curated"}


@pytest.mark.parametrize("saved_year", [None, 1961])
def test_a_cap_saved_without_this_books_year_is_never_offered(
        client, fmv, monkeypatch, tmp_path, saved_year):
    """Pricing one volume at another grade stamps its year on a yearless row,
    but nobody ever said the saved cap was for that volume."""
    runner, rec = fmv
    blank = {**FF98, "year": None}
    (first,) = _price(runner, monkeypatch, tmp_path, [blank])
    if saved_year:      # the auction has a year; the stored row still has none
        assert _record(rec, tmp_path, [_change("98", 8000)])[0] == 0
        _price(runner, monkeypatch, tmp_path, [{**FF98, "year": saved_year}])
    assert _record(rec, tmp_path, [_change("98", 9000)])[0] == 0
    _price(runner, monkeypatch, tmp_path, [{**FF98, "grade": 8.0}],
           out="other.json")
    with _db(client) as conn:
        assert [r["year"] for r in conn.execute(
            "SELECT year FROM comics")] == [1998]

    (row,) = _price(runner, monkeypatch, tmp_path, [FF98])
    assert row["source"] == "skipped_hand_priced"
    assert (row["proposal"]["path"], row["proposal"]["max_bid"]) == ("skip", None)
    assert row["proposal"]["curated"] is True
    assert "curated cap of $9000" in row["proposal"]["evidence"]
    assert "never confirmed" in row["proposal"]["evidence"]
    assert "Buy It Now" not in row["proposal"]["evidence"]
    assert runner._brief_row(row)["max_bid"] is None
    # Approving the table as shown bids nothing and keeps the row.
    before = _fmv_rows(client)
    code, overrides = _record(rec, tmp_path, [
        {"item_id": "98", "decision": "approve"}])
    assert (code, overrides) == (0, {"98": {"skip": True}})
    assert _fmv_rows(client) == before
    # Typing the same number confirms it for this volume.
    code, overrides = _record(rec, tmp_path, [_change("98", 9000)])
    assert (code, overrides) == (0, {"98": {"max_bid": 9000}})
    _price(runner, monkeypatch, tmp_path, [FF98], out="confirmed.json")
    (again,) = json.loads((tmp_path / "confirmed.json").read_text())
    assert again["proposal"]["max_bid"] == 9000
    assert "never confirmed" not in again["proposal"]["evidence"]
    # Retracting that puts back the unconfirmed cap, still unconfirmed.
    assert _record(rec, tmp_path, [_skip("98")])[0] == 0
    assert _fmv_rows(client) == before
    (row,) = _price(runner, monkeypatch, tmp_path, [FF98])
    assert row["proposal"]["max_bid"] is None
    assert row["db_row"]["fmv_id"] == first["fmv_id"]


def test_an_older_curated_price_works_as_before(
        client, fmv, monkeypatch, tmp_path):
    """The rows curated before `fmv_curations` existed hold a band, not a cap."""
    runner, _ = fmv
    client.post("/api/comics", json={
        **{k: FF98[k] for k in ("title", "issue", "year", "grade")},
        "fmv_low": 400, "fmv_high": 500, "fmv_comps": 6,
        "fmv_notes": "hand § band", "fmv_provenance": "hand"}
    ).raise_for_status()
    (row,) = _price(runner, monkeypatch, tmp_path, [FF98])
    assert row["source"] == "skipped_hand_priced"
    assert (row["fmv"]["fmv_high"], row["fmv"]["max_bid"]) == (500, 400)
    assert row["proposal"] is None


def test_an_identical_reprice_does_not_make_a_results_file_stale(
        client, fmv, monkeypatch, tmp_path):
    runner, rec = fmv
    (row,) = _price(runner, monkeypatch, tmp_path, [BOOK], out="a.json")
    _price(runner, monkeypatch, tmp_path, [BOOK], out="b.json")
    before = _fmv_rows(client)
    assert _record(rec, tmp_path, [_approve("111")], results="a.json")[0] == 0
    assert _cap(client, row["fmv_id"]) == ("hand", 60)
    # The row is curated now, so the other file is stale after all.
    assert _record(rec, tmp_path, [_approve("111")], results="b.json")[0] == 1
    assert _record(rec, tmp_path, [_skip("111")], results="a.json")[0] == 0
    assert _fmv_rows(client) == before


@pytest.mark.parametrize("comps", [
    [(200, 7.0), (200, 7.0), (300, 8.0)],               # another cap
    [(100, 7.0), (120, 7.0), (200, 8.0), (210, 8.0)],   # same cap, more sales
    [(100, 4.0), (120, 4.0)],                           # no cap
    [(100, 6.0), (120, 6.0), (110, 6.0)],               # a price
])
def test_a_reprice_the_user_did_not_see_is_still_refused(
        client, fmv, monkeypatch, tmp_path, comps):
    runner, rec = fmv
    _price(runner, monkeypatch, tmp_path, [BOOK], out="a.json")
    _price(runner, monkeypatch, tmp_path, [BOOK], comps, out="b.json")
    before = _fmv_rows(client)
    assert _record(rec, tmp_path, [_approve("111")],
                   results="a.json") == (1, None)
    assert _fmv_rows(client) == before


def test_probe_writes_nothing(client, fmv, monkeypatch, tmp_path):
    runner, rec = fmv
    _price(runner, monkeypatch, tmp_path, [BOOK])
    before = _fmv_rows(client)
    code, overrides = _record(rec, tmp_path, [
        {"item_id": "111", "decision": "approve", "max_bid": 60}], probe=True)
    assert code == 0 and overrides is None
    assert _fmv_rows(client) == before and _get(client) == []


def test_a_probe_results_file_cannot_be_recorded(
        client, fmv, monkeypatch, tmp_path, capsys):
    runner, rec = fmv
    _price(runner, monkeypatch, tmp_path, [BOOK], probe=True)
    code, overrides = _record(rec, tmp_path, [
        {"item_id": "111", "decision": "change", "max_bid": 60}])
    assert code == 1 and overrides is None
    assert "stored no row" in capsys.readouterr().err
    assert _fmv_rows(client) == [] and _get(client) == []


def test_the_table_is_created_on_an_existing_database():
    from gixen_overlay.db import create_tables
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE bids (id INTEGER PRIMARY KEY, item_id TEXT, "
                 "max_bid REAL, fmv_id INTEGER)")
    create_tables(conn)
    conn.execute("DROP TABLE fmv_proposals")
    create_tables(conn)
    create_tables(conn)
    assert conn.execute("SELECT COUNT(*) FROM fmv_proposals").fetchone()[0] == 0
