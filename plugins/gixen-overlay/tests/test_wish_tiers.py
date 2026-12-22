"""BUI-1497: want tiers over the comics-server API."""
from __future__ import annotations

from typing import get_args

import pytest

from gixen_overlay.models import WishTier
from locg.commands import WISH_TIERS

from .conftest import _seed_collection, _seed_wish_list, _seeded_client


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    _seed_collection(store, [{
        "full_title": "The Amazing Spider-Man #300", "series_name": "The Amazing Spider-Man",
        "publisher_name": "Marvel Comics", "release_date": "1988-05-01", "in_collection": 1,
    }])
    _seed_wish_list(store, [{"name": "Batman #227"}, {"name": "Thor #126"}])
    with _seeded_client(tmp_path, monkeypatch, store) as c:
        c.store = store
        yield c


def _set(client, *items):
    return client.post("/api/comics/wish-list/tier", json={"items": list(items)})


def test_model_tiers_match_locg():
    assert get_args(WishTier) == WISH_TIERS


def test_set_tier_shows_on_the_wish_list_and_both_checks(client):
    r = _set(client, {"name": "Batman #227", "tier": "must_have"}, {"name": "X #9", "tier": "want"})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 1 and r.json()["not_found"] == ["X #9"]
    assert client.get("/api/comics/wish-list").json()[0]["tier"] == "must_have"

    single = client.get("/api/comics/collection/check", params={"series": "Batman", "issue": "227"})
    assert single.json()["wish_tier"] == "must_have"
    batch = client.post("/api/comics/collection/check/batch", json={"items": [
        {"series": "Batman", "issue": "227"}, {"series": "Thor", "issue": "126"},
        {"series": "Amazing Spider-Man", "issue": "300"},
    ]}).json()["results"]
    assert [b["wish_tier"] for b in batch] == ["must_have", "fill_in", None]


@pytest.mark.parametrize("items", [
    [], [{"name": "Batman #227", "tier": "grail"}], [{"name": " ", "tier": "want"}],
])
def test_bad_request_is_422(client, items):
    assert _set(client, *items).status_code == 422


def test_add_accepts_a_tier(client):
    client.post("/api/comics/wish-list", json={"title": "Thor #337", "tier": "want"})
    client.post("/api/comics/wish-list/batch", json={"items": [{"title": "Thor #338", "tier": "want"}]})
    tiers = {i["name"]: i.get("tier") for i in client.get("/api/comics/wish-list").json()}
    assert tiers["Thor #337"] == tiers["Thor #338"] == "want"


@pytest.mark.parametrize("content", [
    "{ not json", '{"items": null}', '{"items": ["x", {"name": null}, {"name": 5}]}',
])
def test_corrupt_wish_list_never_breaks_an_ownership_check(client, content):
    (client.store / "wish-list.json").write_text(content)
    r = client.get("/api/comics/collection/check",
                   params={"series": "Amazing Spider-Man", "issue": "300"})
    assert r.status_code == 200
    assert (r.json()["match_status"], r.json()["wish_tier"]) == ("in_collection", None)
