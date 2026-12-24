"""BUI-1624: wishes for bought books, over the API."""
from __future__ import annotations

import json

import pytest

from .conftest import _seed_collection, _seed_wish_list, _seeded_client

COMMIT = "/api/comics/collection/record-win/commit"
RESTORE = "/api/comics/wish-list/restore"
WISH = {"name": "Batman #227", "series_name": "Batman (1940 - 2011)",
        "release_date": "1970-10-01", "tier": "must_have"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    _seed_collection(store, [])
    _seed_wish_list(store, [])
    with _seeded_client(tmp_path, monkeypatch, store) as c:
        c.store = store
        yield c


def test_commit_returns_the_wish_cleanup_switched_off(client):
    r = client.post(COMMIT, json={"wins": [], "resolved_reviews": []})
    assert r.status_code == 200, r.text
    assert r.json()["wish_cleanup"] == {
        "enabled": False, "removed": [], "would_remove": [], "review": []}


def test_restore_reads_the_audit_log(client):
    (client.store / "import-history.jsonl").write_text(json.dumps(
        {"type": "wish_removed_bought", "details": {"wish": WISH}}) + "\n")
    assert client.post(RESTORE, json={"name": "Batman #1"}).status_code == 404
    assert client.post(RESTORE, json={"name": ""}).status_code == 422
    assert client.post(RESTORE, json={"name": "Batman #227"}).json()["restored"] == WISH
    assert client.post(RESTORE, json={"name": "Batman #227"}).status_code == 409
