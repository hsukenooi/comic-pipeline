"""BUI-1623: the live cleanup for The Mighty Thor #1, over the API."""
from __future__ import annotations

import json

import pytest

from .conftest import _seed_collection, _seed_wish_list, _seeded_client

V3 = "The Mighty Thor (Vol. 3) (2015 - 2018)"
V2 = "The Mighty Thor (Vol. 2) (2015 - 2018)"
DELETE = "/api/comics/collection/remediate/delete"
RENAME = "/api/comics/wish-list/rename-series"
IDENTITY = {
    "full_title": "The Mighty Thor #1", "release_date": "2015-11-18", "source": "locg_export",
}
RENAME_BODY = {"name": "The Mighty Thor #1", "series_name": V3, "new_series_name": V2}


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    _seed_collection(store, [
        {**IDENTITY, "series_name": series, "publisher_name": "Marvel Comics",
         "in_collection": 0, "in_wish_list": 1}
        for series in (V3, V2)
    ])
    _seed_wish_list(store, [{
        "name": "The Mighty Thor #1", "series_name": V3,
        "release_date": "2015-11-18", "tier": "fill_in",
    }])
    with _seeded_client(tmp_path, monkeypatch, store) as c:
        c.store = store
        yield c


def _series(client):
    return [r["series_name"] for r in json.loads((client.store / "collection.json").read_text())["comics"]]


def test_delete_needs_the_series_and_removes_only_that_row(client):
    r = client.post(DELETE, json=IDENTITY)
    assert (r.status_code, r.json()["detail"]["count"]) == (409, 2)
    assert client.post(DELETE, json={**IDENTITY, "series_name": "The Mighty Thor"}).status_code == 404
    assert client.post(DELETE, json={**IDENTITY, "series_name": ""}).status_code == 422

    r = client.post(DELETE, json={**IDENTITY, "series_name": V3, "dry_run": True})
    assert r.json()["row"]["series_name"] == V3
    assert _series(client) == [V3, V2]

    assert client.post(DELETE, json={**IDENTITY, "series_name": V3}).status_code == 200
    assert _series(client) == [V2]
    assert len(client.get("/api/comics/wish-list").json()) == 1


def test_rename_keeps_the_wish_and_its_tier(client):
    assert client.post(RENAME, json={**RENAME_BODY, "dry_run": True}).json()["status"] == "preview"
    r = client.post(RENAME, json=RENAME_BODY)
    assert r.status_code == 200, r.text
    [wish] = client.get("/api/comics/wish-list").json()
    assert (wish["series_name"], wish["tier"]) == (V2, "fill_in")
    assert client.post(RENAME, json=RENAME_BODY).status_code == 404
    assert client.post(RENAME, json={**RENAME_BODY, "new_series_name": ""}).status_code == 422
