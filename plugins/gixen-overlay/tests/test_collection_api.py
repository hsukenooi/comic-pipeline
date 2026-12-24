"""Integration tests for the BUI-91/92 collection + wish-list API endpoints.

These exercise the real gixen-cli server (server.main.app) with the real
overlay plugin loaded, pointing locg-cli's store (LOCG_DATA_DIR) at a seeded
temp directory. Mirrors the `api` fixture pattern in
test_gixen_overlay_routes.py but adds the seeded collection/wish-list store.
BUI-640: the shared plumbing (plugin install, gixen mock, env setup,
TestClient) now lives in conftest.py's `_seeded_client`; `server_default_
store_client` below still builds its own client inline since it deliberately
leaves LOCG_DATA_DIR unset (see conftest.py's BUI-640 docstring).
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from .conftest import _install_real_plugin, _mock_gixen, _seed_collection, _seed_wish_list, _seeded_client

# A small owned collection: one owned ASM #300, one *wish-list-only* row
# (in_collection=0) to prove the copies-owned gate is respected.
_OWNED = [
    {
        "full_title": "The Amazing Spider-Man #300",
        "series_name": "The Amazing Spider-Man",
        "publisher_name": "Marvel Comics",
        "release_date": "1988-05-01",
        "in_collection": 1,
    },
    {
        "full_title": "Fantastic Four #48",
        "series_name": "Fantastic Four",
        "publisher_name": "Marvel Comics",
        "release_date": "1966-03-01",
        "in_collection": 0,  # wish-list / read but not owned
    },
]

_WISH = [
    {"name": "Fantastic Four #48", "id": 6977652},
    {"name": "X-Men #1", "id": None},
]


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    _seed_collection(store, _OWNED)
    _seed_wish_list(store, _WISH)

    with _seeded_client(tmp_path, monkeypatch, store) as c:
        yield c


# --- collection check ------------------------------------------------------

def test_check_owned(client):
    r = client.get("/api/comics/collection/check", params={"series": "Amazing Spider-Man", "issue": "300", "year": "1988"})
    assert r.status_code == 200
    body = r.json()
    assert body["match_status"] == "in_collection"
    assert body["full_title_matched"] == "The Amazing Spider-Man #300"
    assert body["cache_age_days"] is not None
    # BUI-249: provenance fields — a direct series-key match is "exact", never
    # "alias", and carries the matched row's decorated series name + date.
    assert body["match_kind"] == "exact"
    assert body["matched_series_name"] == "The Amazing Spider-Man"
    assert body["matched_release_date"] == "1988-05-01"


def test_check_owned_with_leading_article_dropped(client):
    """Parity with the local matcher: identify often drops the leading article
    ("The"), and the series-key normalizer strips it — so the plain name still
    matches the owned "The Amazing Spider-Man" (the BUI-45 / 17-owned-Hulks
    failure class)."""
    r = client.get("/api/comics/collection/check", params={"series": "The Amazing Spider-Man", "issue": "300", "year": "1988"})
    assert r.json()["match_status"] == "in_collection"


def test_check_not_owned_returns_not_in_cache(client):
    r = client.get("/api/comics/collection/check", params={"series": "Batman", "issue": "1", "year": "1940"})
    assert r.status_code == 200
    body = r.json()
    assert body["match_status"] == "not_in_cache"
    assert body["full_title_matched"] is None
    # BUI-249: no verdict, no provenance to report (R11).
    assert body["matched_series_name"] is None
    assert body["matched_release_date"] is None
    assert body["match_kind"] is None
    # BUI-250: no row at all — genuinely untracked, not just unowned.
    assert body["in_wish_list"] is False


def test_check_wishlist_only_row_is_not_owned(client):
    """A row with in_collection=0 (wish-list/read but not owned) must NOT count
    as owned — the copies-owned gate (BUI-26 bug D)."""
    r = client.get("/api/comics/collection/check", params={"series": "Fantastic Four", "issue": "48", "year": "1966"})
    assert r.json()["match_status"] == "not_in_cache"


def test_check_wishlist_only_row_flags_in_wish_list(client):
    """BUI-250: the same in_collection=0 row from test_check_wishlist_only_row_is_not_owned
    is a tracked-but-not-owned row, not a genuinely untracked issue — in_wish_list
    distinguishes it from test_check_not_owned_returns_not_in_cache's true miss."""
    r = client.get("/api/comics/collection/check", params={"series": "Fantastic Four", "issue": "48", "year": "1966"})
    body = r.json()
    assert body["match_status"] == "not_in_cache"
    assert body["in_wish_list"] is True


def test_check_owned_row_reports_in_wish_list_false(client):
    """An owned row with no separate wish-list-only edition of the same issue
    reports in_wish_list False alongside match_status in_collection."""
    r = client.get("/api/comics/collection/check", params={"series": "Amazing Spider-Man", "issue": "300", "year": "1988"})
    assert r.json()["in_wish_list"] is False


def test_check_requires_series_and_issue(client):
    assert client.get("/api/comics/collection/check", params={"series": "Batman"}).status_code == 422
    assert client.get("/api/comics/collection/check", params={"issue": "1"}).status_code == 422


# --- collection check (batch, BUI-204) -------------------------------------

def test_check_batch_mixed_owned_and_not(client):
    """A multi-item happy path: each pair gets the same verdict the single-item
    endpoint would, echoed with its series+issue so the caller can correlate."""
    r = client.post(
        "/api/comics/collection/check/batch",
        json={"items": [
            {"series": "Amazing Spider-Man", "issue": "300", "year": "1988"},
            {"series": "Batman", "issue": "1", "year": "1940"},
            {"series": "Fantastic Four", "issue": "48", "year": "1966"},  # in_collection=0
        ]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 3
    by_key = {(x["series"], x["issue"]): x for x in body["results"]}
    assert by_key[("Amazing Spider-Man", "300")]["match_status"] == "in_collection"
    assert by_key[("Amazing Spider-Man", "300")]["full_title_matched"] == "The Amazing Spider-Man #300"
    assert by_key[("Batman", "1")]["match_status"] == "not_in_cache"
    # in_collection=0 row is not owned — the copies-owned gate holds in batch too.
    assert by_key[("Fantastic Four", "48")]["match_status"] == "not_in_cache"


def test_check_batch_per_item_matches_single_endpoint(client):
    """Each batch result must equal what the single-item endpoint returns for the
    same pair — the batch is a fan-out, not a reimplementation."""
    pairs = [
        {"series": "The Amazing Spider-Man", "issue": "300", "year": "1988"},
        {"series": "Batman", "issue": "1", "year": "1940"},
    ]
    batch = client.post(
        "/api/comics/collection/check/batch", json={"items": pairs}
    ).json()["results"]
    for pair, got in zip(pairs, batch):
        single = client.get("/api/comics/collection/check", params=pair).json()
        # The batch entry is the single verdict plus echoed series/issue.
        assert {k: got[k] for k in single} == single


def test_check_batch_rejects_empty_items(client):
    assert client.post(
        "/api/comics/collection/check/batch", json={"items": []}
    ).status_code == 422


def test_check_batch_rejects_blank_series_or_issue(client):
    assert client.post(
        "/api/comics/collection/check/batch",
        json={"items": [{"series": "  ", "issue": "1"}]},
    ).status_code == 422
    assert client.post(
        "/api/comics/collection/check/batch",
        json={"items": [{"series": "Batman", "issue": "  "}]},
    ).status_code == 422


def test_check_batch_refuses_when_store_never_imported(client):
    """R11 lifted to the batch boundary: a never-imported store must NOT answer a
    list of 'not owned' verdicts — the whole call 409s, like the single endpoint."""
    (client.store / "collection.json").unlink()
    r = client.post(
        "/api/comics/collection/check/batch",
        json={"items": [{"series": "Batman", "issue": "1", "year": "1940"}]},
    )
    assert r.status_code == 409


def test_check_batch_year_catches_masthead_owned_book(client):
    """Parity with the single-item year-gated masthead fallback (BUI-184): with
    the per-issue cover year, 'The Mighty Thor #154' resolves to owned 'Thor'."""
    _seed_collection(client.store, [{
        "full_title": "Thor #154",
        "series_name": "Thor",
        "publisher_name": "Marvel Comics",
        "release_date": "1968-07-01",
        "in_collection": 1,
    }])
    r = client.post(
        "/api/comics/collection/check/batch",
        json={"items": [{"series": "The Mighty Thor", "issue": "154", "year": "1968"}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["results"][0]["match_status"] == "in_collection"


def test_check_batch_distinguishes_untracked_wishlisted_and_owned(client):
    """BUI-250: same three-way distinction as the single endpoint, via batch.
    Untracked (in_wish_list False), wishlisted-not-owned (still not_in_cache,
    in_wish_list True), and owned (in_wish_list False) must all be visible in
    one fan-out call."""
    r = client.post(
        "/api/comics/collection/check/batch",
        json={"items": [
            {"series": "Batman", "issue": "1", "year": "1940"},  # untracked
            {"series": "Fantastic Four", "issue": "48", "year": "1966"},  # wishlisted, in_collection=0
            {"series": "Amazing Spider-Man", "issue": "300", "year": "1988"},  # owned
        ]},
    )
    assert r.status_code == 200, r.text
    by_key = {(x["series"], x["issue"]): x for x in r.json()["results"]}

    untracked = by_key[("Batman", "1")]
    assert untracked["match_status"] == "not_in_cache"
    assert untracked["in_wish_list"] is False

    wishlisted = by_key[("Fantastic Four", "48")]
    assert wishlisted["match_status"] == "not_in_cache"
    assert wishlisted["in_wish_list"] is True

    owned = by_key[("Amazing Spider-Man", "300")]
    assert owned["match_status"] == "in_collection"
    assert owned["in_wish_list"] is False


def test_check_year_plus_one_skew_no_longer_false_negatives(client):
    """BUI-251: reproduces the BUI-247 audit finding at the HTTP layer —
    Avengers #1 (2013), confirmed owned, returned not_in_cache when queried
    WITH its year because the stored release_date sits one year LATER than the
    query year (the opposite skew direction from BUI-214's year-minus-1 case).
    The symmetric ±1 window must resolve it as in_collection."""
    _seed_collection(client.store, [{
        "full_title": "Avengers #1",
        "series_name": "Avengers (Vol. 5) (2013 - 2015)",
        "publisher_name": "Marvel Comics",
        "release_date": "2014-01-08",
        "in_collection": 1,
    }])
    r = client.get(
        "/api/comics/collection/check",
        params={"series": "Avengers", "issue": "1", "year": "2013"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["match_status"] == "in_collection"
    assert body["full_title_matched"] == "Avengers #1"


def test_check_alias_match_flags_wrong_volume(client):
    """BUI-249: the alias pass can land on an owned issue of the WRONG volume —
    querying 'The Mighty Thor #5' (Vol.3, 2015) with no year resolves to the
    owned 'Thor #5' (Vol.1, 1966) via the masthead alias in owned_match_keys.
    That's a silent false positive: the intended Mighty Thor Vol.3 #5 is NOT
    owned. match_kind == "alias" plus the matched row's decorated series name
    and release date are how a caller detects this and flags "confirm volume"
    instead of trusting the bare in_collection verdict."""
    _seed_collection(client.store, [{
        "full_title": "Thor #5",
        "series_name": "Thor (Vol. 1) (1966 - 1996)",
        "publisher_name": "Marvel Comics",
        "release_date": "1966-08-01",
        "in_collection": 1,
    }])
    r = client.get(
        "/api/comics/collection/check",
        params={"series": "The Mighty Thor", "issue": "5"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["match_status"] == "in_collection"
    assert body["full_title_matched"] == "Thor #5"
    assert body["match_kind"] == "alias"
    assert body["matched_series_name"] == "Thor (Vol. 1) (1966 - 1996)"
    assert body["matched_release_date"] == "1966-08-01"


def test_check_batch_alias_match_flags_wrong_volume(client):
    """Same false positive as test_check_alias_match_flags_wrong_volume, via the
    batch endpoint — the provenance fields must be present there too."""
    _seed_collection(client.store, [{
        "full_title": "Thor #5",
        "series_name": "Thor (Vol. 1) (1966 - 1996)",
        "publisher_name": "Marvel Comics",
        "release_date": "1966-08-01",
        "in_collection": 1,
    }])
    r = client.post(
        "/api/comics/collection/check/batch",
        json={"items": [{"series": "The Mighty Thor", "issue": "5"}]},
    )
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    assert result["match_status"] == "in_collection"
    assert result["match_kind"] == "alias"
    assert result["matched_series_name"] == "Thor (Vol. 1) (1966 - 1996)"


_CROSS_VOLUME_FF18 = [
    {
        "full_title": "Fantastic Four #18",
        "series_name": "Fantastic Four (Vol. 1) (1961 - 1996)",
        "publisher_name": "Marvel Comics",
        "release_date": "1963-09-01",
        "in_collection": 1,
    },
    {
        "full_title": "Fantastic Four #18",
        "series_name": "Fantastic Four (Vol. 7) (2022 - 2025)",
        "publisher_name": "Marvel Comics",
        "release_date": "2024-02-14",
        "in_collection": 1,
    },
]


def test_check_no_year_cross_volume_returns_ambiguous(client):
    """BUI-284: the same issue owned under two masthead volumes, checked with no
    year, comes back as `ambiguous_cross_volume` (a 200 passthrough) rather than
    a silent in_collection. The endpoint surfaces the colliding volumes so the
    caller can re-check WITH the cover year."""
    _seed_collection(client.store, _CROSS_VOLUME_FF18)
    r = client.get(
        "/api/comics/collection/check",
        params={"series": "Fantastic Four", "issue": "18"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["match_status"] == "ambiguous_cross_volume"
    assert body["match_kind"] == "cross_volume"
    names = {c["series_name"] for c in body["candidates"]}
    assert names == {
        "Fantastic Four (Vol. 1) (1961 - 1996)",
        "Fantastic Four (Vol. 7) (2022 - 2025)",
    }


def test_check_year_resolves_cross_volume(client):
    """BUI-284: supplying the cover year resolves the collision to one volume —
    unchanged in_collection behavior on the year-supplied path."""
    _seed_collection(client.store, _CROSS_VOLUME_FF18)
    r = client.get(
        "/api/comics/collection/check",
        params={"series": "Fantastic Four", "issue": "18", "year": "1963"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["match_status"] == "in_collection"
    assert body["matched_series_name"] == "Fantastic Four (Vol. 1) (1961 - 1996)"


# --- printing-marker conflict (BUI-364) --------------------------------------

# The confirmed BUI-364 incident state (Absolute Martian Manhunter #1, eBay
# 147434010581): the 2nd printing is owned; the base printing is tracked
# wish-list-only. A base-printing query must not read as unqualified ownership.
_AMM_PRINTINGS = [
    {
        "full_title": "Absolute Martian Manhunter #1 2nd Printing",
        "series_name": "Absolute Martian Manhunter (2025)",
        "publisher_name": "DC Comics",
        "release_date": "2025-06-18",
        "in_collection": 1,
    },
    {
        "full_title": "Absolute Martian Manhunter #1",
        "series_name": "Absolute Martian Manhunter (2025)",
        "publisher_name": "DC Comics",
        "release_date": "2025-03-19",
        "in_collection": 0,
        "in_wish_list": 1,
    },
]


def test_check_printing_conflict_surfaced(client):
    """BUI-364: an owned '2nd Printing' row satisfying a base-printing query is
    flagged mechanically — printing_conflict=True plus the conflicting rows,
    showing the base printing is wish-listed, not owned. match_status stays
    in_collection (the reprint IS owned); the flag qualifies, never flips (R11)."""
    _seed_collection(client.store, _AMM_PRINTINGS)
    r = client.get(
        "/api/comics/collection/check",
        params={"series": "Absolute Martian Manhunter", "issue": "1"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["match_status"] == "in_collection"
    assert body["full_title_matched"] == "Absolute Martian Manhunter #1 2nd Printing"
    assert body["printing_conflict"] is True
    by_title = {c["full_title"]: c for c in body["printing_candidates"]}
    base = by_title["Absolute Martian Manhunter #1"]
    assert base["in_collection"] is False
    assert base["in_wish_list"] is True


def test_check_batch_printing_conflict_parity(client):
    """BUI-364/BUI-204 parity: the batch endpoint surfaces the same
    printing_conflict fields per item as the single-item endpoint."""
    _seed_collection(client.store, _AMM_PRINTINGS)
    r = client.post(
        "/api/comics/collection/check/batch",
        json={"items": [{"series": "Absolute Martian Manhunter", "issue": "1"}]},
    )
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    assert result["match_status"] == "in_collection"
    assert result["printing_conflict"] is True
    assert any(
        c["full_title"] == "Absolute Martian Manhunter #1"
        for c in result["printing_candidates"]
    )


def test_check_unmarked_owned_row_printing_conflict_false(client):
    """BUI-364: the field is present (False) on a clean owned verdict, so
    callers can read it unconditionally on every row."""
    r = client.get(
        "/api/comics/collection/check",
        params={"series": "Amazing Spider-Man", "issue": "300", "year": "1988"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["match_status"] == "in_collection"
    assert body["printing_conflict"] is False
    assert "printing_candidates" not in body


def test_check_batch_cross_volume_returns_ambiguous(client):
    """BUI-284: the batch endpoint carries the ambiguous verdict per-item too."""
    _seed_collection(client.store, _CROSS_VOLUME_FF18)
    r = client.post(
        "/api/comics/collection/check/batch",
        json={"items": [{"series": "Fantastic Four", "issue": "18"}]},
    )
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    assert result["match_status"] == "ambiguous_cross_volume"
    assert result["match_kind"] == "cross_volume"


# --- wish-list -------------------------------------------------------------

def test_wish_list_returns_items(client):
    r = client.get("/api/comics/wish-list")
    assert r.status_code == 200
    items = r.json()
    names = {i["name"] for i in items}
    assert names == {"Fantastic Four #48", "X-Men #1"}


def test_wish_list_title_filter(client):
    r = client.get("/api/comics/wish-list", params={"title": "Fantastic"})
    assert [i["name"] for i in r.json()] == ["Fantastic Four #48"]


def test_wish_list_empty_when_never_imported(client):
    (client.store / "wish-list.json").unlink()
    r = client.get("/api/comics/wish-list")
    assert r.status_code == 200
    assert r.json() == []


def test_wish_list_empty_on_corrupt_cache(client):
    """BUI-184: a corrupt wish-list JSON yields an empty list, not a 500 —
    seller-scan must not break entirely on a single bad write."""
    (client.store / "wish-list.json").write_text("{ this is not json")
    r = client.get("/api/comics/wish-list")
    assert r.status_code == 200
    assert r.json() == []


# --- status / export -------------------------------------------------------

def test_collection_status(client):
    r = client.get("/api/comics/collection/status")
    assert r.status_code == 200
    body = r.json()
    assert body["row_count"] == 2
    assert body["last_full_import"] == "2026-06-01T00:00:00.000000Z"
    assert "locg_cli_version" in body


def test_series_names_empty_by_default(client):
    """The seed fixture carries an empty series_name_index, so the endpoint
    answers with an empty list (BUI-129)."""
    r = client.get("/api/comics/collection/series-names")
    assert r.status_code == 200
    assert r.json() == {"series_names": [], "count": 0}


def test_series_names_returns_canonical_names(client):
    """Once the index is populated, the endpoint surfaces the catalog spellings
    a caller can resolve an ambiguous query against (BUI-129)."""
    payload = json.loads((client.store / "collection.json").read_text())
    payload["series_name_index"] = {
        "uncanny x men": "Uncanny X-Men",
        "amazing spider man": "The Amazing Spider-Man",
    }
    (client.store / "collection.json").write_text(json.dumps(payload))

    r = client.get("/api/comics/collection/series-names")
    assert r.status_code == 200
    body = r.json()
    assert body["series_names"] == ["The Amazing Spider-Man", "Uncanny X-Men"]
    assert body["count"] == 2


# --- series-names resolve (BUI-449) -----------------------------------------

def test_series_names_resolve_exact_match(client):
    """Thin-wrapper wiring check: the overlay endpoint delegates to locg-cli's
    resolver (the one tested place the matching logic lives) and round-trips
    its response shape."""
    payload = json.loads((client.store / "collection.json").read_text())
    payload["series_name_index"] = {"uncanny x men": "Uncanny X-Men"}
    (client.store / "collection.json").write_text(json.dumps(payload))

    r = client.post(
        "/api/comics/collection/series-names/resolve",
        json={"names": ["Uncanny X-Men (Vol. 1)"]},
    )
    assert r.status_code == 200
    assert r.json() == {
        "results": [
            {
                "query": "Uncanny X-Men (Vol. 1)",
                "resolved": "Uncanny X-Men",
                "match_kind": "exact",
            }
        ]
    }


def test_series_names_resolve_no_confident_match(client):
    r = client.post(
        "/api/comics/collection/series-names/resolve",
        json={"names": ["Some Unknown Series"]},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["results"][0]["resolved"] is None
    assert body["results"][0]["match_kind"] is None


def test_series_names_resolve_rejects_empty_names(client):
    r = client.post("/api/comics/collection/series-names/resolve", json={"names": []})
    assert r.status_code == 422


def test_collection_export_returns_csv(client):
    r = client.get("/api/comics/collection/export")
    assert r.status_code == 200
    body = r.json()
    # The endpoint returns the file *contents* (read from the server store) so
    # the caller can save + upload them; plus the pending-push counts.
    assert isinstance(body["csv"], str) and body["csv"].strip()  # non-empty CSV (header at least)
    assert "notes_md" in body
    assert isinstance(body["ready_count"], int)


def test_collection_export_wins_only_by_default(client):
    """BUI-208: the default export is wins-only — no wish rows, so the CSV can
    never carry an In Collection=0 row (the LOCG-delete trigger)."""
    import csv
    import io

    body = client.get("/api/comics/collection/export").json()
    assert body["wish_list_count"] == 0
    assert body["pushed_wishes"] is False
    rows = list(csv.DictReader(io.StringIO(body["csv"])))
    assert all(row["In Collection"] != "0" for row in rows)


def test_collection_export_push_wishes_includes_local_only_wish(client):
    """?push_wishes=true is the explicit owned-safe wish mirror: the local-only,
    not-owned wish ("X-Men #1") ships as an In Collection=0 row."""
    import csv
    import io

    body = client.get("/api/comics/collection/export", params={"push_wishes": "true"}).json()
    assert body["pushed_wishes"] is True
    assert body["wish_list_count"] >= 1
    rows = list(csv.DictReader(io.StringIO(body["csv"])))
    wish_rows = [row for row in rows if row["In Wish List"] == "1"]
    assert any(row["In Collection"] == "0" for row in wish_rows)
    assert "X-Men #1" in {row["Full Title"] for row in wish_rows}


# ===========================================================================
# BUI-92: write endpoints
# ===========================================================================

def _reseed_with_index(store, index):
    """Re-seed collection.json with a series_name_index so record-win resolves
    canonical series without a Metron call."""
    payload = json.loads((store / "collection.json").read_text())
    payload["series_name_index"] = index
    (store / "collection.json").write_text(json.dumps(payload))


_ASM_INDEX = {"amazing spider man": "The Amazing Spider-Man"}


@pytest.fixture
def offline_metron():
    """Stub `locg.metron.MetronClient` so the record-win suite is hermetic
    regardless of exported METRON_USERNAME/METRON_PASSWORD (BUI-492).

    Without this, a test that reaches the real `cmd_collection_record_win`
    (i.e. doesn't mock the function itself) instantiates a REAL MetronClient
    — with live credentials in the environment that means real network calls
    and a possible 60s rate-limit sleep. `lookup_issue` returning None mirrors
    the offline/degraded behavior these tests actually exercise (series
    resolution comes from the seeded `series_name_index` via
    `_reseed_with_index`, not from Metron), so this is a network-isolation
    stub, not a weakened assertion. Mirrors the inline pattern
    `test_record_win_commit_survives_the_bui476_guard_with_locg_data_dir_unset`
    used before this fixture existed.
    """
    m = MagicMock()
    m.lookup_issue.return_value = None
    m.degraded = False
    with patch("locg.metron.MetronClient", return_value=m):
        yield m


# BUI-453: the standalone `POST /api/comics/collection/record-win` endpoint
# (and its dedicated tests: appends-and-is-readable, skips-already-owned,
# partial-failure-returns-non-200, non-runtime-error-returns-useful-500) was
# removed as unreferenced — /comic:collection-add now goes exclusively
# through `POST .../record-win/commit` (BUI-428) below, which already covers
# the same series_name_index-resolution, BUI-137 partial-failure, and
# BUI-184 non-RuntimeError behavior (see
# test_record_win_commit_merges_and_marks_exactly_the_committed_set,
# test_record_win_commit_partial_failure_returns_500_and_marks_nothing_seen,
# test_record_win_commit_unhandled_exception_marks_nothing_seen).


# ===========================================================================
# BUI-428: POST /api/comics/collection/record-win/commit — the atomic
# merge + record + mark-seen + status endpoint that collapses
# /comic:collection-add Steps 3/3b/5 into one call.
# ===========================================================================

def test_record_win_commit_merges_and_marks_exactly_the_committed_set(client, offline_metron):
    """The mark-seen set must equal the set the server actually merged and
    submitted to cmd_collection_record_win — the core BUI-428 fix. Verified
    directly by reading back GET .../record-win/seen, not by trusting the
    response body alone.
    """
    _reseed_with_index(client.store, _ASM_INDEX)
    win_a = {
        "item_id": "115500010001",
        "current_bid": "12.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "310", "year": "1988"},
    }
    win_b = {
        "item_id": "115500010002",
        "current_bid": "15.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "311", "year": "1988"},
    }
    r = client.post(
        "/api/comics/collection/record-win/commit",
        json={"wins": [win_a], "resolved_reviews": [win_b]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rows_written"] == 2
    assert set(body["committed_item_ids"]) == {"115500010001", "115500010002"}
    assert body["marked_seen"] == 2
    assert "pending_push_count" in body
    assert "oldest_pending_days" in body

    seen = client.get("/api/comics/collection/record-win/seen").json()["item_ids"]
    assert set(seen) == {"115500010001", "115500010002"}


def test_record_win_commit_skipped_already_owned_is_still_marked_seen(client, offline_metron):
    """A win that matches an already-owned row (BUI-34) is fully processed —
    just not re-written — so it belongs in the committed/seen set too, or a
    future run would re-POST it forever.
    """
    _reseed_with_index(client.store, _ASM_INDEX)
    win = {
        "item_id": "115500010003",
        "current_bid": "999.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "300", "year": "1988"},
    }
    r = client.post(
        "/api/comics/collection/record-win/commit",
        json={"wins": [win], "resolved_reviews": []},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rows_written"] == 0
    assert body["skipped_already_owned"] >= 1
    assert body["committed_item_ids"] == ["115500010003"]
    assert body["marked_seen"] == 1

    seen = client.get("/api/comics/collection/record-win/seen").json()["item_ids"]
    assert "115500010003" in seen


@pytest.mark.parametrize("key, written", [("wins", 0), ("resolved_reviews", 1)])
def test_record_win_commit_separate_cover_needs_a_resolved_entry(
    client, offline_metron, key, written
):
    """BUI-1615: the flag records a second cover only on a person-resolved
    entry. On an automatic win it is ignored and the owned skip stands."""
    _reseed_with_index(client.store, _ASM_INDEX)
    win = {
        "item_id": "115500010004",
        "current_bid": "20.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {
            "series": "Amazing Spider-Man", "issue": "300", "year": "1988",
            "variant_text": "Cover B Smith",
        },
        "separate_cover": True,
    }
    r = client.post("/api/comics/collection/record-win/commit", json={key: [win]})
    assert r.status_code == 200, r.text
    assert r.json()["rows_written"] == written
    assert r.json()["skipped_already_owned"] == 1 - written


def test_record_win_commit_empty_payload_returns_zero_and_status_scalars(client):
    """Nothing new to record (both lists empty or omitted) still returns the
    scalar shape — including the fresh status fields — with zero counts and
    marks nothing seen, matching the old skill's 'nothing to record, still
    report status' branch.
    """
    r = client.post("/api/comics/collection/record-win/commit", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rows_written"] == 0
    assert body["committed_item_ids"] == []
    assert body["marked_seen"] == 0
    assert "pending_push_count" in body
    assert "oldest_pending_days" in body


def test_record_win_commit_partial_failure_returns_500_and_marks_nothing_seen(client):
    """BUI-137/BUI-428: a partial_failure must still 500 (never a misleading
    200), AND — the atomicity requirement this endpoint adds — must mark
    NOTHING seen, so a retry still finds these item_ids unprocessed.
    """
    partial = {
        "rows_written": 25,
        "partial_failure": True,
        "manual_variant_count": 0,
        "manual_series_count": 0,
        "metron_lookups_succeeded": 0,
        "skipped_already_owned": 0,
    }
    win = {
        "item_id": "115500019999",
        "current_bid": "10.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "402", "year": "1995"},
    }
    with patch("gixen_overlay.routes.cmd_collection_record_win", return_value=partial):
        r = client.post(
            "/api/comics/collection/record-win/commit",
            json={"wins": [win], "resolved_reviews": []},
        )
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "partial_failure"
    assert detail["rows_written"] == 25

    seen = client.get("/api/comics/collection/record-win/seen").json()["item_ids"]
    assert "115500019999" not in seen


def test_record_win_commit_self_collision_holds_only_the_colliding_item(client, offline_metron):
    """BUI-1387: a self-collision holds only its own item. The ordinary win in
    the same commit lands in the collection AND the seen-set; the colliding
    item keeps its first book on disk and stays unseen, reported in
    `held_item_ids`."""
    _reseed_with_index(client.store, _ASM_INDEX)

    def win(item_id, series, issue, year="1988"):
        return {
            "item_id": item_id,
            "current_bid": "10.00",
            "end_date_iso": "2026-06-04T18:00:00Z",
            "identify_data": {"series": series, "issue": issue, "year": year},
        }

    ordinary = win("115500018881", "Amazing Spider-Man", "310")
    # Two different books on one item ID and one issue: a self-collision.
    lot_a = win("115500018888", "Amazing Spider-Man", "311")
    lot_b = win("115500018888", "Amazing Spider-Man Annual", "311")
    r = client.post(
        "/api/comics/collection/record-win/commit",
        json={"wins": [ordinary, lot_a, lot_b], "resolved_reviews": []},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["held_item_ids"] == ["115500018888"]
    assert len(body["self_collision_titles"]) == 1
    assert body["committed_item_ids"] == ["115500018881"]
    assert body["marked_seen"] == 1

    seen = client.get("/api/comics/collection/record-win/seen").json()["item_ids"]
    assert "115500018881" in seen
    assert "115500018888" not in seen

    rows = json.loads((client.store / "collection.json").read_text())["comics"]
    by_item = {}
    for row in rows:
        by_item.setdefault(row.get("gixen_item_id"), []).append(row["full_title"])
    assert len(by_item["115500018881"]) == 1
    assert len(by_item["115500018888"]) == 1  # first book kept, second refused
    kept = by_item["115500018888"][0]
    assert "311" in kept and "Annual" not in kept  # the FIRST book (ASM #311)

    # A re-run re-records the held item in place: no duplicate row.
    r2 = client.post(
        "/api/comics/collection/record-win/commit",
        json={"wins": [lot_a, lot_b], "resolved_reviews": []},
    )
    assert r2.status_code == 200, r2.text
    rows = json.loads((client.store / "collection.json").read_text())["comics"]
    assert sum(1 for x in rows if x.get("gixen_item_id") == "115500018888") == 1


def test_record_win_commit_self_collision_without_item_ids_marks_nothing_seen(client):
    """BUI-1384 backstop: collision titles with no item IDs to hold cannot be
    attributed, so the commit 500s and marks nothing seen."""
    result = {
        "rows_written": 2,
        "rows_inserted": 1,
        "rows_overwritten": 1,
        "self_collision_titles": ["X-Men Annual #6"],
        "partial_failure": False,
    }
    win = {
        "item_id": "115500018889",
        "current_bid": "10.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "X-Men", "issue": "6", "year": "1966"},
    }
    with patch("gixen_overlay.routes.cmd_collection_record_win", return_value=result):
        r = client.post(
            "/api/comics/collection/record-win/commit",
            json={"wins": [win], "resolved_reviews": []},
        )
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["error"] == "self_collision"
    seen = client.get("/api/comics/collection/record-win/seen").json()["item_ids"]
    assert "115500018889" not in seen


def test_record_win_commit_partial_failure_with_non_json_value_still_renders_500(client):
    """BUI-491: a non-JSON-native value (e.g. a Path) landing in the
    partial_failure result dict must not abort the response with a
    render-time TypeError — jsonable_encoder must convert it so the 500 body
    still renders, carrying the coerced value.
    """
    partial = {
        "rows_written": 25,
        "partial_failure": True,
        "manual_variant_count": 0,
        "manual_series_count": 0,
        "metron_lookups_succeeded": 0,
        "skipped_already_owned": 0,
        "store_path": Path("/tmp/some-store"),
    }
    win = {
        "item_id": "115500019998",
        "current_bid": "10.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "402", "year": "1995"},
    }
    with patch("gixen_overlay.routes.cmd_collection_record_win", return_value=partial):
        r = client.post(
            "/api/comics/collection/record-win/commit",
            json={"wins": [win], "resolved_reviews": []},
        )
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "partial_failure"
    assert detail["store_path"] == "/tmp/some-store"


def test_record_win_commit_unhandled_exception_marks_nothing_seen(client):
    """BUI-184/BUI-428: an unhandled mid-batch exception must 500 (commit
    state uncertain) and must not mark the attempted item_ids seen — the
    mark-seen step must never run past an exception.
    """
    win = {
        "item_id": "115500018888",
        "current_bid": "10.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "403", "year": "1995"},
    }
    with patch(
        "gixen_overlay.routes.cmd_collection_record_win",
        side_effect=ValueError("boom mid-batch"),
    ):
        r = client.post(
            "/api/comics/collection/record-win/commit",
            json={"wins": [win], "resolved_reviews": []},
        )
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "record_win_failed"

    seen = client.get("/api/comics/collection/record-win/seen").json()["item_ids"]
    assert "115500018888" not in seen


def test_record_win_commit_dedups_item_id_shared_across_wins_and_reviews(client, offline_metron):
    """A lot expanding into multiple entries (or the same item_id appearing in
    both lists for any other reason) shares one item_id — the committed/seen
    set must dedup it, not double-count.
    """
    _reseed_with_index(client.store, _ASM_INDEX)
    win = {
        "item_id": "115500010005",
        "current_bid": "20.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "312", "year": "1988"},
    }
    review = {
        "item_id": "115500010005",
        "current_bid": "20.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "313", "year": "1988"},
    }
    r = client.post(
        "/api/comics/collection/record-win/commit",
        json={"wins": [win], "resolved_reviews": [review]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["committed_item_ids"] == ["115500010005"]
    assert body["marked_seen"] == 1


def test_wish_list_add_appends(client):
    r = client.post("/api/comics/wish-list", json={"title": "Daredevil #1"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Daredevil #1" in names


def test_wish_list_add_persists_year(client):
    """BUI-387: POST /api/comics/wish-list stamps the per-issue cover year on the
    created entry (a separate `year` field) — not only consumed by the add-time
    owned-guard — and it round-trips on the wish-list read (also exposed for
    seller-scan precision)."""
    r = client.post("/api/comics/wish-list", json={"title": "Daredevil #1", "year": "1964"})
    assert r.status_code == 200, r.text
    assert r.json()["added"]["year"] == "1964"
    items = {i["name"]: i for i in client.get("/api/comics/wish-list").json()}
    assert items["Daredevil #1"]["year"] == "1964"


def test_wish_list_add_without_year_stores_no_year_field(client):
    """BUI-387: omitting `year` keeps the exact pre-387 entry shape (no `year`
    key) so an unstamped wish stays year-blind in the conflicts audit."""
    r = client.post("/api/comics/wish-list", json={"title": "Daredevil #1"})
    assert r.status_code == 200, r.text
    items = {i["name"]: i for i in client.get("/api/comics/wish-list").json()}
    assert "year" not in items["Daredevil #1"]


def test_wish_list_add_rejects_malformed_year(client):
    """BUI-387: a malformed `year` (a range paste / garbage) is rejected 422 at
    the endpoint — the shared 4-digit guard in cmd_wish_list_add surfaces through
    api_wish_list_add's error path — and nothing is persisted."""
    r = client.post("/api/comics/wish-list", json={"title": "Daredevil #1", "year": "1963 - 2011"})
    assert r.status_code == 422, r.text
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Daredevil #1" not in names


def test_wish_list_add_rejects_empty_title(client):
    assert client.post("/api/comics/wish-list", json={"title": "   "}).status_code == 422
    assert client.post("/api/comics/wish-list", json={}).status_code == 422


def test_wish_list_remove_deletes_item(client):
    """BUI-128: DELETE removes the matching entry and returns the locg-cli
    success shape."""
    r = client.delete("/api/comics/wish-list", params={"title": "X-Men #1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["removed"]["name"] == "X-Men #1"
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "X-Men #1" not in names


def test_wish_list_remove_404_when_title_not_found(client):
    r = client.delete("/api/comics/wish-list", params={"title": "Nonexistent #999"})
    assert r.status_code == 404
    # The other items are untouched.
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "X-Men #1" in names


def test_wish_list_remove_422_when_title_blank(client):
    assert client.delete("/api/comics/wish-list", params={"title": "   "}).status_code == 422
    assert client.delete("/api/comics/wish-list").status_code == 422


def test_wish_list_remove_404_when_never_imported(client):
    (client.store / "wish-list.json").unlink()
    r = client.delete("/api/comics/wish-list", params={"title": "X-Men #1"})
    assert r.status_code == 404


def test_import_requires_a_file(client):
    assert client.post("/api/comics/collection/import").status_code == 422


def test_import_rejects_bad_upload(client):
    r = client.post(
        "/api/comics/collection/import",
        files={"file": ("junk.xlsx", b"not a real xlsx", "application/octet-stream")},
    )
    assert r.status_code == 422


def test_import_rejects_over_cap_upload_without_parsing(client):
    """BUI-106: an over-cap upload is rejected with 413 during streaming, before
    the whole body is buffered and handed to the parser. We assert the parser
    (cmd_collection_import) is never reached — proof the abort happens early, not
    after locg-cli's stat()-based 10 MB guard fires on an already-buffered file."""
    from unittest.mock import patch
    from locg.collection_io import MAX_XLSX_BYTES

    oversize = b"\0" * (MAX_XLSX_BYTES + 1)
    with patch("gixen_overlay.routes.cmd_collection_import") as parse:
        r = client.post(
            "/api/comics/collection/import",
            files={"file": ("huge.xlsx", oversize, "application/octet-stream")},
        )
    assert r.status_code == 413
    parse.assert_not_called()


def test_import_applies_xlsx_and_is_readable(client):
    import io
    import openpyxl
    from locg.collection_io import LOCG_XLSX_HEADERS

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(list(LOCG_XLSX_HEADERS))
    ws.append([
        "Marvel", "X-Men", "X-Men #1", "1963-09-01",
        1, 0, 0, None, "Print", None, None, None, None,
        None, None, None, None, None, None, None, None,
    ])
    buf = io.BytesIO()
    wb.save(buf)

    r = client.post(
        "/api/comics/collection/import",
        files={"file": ("import.xlsx", buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r.status_code == 200, r.text
    # import_xlsx merges; the new row is added.
    assert r.json().get("added", 0) >= 1

    chk = client.get("/api/comics/collection/check", params={"series": "X-Men", "issue": "1", "year": "1963"})
    assert chk.json()["match_status"] == "in_collection"


# ===========================================================================
# Review hardening: R11 endpoint guard + import error-class distinction
# ===========================================================================

def test_check_refuses_when_store_never_imported(client):
    """R11 defense-in-depth: an un-imported store must NOT answer 'not owned'
    for everything — the endpoint returns 409, not 200 not_in_cache, so a
    caller that skips the bootstrap guard can't be tricked into a dupe buy."""
    (client.store / "collection.json").unlink()  # never-imported store
    r = client.get("/api/comics/collection/check", params={"series": "Batman", "issue": "1", "year": "1940"})
    assert r.status_code == 409


def test_check_not_in_cache_still_200_when_imported(client):
    """A genuinely-not-owned comic against an *imported* store is still a normal
    200 not_in_cache (the guard only fires on a never-imported store)."""
    r = client.get("/api/comics/collection/check", params={"series": "Batman", "issue": "1", "year": "1940"})
    assert r.status_code == 200
    assert r.json()["match_status"] == "not_in_cache"


def test_import_server_fault_is_not_masked_as_422(client):
    """An unexpected server-side fault during import (e.g. OSError) must NOT be
    caught by the narrow 'bad upload' clause and mislabeled a 422 client error.
    It propagates as a server fault (a 500 in production; the TestClient, with
    raise_server_exceptions=True, re-raises it here) — the point is it is never
    returned as a 422."""
    from unittest.mock import patch
    with patch("gixen_overlay.routes.cmd_collection_import", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            client.post(
                "/api/comics/collection/import",
                files={"file": ("import.xlsx", b"anything", "application/octet-stream")},
            )


# --- BUI-130: wish-list conflict audit + bulk remove + add prevention --------

def test_conflicts_flags_owned_wish_list_item(client):
    """A wish-list entry the user owns is surfaced; an unowned one is not."""
    _seed_wish_list(client.store, [
        {"name": "Amazing Spider-Man #300", "id": 111},  # owned (matches ASM #300)
        {"name": "X-Men #1", "id": None},                # not owned
    ])
    r = client.get("/api/comics/wish-list/conflicts")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2
    assert body["checked"] == 2
    assert [c["name"] for c in body["conflicts"]] == ["Amazing Spider-Man #300"]
    assert body["conflicts"][0]["full_title_matched"] == "The Amazing Spider-Man #300"


def test_conflicts_excludes_wish_only_row(client):
    """The default seed wish-lists Fantastic Four #48, which is in_collection=0
    (wish/read but not owned). The copies-owned gate means it is NOT a conflict."""
    r = client.get("/api/comics/wish-list/conflicts")
    assert r.status_code == 200, r.text
    assert r.json()["conflicts"] == []


def test_conflicts_409_when_never_imported(client):
    """An un-imported collection can't answer ownership — refuse rather than
    report a false 'no conflicts' (R11)."""
    (client.store / "collection.json").write_text(json.dumps({
        "schema_version": 1,
        "last_full_import": None,
        "series_name_index": {},
        "comics": [],
    }))
    assert client.get("/api/comics/wish-list/conflicts").status_code == 409


def test_remove_conflicts_unscoped_without_confirm_is_dry_run(client):
    """BUI-266 (P1): an unscoped call with no ``confirm`` must NOT mutate — it
    returns the same preview as the GET audit. This is the safe default that
    closes the BUI-259 incident (114 removed when ~6 were intended)."""
    _seed_wish_list(client.store, [
        {"name": "Amazing Spider-Man #300", "id": None},  # owned
        {"name": "X-Men #1", "id": None},                 # not owned
    ])
    r = client.post("/api/comics/wish-list/remove-conflicts")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True
    assert body["removed_count"] == 0
    assert [c["name"] for c in body["conflicts"]] == ["Amazing Spider-Man #300"]
    # Nothing was mutated.
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert names == {"Amazing Spider-Man #300", "X-Men #1"}


def test_remove_conflicts_confirm_true_sweeps_all(client):
    """The original global-sweep behavior is still reachable via an explicit
    ``confirm: true`` — for a caller that has already reviewed the preview."""
    _seed_wish_list(client.store, [
        {"name": "Amazing Spider-Man #300", "id": None},  # owned
        {"name": "X-Men #1", "id": None},                 # not owned
    ])
    r = client.post("/api/comics/wish-list/remove-conflicts", json={"confirm": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed_count"] == 1
    assert body["remaining"] == 1
    assert body["scoped"] is False
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert names == {"X-Men #1"}


def test_remove_conflicts_scoped_by_names_touches_only_named_set(client):
    """BUI-266: passing ``names`` scopes removal to exactly that set, so a
    caller can review the audit's provenance and remove only the confirmed
    conflicts without sweeping any other pre-existing one."""
    _seed_wish_list(client.store, [
        {"name": "Amazing Spider-Man #300", "id": None},  # owned
        {"name": "X-Men #1", "id": None},                 # not owned
    ])
    r = client.post(
        "/api/comics/wish-list/remove-conflicts",
        json={"names": ["Amazing Spider-Man #300"]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed_count"] == 1
    assert body["scoped"] is True
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert names == {"X-Men #1"}


def test_remove_conflicts_rejects_non_string_names(client):
    _seed_wish_list(client.store, [{"name": "Amazing Spider-Man #300", "id": None}])
    r = client.post("/api/comics/wish-list/remove-conflicts", json={"names": [123]})
    assert r.status_code == 422


def test_remove_conflicts_409_when_never_imported(client):
    (client.store / "collection.json").write_text(json.dumps({
        "schema_version": 1,
        "last_full_import": None,
        "series_name_index": {},
        "comics": [],
    }))
    assert client.post("/api/comics/wish-list/remove-conflicts").status_code == 409


def test_wish_list_add_rejects_owned_title(client):
    """Part 3: the API boundary refuses to wish-list a book already owned."""
    r = client.post("/api/comics/wish-list", json={"title": "Amazing Spider-Man #300"})
    assert r.status_code == 409, r.text
    # The owned title was not appended.
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Amazing Spider-Man #300" not in names


def test_wish_list_add_409_when_cross_volume_owned_no_year(client):
    """BUI-284: the owned-guard must still 409 a book owned under >1 volume even
    with no year — cmd_collection_check returns `ambiguous_cross_volume`, which
    counts as owned. Treating it as not-owned would let an owned book onto the
    wish-list and be exported In Collection=0 → deleted (BUI-122)."""
    _seed_collection(client.store, _CROSS_VOLUME_FF18)
    r = client.post("/api/comics/wish-list", json={"title": "Fantastic Four #18"})
    assert r.status_code == 409, r.text
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Fantastic Four #18" not in names


def test_wish_list_add_force_overrides_owned(client):
    r = client.post(
        "/api/comics/wish-list",
        json={"title": "Amazing Spider-Man #300", "force": True},
    )
    assert r.status_code == 200, r.text
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Amazing Spider-Man #300" in names


def test_wish_list_add_allows_unowned_title(client):
    r = client.post("/api/comics/wish-list", json={"title": "Daredevil #181"})
    assert r.status_code == 200, r.text


def test_wish_list_add_duplicate_is_noop(client):
    """BUI-285: adding a series+issue already on the wish-list is a 200 no-op —
    it returns the existing entry and does NOT append a duplicate row (a dup
    would be double-pushed to LOCG and defeat the BUI-266 scoped removal).
    'X-Men #1' is already in the seeded wish-list."""
    before = client.get("/api/comics/wish-list").json()
    r = client.post("/api/comics/wish-list", json={"title": "X-Men #1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "exists"
    assert body["existing"]["name"] == "X-Men #1"
    assert body["items"] == len(before)  # superset field, unchanged count
    after = client.get("/api/comics/wish-list").json()
    assert len(after) == len(before)  # no new row appended
    assert sum(1 for i in after if i["name"] == "X-Men #1") == 1


def test_wish_list_add_force_appends_duplicate(client):
    """BUI-285: force=true bypasses the idempotency dedup (as it bypasses the
    owned-guard) — the escape hatch for a genuinely distinct printing that
    happens to share series + issue."""
    r = client.post("/api/comics/wish-list", json={"title": "X-Men #1", "force": True})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    names = [i["name"] for i in client.get("/api/comics/wish-list").json()]
    assert names.count("X-Men #1") == 2  # duplicate appended under force


def test_wish_list_add_unparseable_title_appends(client):
    """BUI-285: a title with no issue token can't be dedup-compared, so it
    appends as before rather than erroring."""
    r = client.post("/api/comics/wish-list", json={"title": "Some Graphic Novel"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Some Graphic Novel" in names


def test_wish_list_add_dedup_normalizes_issue_and_case(client):
    """BUI-285: dedup keys on the normalized issue token (leading zeros stripped)
    and is case-insensitive on the series — 'x-men #001' duplicates 'X-Men #1'."""
    r = client.post("/api/comics/wish-list", json={"title": "x-men #001"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "exists"
    names = [i["name"] for i in client.get("/api/comics/wish-list").json()]
    assert names.count("X-Men #1") == 1
    assert "x-men #001" not in names


def test_wish_list_add_distinct_volume_still_appends(client):
    """BUI-285/BUI-284: a volume-decorated name is a DISTINCT entry from a bare
    masthead of the same issue — dedup must not collapse it (never uses the
    normalized key). 'X-Men (Vol. 2) #1' appends alongside 'X-Men #1'."""
    r = client.post("/api/comics/wish-list", json={"title": "X-Men (Vol. 2) #1"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "X-Men (Vol. 2) #1" in names
    assert "X-Men #1" in names  # original untouched


def test_wish_list_add_owned_guard_precedes_dedup(client):
    """BUI-285: the owned-guard still runs BEFORE the idempotency check — an owned
    book is 409'd, not silently reported as an existing wish."""
    r = client.post("/api/comics/wish-list", json={"title": "Amazing Spider-Man #300"})
    assert r.status_code == 409, r.text


def test_wish_list_add_year_catches_masthead_owned_book(client):
    """BUI-184/BUI-197: the owned-guard catches a book stored under its base
    masthead. BUI-197 routed the masthead alias through owned_match_keys, so the
    guard now fires WITH or WITHOUT a year — the no-year case is the safe
    direction (it blocks a wished-already-owned book from entering the list and
    later being exported as In Collection=0)."""
    _seed_collection(client.store, [{
        "full_title": "Thor #154",
        "series_name": "Thor",
        "publisher_name": "Marvel Comics",
        "release_date": "1968-07-01",
        "in_collection": 1,
    }])
    # With the per-issue cover year, "The Mighty Thor" → owned "Thor" → 409.
    owned = client.post(
        "/api/comics/wish-list",
        json={"title": "The Mighty Thor #154", "year": "1968"},
    )
    assert owned.status_code == 409, owned.text

    # BUI-197: WITHOUT the year the masthead alias now also fires → still 409.
    # This is strictly safer — it closes the no-year hole that let an owned book
    # be wish-listed and then deleted on the next sync.
    no_year = client.post(
        "/api/comics/wish-list", json={"title": "The Mighty Thor #154"}
    )
    assert no_year.status_code == 409, no_year.text


def test_wish_list_add_wrong_year_fails_open_not_false_block(client):
    """BUI-129 contract: a non-matching year must not falsely report owned. Own
    Thor #154 (1968); a query with the wrong cover year doesn't 409 (the per-issue
    year gate excludes the mismatched row) — a wrong year fails OPEN, it never
    closes onto the wrong book. So the year must be the issue's actual cover
    year, never year_began."""
    _seed_collection(client.store, [{
        "full_title": "Thor #154",
        "series_name": "Thor",
        "publisher_name": "Marvel Comics",
        "release_date": "1968-07-01",
        "in_collection": 1,
    }])
    r = client.post(
        "/api/comics/wish-list",
        json={"title": "The Mighty Thor #154", "year": "1975"},
    )
    assert r.status_code == 200, r.text


# --- BUI-372: printing awareness on the wish-list paths ----------------------

def test_wish_list_add_409_detail_is_additive_dict(client):
    """BUI-372: the 409 detail is now a dict — additive over the prior plain
    string. A genuine duplicate (no printing marker involved) reports
    printing_conflict=False/printing_candidates=None, and the human-readable
    text still lives at detail['message'] for any consumer that used to read
    detail as a string."""
    r = client.post("/api/comics/wish-list", json={"title": "Amazing Spider-Man #300"})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert isinstance(detail, dict)
    assert detail["error"] == "already_owned"
    assert "force=true" in detail["message"]
    assert detail["full_title_matched"] == "The Amazing Spider-Man #300"
    assert detail["printing_conflict"] is False
    assert detail["printing_candidates"] is None


def test_wish_list_add_409_detail_surfaces_printing_conflict(client):
    """BUI-372: a printing-conflict 409 (AMM #1 incident, reproduced at
    wish-list-add time) carries printing_conflict=True plus the
    printing_candidates list, so a caller can tell force=true is the CORRECT
    action here — a distinct printing, not a genuine duplicate."""
    _seed_collection(client.store, _AMM_PRINTINGS)
    r = client.post(
        "/api/comics/wish-list", json={"title": "Absolute Martian Manhunter #1"}
    )
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["printing_conflict"] is True
    assert detail["full_title_matched"] == "Absolute Martian Manhunter #1 2nd Printing"
    titles = {c["full_title"] for c in detail["printing_candidates"]}
    assert "Absolute Martian Manhunter #1" in titles

    # force=true is the documented escape hatch and still works.
    forced = client.post(
        "/api/comics/wish-list",
        json={"title": "Absolute Martian Manhunter #1", "force": True},
    )
    assert forced.status_code == 200, forced.text


# --- wish-list add (batch, BUI-447) -----------------------------------------

def test_wish_list_add_batch_new_items_are_ok(client):
    """Two brand-new titles in one batch call both add successfully."""
    r = client.post(
        "/api/comics/wish-list/batch",
        json={"items": [{"title": "Daredevil #181"}, {"title": "Swamp Thing #21"}]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2
    assert [item["status"] for item in body["results"]] == ["ok", "ok"]
    assert [item["title"] for item in body["results"]] == ["Daredevil #181", "Swamp Thing #21"]

    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert {"Daredevil #181", "Swamp Thing #21"} <= names


def test_wish_list_add_batch_existing_item_is_idempotent(client):
    """BUI-285 idempotency carries into the batch path: re-adding 'X-Men #1'
    (already seeded) is a no-op reported as status 'exists', not a duplicate row."""
    before = client.get("/api/comics/wish-list").json()
    r = client.post("/api/comics/wish-list/batch", json={"items": [{"title": "X-Men #1"}]})
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    assert result["status"] == "exists"
    assert result["existing"]["name"] == "X-Men #1"

    after = client.get("/api/comics/wish-list").json()
    assert len(after) == len(before)  # no new row appended
    assert sum(1 for i in after if i["name"] == "X-Men #1") == 1


def test_wish_list_add_batch_owned_item_is_rejected(client):
    """The BUI-130 owned-guard fires per item — an already-owned title in the
    batch is reported as owned-409, not silently added (BUI-122 data-loss guard)."""
    r = client.post(
        "/api/comics/wish-list/batch",
        json={"items": [{"title": "Amazing Spider-Man #300"}]},
    )
    assert r.status_code == 200, r.text  # the batch call itself always 200s
    result = r.json()["results"][0]
    assert result["status"] == "owned-409"
    assert result["full_title_matched"] == "The Amazing Spider-Man #300"
    assert "force=true" in result["message"]
    assert result["printing_conflict"] is False

    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Amazing Spider-Man #300" not in names


def test_wish_list_add_batch_owned_item_with_force_is_added(client):
    """force=true on the OWNED item itself overrides the guard — per item, not
    a batch-wide switch."""
    r = client.post(
        "/api/comics/wish-list/batch",
        json={"items": [{"title": "Amazing Spider-Man #300", "force": True}]},
    )
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    assert result["status"] == "ok"

    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Amazing Spider-Man #300" in names


def test_wish_list_add_batch_partial_mix_reports_each_item_correctly(client):
    """Adversarial case: a batch with one new, one owned (no force), one owned
    WITH force, and one already-wishlisted item must report each item's own
    correct status — the owned-guard must never leak across items (an owned
    item's force=True must not waive the guard for a different owned item that
    didn't set force), and nothing is silently dropped."""
    r = client.post(
        "/api/comics/wish-list/batch",
        json={
            "items": [
                {"title": "Daredevil #181"},  # new -> ok
                {"title": "Amazing Spider-Man #300"},  # owned, no force -> owned-409
                {"title": "Amazing Spider-Man #300", "force": True},  # owned, force -> ok
                {"title": "X-Men #1"},  # already wishlisted -> exists
            ]
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 4
    statuses = [item["status"] for item in body["results"]]
    assert statuses == ["ok", "owned-409", "ok", "exists"]

    names = [i["name"] for i in client.get("/api/comics/wish-list").json()]
    assert "Daredevil #181" in names
    assert names.count("Amazing Spider-Man #300") == 1  # only the force=true add landed
    assert names.count("X-Men #1") == 1  # the exists no-op did not duplicate it


def test_wish_list_add_batch_rejects_empty_items(client):
    r = client.post("/api/comics/wish-list/batch", json={"items": []})
    assert r.status_code == 422


def test_wish_list_add_batch_rejects_blank_title(client):
    r = client.post(
        "/api/comics/wish-list/batch", json={"items": [{"title": "  "}]}
    )
    assert r.status_code == 422


def test_wish_list_add_batch_item_error_does_not_abort_others(client):
    """A malformed per-item year is reported as status 'error' for that item
    only — it must not fail the whole batch or block a valid sibling item."""
    r = client.post(
        "/api/comics/wish-list/batch",
        json={
            "items": [
                {"title": "Daredevil #181", "year": "1963 - 2011"},  # malformed year
                {"title": "Swamp Thing #21"},  # valid, unaffected
            ]
        },
    )
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert results[0]["status"] == "error"
    assert results[1]["status"] == "ok"

    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Daredevil #181" not in names  # the malformed-year add did not persist
    assert "Swamp Thing #21" in names


def test_conflicts_endpoint_excludes_printing_decoy(client):
    """BUI-372: an owned reprint matching a wishlisted BASE printing is not a
    genuine conflict — GET .../conflicts puts it in printing_conflicts, not
    conflicts, so it can never be swept by remove-conflicts."""
    _seed_collection(client.store, _AMM_PRINTINGS)
    _seed_wish_list(client.store, [{"name": "Absolute Martian Manhunter #1", "id": None}])

    r = client.get("/api/comics/wish-list/conflicts")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["conflicts"] == []
    assert [c["name"] for c in body["printing_conflicts"]] == ["Absolute Martian Manhunter #1"]


def test_remove_conflicts_endpoint_never_removes_printing_decoy(client):
    """BUI-372: even an explicit confirm=true unscoped sweep must not remove a
    printing-conflict decoy — it was never in `conflicts` to begin with."""
    _seed_collection(client.store, _AMM_PRINTINGS)
    _seed_wish_list(client.store, [{"name": "Absolute Martian Manhunter #1", "id": None}])

    r = client.post("/api/comics/wish-list/remove-conflicts", json={"confirm": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed_count"] == 0
    assert len(body["printing_conflicts"]) == 1
    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert names == {"Absolute Martian Manhunter #1"}


# ===========================================================================
# BUI-476: the mutating locg-cli commands (import, record-win) now REFUSE with
# `explicit_store_required` when called with no cache= and no LOCG_DATA_DIR.
# The server must never be able to trigger that — `_ensure_collection_store()`
# sets LOCG_DATA_DIR before every collection call. These tests prove the
# invariant against the real endpoints with LOCG_DATA_DIR genuinely UNSET in
# the process env, which the `client` fixture above cannot show (it sets the
# var itself, so it would pass the guard even if _ensure_collection_store were
# deleted).
# ===========================================================================


@pytest.fixture
def server_default_store_client(tmp_path, monkeypatch):
    """A client with LOCG_DATA_DIR UNSET — the store is resolved solely by
    `_ensure_collection_store()` from DB_PATH, exactly as on the Mac Mini."""
    monkeypatch.delenv("LOCG_DATA_DIR", raising=False)
    store = tmp_path / "collection-store"
    store.mkdir()
    _seed_collection(store, _OWNED)
    _seed_wish_list(store, _WISH)

    _install_real_plugin(monkeypatch)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("GIXEN_USERNAME", "testuser")
    monkeypatch.setenv("GIXEN_PASSWORD", "testpass")
    monkeypatch.setenv("GIXEN_SYNC_ENABLED", "false")
    monkeypatch.setenv("LOCAL_SNIPER_ENABLED", "false")
    with patch("server.main.GixenClient", return_value=_mock_gixen()):
        from server.main import app

        with TestClient(app) as c:
            c.store = store
            yield c


def test_record_win_commit_survives_the_bui476_guard_with_locg_data_dir_unset(
    server_default_store_client, offline_metron,
):
    """THE BUI-476 SAFETY INVARIANT. With LOCG_DATA_DIR unset in the process
    env, `POST /api/comics/collection/record-win/commit` must still record and
    mark seen — `_ensure_collection_store()` sets the var before
    `cmd_collection_record_win` sees it, so the new guard cannot fire. A guard
    that 500s this endpoint is far worse than the bug it fixes.
    """
    client = server_default_store_client
    # Seed the index so series resolution needs no Metron call — the
    # `offline_metron` fixture stubs the remaining date lookup so it cannot
    # reach the network either; this test is about the store guard, not about
    # Metron availability.
    _reseed_with_index(client.store, _ASM_INDEX)
    win = {
        "item_id": "115500047601",
        "current_bid": "12.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "310", "year": "1988"},
    }
    r = client.post(
        "/api/comics/collection/record-win/commit",
        json={"wins": [win], "resolved_reviews": []},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("status") != "explicit_store_required"
    assert body["rows_written"] == 1
    assert body["committed_item_ids"] == ["115500047601"]
    assert body["marked_seen"] == 1


def test_collection_import_survives_the_bui476_guard_with_locg_data_dir_unset(
    server_default_store_client,
):
    """Same invariant for the other guarded mutating command:
    `POST /api/comics/collection/import` reaches `cmd_collection_import` with
    no cache=, relying entirely on `_ensure_collection_store()`. A real xlsx
    that genuinely imports (and is then readable back) is the proof — a
    refusal would return a 200 whose body has `status: explicit_store_required`
    and no `added`.
    """
    import io
    import openpyxl
    from locg.collection_io import LOCG_XLSX_HEADERS

    client = server_default_store_client
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(list(LOCG_XLSX_HEADERS))
    ws.append([
        "Marvel", "X-Men", "X-Men #1", "1963-09-01",
        1, 0, 0, None, "Print", None, None, None, None,
        None, None, None, None, None, None, None, None,
    ])
    buf = io.BytesIO()
    wb.save(buf)

    r = client.post(
        "/api/comics/collection/import",
        files={"file": ("import.xlsx", buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("status") != "explicit_store_required"
    assert body.get("added", 0) >= 1

    chk = client.get(
        "/api/comics/collection/check", params={"series": "X-Men", "issue": "1", "year": "1963"}
    )
    assert chk.json()["match_status"] == "in_collection"


def test_record_win_commit_refusal_marks_nothing_seen(client):
    """Defense in depth (BUI-476): the guard is unreachable from here, but the
    mark-seen set is derived from the REQUEST, not from what was written — so
    a refusal that ever did slip through would mark every win seen having
    recorded none, and BUI-121's seen-set makes that unrecoverable by re-run.
    Assert the backstop 500s instead.
    """
    refusal = {"status": "explicit_store_required", "error": "LOCG_DATA_DIR is not set"}
    win = {
        "item_id": "115500047602",
        "current_bid": "10.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "402", "year": "1995"},
    }
    with patch("gixen_overlay.routes.cmd_collection_record_win", return_value=refusal):
        r = client.post(
            "/api/comics/collection/record-win/commit",
            json={"wins": [win], "resolved_reviews": []},
        )
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["error"] == "explicit_store_required"

    seen = client.get("/api/comics/collection/record-win/seen").json()["item_ids"]
    assert "115500047602" not in seen


def test_record_win_commit_refusal_with_non_json_value_still_renders_500(client):
    """BUI-491: same non-JSON-native guard as the partial_failure case, for the
    explicit_store_required refusal — a datetime landing in the refusal
    payload must not abort the response with a render-time TypeError.
    """
    refusal = {
        "status": "explicit_store_required",
        "error": "LOCG_DATA_DIR is not set",
        "attempted_at": datetime(2026, 7, 21, 12, 0, 0),
    }
    win = {
        "item_id": "115500047603",
        "current_bid": "10.00",
        "end_date_iso": "2026-06-04T18:00:00Z",
        "identify_data": {"series": "Amazing Spider-Man", "issue": "402", "year": "1995"},
    }
    with patch("gixen_overlay.routes.cmd_collection_record_win", return_value=refusal):
        r = client.post(
            "/api/comics/collection/record-win/commit",
            json={"wins": [win], "resolved_reviews": []},
        )
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "explicit_store_required"
    assert detail["attempted_at"] == "2026-07-21T12:00:00"


def test_collection_import_refusal_returns_500_not_a_misleading_200(client):
    """Defense in depth (BUI-476), symmetric with the record-win backstop: a
    refusal served as a 200 would slip past `/comic:collection-sync`'s
    `curl -sf` check and read as a successful reconcile that imported nothing.
    The refusal's own explanatory text must survive under `refusal_detail`.
    """
    refusal = {"status": "explicit_store_required", "error": "LOCG_DATA_DIR is not set"}
    with patch("gixen_overlay.routes.cmd_collection_import", return_value=refusal):
        r = client.post(
            "/api/comics/collection/import",
            files={"file": ("import.xlsx", b"anything", "application/octet-stream")},
        )
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "explicit_store_required"
    assert detail["refusal_detail"] == "LOCG_DATA_DIR is not set"


def test_collection_import_refusal_with_non_json_value_still_renders_500(client):
    """BUI-491: same guard as the record-win refusal, for api_collection_import's
    explicit_store_required backstop — a datetime landing in import_result must
    not abort the response with a render-time TypeError.
    """
    refusal = {
        "status": "explicit_store_required",
        "error": "LOCG_DATA_DIR is not set",
        "attempted_at": datetime(2026, 7, 21, 12, 0, 0),
    }
    with patch("gixen_overlay.routes.cmd_collection_import", return_value=refusal):
        r = client.post(
            "/api/comics/collection/import",
            files={"file": ("import.xlsx", b"anything", "application/octet-stream")},
        )
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "explicit_store_required"
    assert detail["attempted_at"] == "2026-07-21T12:00:00"


def test_record_win_commit_refusal_preserves_the_explanatory_text(client):
    """The 500 detail must keep the refusal's own sentence — it is the only
    part that says WHICH env var is unset and how to set it, and this branch
    only fires when the reachability argument has already failed."""
    refusal = {
        "status": "explicit_store_required",
        "error": "LOCG_DATA_DIR is not set — set it to $HOME/.comics-server/collection-store",
    }
    with patch("gixen_overlay.routes.cmd_collection_record_win", return_value=refusal):
        r = client.post(
            "/api/comics/collection/record-win/commit",
            json={"wins": [], "resolved_reviews": []},
        )
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "explicit_store_required"
    assert "$HOME/.comics-server/collection-store" in detail["refusal_detail"]


# ===========================================================================
# BUI-489: extends the BUI-476 guard invariant to the wish-list writers, and
# gives cmd_collection_export a distinct not-imported signal instead of a
# silent zero-row "success". _ensure_collection_store() sets LOCG_DATA_DIR
# before every collection call, so the wish-list writers' new guard is
# unreachable from these endpoints in practice — the backstop tests mock the
# underlying cmd_* function directly (mirrors test_record_win_commit_refusal_
# marks_nothing_seen above); the "survives" test proves the real endpoint
# still works with LOCG_DATA_DIR genuinely unset (mirrors test_record_win_
# commit_survives_the_bui476_guard_with_locg_data_dir_unset).
# ===========================================================================

_BUI489_REFUSAL = {
    "status": "explicit_store_required",
    "error": "LOCG_DATA_DIR is not set",
}


def test_wish_list_add_backstop_500s_on_explicit_store_required(client):
    with patch("gixen_overlay.routes.cmd_wish_list_add", return_value=_BUI489_REFUSAL):
        r = client.post("/api/comics/wish-list", json={"title": "Daredevil #1"})
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["error"] == "explicit_store_required"


def test_wish_list_add_batch_backstop_500s_on_explicit_store_required(client):
    """Found in BUI-489 code review: unlike the single-item add endpoint,
    the batch loop's plain `"error" in result` branch would otherwise fold
    a store refusal into an ordinary per-item {"status": "error", ...}
    entry inside a 200 overall response — indistinguishable from a mundane
    per-item validation failure. Must 500 the whole batch instead."""
    with patch("gixen_overlay.routes.cmd_wish_list_add", return_value=_BUI489_REFUSAL):
        r = client.post(
            "/api/comics/wish-list/batch",
            json={"items": [{"title": "Daredevil #1"}, {"title": "X-Men #1"}]},
        )
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["error"] == "explicit_store_required"


def test_wish_list_remove_backstop_500s_on_explicit_store_required(client):
    with patch("gixen_overlay.routes.cmd_wish_list_remove", return_value=_BUI489_REFUSAL):
        r = client.delete("/api/comics/wish-list", params={"title": "X-Men #1"})
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["error"] == "explicit_store_required"


def test_wish_list_remove_conflicts_backstop_500s_on_explicit_store_required(client):
    with patch(
        "gixen_overlay.routes.cmd_wish_list_remove_conflicts", return_value=_BUI489_REFUSAL
    ):
        r = client.post(
            "/api/comics/wish-list/remove-conflicts",
            json={"names": ["Fantastic Four #48"]},
        )
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["error"] == "explicit_store_required"

    # The unscoped confirm=true path goes through the same _checked() wrapper.
    with patch(
        "gixen_overlay.routes.cmd_wish_list_remove_conflicts", return_value=_BUI489_REFUSAL
    ):
        r = client.post("/api/comics/wish-list/remove-conflicts", json={"confirm": True})
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["error"] == "explicit_store_required"


def test_wish_list_add_survives_the_bui489_guard_with_locg_data_dir_unset(
    server_default_store_client,
):
    """THE BUI-489 SAFETY INVARIANT for the wish-list writers, mirroring
    test_record_win_commit_survives_the_bui476_guard_with_locg_data_dir_unset:
    with LOCG_DATA_DIR unset in the process env, POST /api/comics/wish-list
    must still add — _ensure_collection_store() sets the var before
    cmd_wish_list_add sees it, so the guard cannot fire. A guard that 500s
    this endpoint is far worse than the bug it fixes.
    """
    client = server_default_store_client
    r = client.post("/api/comics/wish-list", json={"title": "Daredevil #1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("status") != "explicit_store_required"

    names = {i["name"] for i in client.get("/api/comics/wish-list").json()}
    assert "Daredevil #1" in names


def test_collection_export_returns_409_on_not_imported_signal(client):
    """BUI-489 Part 2: cmd_collection_export's distinct not-imported signal
    must 409, not be read as `result["csv_path"]` (which the not-imported
    branch never populates — an unconditional read would 500 with a
    KeyError instead of this clean, documented refusal)."""
    not_imported = {
        "status": "not_imported",
        "error": "collection store is empty and has never been imported",
    }
    with patch("gixen_overlay.routes.cmd_collection_export", return_value=not_imported):
        r = client.get("/api/comics/collection/export")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["status"] == "not_imported"


def test_collection_export_normal_store_still_exports_200(client):
    """The common case must be unaffected: a real, seeded store exports
    normally with the csv/notes_md contents, no 409."""
    r = client.get("/api/comics/collection/export")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("status") != "not_imported"
    assert "csv" in body
    assert "notes_md" in body


# ===========================================================================
# BUI-498: POST /api/comics/collection/record-win/era-evidence — null-year
# era confirmation for the auto-record gate. Fails closed onto BUI-475's
# hold-all whenever the Metron cover year can't place the issue in-era.
# ===========================================================================


def test_era_evidence_empty_wins_returns_empty_results(client):
    r = client.post("/api/comics/collection/record-win/era-evidence", json={"wins": []})
    assert r.status_code == 200, r.text
    assert r.json() == {"results": []}


def test_era_evidence_confirms_null_year_win_in_window(client):
    """End to end through the endpoint + the real cmd function: a null-year win
    whose Metron cover year lands inside the resolved volume's window confirms."""
    _reseed_with_index(client.store, {"ghost rider": "Ghost Rider (1990 - 1998)"})
    m = MagicMock()
    m.lookup_issue.return_value = {"cover_date": "1992-05-01", "store_date": None}
    m.lookup_issue_request_cost.return_value = 2
    m.degraded = False
    with patch("locg.metron.MetronClient", return_value=m):
        r = client.post(
            "/api/comics/collection/record-win/era-evidence",
            json={"wins": [{"item_id": "gr25", "series": "Ghost Rider", "issue": "25"}]},
        )
    assert r.status_code == 200, r.text
    assert r.json() == {"results": [{"item_id": "gr25", "era_confirmed": True}]}


def test_era_evidence_holds_when_metron_unavailable(client, offline_metron):
    """Fail closed: Metron offline (lookup returns None) holds even a locally
    resolvable null-year win — the BUI-475 fallback."""
    _reseed_with_index(client.store, {"ghost rider": "Ghost Rider (1990 - 1998)"})
    r = client.post(
        "/api/comics/collection/record-win/era-evidence",
        json={"wins": [{"item_id": "gr25", "series": "Ghost Rider", "issue": "25"}]},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"results": [{"item_id": "gr25", "era_confirmed": False}]}


def test_era_evidence_holds_sole_owned_wrong_era(client):
    """The BUI-421 case through the endpoint: the collection owns only a modern
    Fantastic Four volume, but the win is the vintage FF #16 — Metron's 1963
    cover year is outside the sole owned volume's window, so it HOLDS."""
    _reseed_with_index(
        client.store, {"fantastic four": "Fantastic Four (Vol. 3) (1998 - 2003)"}
    )
    m = MagicMock()
    m.lookup_issue.return_value = {"cover_date": "1963-07-01", "store_date": None}
    m.lookup_issue_request_cost.return_value = 2
    m.degraded = False
    with patch("locg.metron.MetronClient", return_value=m):
        r = client.post(
            "/api/comics/collection/record-win/era-evidence",
            json={"wins": [{"item_id": "ff16", "series": "Fantastic Four", "issue": "16"}]},
        )
    assert r.status_code == 200, r.text
    assert r.json() == {"results": [{"item_id": "ff16", "era_confirmed": False}]}


def test_era_evidence_endpoint_threads_identity_and_returns_verbatim(client):
    """Contract: the endpoint model_dumps each win (preserving item_id / series /
    issue / edition) into the cmd function and returns its output unchanged."""
    captured = {}

    def fake(items):
        captured["items"] = items
        return {"results": [{"item_id": "x", "era_confirmed": True}]}

    with patch(
        "gixen_overlay.routes.cmd_collection_record_win_era_evidence", side_effect=fake
    ):
        r = client.post(
            "/api/comics/collection/record-win/era-evidence",
            json={"wins": [{"item_id": "x", "series": "S", "issue": "1", "edition": "annual"}]},
        )
    assert r.status_code == 200, r.text
    assert r.json() == {"results": [{"item_id": "x", "era_confirmed": True}]}
    assert captured["items"] == [
        {"item_id": "x", "series": "S", "issue": "1", "edition": "annual"}
    ]


# --- reversed-wins review list (BUI-1348) ------------------------------------

def _seed_reversed_bid(client, item_id, *, status="LOST", prior=None,
                       ebay_status="OUTBID", note=True, title="ASM 300"):
    import os
    import sqlite3
    from server.db import WIN_REVERSED_NOTE
    db = sqlite3.connect(os.environ["DB_PATH"])
    db.execute(
        "INSERT INTO bids (item_id, ebay_title, max_bid, status, prior_status, "
        "winning_bid, ebay_bid_status, ebay_bid_checked_at, notes) "
        "VALUES (?, ?, 25.0, ?, ?, 25.0, ?, '2026-11-05T00:00:00+00:00', ?)",
        (item_id, title, status, prior, ebay_status,
         WIN_REVERSED_NOTE if note else None),
    )
    db.commit()
    db.close()


def _win_row(full_title, item_id, source, copies=1):
    return {
        "full_title": full_title,
        "series_name": "The Amazing Spider-Man",
        "publisher_name": "Marvel Comics",
        "release_date": "1988-05-01",
        "in_collection": copies,
        "source": source,
        "gixen_item_id": item_id,
    }


def test_reversed_wins_lists_every_matching_row_and_never_mutates(client):
    from gixen_overlay.db import mark_collection_wins_seen
    rows = [
        _win_row("The Amazing Spider-Man #300", "188733995492", "agent_win"),
        _win_row("The Amazing Spider-Man #300", "188733995492", "locg_export"),
        _win_row("The Amazing Spider-Man #301", "999", "agent_win"),
    ]
    _seed_collection(client.store, rows)
    before = (client.store / "collection.json").read_text()
    _seed_reversed_bid(client, "188733995492")
    # Purge-swept reversal: recorded, but its row was absorbed (no id on it).
    _seed_reversed_bid(client, "800412993298", status="REMOVED", prior="LOST")
    import os
    import sqlite3
    db = sqlite3.connect(os.environ["DB_PATH"])
    mark_collection_wins_seen(db, ["188733995492", "800412993298"])
    db.close()
    # Not a reversal: OUTBID without the marker, and a marker without OUTBID.
    _seed_reversed_bid(client, "999", note=False)
    _seed_reversed_bid(client, "999", ebay_status="WINNING", status="WON")
    # A reversal the collection never recorded is not flagged.
    _seed_reversed_bid(client, "555")

    r = client.get("/api/comics/collection/reversed-wins")
    assert r.status_code == 200, r.text
    body = r.json()
    by_item = {w["item_id"]: w for w in body["reversed_wins"]}
    assert body["count"] == 2 and set(by_item) == {"188733995492", "800412993298"}
    tie = by_item["188733995492"]
    assert tie["recorded_by_collection_add"] is True
    assert sorted(r["source"] for r in tie["collection_rows"]) == ["agent_win", "locg_export"]
    assert {"full_title", "release_date", "source"} <= set(tie["collection_rows"][0])
    absorbed = by_item["800412993298"]
    assert absorbed["collection_rows"] == []
    assert (absorbed["bid_status"], absorbed["prior_status"]) == ("REMOVED", "LOST")
    assert (client.store / "collection.json").read_text() == before


def test_reversed_wins_flags_a_row_carrying_the_id_without_seen_entry(client):
    _seed_collection(client.store, [_win_row("The Amazing Spider-Man #300", "188733995492", "agent_win")])
    _seed_reversed_bid(client, "188733995492")
    body = client.get("/api/comics/collection/reversed-wins").json()
    assert body["count"] == 1
    assert body["reversed_wins"][0]["recorded_by_collection_add"] is False
    assert len(body["reversed_wins"][0]["collection_rows"]) == 1


def test_reversed_wins_empty_without_reversals(client):
    body = client.get("/api/comics/collection/reversed-wins").json()
    assert body == {"count": 0, "dismissed_count": 0, "reversed_wins": []}


def test_reversed_wins_unreadable_store_is_500_not_empty(client):
    _seed_reversed_bid(client, "188733995492")
    (client.store / "collection.json").write_text("{not json")
    r = client.get("/api/comics/collection/reversed-wins")
    assert r.status_code == 500


# --- dismissing reviewed reversed wins (BUI-1355) -----------------------------

_DISMISS = "/api/comics/collection/reversed-wins/dismiss"


def _seed_two_reversed(client):
    _seed_collection(client.store, [_win_row("The Amazing Spider-Man #300", "111", "agent_win")])
    _seed_reversed_bid(client, "111")
    _seed_reversed_bid(client, "222", status="REMOVED", prior="LOST")
    import os
    import sqlite3
    from gixen_overlay.db import mark_collection_wins_seen
    db = sqlite3.connect(os.environ["DB_PATH"])
    mark_collection_wins_seen(db, ["222"])
    db.close()


def test_dismissed_reversed_win_disappears_and_include_dismissed_shows_it(client):
    _seed_two_reversed(client)
    before = (client.store / "collection.json").read_text()
    r = client.post(_DISMISS, json={"item_ids": ["222"], "note": "absorbed, fixed"})
    assert r.status_code == 200, r.text
    assert r.json() == {"dismissed": 1, "already_dismissed": [], "unknown": []}
    body = client.get("/api/comics/collection/reversed-wins").json()
    assert body["count"] == 1 and body["dismissed_count"] == 1
    assert [w["item_id"] for w in body["reversed_wins"]] == ["111"]
    assert body["reversed_wins"][0]["dismissed"] is False
    full = client.get("/api/comics/collection/reversed-wins?include_dismissed=true").json()
    assert full["count"] == 2 and full["dismissed_count"] == 1
    flags = {w["item_id"]: w["dismissed"] for w in full["reversed_wins"]}
    assert flags == {"111": False, "222": True}
    assert (client.store / "collection.json").read_text() == before


def test_dismiss_unknown_id_reported_and_not_written(client):
    _seed_two_reversed(client)
    r = client.post(_DISMISS, json={"item_ids": ["nope", "111"]})
    assert r.json() == {"dismissed": 1, "already_dismissed": [], "unknown": ["nope"]}
    import os
    import sqlite3
    db = sqlite3.connect(os.environ["DB_PATH"])
    db.row_factory = sqlite3.Row
    from gixen_overlay.db import get_reversed_wins_dismissed
    assert get_reversed_wins_dismissed(db) == {"111"}
    db.close()


def test_redismiss_is_idempotent(client):
    _seed_two_reversed(client)
    assert client.post(_DISMISS, json={"item_ids": ["111"]}).json()["dismissed"] == 1
    r = client.post(_DISMISS, json={"item_ids": ["111"]})
    assert r.status_code == 200
    assert r.json() == {"dismissed": 0, "already_dismissed": ["111"], "unknown": []}


def test_dismiss_rejects_empty_list(client):
    assert client.post(_DISMISS, json={"item_ids": []}).status_code == 422
    assert client.post(_DISMISS, json={}).status_code == 422


# --- real writer -> real reader (BUI-1348) ------------------------------------

def _gixen_won_row(item_id, title="ASM 300", status="WON", prior=None):
    """Insert a WON row shaped like Gixen sync output, ended two hours ago."""
    import os
    import sqlite3
    from datetime import datetime, timedelta, timezone
    end = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    db = sqlite3.connect(os.environ["DB_PATH"])
    db.execute(
        "INSERT INTO bids (item_id, ebay_title, max_bid, status, prior_status, "
        "winning_bid, auction_end_at, resolved_at) VALUES (?, ?, 25.0, ?, ?, 25.0, ?, ?)",
        (item_id, title, status, prior, end, end),
    )
    db.commit()
    db.close()


def _run_real_writer(status):
    """candidate_rows + apply_results (the code run_win_confirmation runs), with
    only the eBay lookup result supplied. Returns the reversed count."""
    import os
    import sqlite3
    from datetime import datetime, timezone
    import server.win_confirm as wc
    db = sqlite3.connect(os.environ["DB_PATH"])
    db.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc)
    rows = wc.candidate_rows(db, now)
    assert rows, "writer found no candidate: the seeded WON row is unrealistic"
    results = {
        str(r["item_id"]): {"item_id": str(r["item_id"]), "resolved": True,
                            "status": status, "final_price": 25.0, "currency": "USD"}
        for r in rows
    }
    n = wc.apply_results(db, rows, results, now.isoformat())
    db.commit()
    db.close()
    return n


def _record_win(client, item_id):
    import os
    import sqlite3
    from gixen_overlay.db import mark_collection_wins_seen
    _seed_collection(client.store, [_win_row("The Amazing Spider-Man #300", item_id, "agent_win")])
    db = sqlite3.connect(os.environ["DB_PATH"])
    mark_collection_wins_seen(db, [item_id])
    db.close()


def test_win_confirm_reversal_reaches_reversed_wins_list(client):
    _gixen_won_row("188733995492")
    _record_win(client, "188733995492")
    assert client.get("/api/comics/collection/reversed-wins").json()["count"] == 0

    assert _run_real_writer("OUTBID") == 1

    body = client.get("/api/comics/collection/reversed-wins").json()
    assert body["count"] == 1
    w = body["reversed_wins"][0]
    assert w["item_id"] == "188733995492"
    assert w["bid_status"] == "LOST"
    assert w["recorded_by_collection_add"] is True
    assert w["dismissed"] is False
    assert w["reversed_at"]
    assert len(w["collection_rows"]) == 1


def test_win_confirm_reversal_of_purge_swept_win_reaches_list(client):
    _gixen_won_row("800412993298", status="REMOVED", prior="WON")
    _record_win(client, "800412993298")
    assert _run_real_writer("OUTBID") == 1
    w = client.get("/api/comics/collection/reversed-wins").json()["reversed_wins"][0]
    assert (w["bid_status"], w["prior_status"]) == ("REMOVED", "LOST")
    assert w["recorded_by_collection_add"] is True


def test_win_confirm_non_outbid_leaves_win_and_list_empty(client):
    _gixen_won_row("188733995492")
    _record_win(client, "188733995492")
    assert _run_real_writer("WINNING") == 0
    import os
    import sqlite3
    db = sqlite3.connect(os.environ["DB_PATH"])
    assert db.execute("SELECT status FROM bids").fetchone()[0] == "WON"
    db.close()
    assert client.get("/api/comics/collection/reversed-wins").json()["count"] == 0
