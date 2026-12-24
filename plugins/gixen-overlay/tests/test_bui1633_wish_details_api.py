"""BUI-1633: a wish's series and release date, over the API."""
from __future__ import annotations

import pytest

from .conftest import _seed_collection, _seed_wish_list, _seeded_client

VOID = "Void Rivals (2023 - Present)"
ROW = {"full_title": "Void Rivals #1", "series_name": VOID, "release_date": "2023-06-14",
       "publisher_name": "Image Comics", "source": "locg_export",
       "in_collection": 0, "in_wish_list": 0}
FILL = "/api/comics/wish-list/fill-details"
SAVED = {"series_name": VOID, "release_date": "2023-07-19"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    _seed_collection(store, [ROW])
    _seed_wish_list(store, [{"name": "Void Rivals #4", "year": "2023", "source": "local"}])
    with _seeded_client(tmp_path, monkeypatch, store) as c:
        yield c


def test_add_and_batch_save_the_details(client):
    one = {"title": "Void Rivals #2", "year": "2023", "store_date": "2023-07-19"}
    added = client.post("/api/comics/wish-list", json=one).json()["added"]
    assert SAVED.items() <= added.items()
    batch = client.post("/api/comics/wish-list/batch",
                        json={"items": [{**one, "title": "Void Rivals #3"}]}).json()
    assert SAVED.items() <= batch["results"][0]["added"].items()


def test_fill_previews_by_default(client):
    body = {"store_dates": {"Void Rivals #4": "2023-09-20"}}
    preview = client.post(FILL, json=body).json()
    assert preview["status"] == "preview" and len(preview["filled"]) == 1
    assert "series_name" not in client.get("/api/comics/wish-list").json()[0]
    assert client.post(FILL, json={**body, "dry_run": False}).json()["status"] == "ok"
    assert client.get("/api/comics/wish-list").json()[0]["release_date"] == "2023-09-20"
