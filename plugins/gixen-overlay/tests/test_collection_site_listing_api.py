"""`POST /api/comics/collection/site-listing` (BUI-1620).

The rules live in locg's `cmd_collection_set_site_listing` and are tested in
`packages/locg-cli/tests/test_collection_io.py`. This covers the HTTP side: the
link reaches the store, and a refusal is never a 200.
"""
from __future__ import annotations

import json

import pytest

from .conftest import _seed_collection, _seeded_client

_ROW = {
    "publisher_name": "Marvel Comics",
    "series_name": "The Avengers (1963 - 1996)",
    "full_title": "The Avengers #181 Newsstand Edition",
    "release_date": "1979-03-01",
}
_ENTRY = {
    "series_name": "The Avengers (1963 - 1996)",
    "full_title": "The Avengers #181",
    "release_date": "1978-12-12",
}
_BODY = {**_ROW, "listed_as": _ENTRY, "reason": "no newsstand entry", "by": "tester"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    _seed_collection(store, [{**_ROW, "in_collection": 1, "source": "agent_win"}])
    with _seeded_client(tmp_path, monkeypatch, store) as c:
        yield c


def _stored(client) -> dict:
    return json.loads((client.store / "collection.json").read_text())["comics"][0]


def _post(client, body):
    return client.post("/api/comics/collection/site-listing", json=body)


def test_link_and_unlink(client):
    assert _post(client, _BODY).status_code == 200
    assert _stored(client)["site_listing"]["full_title"] == "The Avengers #181"
    assert _post(client, {**_BODY, "listed_as": None}).status_code == 200
    assert "site_listing" not in _stored(client)


@pytest.mark.parametrize("change, code", [
    ({"full_title": "The Avengers #999"}, 404),
    ({"listed_as": None}, 409),
    ({"reason": ""}, 422),
    ({"listed_as": {**_ENTRY, "release_date": ""}}, 422),
])
def test_refusals_are_not_200(client, change, code):
    assert _post(client, {**_BODY, **change}).status_code == code
    assert "site_listing" not in _stored(client)


def test_leaving_listed_as_out_does_not_remove_a_link(client):
    _post(client, _BODY)
    body = {k: v for k, v in _BODY.items() if k != "listed_as"}
    assert _post(client, body).status_code == 422
    assert "site_listing" in _stored(client)
