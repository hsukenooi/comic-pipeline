"""Integration tests for gixen-overlay plugin routes.

Uses the real gixen-cli server (server.main.app) with the real plugin
loaded via the entry-point discovery path.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from gixen_overlay.db import certifier_from_title
from gixen_overlay.title_parser import parse_title

_STATIC_DIR = os.path.join(
    os.path.dirname(__file__), "..", "src", "gixen_overlay", "static"
)


def _extract_js_function(source: str, name: str) -> str:
    """Slice a top-level `function <name>(...) { ... }` out of JS source by
    brace-matching, so we can execute it in node without a JS test runner."""
    start = source.index(f"function {name}(")
    depth = 0
    i = source.index("{", start)
    while i < len(source):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
        i += 1
    raise AssertionError(f"unterminated function {name} in source")  # pragma: no cover


def _run_outcome(row: dict) -> str:
    """Execute v2-comics.html's outcome() in node against a single row and
    return the rendered HTML string. Skips if node is unavailable."""
    node = shutil.which("node")
    if node is None:  # pragma: no cover
        pytest.skip("node not installed")
    with open(os.path.join(_STATIC_DIR, "v2-comics.html")) as fh:
        html = fh.read()
    outcome_src = _extract_js_function(html, "outcome")
    script = (
        "function numericMax(r){return r.max_bid_numeric!=null?"
        "parseFloat(r.max_bid_numeric):null;}\n"
        f"{outcome_src}\n"
        "const row=JSON.parse(process.argv[1]);\n"
        "process.stdout.write(outcome(row));\n"
    )
    out = subprocess.run(
        [node, "-e", script, json.dumps(row)],
        capture_output=True, text=True, check=True,
    )
    return out.stdout


def _run_is_ended(row: dict) -> bool:
    """Execute v2-comics.html's isEnded() (a const arrow + its TERMINAL_STATUSES
    table) in node against a single row. Skips if node is unavailable."""
    node = shutil.which("node")
    if node is None:  # pragma: no cover
        pytest.skip("node not installed")
    with open(os.path.join(_STATIC_DIR, "v2-comics.html")) as fh:
        html = fh.read()
    start = html.index("const TERMINAL_STATUSES")
    end = html.index('=== "ENDED";', start) + len('=== "ENDED";')
    snippet = html[start:end]
    script = (
        f"{snippet}\n"
        "const row=JSON.parse(process.argv[1]);\n"
        "process.stdout.write(isEnded(row) ? '1' : '0');\n"
    )
    out = subprocess.run(
        [node, "-e", script, json.dumps(row)],
        capture_output=True, text=True, check=True,
    )
    return out.stdout == "1"


# `api` fixture: see conftest.py (BUI-630 de-duplicated the three hand-copies).


# ---------------------------------------------------------------------------
# GET /v2/comics
# ---------------------------------------------------------------------------


def test_comics_returns_html(api):
    r = api.get("/comics")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_comics_page_references_new_endpoints(api):
    body = api.get("/comics").text
    assert "/api/comics/snipes" in body
    assert "/api/comics/history" in body


def test_comics_page_has_no_stale_v2_comics_urls(api):
    body = api.get("/comics").text
    # Route was renamed from /v2/comics to /comics; nothing inside the page
    # should still point at the old URL.
    assert "/v2/comics" not in body


# ---------------------------------------------------------------------------
# GET /api/comics
# ---------------------------------------------------------------------------


def test_list_comics_empty_on_fresh_db(api):
    r = api.get("/api/comics")
    assert r.status_code == 200
    assert r.json() == []


# ---------------------------------------------------------------------------
# BUI-113: seller-scan seen-tracking endpoints
# ---------------------------------------------------------------------------


def test_seller_scan_seen_empty_on_fresh_db(api):
    r = api.get("/api/comics/seller-scan/seen")
    assert r.status_code == 200
    assert r.json() == {"item_ids": []}


def test_seller_scan_seen_post_then_get_roundtrips(api):
    r = api.post(
        "/api/comics/seller-scan/seen",
        json={"item_ids": ["111", "222"], "seller": "tuners36"},
    )
    assert r.status_code == 200
    assert r.json() == {"marked": 2}
    assert api.get("/api/comics/seller-scan/seen").json() == {
        "item_ids": ["111", "222"]
    }


def test_seller_scan_seen_post_is_idempotent(api):
    api.post("/api/comics/seller-scan/seen", json={"item_ids": ["111"]})
    # Re-marking an existing id inserts nothing new.
    r = api.post(
        "/api/comics/seller-scan/seen",
        json={"item_ids": ["111", "333"]},
    )
    assert r.json() == {"marked": 1}
    assert api.get("/api/comics/seller-scan/seen").json() == {
        "item_ids": ["111", "333"]
    }


def test_seller_scan_seen_filters_by_seller(api):
    api.post(
        "/api/comics/seller-scan/seen",
        json={"item_ids": ["111"], "seller": "tuners36"},
    )
    api.post(
        "/api/comics/seller-scan/seen",
        json={"item_ids": ["222"], "seller": "beatlebluecat"},
    )
    # No filter → every id; seller filter → just that seller's.
    assert api.get("/api/comics/seller-scan/seen").json() == {
        "item_ids": ["111", "222"]
    }
    assert api.get(
        "/api/comics/seller-scan/seen", params={"seller": "tuners36"}
    ).json() == {"item_ids": ["111"]}


def test_seller_scan_seen_remove_deletes_only_that_seller(api):
    """BUI-542 (--forget): DELETE removes one seller's seen entries and
    leaves every other seller's untouched."""
    api.post(
        "/api/comics/seller-scan/seen",
        json={"item_ids": ["111"], "seller": "tuners36"},
    )
    api.post(
        "/api/comics/seller-scan/seen",
        json={"item_ids": ["222"], "seller": "beatlebluecat"},
    )
    r = api.delete(
        "/api/comics/seller-scan/seen", params={"seller": "tuners36"}
    )
    assert r.status_code == 200
    assert r.json() == {"removed": 1}
    assert api.get("/api/comics/seller-scan/seen").json() == {"item_ids": ["222"]}


def test_seller_scan_seen_remove_returns_zero_when_nothing_to_remove(api):
    r = api.delete(
        "/api/comics/seller-scan/seen", params={"seller": "nosuchseller"}
    )
    assert r.status_code == 200
    assert r.json() == {"removed": 0}


def test_seller_scan_seen_remove_requires_seller_param(api):
    """No default "forget everyone" — omitting `seller` is a 422, not a
    global wipe."""
    r = api.delete("/api/comics/seller-scan/seen")
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# BUI-121: collection-wins seen-tracking endpoints
# ---------------------------------------------------------------------------


def test_collection_wins_seen_empty_on_fresh_db(api):
    r = api.get("/api/comics/collection/record-win/seen")
    assert r.status_code == 200
    assert r.json() == {"item_ids": []}


# BUI-453: the standalone `POST /api/comics/collection/record-win/seen`
# endpoint (and its dedicated round-trip/idempotency/accumulates tests) was
# removed as unreferenced — `POST .../record-win/commit` (BUI-428) marks
# seen internally via `mark_collection_wins_seen` directly, never over HTTP.
# The GET route above stays live (`gixen record-win-prep` still calls it) and
# stays covered reading a non-empty state via the commit tests in
# test_collection_api.py (e.g.
# test_record_win_commit_merges_and_marks_exactly_the_committed_set), plus
# the DB-layer mark/get unit tests in test_gixen_overlay_db.py.


# ---------------------------------------------------------------------------
# POST /api/comics/collection/record-win/commit (BUI-255: async offload)
# ---------------------------------------------------------------------------


def test_record_win_commit_offloaded_does_not_block_other_endpoints(api):
    """A slow record-win/commit call must not freeze the rest of the server.

    Regression test for the BUI-247 audit finding: `cmd_collection_record_win`
    used to run directly on the request coroutine, so a Metron rate-limit
    sleep inside it blocked the ENTIRE single-worker event loop — every other
    endpoint (e.g. GET /api/comics) hung until the batch finished, requiring a
    server restart. `asyncio.to_thread` (BUI-255) now offloads the call to a
    worker thread so the event loop keeps serving other requests concurrently.
    BUI-453: ported from the removed standalone `POST .../record-win`
    endpoint to `.../record-win/commit` (the live path), which offloads via
    the identical `asyncio.to_thread(cmd_collection_record_win, ...)` call.

    The mock uses a plain blocking wait (not `asyncio.sleep`) — that's what
    actually wedges an un-offloaded coroutine; an awaited `asyncio.sleep`
    would yield the loop either way and wouldn't reproduce the bug.
    """
    import threading
    import time

    release = threading.Event()

    def _slow_record_win(wins):
        # Blocks only the worker thread this runs on, not the event loop —
        # exactly what a real Metron rate-limit sleep (BUI-260) would do.
        release.wait(timeout=5)
        return {
            "rows_written": len(wins),
            "chunks_committed": 1,
            "skipped_already_owned": 0,
            "skipped_already_owned_titles": [],
            "manual_variant_count": 0,
            "manual_series_count": 0,
            "metron_lookups_attempted": 0,
            "metron_lookups_succeeded": 0,
            "metron_variant_lookups_attempted": 0,
            "metron_variant_matches": 0,
            "partial_failure": False,
        }

    result_holder: dict = {}

    def _post_record_win_commit():
        result_holder["response"] = api.post(
            "/api/comics/collection/record-win/commit",
            json={
                "wins": [{
                    "item_id": "1",
                    "current_bid": 10.0,
                    "end_date_iso": "2026-01-01T00:00:00Z",
                    "identify_data": {"series": "X-Men", "issue": "1"},
                }],
            },
        )

    with patch(
        "gixen_overlay.routes.cmd_collection_record_win",
        side_effect=_slow_record_win,
    ):
        thread = threading.Thread(target=_post_record_win_commit)
        thread.start()
        try:
            # Give the POST a moment to actually start and block on release.wait().
            time.sleep(0.2)
            start = time.monotonic()
            other = api.get("/api/comics")
            elapsed = time.monotonic() - start
        finally:
            release.set()
            thread.join(timeout=5)

    assert other.status_code == 200
    # Must return promptly — NOT queued behind the still-blocked
    # record-win/commit call (which only releases after `release.set()` above).
    assert elapsed < 2.0

    assert result_holder["response"].status_code == 200
    assert result_holder["response"].json()["rows_written"] == 1


# ---------------------------------------------------------------------------
# POST /api/comics
# ---------------------------------------------------------------------------


def test_upsert_comic_creates_comic(api):
    r = api.post("/api/comics", json={
        "title": "Amazing Spider-Man", "issue": "300", "year": 1988,
        "grade": 9.2, "fmv_low": 800.0, "fmv_high": 1000.0,
        "fmv_comps": 12, "fmv_confidence": "high", "fmv_notes": "Key issue",
    })
    assert r.status_code == 200
    data = r.json()
    assert data["id"] > 0
    assert data["title"] == "Amazing Spider-Man"
    # POST returns the comics (identity) row; fmv data lives in the fmv table
    assert "fmv_confidence" not in data
    # Verify fmv was stored via GET /api/comics
    gr = api.get("/api/comics", params={"grade": 9.2})
    assert gr.status_code == 200
    rows = gr.json()
    assert len(rows) == 1
    assert rows[0]["fmv_confidence"] == "high"


def test_upsert_comic_strips_doubled_issue_number(api):
    """BUI-591: POST /api/comics used to store `title` verbatim, so any
    writer that didn't normalize client-side (unlike comic-fmv, BUI-346)
    could persist the issue doubled into the title (real incident: comics
    rows 640/642, 'X-Men #123'/'X-Men #127'). The boundary must now strip it
    itself, regardless of what the caller sent."""
    r = api.post("/api/comics", json={"title": "X-Men #123", "issue": "123", "year": 1991})
    assert r.status_code == 200
    assert r.json()["title"] == "X-Men"


def test_upsert_comic_twice_upserts(api):
    payload = {"title": "X-Men", "issue": "1", "year": 1963,
               "grade": 8.0, "fmv_low": 500.0, "fmv_high": 700.0,
               "fmv_comps": 5, "fmv_confidence": "medium", "fmv_notes": ""}
    r1 = api.post("/api/comics", json=payload)
    payload["fmv_low"] = 550.0
    r2 = api.post("/api/comics", json=payload)
    assert r1.json()["id"] == r2.json()["id"]
    # fmv_low is updated in the fmv table; verify via GET
    gr = api.get("/api/comics", params={"grade": 8.0})
    assert gr.status_code == 200
    assert gr.json()[0]["fmv_low"] == 550.0


def test_upsert_comic_without_grade_creates_no_fmv(api):
    r = api.post("/api/comics", json={"title": "X-Men", "issue": "1", "year": 1963})
    assert r.status_code == 200
    gr = api.get("/api/comics")
    assert gr.status_code == 200
    rows = gr.json()
    assert len(rows) == 1
    assert rows[0]["grade"] is None


def test_upsert_comic_without_year_creates_yearless_row(api):
    """PER-98: year is optional — yearless inserts create a NULL-year row."""
    r = api.post("/api/comics", json={"title": "X-Men", "issue": "1"})
    assert r.status_code == 200
    assert r.json()["year"] is None


def test_upsert_comic_response_includes_comic_id_and_fmv_id(api):
    """PER-144: response includes both comic_id and fmv_id when FMV is provided."""
    r = api.post("/api/comics", json={
        "title": "Daredevil", "issue": "1", "year": 1964,
        "grade": 7.0, "fmv_low": 1200.0, "fmv_high": 1500.0,
    })
    assert r.status_code == 200
    data = r.json()
    assert data["comic_id"] == data["id"]
    assert data["comic_id"] > 0
    assert isinstance(data["fmv_id"], int)
    assert data["fmv_id"] > 0


def test_upsert_comic_response_fmv_id_null_without_grade(api):
    """PER-144: fmv_id is null when no grade is supplied."""
    r = api.post("/api/comics", json={
        "title": "Daredevil", "issue": "1", "year": 1964,
    })
    assert r.status_code == 200
    data = r.json()
    assert data["comic_id"] == data["id"]
    assert data["fmv_id"] is None


def test_upsert_comic_invalid_confidence_returns_422(api):
    r = api.post("/api/comics", json={
        "title": "X-Men", "issue": "1", "year": 1963,
        "fmv_confidence": "very_high",
    })
    assert r.status_code == 422


def test_upsert_comic_newly_flagged_clears_stale_price(api):
    """BUI-132 residual #2 end-to-end: POST a priced FMV, then re-POST the same
    comic+grade as needs_manual (fmv_flag_reason set, no price). The stale price
    must be cleared and the flag stored."""
    priced = {"title": "Fantastic Four", "issue": "63", "year": 1967,
              "grade": 9.6, "fmv_low": 800.0, "fmv_high": 1000.0, "fmv_comps": 12}
    api.post("/api/comics", json=priced)
    api.post("/api/comics", json={
        "title": "Fantastic Four", "issue": "63", "year": 1967,
        "grade": 9.6, "fmv_flag_reason": "one_sided",
    })
    rows = api.get("/api/comics", params={"grade": 9.6}).json()
    assert len(rows) == 1
    assert rows[0]["fmv_low"] is None
    assert rows[0]["fmv_high"] is None
    assert rows[0]["fmv_flag_reason"] == "one_sided"


def test_upsert_comic_n0_stub_does_not_wipe_real_price(api):
    """BUI-132 constraint: the n=0 stub guard survives. A bare stub POST (grade
    only, no price, no flag) over a priced row keeps the price."""
    api.post("/api/comics", json={
        "title": "Hulk", "issue": "181", "year": 1974,
        "grade": 9.8, "fmv_low": 5000.0, "fmv_high": 7000.0, "fmv_comps": 6,
    })
    api.post("/api/comics", json={
        "title": "Hulk", "issue": "181", "year": 1974, "grade": 9.8,
    })
    rows = api.get("/api/comics", params={"grade": 9.8}).json()
    assert rows[0]["fmv_low"] == 5000.0
    assert rows[0]["fmv_high"] == 7000.0
    assert rows[0]["fmv_flag_reason"] is None


def test_upsert_comic_invalid_flag_reason_returns_422(api):
    r = api.post("/api/comics", json={
        "title": "X-Men", "issue": "1", "year": 1963, "grade": 9.0,
        "fmv_flag_reason": "bogus_reason",
    })
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# POST /api/comics — multi-issue lot refusal (BUI-625, BUI-596 class D)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("title, issue", [
    ("Amazing Spider-man #18,19,20,21,22 lot of 5 NM Gems Wow", "18"),
    ("Uncanny X-men #146,147 Bronze age Dr. Doom lot of 2 Wow", "146"),
    # Hashless — verbatim from bids.ebay_title on the live Mac Mini.
    ("Uncanny X-men  5,6,7,8,9  Bronze age lot of 5 Fine to VF", "5"),
    ("Akira 1,2,3,4,5,6,7,8,9 Marvel Epic Comics 1988 1st Prints High Grades", "1"),
    # `lot of N` with no enumerated run.
    ("Uncanny X-men #146 Bronze age Dr. Doom lot of 2 Wow", "146"),
])
def test_upsert_comic_multi_issue_lot_returns_422(api, title, issue):
    """A lot listing names several books and `issue` holds only the first, so
    there is no honest row to write. Refusing beats storing the lie that a
    five-book lot IS issue 18."""
    r = api.post("/api/comics", json={"title": title, "issue": issue})
    assert r.status_code == 422, r.text


def test_upsert_comic_multi_issue_lot_writes_no_row(api):
    """The refusal must be a refusal: no `comics` row, and in particular not a
    truncated one asserting the lot is its first issue."""
    api.post("/api/comics", json={
        "title": "Amazing Spider-man #18,19,20,21,22 lot of 5 NM Gems Wow",
        "issue": "18",
    })
    assert api.get("/api/comics").json() == []


def test_upsert_comic_multi_issue_lot_detail_is_actionable(api):
    """The 422 body is what a human debugging a failed comic-fmv run reads, so
    it must name the shape and the fix, not just refuse."""
    r = api.post("/api/comics", json={
        "title": "Amazing Spider-man #18,19,20,21,22 lot of 5 NM Gems Wow",
        "issue": "18",
    })
    detail = r.json()["detail"]
    assert "multi-issue lot" in detail
    assert "one request per issue" in detail.lower()


def test_upsert_comic_multi_issue_lot_is_persisted_to_the_rejections_ledger(api):
    """The BUI-625 acceptance criterion, and why refusing is safe: the write is
    surfaced in BUI-601's ledger rather than silently dropped."""
    api.post("/api/comics", json={
        "title": "Amazing Spider-man #18,19,20,21,22 lot of 5 NM Gems Wow",
        "issue": "18",
    })
    report = api.get("/api/comics/health/rejections").json()
    assert report["count"] == 1
    row = report["rejections"][0]
    assert row["method"] == "POST"
    assert row["path"] == "/api/comics"
    assert row["status"] == 422
    assert "multi-issue lot" in row["detail"]
    # The payload snapshot is what makes the refusal diagnosable after the fact.
    assert "lot of 5" in row["payload"]


def test_upsert_comic_single_issue_from_the_same_lot_still_succeeds(api):
    """The refusal must not block the documented remedy — posting the lot's
    issues one at a time."""
    for issue in ("18", "19", "20"):
        r = api.post("/api/comics", json={"title": "Amazing Spider-man", "issue": issue})
        assert r.status_code == 200, r.text
    assert len(api.get("/api/comics").json()) == 3


def test_upsert_comic_edition_designation_round_trips_into_variant(api):
    """The class-C half of BUI-625's acceptance criterion, end to end over
    HTTP: the designation lands in `variant`, and the base edition stays a
    separate row."""
    r = api.post("/api/comics", json={
        "title": "Absolute Flash #10 Nick Robles Cover", "issue": "10",
    })
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Absolute Flash"
    assert r.json()["variant"] == "Nick Robles Cover"

    base = api.post("/api/comics", json={"title": "Absolute Flash", "issue": "10"})
    assert base.json()["comic_id"] != r.json()["comic_id"]


# ---------------------------------------------------------------------------
# GET /api/comics — locg_id and max_age_days filters (comic-fmv cache lookup)
# ---------------------------------------------------------------------------


def test_list_comics_by_locg_id(api):
    """GET /api/comics?locg_id=N returns rows with that LOCG ID."""
    api.post("/api/comics", json={
        "title": "Amazing Spider-Man", "issue": "300", "year": 1988,
        "grade": 9.2, "fmv_low": 800, "fmv_high": 1000, "fmv_comps": 12,
        "fmv_confidence": "high", "fmv_notes": "key",
        "locg_id": 6977652,
    })
    api.post("/api/comics", json={
        "title": "Hulk", "issue": "181", "year": 1974,
        "grade": 9.0, "fmv_low": 50, "fmv_high": 70, "fmv_comps": 10,
        "fmv_confidence": "high", "fmv_notes": "",
        "locg_id": 12345,
    })
    rows = api.get("/api/comics", params={"locg_id": 6977652}).json()
    assert len(rows) == 1
    assert rows[0]["title"] == "Amazing Spider-Man"


def _post_variant_pair(api):
    """A base cover and its Newsstand sibling, over the real HTTP surface."""
    for variant in (None, "Newsstand"):
        body = {"title": "X-Men", "issue": "96", "year": 1975, "grade": 4.0,
                "fmv_low": 35, "fmv_high": 45, "fmv_comps": 8,
                "fmv_confidence": "medium", "fmv_notes": "n"}
        if variant:
            body["variant"] = variant
        assert api.post("/api/comics", json=body).status_code == 200


def test_list_comics_serves_variant_over_http(api):
    """BUI-777: `variant` must survive the ROUTE, not just `list_comics` — the
    guard reads it off the JSON. Asserted at the HTTP surface because a field
    selected in SQL but dropped on the way out is exactly the 'correct check
    that never reaches the data' failure this ticket family exists for."""
    _post_variant_pair(api)
    rows = api.get("/api/comics", params={"title": "X-Men"}).json()
    assert len(rows) == 2
    assert all("variant" in r for r in rows)
    assert {r["variant"] for r in rows} == {None, "Newsstand"}


def test_list_comics_variant_filter_is_wired_through_the_route(api):
    """The query param must actually reach `list_comics`. FastAPI silently
    ignores params a handler does not declare, so an unwired param would
    return EVERY row while looking like it filtered — the BUI-139/775 trap."""
    _post_variant_pair(api)
    rows = api.get("/api/comics",
                   params={"title": "X-Men", "variant": "Newsstand"}).json()
    assert [r["variant"] for r in rows] == ["Newsstand"]


def test_list_comics_without_variant_param_is_unchanged(api):
    """API-contract guarantee: an existing caller that omits the new param
    sees exactly its previous behavior — every variant, unfiltered."""
    _post_variant_pair(api)
    assert len(api.get("/api/comics", params={"title": "X-Men"}).json()) == 2


def test_list_comics_by_locg_variant_id_scopes_to_variant(api):
    """BUI-139: a base cover and a Newsstand variant of one issue share the same
    issue-level locg_id (only locg_variant_id differs). GET with locg_variant_id
    must return only the matching-variant row, so comic-fmv can't reuse the base
    cover's FMV for the variant (a different price tier)."""
    # Base cover (NULL variant) and Newsstand variant: same title/issue/year +
    # same locg_id, different locg_variant_id, different FMV.
    api.post("/api/comics", json={
        "title": "Ghost Rider", "issue": "1", "year": 1973,
        "grade": 9.4, "fmv_low": 300, "fmv_high": 400, "fmv_confidence": "high",
        "locg_id": 555,
    })
    api.post("/api/comics", json={
        "title": "Ghost Rider", "issue": "1", "year": 1973, "variant": "Newsstand",
        "grade": 9.4, "fmv_low": 900, "fmv_high": 1100, "fmv_confidence": "high",
        "locg_id": 555, "locg_variant_id": 999,
    })
    # locg_id alone is variant-blind: both rows come back.
    both = api.get("/api/comics", params={"locg_id": 555}).json()
    assert len(both) == 2
    # Scoped to the variant: only the Newsstand row.
    variant = api.get("/api/comics", params={"locg_id": 555, "locg_variant_id": 999}).json()
    assert len(variant) == 1
    assert variant[0]["locg_variant_id"] == 999
    assert variant[0]["fmv_low"] == 900


def test_list_comics_max_age_days_excludes_stale(api):
    """GET /api/comics?max_age_days=N excludes rows past the cutoff."""
    from datetime import datetime, timedelta, timezone
    import sqlite3

    api.post("/api/comics", json={
        "title": "Hulk", "issue": "181", "year": 1974,
        "grade": 9.0, "fmv_low": 50, "fmv_high": 70, "fmv_comps": 10,
        "fmv_confidence": "high", "fmv_notes": "",
    })
    conn = sqlite3.connect(os.environ["DB_PATH"])
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    conn.execute("UPDATE fmv SET updated_at = ?", (old,))
    conn.commit()
    conn.close()

    assert api.get("/api/comics", params={"max_age_days": 7}).json() == []
    assert len(api.get("/api/comics", params={"max_age_days": 60}).json()) == 1


def test_list_comics_locg_id_plus_max_age(api):
    """The fmv-cache lookup pattern from comic-fmv: locg_id + grade + max_age_days."""
    api.post("/api/comics", json={
        "title": "ASM", "issue": "300", "year": 1988,
        "grade": 9.2, "fmv_low": 800, "fmv_high": 1000, "fmv_comps": 12,
        "fmv_confidence": "high", "fmv_notes": "",
        "locg_id": 6977652,
    })
    rows = api.get("/api/comics", params={
        "locg_id": 6977652, "grade": 9.2, "max_age_days": 7,
    }).json()
    assert len(rows) == 1
    assert rows[0]["fmv_low"] == 800


# ---------------------------------------------------------------------------
# POST /api/extract-comics
# ---------------------------------------------------------------------------


def test_extract_comics_links_unlinked_bid(api):
    r = api.post("/api/bids", json={"item_id": "999000111", "max_bid": 50.0})
    assert r.status_code == 200
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Amazing Spider-Man #300 1988 NM", "999000111"))
    raw.commit()
    raw.close()

    r = api.post("/api/extract-comics")
    assert r.status_code == 200
    body = r.json()
    assert body["processed"] == 1
    assert body["linked"] == 1


def test_extract_comics_year_falls_back_to_locg(api, monkeypatch):
    """Title without a year resolves via the LOCG fallback and links cleanly."""
    from gixen_overlay import locg_lookup, routes
    from gixen_overlay.locg_lookup import LocgResolution

    api.post("/api/bids", json={"item_id": "999000113", "max_bid": 50.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Uncanny X-Men #211 (NM+) MARAUDERS WOLVERINE", "999000113"))
    raw.commit()
    raw.close()

    calls = []

    def fake_resolve(series, issue):
        calls.append((series, issue))
        return LocgResolution(year=1986, locg_id=12345, locg_variant_id=None)

    monkeypatch.setattr(routes, "resolve_year_and_locg", fake_resolve)

    r = api.post("/api/extract-comics")
    assert r.status_code == 200
    body = r.json()
    assert body["linked"] == 1
    assert body["skipped"] == []
    # Fallback was the path that resolved the year
    assert calls and calls[0][1] == "211"

    # Comic row carries the resolved year and locg_id
    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    rows = raw.execute(
        "SELECT title, issue, year, locg_id FROM comics WHERE issue=?", ("211",)
    ).fetchall()
    raw.close()
    assert len(rows) == 1
    assert rows[0]["year"] == 1986
    assert rows[0]["locg_id"] == 12345


def test_extract_comics_year_fallback_failure_creates_yearless_row(api, monkeypatch):
    """PER-98: when LOCG can't resolve year, the bid still links — yearless."""
    from gixen_overlay import routes

    api.post("/api/bids", json={"item_id": "999000114", "max_bid": 50.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Amazing Spider-Man #300 NM", "999000114"))
    raw.commit()
    raw.close()

    monkeypatch.setattr(routes, "resolve_year_and_locg", lambda *_: None)

    r = api.post("/api/extract-comics")
    assert r.status_code == 200
    body = r.json()
    # No longer skipped — comic + fmv + bid_fmvs all created with year=NULL
    assert body["linked"] == 1
    assert body["skipped"] == []

    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    rows = raw.execute(
        "SELECT title, issue, year FROM comics WHERE issue=?", ("300",)
    ).fetchall()
    raw.close()
    assert len(rows) == 1
    assert rows[0]["year"] is None


def test_extract_comics_does_not_call_locg_when_year_present(api, monkeypatch):
    """The LOCG fallback is only invoked when the title parser misses the year."""
    from gixen_overlay import routes

    api.post("/api/bids", json={"item_id": "999000115", "max_bid": 50.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Amazing Spider-Man #300 1988 NM", "999000115"))
    raw.commit()
    raw.close()

    def boom(*_a, **_kw):
        raise AssertionError("resolve_year_and_locg should not be called when year is parsed from title")

    monkeypatch.setattr(routes, "resolve_year_and_locg", boom)

    r = api.post("/api/extract-comics")
    assert r.status_code == 200
    assert r.json()["linked"] == 1


def test_extract_comics_idempotent(api):
    r = api.post("/api/bids", json={"item_id": "999000112", "max_bid": 50.0})
    assert r.status_code == 200
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("X-Men #1 1963 VF", "999000112"))
    raw.commit()
    raw.close()

    api.post("/api/extract-comics")
    r2 = api.post("/api/extract-comics")
    assert r2.json()["linked"] == 0


def test_extract_comics_caps_title_reuses_existing_valued_fmv(api):
    """ALL-CAPS eBay title must reuse existing valued FMV row, not create a stub."""
    # Pre-populate a properly-cased comic + valued FMV via POST /api/comics
    r = api.post("/api/comics", json={
        "title": "Batman", "issue": "375", "year": 1984,
        "grade": 8.0, "fmv_low": 50.0, "fmv_high": 70.0, "fmv_confidence": "high",
    })
    assert r.status_code == 200

    # Add a bid with an ALL-CAPS eBay title for the same comic
    api.post("/api/bids", json={"item_id": "999000120", "max_bid": 60.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("BATMAN #375 1984 VF", "999000120"))
    raw.commit()
    raw.close()

    r = api.post("/api/extract-comics")
    assert r.status_code == 200
    body = r.json()
    assert body["linked"] == 1

    # Only one comic row must exist — no stub duplicate
    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    comics = raw.execute("SELECT id FROM comics WHERE issue='375'").fetchall()
    assert len(comics) == 1

    # The bid_fmvs junction must point at the valued FMV, not a stub
    fmvs = raw.execute(
        "SELECT f.low FROM bid_fmvs bf JOIN fmv f ON f.id=bf.fmv_id "
        "JOIN bids b ON b.id=bf.bid_id WHERE b.item_id='999000120'"
    ).fetchall()
    raw.close()
    assert len(fmvs) == 1
    assert fmvs[0]["low"] == 50.0


def test_extract_comics_graded_does_not_cross_editions(api):
    """BUI-144/145: the graded branch must link the bid to the comic_id
    upsert_comic just returned (which encodes year + variant), NOT re-match a
    valued FMV by title/issue across editions. A 1963 ASM #1 bid must not borrow
    the 2018 reprint's FMV."""
    # Seed ASM #1 year=2018 with a valued FMV at 9.4.
    assert api.post("/api/comics", json={
        "title": "Amazing Spider-Man", "issue": "1", "year": 2018,
        "grade": 9.4, "fmv_low": 30.0, "fmv_high": 45.0, "fmv_confidence": "high",
    }).status_code == 200

    # A bid whose eBay title parses to ASM #1 year=1963 grade 9.4 (NM).
    api.post("/api/bids", json={"item_id": "777000001", "max_bid": 500.0})
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Amazing Spider-Man #1 1963 NM", "777000001"))
    raw.commit()
    raw.close()

    assert api.post("/api/extract-comics").status_code == 200

    # The bid's PRIMARY fmv must belong to the 1963 comic, not the 2018 edition.
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.row_factory = sqlite3.Row
    row = raw.execute(
        "SELECT c.year FROM bid_fmvs bf "
        "JOIN fmv f ON f.id = bf.fmv_id JOIN comics c ON c.id = f.comic_id "
        "JOIN bids b ON b.id = bf.bid_id "
        "WHERE b.item_id = '777000001' AND bf.is_primary = 1"
    ).fetchone()
    raw.close()
    assert row is not None
    assert row["year"] == 1963  # NOT 2018 — no cross-edition FMV borrow


def test_extract_comics_no_grade_links_to_existing_valued_fmv(api):
    """Grade-null bid links to any existing valued FMV for the comic."""
    api.post("/api/comics", json={
        "title": "Batman", "issue": "375", "year": 1984,
        "grade": 8.0, "fmv_low": 50.0, "fmv_high": 70.0, "fmv_confidence": "high",
    })
    api.post("/api/bids", json={"item_id": "999000121", "max_bid": 60.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Batman #375 1984", "999000121"))
    raw.commit()
    raw.close()

    r = api.post("/api/extract-comics")
    assert r.status_code == 200
    body = r.json()
    assert body["linked"] == 1
    assert body["skipped"] == []

    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    fmvs = raw.execute(
        "SELECT f.low FROM bid_fmvs bf JOIN fmv f ON f.id=bf.fmv_id "
        "JOIN bids b ON b.id=bf.bid_id WHERE b.item_id='999000121'"
    ).fetchall()
    raw.close()
    assert len(fmvs) == 1
    assert fmvs[0]["low"] == 50.0


def test_extract_comics_no_grade_no_fmv_goes_to_skipped(api):
    """Grade-null bid with no existing FMV is skipped, not falsely reported as linked."""
    api.post("/api/bids", json={"item_id": "999000122", "max_bid": 60.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Batman #375 1984", "999000122"))
    raw.commit()
    raw.close()

    r = api.post("/api/extract-comics")
    assert r.status_code == 200
    body = r.json()
    assert body["linked"] == 0
    assert any(s["item_id"] == "999000122" for s in body["skipped"])

    # Confirm no bid_fmvs junction was written
    raw = sqlite3.connect(db_path)
    count = raw.execute(
        "SELECT COUNT(*) FROM bid_fmvs bf JOIN bids b ON b.id=bf.bid_id "
        "WHERE b.item_id='999000122'"
    ).fetchone()[0]
    raw.close()
    assert count == 0


# ---------------------------------------------------------------------------
# POST /api/bids/{item_id}/comics/locg
# ---------------------------------------------------------------------------


def test_locg_link_sets_locg_id(api):
    api.post("/api/bids", json={"item_id": "555000010", "max_bid": 30.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    # Title must include a grade so extract-comics creates an fmv row and sets fmv_id
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Daredevil #1 1993 VF", "555000010"))
    raw.commit()
    raw.close()
    api.post("/api/extract-comics")

    r = api.post("/api/bids/555000010/comics/locg", json={"locg_id": 1931243})
    assert r.status_code == 200
    assert r.json()["locg_id"] == 1931243
    assert r.json()["is_primary"] is True


def test_locg_link_commits_under_write_lock(api, monkeypatch):
    """BUI-408 (Stage 1 of BUI-400's shared-connection isolation rollout):
    api_link_locg's write now goes through write_transaction() under the
    same app-wide _write_lock every gixen-cli writer uses (routes.py:
    `async with _write_locked(): with write_transaction(_get_db_path())`),
    instead of committing directly on the shared `db` (app.state.db) with
    no lock (design doc finding 1). Uses the same commit-lock-checking-
    connection technique as gixen-cli's own test_server_api.py BUI-408
    tests: sqlite3.Connection is an immutable C type, so a factory subclass
    is the supported way to observe a real connection's commit() calls.
    Patches server.db's sqlite3.connect AFTER seeding (and after the `api`
    fixture has already opened the app's long-lived _db, since this test
    depends on `api` running first) — sqlite3.connect is one shared
    attribute on the single process-wide sqlite3 module object, so patching
    it earlier would also catch this test's own raw admin seed writes.
    """
    import server.db as db_module
    import server.main as m

    api.post("/api/bids", json={"item_id": "555000012", "max_bid": 30.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    # Title must include a grade so extract-comics creates an fmv row and sets fmv_id
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Daredevil #1 1993 VF", "555000012"))
    raw.commit()
    raw.close()
    api.post("/api/extract-comics")

    record: list[bool] = []

    class _Checking(sqlite3.Connection):
        def commit(self):
            locked = bool(m._write_lock and m._write_lock.locked())
            record.append(locked)
            assert locked, (
                "BUI-408 invariant violated: api_link_locg committed while "
                "_write_lock was not held"
            )
            return super().commit()

    real_connect = db_module.sqlite3.connect

    def _connect_with_check(path_arg, *a, **kw):
        return real_connect(path_arg, *a, factory=_Checking, **kw)

    monkeypatch.setattr(db_module.sqlite3, "connect", _connect_with_check)

    r = api.post("/api/bids/555000012/comics/locg", json={"locg_id": 1931244})
    assert r.status_code == 200
    assert r.json()["locg_id"] == 1931244
    assert record, "guard never observed a commit — test is vacuous"
    assert all(record)


def test_locg_link_auto_create_commits_under_write_lock(api, monkeypatch):
    """BUI-408: covers api_link_locg's auto-create branch specifically
    (upsert_comic/upsert_fmv/link_fmv_to_bid) — these self-commit internally
    (gixen_overlay/db.py) and, per a code-review finding, used to still land
    on the shared `db` with no lock even after routing the function's FINAL
    locg_id UPDATE — the fix bundles the whole resolve-then-write sequence
    (including these upserts) into ONE write_transaction() block. Passing
    `issue` for an issue not already linked to this bid forces this branch
    (test_locg_link_sets_locg_id's setup creates a primary comic/fmv at
    issue '1'; this passes issue '2', which has no existing match)."""
    import server.db as db_module
    import server.main as m

    api.post("/api/bids", json={"item_id": "555000013", "max_bid": 30.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Daredevil #1 1993 VF", "555000013"))
    raw.commit()
    raw.close()
    api.post("/api/extract-comics")

    record: list[bool] = []

    class _Checking(sqlite3.Connection):
        def commit(self):
            locked = bool(m._write_lock and m._write_lock.locked())
            record.append(locked)
            assert locked, (
                "BUI-408 invariant violated: api_link_locg's auto-create "
                "branch committed while _write_lock was not held"
            )
            return super().commit()

    real_connect = db_module.sqlite3.connect

    def _connect_with_check(path_arg, *a, **kw):
        return real_connect(path_arg, *a, factory=_Checking, **kw)

    monkeypatch.setattr(db_module.sqlite3, "connect", _connect_with_check)

    r = api.post(
        "/api/bids/555000013/comics/locg",
        json={"locg_id": 1931245, "issue": "2"},
    )
    assert r.status_code == 200
    assert r.json()["issue"] == "2"
    assert r.json()["locg_id"] == 1931245
    assert record, "guard never observed a commit — test is vacuous"
    assert len(record) >= 2, (
        "expected multiple commits (upsert_comic/upsert_fmv self-commit "
        "internally, plus the block's own final commit) — too few observed "
        "to plausibly have exercised the auto-create branch"
    )
    assert all(record)


def test_locg_link_auto_create_uses_request_year_over_primary(api):
    """BUI-715: the lot-issue auto-create branch prefers a request-supplied
    `year` over the primary book's year — a lot's other issue isn't
    necessarily the same cover year as the primary, and the primary itself
    may still be yearless. Mirrors test_locg_link_auto_create_commits_under_
    write_lock's setup (issue '2' has no existing match, so it forces the
    auto-create branch)."""
    api.post("/api/bids", json={"item_id": "555000020", "max_bid": 30.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Daredevil #1 1993 VF", "555000020"))
    raw.commit()
    raw.close()
    api.post("/api/extract-comics")

    r = api.post(
        "/api/bids/555000020/comics/locg",
        json={"locg_id": 1931250, "issue": "2", "year": 1994},
    )
    assert r.status_code == 200
    assert r.json()["issue"] == "2"
    assert r.json()["year"] == 1994


def test_locg_link_auto_create_falls_back_to_primary_year_when_omitted(api):
    """Omitting `year` on the request preserves the pre-BUI-715 behavior:
    the auto-created issue inherits the primary book's year."""
    api.post("/api/bids", json={"item_id": "555000021", "max_bid": 30.0})
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Daredevil #1 1993 VF", "555000021"))
    raw.commit()
    raw.close()
    api.post("/api/extract-comics")

    r = api.post(
        "/api/bids/555000021/comics/locg",
        json={"locg_id": 1931251, "issue": "2"},
    )
    assert r.status_code == 200
    assert r.json()["issue"] == "2"
    assert r.json()["year"] == 1993  # inherited from the primary (Daredevil #1 1993)


def test_locg_link_unknown_item_returns_404(api):
    r = api.post("/api/bids/000000000/comics/locg", json={"locg_id": 12345})
    assert r.status_code == 404


def test_locg_link_no_primary_returns_409(api):
    api.post("/api/bids", json={"item_id": "555000011", "max_bid": 10.0})
    r = api.post("/api/bids/555000011/comics/locg", json={"locg_id": 12345})
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# POST /api/bids/{item_id}/link-fmv
# ---------------------------------------------------------------------------


def test_link_fmv_creates_junction_and_returns_linked(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "600000001", "max_bid": 50.0})
    # Create comic + fmv with a known locg_id
    api.post("/api/comics", json={
        "title": "Amazing Spider-Man", "issue": "300", "year": 1988,
        "grade": 9.2, "fmv_low": 800.0, "fmv_high": 1000.0, "locg_id": 77777,
    })

    r = api.post("/api/bids/600000001/link-fmv",
                 json={"locg_id": 77777, "grade": 9.2})
    assert r.status_code == 200
    body = r.json()
    assert body["item_id"] == "600000001"
    assert body["linked"] is True
    assert isinstance(body["fmv_id"], int)

    # Confirm /api/comics/snipes now shows enrichment for this bid
    snipes = api.get("/api/comics/snipes").json()
    row = next(s for s in snipes if s["item_id"] == "600000001")
    assert row["cond_grade"] == 9.2
    assert row["fmv_low"] == 800.0
    assert row["fmv_high"] == 1000.0


def test_extract_then_relink_valued_keeps_single_junction_and_fmv(api):
    """BUI-82 regression: extract-comics grade-only link, then a valued
    re-link of the same comic, must leave one junction with a non-null FMV.

    Before the fix the demoted grade-only junction lingered, so lot_count==2
    and the unpriced-lot guard blanked the dashboard FMV of a priced comic.
    """
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "600000099", "max_bid": 50.0})
    # eBay title carries a seller grade (VF -> 8.0): extract-comics makes a
    # grade-only stub fmv (low IS NULL) and links it primary.
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET ebay_title=? WHERE item_id=?",
                ("Amazing Spider-Man #300 1988 VF", "600000099"))
    raw.commit()
    raw.close()
    assert api.post("/api/extract-comics").status_code == 200

    # /comic:fmv prices the same comic at a different (photo) grade -> a new
    # valued fmv row -> the re-link that historically left a duplicate.
    r = api.post("/api/comics", json={
        "title": "Amazing Spider-Man", "issue": "300", "year": 1988,
        "grade": 9.2, "fmv_low": 800.0, "fmv_high": 1000.0,
    })
    comic_id = r.json()["id"]
    r = api.post("/api/bids/600000099/link-fmv",
                 json={"comic_id": comic_id, "grade": 9.2})
    assert r.status_code == 200

    row = next(s for s in api.get("/api/comics/snipes").json()
               if s["item_id"] == "600000099")
    assert row["lot_count"] == 1
    assert row["fmv_low"] == 800.0
    assert row["fmv_high"] == 1000.0
    assert row["cond_grade"] == 9.2


def test_link_fmv_unknown_item_returns_404(api):
    r = api.post("/api/bids/999999999/link-fmv",
                 json={"locg_id": 77777, "grade": 9.2})
    assert r.status_code == 404


def test_link_fmv_unknown_fmv_returns_404(api):
    api.post("/api/bids", json={"item_id": "600000002", "max_bid": 50.0})
    r = api.post("/api/bids/600000002/link-fmv",
                 json={"locg_id": 99999, "grade": 9.8})
    assert r.status_code == 404


def test_link_fmv_by_comic_id_skips_locg_lookup(api):
    """PER-143 strategy 1: comic_id+grade resolves without touching locg_id."""
    api.post("/api/bids", json={"item_id": "600000010", "max_bid": 50.0})
    # No locg_id set on the comic at all
    r = api.post("/api/comics", json={
        "title": "Hulk", "issue": "181", "year": 1974,
        "grade": 9.0, "fmv_low": 300.0, "fmv_high": 500.0,
    })
    comic_id = r.json()["id"]

    r = api.post(
        "/api/bids/600000010/link-fmv",
        json={"comic_id": comic_id, "grade": 9.0},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["linked"] is True
    assert isinstance(body["fmv_id"], int)

    # Sanity: dashboard now shows enrichment for this bid
    row = next(s for s in api.get("/api/comics/snipes").json()
               if s["item_id"] == "600000010")
    assert row["cond_grade"] == 9.0
    assert row["fmv_low"] == 300.0


def test_link_fmv_by_series_issue_grade_when_locg_id_null(api):
    """PER-143 strategy 3: series+issue+grade resolves when locg_id is NULL."""
    api.post("/api/bids", json={"item_id": "600000011", "max_bid": 50.0})
    # locg_id deliberately omitted — mirrors the post-fmv_runner reality
    api.post("/api/comics", json={
        "title": "Avengers", "issue": "10", "year": 1964,
        "grade": 5.0, "fmv_low": 200.0, "fmv_high": 300.0,
    })

    r = api.post(
        "/api/bids/600000011/link-fmv",
        json={"series": "Avengers", "issue": "10", "grade": 5.0},
    )
    assert r.status_code == 200
    assert r.json()["linked"] is True

    row = next(s for s in api.get("/api/comics/snipes").json()
               if s["item_id"] == "600000011")
    assert row["cond_grade"] == 5.0
    assert row["fmv_low"] == 200.0


def test_link_fmv_by_series_issue_grade_case_insensitive(api):
    """series matches case-insensitively — ALL-CAPS eBay titles should still link."""
    api.post("/api/bids", json={"item_id": "600000012", "max_bid": 50.0})
    api.post("/api/comics", json={
        "title": "Amazing Spider-Man", "issue": "300", "year": 1988,
        "grade": 9.2, "fmv_low": 800.0, "fmv_high": 1000.0,
    })

    r = api.post(
        "/api/bids/600000012/link-fmv",
        json={"series": "AMAZING SPIDER-MAN", "issue": "300", "grade": 9.2},
    )
    assert r.status_code == 200
    assert r.json()["linked"] is True


def test_link_fmv_by_series_issue_year_grade_disambiguates(api):
    """When year is supplied, only the (series, issue, year, grade) row matches."""
    api.post("/api/bids", json={"item_id": "600000013", "max_bid": 50.0})
    # Two volumes of the same series at the same grade
    api.post("/api/comics", json={
        "title": "X-Men", "issue": "1", "year": 1963,
        "grade": 8.0, "fmv_low": 5000.0, "fmv_high": 8000.0,
    })
    api.post("/api/comics", json={
        "title": "X-Men", "issue": "1", "year": 1991,
        "grade": 8.0, "fmv_low": 10.0, "fmv_high": 20.0,
    })

    r = api.post(
        "/api/bids/600000013/link-fmv",
        json={"series": "X-Men", "issue": "1", "year": 1991, "grade": 8.0},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["linked"] is True

    row = next(s for s in api.get("/api/comics/snipes").json()
               if s["item_id"] == "600000013")
    assert row["fmv_low"] == 10.0  # the 1991 volume, not 1963


def test_link_fmv_404_lists_attempted_strategies(api):
    """404 detail names every strategy actually attempted."""
    api.post("/api/bids", json={"item_id": "600000014", "max_bid": 50.0})
    r = api.post(
        "/api/bids/600000014/link-fmv",
        json={"comic_id": 99999, "locg_id": 88888,
              "series": "Nope", "issue": "1", "grade": 1.0},
    )
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert "comic_id=99999" in detail
    assert "locg_id=88888" in detail
    assert "series='Nope'" in detail


def test_link_fmv_with_year_promotes_yearless_comic(api):
    """BUI-715: a link-fmv call that supplies `year` promotes the matched
    book's still-yearless comics row in the same request, via upsert_comic's
    existing reconciliation — extending the yearless->yeared promotion
    precedent onto the link path instead of leaving a caller-known year
    stranded."""
    api.post("/api/bids", json={"item_id": "600000020", "max_bid": 50.0})
    r = api.post("/api/comics", json={
        "title": "Invincible", "issue": "2",
        "grade": 8.0, "fmv_low": 300.0, "fmv_high": 400.0,
    })
    comic_id = r.json()["id"]
    assert r.json()["year"] is None

    r1 = api.post("/api/bids/600000020/link-fmv",
                   json={"comic_id": comic_id, "grade": 8.0})
    assert r1.status_code == 200
    fmv_id_before = r1.json()["fmv_id"]

    # Year becomes known later; re-link supplies it.
    r2 = api.post("/api/bids/600000020/link-fmv",
                   json={"comic_id": comic_id, "grade": 8.0, "year": 2003})
    assert r2.status_code == 200
    assert r2.json()["fmv_id"] == fmv_id_before  # same fmv row, comic promoted in place

    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    comics = raw.execute(
        "SELECT id, year FROM comics WHERE title='Invincible' AND issue='2'"
    ).fetchall()
    raw.close()
    assert [dict(c) for c in comics] == [{"id": comic_id, "year": 2003}]


def test_link_fmv_year_merges_yearless_into_preexisting_yeared_sibling(api):
    """BUI-715 data-integrity case: if a genuinely separate yeared sibling
    already exists for the same (title, issue) when link-fmv learns the
    year, promotion must MERGE into it (fmv/bid_fmvs reparented, yearless
    row deleted) rather than leaving two comics rows / a duplicate fmv link
    — the BUI-579/581 duplicate-identity hazard this ticket closes."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "600000021", "max_bid": 50.0})
    r = api.post("/api/comics", json={
        "title": "Invincible", "issue": "7",
        "grade": 8.5, "fmv_low": 200.0, "fmv_high": 260.0,
    })
    yearless_comic_id = r.json()["id"]
    api.post("/api/bids/600000021/link-fmv",
              json={"comic_id": yearless_comic_id, "grade": 8.5})

    # A genuinely separate yeared sibling for the same book, seeded directly
    # (simulating pre-existing/legacy data — upsert_comic itself would never
    # create this pair going forward).
    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO comics (title, issue, year) VALUES ('Invincible', '7', 2004)"
    )
    raw.commit()
    yeared_comic_id = raw.execute(
        "SELECT id FROM comics WHERE title='Invincible' AND issue='7' AND year=2004"
    ).fetchone()[0]
    raw.close()

    r2 = api.post("/api/bids/600000021/link-fmv",
                   json={"comic_id": yearless_comic_id, "grade": 8.5, "year": 2004})
    assert r2.status_code == 200
    new_fmv_id = r2.json()["fmv_id"]

    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    remaining = raw.execute(
        "SELECT id, year FROM comics WHERE title='Invincible' AND issue='7'"
    ).fetchall()
    assert [dict(c) for c in remaining] == [{"id": yeared_comic_id, "year": 2004}]
    fmv_row = raw.execute("SELECT comic_id FROM fmv WHERE id=?", (new_fmv_id,)).fetchone()
    assert fmv_row["comic_id"] == yeared_comic_id
    bf = raw.execute(
        "SELECT bf.fmv_id FROM bid_fmvs bf JOIN bids b ON b.id=bf.bid_id "
        "WHERE b.item_id='600000021'"
    ).fetchone()
    assert bf["fmv_id"] == new_fmv_id, "bid_fmvs must be reparented onto the surviving fmv row"
    raw.close()


def test_link_fmv_without_year_does_not_touch_yearless_comic(api):
    """No `year` on the request must leave a yearless match yearless —
    promotion is opt-in, triggered only when the caller actually supplies a
    year."""
    api.post("/api/bids", json={"item_id": "600000022", "max_bid": 50.0})
    r = api.post("/api/comics", json={
        "title": "Invincible", "issue": "10",
        "grade": 8.0, "fmv_low": 250.0, "fmv_high": 320.0,
    })
    comic_id = r.json()["id"]

    r2 = api.post("/api/bids/600000022/link-fmv",
                   json={"comic_id": comic_id, "grade": 8.0})
    assert r2.status_code == 200

    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    row = raw.execute("SELECT year FROM comics WHERE id=?", (comic_id,)).fetchone()
    raw.close()
    assert row[0] is None


# ---------------------------------------------------------------------------
# POST /api/comics/backfill-year
# ---------------------------------------------------------------------------


def test_backfill_year_dry_run_resolves_without_writing(api, monkeypatch):
    """BUI-715: dry_run (default) reports what would be written without
    mutating the DB — mirrors /api/sweep-orphans' dry_run convention."""
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    api.post("/api/bids", json={"item_id": "700000001", "max_bid": 50.0})
    r = api.post("/api/comics", json={
        "title": "Invincible", "issue": "13",
        "grade": 8.0, "fmv_low": 200.0, "fmv_high": 260.0,
    })
    comic_id = r.json()["id"]
    api.post("/api/bids/700000001/link-fmv", json={"comic_id": comic_id, "grade": 8.0})

    monkeypatch.setattr(
        routes, "resolve_year_and_locg",
        lambda series, issue, **_kw: LocgResolution(year=2005, locg_id=555, locg_variant_id=None),
    )

    r = api.post("/api/comics/backfill-year")  # dry_run defaults True
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)
    assert entry["resolved"] is True
    assert entry["year"] == 2005

    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    row = raw.execute("SELECT year FROM comics WHERE id=?", (comic_id,)).fetchone()
    raw.close()
    assert row[0] is None, "dry_run must not write"


def test_backfill_year_commits_and_reports_resolved_count(api, monkeypatch):
    """dry_run=false writes the resolved year through upsert_comic (the same
    single `db` connection every overlay write uses)."""
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    api.post("/api/bids", json={"item_id": "700000002", "max_bid": 50.0})
    r = api.post("/api/comics", json={
        "title": "Invincible", "issue": "31",
        "grade": 8.5, "fmv_low": 100.0, "fmv_high": 150.0,
    })
    comic_id = r.json()["id"]
    api.post("/api/bids/700000002/link-fmv", json={"comic_id": comic_id, "grade": 8.5})

    monkeypatch.setattr(
        routes, "resolve_year_and_locg",
        lambda series, issue, **_kw: LocgResolution(year=2009, locg_id=None, locg_variant_id=None),
    )

    r = api.post("/api/comics/backfill-year", params={"dry_run": "false"})
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is False
    assert body["resolved"] >= 1

    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    row = raw.execute("SELECT year FROM comics WHERE id=?", (comic_id,)).fetchone()
    raw.close()
    assert row[0] == 2009


def test_backfill_year_unresolved_is_reported_not_silently_dropped(api, monkeypatch):
    """A book the LOCG fallback can't resolve is reported as resolved=false,
    not silently skipped from the response."""
    from gixen_overlay import routes

    api.post("/api/bids", json={"item_id": "700000003", "max_bid": 50.0})
    r = api.post("/api/comics", json={
        "title": "Some Obscure Book", "issue": "1",
        "grade": 9.0, "fmv_low": 10.0, "fmv_high": 15.0,
    })
    comic_id = r.json()["id"]
    api.post("/api/bids/700000003/link-fmv", json={"comic_id": comic_id, "grade": 9.0})

    monkeypatch.setattr(routes, "resolve_year_and_locg", lambda *_a, **_kw: None)

    r = api.post("/api/comics/backfill-year")
    assert r.status_code == 200
    body = r.json()
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)
    assert entry["resolved"] is False
    assert "year" not in entry


# ---------------------------------------------------------------------------
# BUI-788: a throttled row must be distinguishable from an unresolvable one.
#
# Before this, `unresolved` was one undifferentiated number and every entry
# read as "Metron doesn't know this book". That understated what a re-run
# would recover — BUI-773's 90-row residual looked fully structural when 5 of
# the 90 resolved on the first retry.
# ---------------------------------------------------------------------------

def _resolver_failing_with(reason, retryable):
    """A resolver double that fails the way locg_lookup would for `reason`."""
    def fake(series, issue, *, outcome=None, **_kw):
        if outcome is not None:
            outcome["reason"] = reason
            outcome["retryable"] = retryable
        return None
    return fake


def _linked_yearless_comic(api, item_id, title):
    api.post("/api/bids", json={"item_id": item_id, "max_bid": 20.0})
    r = api.post("/api/comics", json={
        "title": title, "issue": "1", "grade": 8.0, "fmv_low": 10.0, "fmv_high": 15.0,
    })
    comic_id = r.json()["id"]
    api.post(f"/api/bids/{item_id}/link-fmv", json={"comic_id": comic_id, "grade": 8.0})
    return comic_id


def test_backfill_year_throttled_row_is_reported_as_retryable(api, monkeypatch):
    from gixen_overlay import routes

    comic_id = _linked_yearless_comic(api, "700000031", "Throttled Book")
    monkeypatch.setattr(
        routes, "resolve_year_and_locg", _resolver_failing_with("throttled", True)
    )

    body = api.post("/api/comics/backfill-year").json()
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)

    assert entry["resolved"] is False
    assert entry["reason"] == "throttled"
    assert entry["retryable"] is True
    assert body["unresolved_by_reason"]["throttled"] == 1
    assert body["retryable_unresolved"] == 1


def test_backfill_year_unresolvable_row_is_not_retryable(api, monkeypatch):
    """The contrast case: same `resolved: false`, opposite retry advice."""
    from gixen_overlay import routes

    comic_id = _linked_yearless_comic(api, "700000032", "Unknown Book")
    monkeypatch.setattr(
        routes, "resolve_year_and_locg", _resolver_failing_with("unresolvable", False)
    )

    body = api.post("/api/comics/backfill-year").json()
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)

    assert entry["reason"] == "unresolvable"
    assert entry["retryable"] is False
    assert body["retryable_unresolved"] == 0
    assert "throttled" not in body["unresolved_by_reason"]


def test_backfill_year_unlabelled_failure_defaults_to_retryable(api, monkeypatch):
    """A resolver that returns a bare None (an older double, or a caller that
    doesn't populate the out-param) must not be filed as unresolvable —
    assuming terminal on no evidence is exactly the BUI-788 defect."""
    from gixen_overlay import routes

    comic_id = _linked_yearless_comic(api, "700000033", "Silent Failure Book")
    monkeypatch.setattr(routes, "resolve_year_and_locg", lambda *_a, **_kw: None)

    body = api.post("/api/comics/backfill-year").json()
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)

    assert entry["reason"] == "cli_error"
    assert entry["retryable"] is True


def test_backfill_year_reason_counts_account_for_every_unresolved_row(api, monkeypatch):
    """`unresolved_by_reason` must sum to `unresolved` — otherwise the split
    quietly loses rows and the roll-up is less trustworthy than the plain
    count it replaces. Mixes all three unresolved shapes: a throttle, a
    terminal miss, and a PER-104 guard skip (Metron answered; the WRITE was
    refused), which is unresolved for a third reason entirely.
    """
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    # A yeared sibling at a DIFFERENT year, to fire upsert_comic's guard.
    conn = sqlite3.connect(os.environ["DB_PATH"])
    conn.execute(
        "INSERT INTO comics (title, issue, year) VALUES (?, ?, ?)", ("Guarded Twin", "1", 1968)
    )
    cur = conn.execute(
        "INSERT INTO comics (title, issue, year) VALUES (?, ?, NULL)", ("Guarded Twin", "1")
    )
    guarded_id = cur.lastrowid
    conn.execute(
        "INSERT INTO fmv (comic_id, grade, low, high) VALUES (?, ?, ?, ?)",
        (guarded_id, 9.0, 50.0, 70.0),
    )
    conn.commit()
    conn.close()
    api.post("/api/bids", json={"item_id": "700000034", "max_bid": 50.0})
    api.post("/api/bids/700000034/link-fmv", json={"comic_id": guarded_id, "grade": 9.0})

    throttled_id = _linked_yearless_comic(api, "700000035", "Throttled Twin")
    missing_id = _linked_yearless_comic(api, "700000036", "Missing Twin")

    def fake(series, issue, *, outcome=None, **_kw):
        if series == "Guarded Twin":
            return LocgResolution(year=1999)  # resolves, then the guard refuses
        reason = "throttled" if series == "Throttled Twin" else "unresolvable"
        if outcome is not None:
            outcome["reason"] = reason
            outcome["retryable"] = reason == "throttled"
        return None

    monkeypatch.setattr(routes, "resolve_year_and_locg", fake)

    body = api.post("/api/comics/backfill-year", params={"dry_run": "false"}).json()

    assert sum(body["unresolved_by_reason"].values()) == body["unresolved"]
    assert body["unresolved_by_reason"]["throttled"] == 1
    assert body["unresolved_by_reason"]["unresolvable"] == 1
    assert body["unresolved_by_reason"]["yeared_sibling_conflict"] == 1
    # Only the throttled row is worth a re-run: the guard refuses the same
    # write every time, and Metron's "no" does not change on retry.
    assert body["retryable_unresolved"] == 1

    guard_entry = next(e for e in body["results"] if e["comic_id"] == guarded_id)
    assert guard_entry["skipped"] == "yeared_sibling_conflict"
    assert guard_entry["reason"] == "yeared_sibling_conflict"
    assert guard_entry["retryable"] is False
    assert {throttled_id, missing_id} <= {e["comic_id"] for e in body["results"]}


def test_backfill_year_throttled_row_still_advances_next_offset(api, monkeypatch):
    """A throttled row does NOT write, so it stays in the `year IS NULL`
    population and must keep counting toward `unresolved` — which is what
    `next_offset` advances by in a real run (BUI-721). Classifying it must not
    tempt anyone into excluding it from that count: doing so pins next_offset
    and the caller re-scans the same throttled head forever.
    """
    from gixen_overlay import routes

    ids = [
        _linked_yearless_comic(api, "700000037", "Throttled Page A"),
        _linked_yearless_comic(api, "700000038", "Throttled Page B"),
    ]
    monkeypatch.setattr(
        routes, "resolve_year_and_locg", _resolver_failing_with("throttled", True)
    )

    seen = []
    offset = 0
    for _ in range(6):
        body = api.post(
            "/api/comics/backfill-year", params={"limit": 1, "offset": offset, "dry_run": "false"}
        ).json()
        if body["scanned"] == 0:
            break
        assert body["next_offset"] == offset + body["unresolved"] == offset + 1
        seen.extend(e["comic_id"] for e in body["results"])
        offset = body["next_offset"]
    else:
        pytest.fail("throttled rows stalled the paging sequence")

    assert sorted(cid for cid in seen if cid in ids) == sorted(ids)


def test_backfill_year_active_only_excludes_unlinked_comics(api, monkeypatch):
    """active_only=True (the default) scopes to comics with at least one
    bid_fmvs link — a NULL-year row with no bid history is out of scope."""
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    # Yearless comic created but never linked to any bid.
    r = api.post("/api/comics", json={"title": "Unlinked Book", "issue": "1"})
    unlinked_id = r.json()["id"]

    calls = []
    monkeypatch.setattr(
        routes, "resolve_year_and_locg",
        lambda series, issue, **_kw: calls.append((series, issue))
        or LocgResolution(year=1999, locg_id=None, locg_variant_id=None),
    )

    r = api.post("/api/comics/backfill-year")
    assert r.status_code == 200
    body = r.json()
    assert all(e["comic_id"] != unlinked_id for e in body["results"])

    r2 = api.post("/api/comics/backfill-year", params={"active_only": "false"})
    body2 = r2.json()
    assert any(e["comic_id"] == unlinked_id for e in body2["results"])


def test_backfill_year_guard_skip_reports_unresolved_not_resolved(api, monkeypatch):
    """BUI-721: when upsert_comic's PER-104 guard refuses a yearless
    promotion (a yeared sibling exists at a *different* year), the endpoint
    must not report `resolved: true` for a row whose `year` column stayed
    NULL. This is the exact Hulk Annual #1 (comic 328) incident from BUI-715's
    production run — docs/solutions/conventions/
    an-endpoint-success-report-is-not-a-write.md.

    Going through `POST /api/comics` for both rows would let `upsert_comic`
    auto-reconcile them into one row (there'd be no split to guard) — the
    guard only fires on a *pre-existing* split state, so this seeds it
    directly via SQL, the same way the DB-layer PER-104 test does."""
    conn = sqlite3.connect(os.environ["DB_PATH"])
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT INTO comics (title, issue, year) VALUES (?, ?, ?)",
        ("Guarded Book", "1", 1968),
    )
    cur = conn.execute(
        "INSERT INTO comics (title, issue, year) VALUES (?, ?, NULL)",
        ("Guarded Book", "1"),
    )
    comic_id = cur.lastrowid
    conn.execute(
        "INSERT INTO fmv (comic_id, grade, low, high) VALUES (?, ?, ?, ?)",
        (comic_id, 9.0, 50.0, 70.0),
    )
    conn.commit()
    conn.close()

    # Link the yearless row to a bid via the API (active_only scope requires
    # a bid_fmvs link) — resolves onto the fmv row just inserted via comic_id.
    api.post("/api/bids", json={"item_id": "700000004", "max_bid": 50.0})
    api.post("/api/bids/700000004/link-fmv", json={"comic_id": comic_id, "grade": 9.0})

    # Metron resolves to a DIFFERENT year (1999) than the existing yeared
    # sibling (1968) — this is what fires the PER-104 guard.
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    monkeypatch.setattr(
        routes, "resolve_year_and_locg",
        lambda series, issue, **_kw: LocgResolution(year=1999, locg_id=None, locg_variant_id=None),
    )

    r = api.post("/api/comics/backfill-year", params={"dry_run": "false"})
    assert r.status_code == 200
    body = r.json()
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)

    assert entry["resolved"] is False
    assert entry["skipped"] == "yeared_sibling_conflict"
    # The report still surfaces the year Metron returned, for diagnosis —
    # just not as a claim that it was written.
    assert entry["year"] == 1999

    # The top-level resolved_count must not have counted this row (the
    # over-counting half of the original defect).
    assert body["resolved"] == 0
    assert body["unresolved"] == 1

    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    row = raw.execute("SELECT year FROM comics WHERE id=?", (comic_id,)).fetchone()
    raw.close()
    assert row[0] is None, "PER-104 guard must leave the yearless row unwritten"


def _seed_curated_conflict() -> tuple[int, int]:
    """X #1 (1963) hand cap 400 beside X #1 (no year) hand cap 250."""
    conn = sqlite3.connect(os.environ["DB_PATH"])
    ids = []
    for year, cap in ((1963, 400), (None, 250)):
        comic_id = conn.execute(
            "INSERT INTO comics (title, issue, year) VALUES ('X', '1', ?)",
            (year,)).lastrowid
        conn.execute(
            "INSERT INTO fmv (comic_id, grade, flag_reason, pricing_basis, "
            "ceiling_cap, provenance) VALUES (?, 9.0, 'too_wide', 'ceiling', "
            "?, 'hand')", (comic_id, cap))
        ids.append(comic_id)
    conn.commit()
    conn.close()
    return ids[0], ids[1]


@pytest.mark.parametrize("dry_run", ["false", "true"])
def test_backfill_year_pages_to_the_end_past_a_curated_conflict(
    api, monkeypatch, dry_run
):
    """BUI-1572: a refused merge is unresolved, so paging terminates."""
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    _, yearless = _seed_curated_conflict()
    monkeypatch.setattr(
        routes, "resolve_year_and_locg",
        lambda *_a, **_kw: LocgResolution(year=1963, locg_id=None, locg_variant_id=None),
    )

    offset, pages = 0, []
    for _ in range(3):
        body = api.post("/api/comics/backfill-year", params={
            "dry_run": dry_run, "active_only": "false", "offset": offset}).json()
        pages.append(body)
        offset = body["next_offset"]
        if body["scanned"] == 0:
            break

    assert [p["scanned"] for p in pages] == [1, 0]
    (entry,) = pages[0]["results"]
    assert entry["comic_id"] == yearless
    if dry_run == "false":
        # A dry run never calls upsert_comic, so it predicts no merge or skip.
        assert entry["resolved"] is False
        assert entry["skipped"] == entry["reason"] == "curated_price_conflict"
        assert "merged" not in entry


def test_link_fmv_keeps_the_resolved_row_when_the_merge_is_refused(api):
    """BUI-1572: the bid must not move to the other curated price."""
    _, yearless = _seed_curated_conflict()
    conn = sqlite3.connect(os.environ["DB_PATH"])
    wanted = conn.execute(
        "SELECT id FROM fmv WHERE comic_id=?", (yearless,)).fetchone()[0]
    conn.close()
    api.post("/api/bids", json={"item_id": "700000005", "max_bid": 50.0})

    r = api.post("/api/bids/700000005/link-fmv",
                 json={"comic_id": yearless, "grade": 9.0, "year": 1963})

    assert r.status_code == 200, r.text
    assert r.json()["fmv_id"] == wanted


def test_backfill_year_offset_pages_past_unresolvable_head(api, monkeypatch):
    """BUI-721: the scan has no OFFSET, so unresolved rows re-occupy the head
    of every subsequent scan — a repeated small-limit run over an
    unresolvable head must still terminate with full coverage instead of
    stalling. Threading each response's `next_offset` into the next call's
    `offset` must visit every in-scope row exactly once."""
    from gixen_overlay import routes

    comic_ids = []
    for i, item_id in enumerate(["700000005", "700000006", "700000007"]):
        api.post("/api/bids", json={"item_id": item_id, "max_bid": 20.0})
        r = api.post("/api/comics", json={
            "title": f"Unresolvable Book {i}", "issue": "1",
            "grade": 8.0, "fmv_low": 10.0, "fmv_high": 15.0,
        })
        comic_id = r.json()["id"]
        comic_ids.append(comic_id)
        api.post(f"/api/bids/{item_id}/link-fmv", json={"comic_id": comic_id, "grade": 8.0})

    # Every row is permanently unresolvable — models the BUI-715 stall case.
    monkeypatch.setattr(routes, "resolve_year_and_locg", lambda *_a, **_kw: None)

    seen: list[int] = []
    offset = 0
    for _ in range(10):  # generous bound; a real stall would exceed this
        r = api.post(
            "/api/comics/backfill-year", params={"limit": 2, "offset": offset}
        )
        assert r.status_code == 200
        body = r.json()
        if body["scanned"] == 0:
            break
        seen.extend(e["comic_id"] for e in body["results"])
        offset = body["next_offset"]
    else:
        pytest.fail("backfill-year did not terminate within 10 rounds — offset paging is stuck")

    # Every in-scope comic was visited exactly once — no duplicate re-scan of
    # the stuck head, no row skipped over.
    assert sorted(cid for cid in seen if cid in comic_ids) == sorted(comic_ids)
    assert len(seen) == len(comic_ids)


def test_backfill_year_dry_run_paging_terminates(api, monkeypatch):
    """BUI-721: `next_offset` must advance by the whole page in a dry run.

    The paging recurrence `next_offset = offset + unresolved` is only correct
    when a resolved row LEAVES the `year IS NULL` population — i.e. when it was
    written. A dry run writes nothing, so every scanned row stays. Advancing by
    the unresolved count alone re-scans the resolvable ones, and when a whole
    page resolves it advances by ZERO: the caller loops forever, spending a
    Metron call per row per round. That is the same stall BUI-721 exists to
    fix, and `dry_run=True` is this endpoint's default, so it sits on the
    default path rather than in a corner.
    """
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    comic_ids = []
    for i, item_id in enumerate(["700000021", "700000022", "700000023", "700000024"]):
        api.post("/api/bids", json={"item_id": item_id, "max_bid": 20.0})
        r = api.post("/api/comics", json={
            "title": f"Resolvable Book {i}", "issue": "1",
            "grade": 8.0, "fmv_low": 10.0, "fmv_high": 15.0,
        })
        comic_id = r.json()["id"]
        comic_ids.append(comic_id)
        api.post(f"/api/bids/{item_id}/link-fmv", json={"comic_id": comic_id, "grade": 8.0})

    # Every row resolves — the case that pins next_offset at 0.
    monkeypatch.setattr(
        routes, "resolve_year_and_locg",
        lambda series, issue, **_kw: LocgResolution(year=1999, locg_id=None, locg_variant_id=None),
    )

    seen: list[int] = []
    offset = 0
    for _ in range(10):
        r = api.post("/api/comics/backfill-year",
                     params={"limit": 2, "offset": offset, "dry_run": "true"})
        assert r.status_code == 200
        body = r.json()
        if body["scanned"] == 0:
            break
        seen.extend(e["comic_id"] for e in body["results"])
        offset = body["next_offset"]
    else:
        pytest.fail(
            "dry-run backfill-year did not terminate within 10 rounds — "
            "next_offset does not advance when a page fully resolves"
        )

    # Each in-scope row previewed exactly once: no re-scan, none skipped.
    assert sorted(cid for cid in seen if cid in comic_ids) == sorted(comic_ids)
    assert len(seen) == len(comic_ids)


# ---------------------------------------------------------------------------
# BUI-912: the Metron shell-out must not block the event loop.
#
# `resolve_year_and_locg` is a subprocess with a 30s budget. Called straight
# from this async handler it froze the comics server's single event loop for
# `limit * 30s` — at limit=3 the `comics-api` health gate reported "server is
# not responding" for ~90s and a 90-row pass was ~45 minutes of stall. The
# resolution now runs on a worker thread; every DB read/write stays on the loop
# thread (app.state.db is opened with the default check_same_thread=True).
# ---------------------------------------------------------------------------


def _slow_resolver(delay, calls=None, started=None):
    """A resolver double that blocks `delay` seconds like the real subprocess."""
    def fake(series, issue, *, outcome=None, **_kw):
        if calls is not None:
            calls.append(series)
        if started is not None:
            started.set()
        time.sleep(delay)
        if outcome is not None:
            outcome["reason"] = "unresolvable"
            outcome["retryable"] = False
        return None
    return fake


def test_backfill_year_resolution_runs_off_the_loop_thread(api, monkeypatch):
    """BUI-912: the blocking shell-out runs on a worker thread, while the DB
    write stays on the loop thread.

    Both idents are captured inside the SAME request: `upsert_comic` runs
    wherever the handler body runs (the loop thread — `app.state.db` is a
    sqlite3 connection with check_same_thread=True and would raise
    ProgrammingError anywhere else), and the resolver records its own. A
    direct call would make the two identical.
    """
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    comic_id = _linked_yearless_comic(api, "700000051", "Offloaded Book")
    idents: dict[str, int | None] = {"resolver": None, "write": None}

    def resolver(series, issue, **_kw):
        idents["resolver"] = threading.get_ident()
        return LocgResolution(year=1994)

    real_upsert = routes.upsert_comic

    def spy_upsert(*a, **kw):
        idents["write"] = threading.get_ident()
        return real_upsert(*a, **kw)

    monkeypatch.setattr(routes, "resolve_year_and_locg", resolver)
    monkeypatch.setattr(routes, "upsert_comic", spy_upsert)

    body = api.post("/api/comics/backfill-year", params={"dry_run": "false"}).json()
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)

    assert entry["resolved"] is True, "the offloaded resolution must still land"
    assert idents["resolver"] is not None and idents["write"] is not None
    assert idents["resolver"] != idents["write"], (
        "resolve_year_and_locg ran on the same thread as the DB write — it is "
        "still blocking the event loop"
    )


def test_backfill_year_slow_resolution_keeps_health_responsive(api, monkeypatch):
    """BUI-912's own Done-when, in miniature: `/health` must answer while a
    pass is resolving.

    The TestClient's blocking portal is shared across threads inside its
    context manager, so the backfill request and the `/health` request land on
    the SAME event loop — which is what makes this a real test of yielding
    rather than two independent loops.
    """
    from gixen_overlay import routes

    for i, item_id in enumerate(["700000061", "700000062", "700000063"]):
        _linked_yearless_comic(api, item_id, f"Slow Book {i}")

    started = threading.Event()
    # 3 rows x 0.4s: if the handler does not yield, /health cannot answer for
    # ~1.2s. Measured against a 0.4s ceiling, that is a 3x separation.
    monkeypatch.setattr(
        routes, "resolve_year_and_locg", _slow_resolver(0.4, started=started)
    )

    out: dict[str, object] = {}

    def run_pass():
        out["body"] = api.post("/api/comics/backfill-year").json()

    worker = threading.Thread(target=run_pass, daemon=True)
    worker.start()
    try:
        assert started.wait(10), "the resolver never ran"
        t0 = time.monotonic()
        health = api.get("/health")
        elapsed = time.monotonic() - t0
    finally:
        worker.join(30)

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert elapsed < 0.4, (
        f"/health took {elapsed:.2f}s while backfill-year was resolving — the "
        "event loop is still blocked by the shell-out"
    )
    assert out["body"]["scanned"] == 3, "the pass must still complete normally"


def test_backfill_year_refuses_an_overlapping_pass(api, monkeypatch):
    """BUI-912: offloading the shell-out is what makes two concurrent passes
    possible (the handler used to contain no await at all). Two passes at the
    same offset would double-spend Metron's ~20 req/min budget and each
    compute a next_offset the other invalidates, so the second is refused with
    409 rather than queued — a caller whose curl timed out must learn the pass
    is still running, not silently start a duplicate."""
    from gixen_overlay import routes

    _linked_yearless_comic(api, "700000071", "Busy Book")
    started = threading.Event()
    calls: list[str] = []
    monkeypatch.setattr(
        routes,
        "resolve_year_and_locg",
        _slow_resolver(0.5, calls=calls, started=started),
    )

    out: dict[str, object] = {}

    def run_pass():
        out["response"] = api.post("/api/comics/backfill-year")

    worker = threading.Thread(target=run_pass, daemon=True)
    worker.start()
    try:
        assert started.wait(10), "the resolver never ran"
        overlap = api.post("/api/comics/backfill-year")
    finally:
        worker.join(30)

    assert overlap.status_code == 409
    assert "already running" in overlap.json()["detail"]
    assert out["response"].status_code == 200, "the in-flight pass must still finish"
    assert len(calls) == 1, "the refused pass must not have spent a Metron lookup"
    # The lock is released on the way out, so the next pass is accepted.
    assert api.post("/api/comics/backfill-year").status_code == 200


# ---------------------------------------------------------------------------
# BUI-914: absent Metron credentials are an operator config error, not an
# unresolvable population.
#
# Per row `credentials` is the right verdict. In aggregate it reads as "Metron
# genuinely cannot resolve these books", with nothing saying which of the two
# you are looking at — so the endpoint says it once at the top and stops,
# instead of spending up to 30s a row to reprint the same verdict.
# ---------------------------------------------------------------------------


def test_backfill_year_reports_missing_metron_credentials(api, monkeypatch):
    from gixen_overlay import routes

    comic_id = _linked_yearless_comic(api, "700000081", "Credentialless Book")
    monkeypatch.setattr(
        routes, "resolve_year_and_locg", _resolver_failing_with("credentials", False)
    )

    body = api.post("/api/comics/backfill-year").json()

    assert body["metron_credentials_missing"] is True
    assert "METRON_USERNAME" in body["metron_credentials_message"]
    # The per-row verdict is unchanged — the new field is additive.
    entry = next(e for e in body["results"] if e["comic_id"] == comic_id)
    assert entry["reason"] == "credentials"
    assert entry["retryable"] is False
    assert body["unresolved_by_reason"]["credentials"] == 1


def test_backfill_year_healthy_pass_reports_credentials_present(api, monkeypatch):
    """The flag is present and false on a healthy pass, so a caller can gate on
    it unconditionally instead of probing for the key."""
    from gixen_overlay import routes
    from gixen_overlay.locg_lookup import LocgResolution

    _linked_yearless_comic(api, "700000082", "Fine Book")
    monkeypatch.setattr(
        routes, "resolve_year_and_locg", lambda series, issue, **_kw: LocgResolution(year=1977)
    )

    body = api.post("/api/comics/backfill-year").json()

    assert body["metron_credentials_missing"] is False
    assert body["metron_credentials_message"] is None


@pytest.mark.parametrize("dry_run", ["true", "false"])
def test_backfill_year_credentials_verdict_halts_the_pass(api, monkeypatch, dry_run):
    """BUI-914: stop at the first `credentials` row. Every later row would
    spend a subprocess and up to 30s to report the same non-retryable verdict.

    `scanned` must then count the rows actually attempted and `next_offset`
    advance only by those — both modes, since a pass halted at row 1 leaves
    rows 2..N unscanned and still at the head of the population (BUI-721: the
    per-mode arithmetic is unchanged, it just keys off attempted, not the page).
    """
    from gixen_overlay import routes

    for i, item_id in enumerate(["700000091", "700000092", "700000093"]):
        _linked_yearless_comic(api, item_id, f"Credentialless Book {i}")

    calls: list[str] = []

    def resolver(series, issue, *, outcome=None, **_kw):
        calls.append(series)
        if outcome is not None:
            outcome["reason"] = "credentials"
            outcome["retryable"] = False
        return None

    monkeypatch.setattr(routes, "resolve_year_and_locg", resolver)

    body = api.post(
        "/api/comics/backfill-year",
        params={"limit": 3, "offset": 0, "dry_run": dry_run},
    ).json()

    assert len(calls) == 1, f"burned {len(calls)} lookups on a server with no credentials"
    assert body["scanned"] == 1
    assert body["unresolved"] == 1
    assert len(body["results"]) == 1
    assert body["next_offset"] == 1, "must not page past the rows it never scanned"
    assert body["metron_credentials_missing"] is True


def test_backfill_year_credentials_signal_is_logged_once(api, monkeypatch, caplog):
    """One `logger.error`, not one per row — the signal is the point."""
    from gixen_overlay import routes

    for i, item_id in enumerate(["700000101", "700000102"]):
        _linked_yearless_comic(api, item_id, f"Unlogged Book {i}")
    monkeypatch.setattr(
        routes, "resolve_year_and_locg", _resolver_failing_with("credentials", False)
    )

    with caplog.at_level(logging.ERROR, logger="gixen_overlay.routes"):
        api.post("/api/comics/backfill-year", params={"limit": 2})

    credential_errors = [
        r for r in caplog.records
        if r.levelno == logging.ERROR and "credentials" in r.getMessage()
    ]
    assert len(credential_errors) == 1, [r.getMessage() for r in credential_errors]
    assert "METRON_USERNAME" in credential_errors[0].getMessage()


# ---------------------------------------------------------------------------
# GET /api/dashboard-tabs
# ---------------------------------------------------------------------------


def test_dashboard_tabs_returns_comics_tab(api):
    r = api.get("/api/dashboard-tabs")
    assert r.status_code == 200
    tabs = r.json()
    assert isinstance(tabs, list)
    assert tabs == [
        {"label": "comics", "path": "/comics"},
        {"label": "hunt list", "path": "/comics/hunt-list"},  # BUI-1420
    ]


# ---------------------------------------------------------------------------
# GET /api/comics/snipes  +  GET /api/comics/history
# ---------------------------------------------------------------------------


def _set_bid_fields(db_path, item_id, **fields):
    """Patch arbitrary bids columns by item_id."""
    raw = sqlite3.connect(db_path)
    try:
        sets = ", ".join(f"{k}=?" for k in fields)
        raw.execute(f"UPDATE bids SET {sets} WHERE item_id=?",
                    (*fields.values(), item_id))
        raw.commit()
    finally:
        raw.close()


def _link_comic(db_path, item_id, *, title, issue, year, grade,
                fmv_low=None, fmv_high=None, is_primary=True, flag_reason=None,
                ungraded_anchor=None, ungraded_anchor_n=None,
                ceiling_cap=None):
    """Create a comic + fmv row and link it to a bid via bid_fmvs."""
    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    try:
        raw.execute(
            "INSERT OR IGNORE INTO comics (title, issue, year) VALUES (?, ?, ?)",
            (title, issue, year),
        )
        cid = raw.execute(
            "SELECT id FROM comics WHERE title=? AND issue=? AND year=?",
            (title, issue, year),
        ).fetchone()["id"]
        raw.execute(
            "INSERT OR REPLACE INTO fmv "
            "(comic_id, grade, low, high, flag_reason, ungraded_anchor, ungraded_anchor_n,"
            " ceiling_cap, pricing_basis) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, grade, fmv_low, fmv_high, flag_reason,
             ungraded_anchor, ungraded_anchor_n, ceiling_cap,
             "ceiling" if ceiling_cap is not None else None),
        )
        fid = raw.execute(
            "SELECT id FROM fmv WHERE comic_id=? AND grade=?", (cid, grade)
        ).fetchone()["id"]
        bid = raw.execute(
            "SELECT id FROM bids WHERE item_id=?", (item_id,)
        ).fetchone()
        if is_primary:
            raw.execute("UPDATE bid_fmvs SET is_primary=0 WHERE bid_id=?", (bid["id"],))
            raw.execute("UPDATE bids SET fmv_id=? WHERE id=?", (fid, bid["id"]))
        raw.execute(
            "INSERT OR REPLACE INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, ?)",
            (bid["id"], fid, 1 if is_primary else 0),
        )
        raw.commit()
    finally:
        raw.close()


# --- /api/comics/snipes ---


def test_comics_snipes_empty_on_fresh_db(api):
    r = api.get("/api/comics/snipes")
    assert r.status_code == 200
    assert r.json() == []


def test_comics_snipes_single_linked_comic_returns_full_enrichment(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000001", "max_bid": 125.0})
    _set_bid_fields(db_path, "100000001",
                    cached_current_bid="120.00 USD",
                    auction_end_at="2099-01-01T00:00:00+00:00")
    _link_comic(db_path, "100000001",
                title="Amazing Spider-Man", issue="300", year=1988,
                grade=9.4, fmv_low=100.0, fmv_high=200.0)

    r = api.get("/api/comics/snipes")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1
    row = rows[0]
    assert row["item_id"] == "100000001"
    assert row["cond_grade"] == 9.4
    assert row["cond_extra_count"] == 0
    assert row["fmv_low"] == 100.0
    assert row["fmv_high"] == 200.0
    assert row["lot_count"] == 1
    assert row["needs_linking"] is False
    assert row["max_bid_numeric"] == 125.0
    assert row["current_bid_numeric"] == 120.0
    # 120 / midpoint(150) * 100 = 80.0
    assert row["value_pct"] == pytest.approx(80.0)


def test_comics_snipes_lot_aggregates_fmv_and_blanks_value(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000002", "max_bid": 300.0})
    _set_bid_fields(db_path, "100000002",
                    cached_current_bid="200.00 USD",
                    auction_end_at="2099-01-01T00:00:00+00:00")
    _link_comic(db_path, "100000002",
                title="Lot Comic A", issue="1", year=1990,
                grade=9.4, fmv_low=50.0, fmv_high=100.0, is_primary=True)
    _link_comic(db_path, "100000002",
                title="Lot Comic B", issue="2", year=1990,
                grade=8.0, fmv_low=40.0, fmv_high=100.0, is_primary=False)
    _link_comic(db_path, "100000002",
                title="Lot Comic C", issue="3", year=1990,
                grade=7.0, fmv_low=60.0, fmv_high=100.0, is_primary=False)

    row = api.get("/api/comics/snipes").json()[0]
    assert row["cond_grade"] == 9.4
    assert row["cond_extra_count"] == 2
    assert row["fmv_low"] == 150.0  # sum of 50+40+60
    assert row["fmv_high"] == 300.0
    assert row["lot_count"] == 3
    # Lots never get a value % per R17 even when all components are priced.
    assert row["value_pct"] is None


def test_comics_snipes_needs_linking_when_no_bid_fmvs(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000003", "max_bid": 30.0})
    _set_bid_fields(db_path, "100000003",
                    auction_end_at="2099-01-01T00:00:00+00:00")

    row = api.get("/api/comics/snipes").json()[0]
    assert row["needs_linking"] is True
    assert row["lot_count"] == 0
    # cond_extra_count is clamped — must not be -1 when lot_count is 0.
    assert row["cond_extra_count"] == 0
    assert row["cond_grade"] is None
    assert row["fmv_low"] is None
    assert row["fmv_high"] is None
    assert row["value_pct"] is None


def test_comics_snipes_partial_null_single_comic_nulls_value(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000004", "max_bid": 150.0})
    _set_bid_fields(db_path, "100000004",
                    cached_current_bid="100.00 USD",
                    auction_end_at="2099-01-01T00:00:00+00:00")
    # fmv_high is NULL — single-comic partial-null rule: keep the available
    # bound, but null value_pct because the midpoint isn't computable.
    _link_comic(db_path, "100000004",
                title="Partial Comic", issue="1", year=1990,
                grade=9.0, fmv_low=100.0, fmv_high=None)

    row = api.get("/api/comics/snipes").json()[0]
    assert row["fmv_low"] == 100.0   # available bound is preserved
    assert row["fmv_high"] is None
    assert row["value_pct"] is None  # but no value signal without a midpoint


def test_comics_snipes_lot_partial_null_nulls_aggregate(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000005", "max_bid": 300.0})
    _set_bid_fields(db_path, "100000005",
                    cached_current_bid="200.00 USD",
                    auction_end_at="2099-01-01T00:00:00+00:00")
    # Two priced, one unpriced — SUM would silently drop the third.
    _link_comic(db_path, "100000005",
                title="Lot A", issue="1", year=1990,
                grade=9.4, fmv_low=100.0, fmv_high=200.0, is_primary=True)
    _link_comic(db_path, "100000005",
                title="Lot B", issue="2", year=1990,
                grade=8.0, fmv_low=50.0, fmv_high=150.0, is_primary=False)
    _link_comic(db_path, "100000005",
                title="Lot C (unpriced)", issue="3", year=1990,
                grade=7.0, fmv_low=None, fmv_high=None, is_primary=False)

    row = api.get("/api/comics/snipes").json()[0]
    assert row["lot_count"] == 3
    assert row["fmv_low"] is None  # nulled because one component is unpriced
    assert row["fmv_high"] is None
    assert row["value_pct"] is None


def test_comics_snipes_excludes_purged(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000006", "max_bid": 50.0})
    _set_bid_fields(db_path, "100000006",
                    status="PURGED",
                    auction_end_at="2099-01-01T00:00:00+00:00")

    r = api.get("/api/comics/snipes")
    assert r.status_code == 200
    assert all(row["item_id"] != "100000006" for row in r.json())


def test_comics_snipes_excludes_removed(api):
    """BUI-49: 'REMOVED' is the renamed tombstone — also excluded from snipes."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000016", "max_bid": 50.0})
    _set_bid_fields(db_path, "100000016",
                    status="REMOVED",
                    auction_end_at="2099-01-01T00:00:00+00:00")

    r = api.get("/api/comics/snipes")
    assert r.status_code == 200
    assert all(row["item_id"] != "100000016" for row in r.json())


def test_comics_snipes_includes_ended_but_pending_bid(api):
    """Mirror /api/snipes: do NOT filter by end date server-side.

    A snipe whose auction has ended but whose status hasn't transitioned yet
    should still appear in /api/comics/snipes — the JS will partition it via
    isEnded() and move it to the ended table.

    BUI-970: /api/comics/snipes unconditionally calls _ensure_fresh_sync and
    _spawn_fallback_task (see test_comics_snipes_triggers_fresh_sync below).
    _ensure_fresh_sync dedupes on a module-level _last_sync_at timestamp that
    is NOT reset per test/app lifespan, so it's only stale (and a no-op) when
    an earlier test in the same process happened to prime it within the last
    _SYNC_TTL seconds — order-dependent. Run this test alone and _last_sync_at
    is still its interpreter-fresh 0.0, so the call is not deduped: a real
    _sync_gixen runs against the mocked GixenClient (list_snipes() -> []),
    which reclassifies this PENDING-but-vanished-from-Gixen bid via the
    BUI-371 vanished-while-live check before the assertion below ever runs,
    removing the row this test exists to prove stays visible. Patching both
    calls (same pattern as test_comics_snipes_triggers_fresh_sync) makes the
    sync/fallback side effect explicit and removes the ordering dependency.
    """
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "100000007", "max_bid": 50.0})
    _set_bid_fields(db_path, "100000007",
                    auction_end_at="2000-01-01T00:00:00+00:00")  # past

    with patch("gixen_overlay.routes._ensure_fresh_sync"), \
         patch("gixen_overlay.routes._spawn_fallback_task"):
        r = api.get("/api/comics/snipes")
    assert any(row["item_id"] == "100000007" for row in r.json())


def test_comics_snipes_excludes_terminal_statuses(api):
    """BUI-83: terminal outcomes (WON/LOST/ENDED/FAILED) belong to history, not
    Active. The server is authoritative — a resolved snipe must not leak into
    /api/comics/snipes even if it has no auction_end_at for the client's
    isEnded() heuristic to key on.
    """
    db_path = os.environ["DB_PATH"]
    for i, status in enumerate(("WON", "LOST", "ENDED", "FAILED")):
        item_id = f"10000010{i}"
        api.post("/api/bids", json={"item_id": item_id, "max_bid": 50.0})
        # No auction_end_at — the exact case the client heuristic can't detect.
        _set_bid_fields(db_path, item_id, status=status)

    returned = {row["item_id"] for row in api.get("/api/comics/snipes").json()}
    for i in range(4):
        assert f"10000010{i}" not in returned


def test_comics_snipes_exposes_flag_reason_and_ungraded_anchor(api):
    """BUI-712: an unpriced-but-linked row (fmv exists, low/high NULL because
    the pool failed a quality gate) carries the BUI-522 ungraded anchor as
    real fields — not a notes-parsing job for the client."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "712000001", "max_bid": 234.50})
    _set_bid_fields(db_path, "712000001",
                    auction_end_at="2099-01-01T00:00:00+00:00")
    _link_comic(db_path, "712000001",
                title="Invincible", issue="2", year=2003, grade=9.8,
                fmv_low=None, fmv_high=None, flag_reason="one_sided",
                ungraded_anchor=335.0, ungraded_anchor_n=11)

    row = api.get("/api/comics/snipes").json()[0]
    assert row["item_id"] == "712000001"
    assert row["fmv_low"] is None
    assert row["fmv_high"] is None
    assert row["needs_linking"] is False
    assert row["flag_reason"] == "one_sided"
    assert row["ungraded_anchor"] == 335.0
    assert row["ungraded_anchor_n"] == 11
    # BUI-522/BUI-713 contract: the anchor must never drive value_pct.
    assert row["value_pct"] is None


def test_comics_snipes_exposes_ceiling_cap_display_only(api):
    """BUI-1076: the dashboard row serves the primary fmv's ceiling_cap, None
    when absent, and it never drives value_pct."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "1076000001", "max_bid": 40.0})
    api.post("/api/bids", json={"item_id": "1076000002", "max_bid": 40.0})
    for iid in ("1076000001", "1076000002"):
        _set_bid_fields(db_path, iid, auction_end_at="2099-01-01T00:00:00+00:00")
    _link_comic(db_path, "1076000001", title="Capped", issue="1", year=1970,
                grade=6.0, flag_reason="one_sided", ceiling_cap=45.0)
    _link_comic(db_path, "1076000002", title="Uncapped", issue="1", year=1970,
                grade=6.0, flag_reason="one_sided")
    rows = {r["item_id"]: r for r in api.get("/api/comics/snipes").json()}
    assert rows["1076000001"]["ceiling_cap"] == 45.0
    assert rows["1076000001"]["value_pct"] is None
    assert rows["1076000001"]["fmv_low"] is None
    assert rows["1076000002"]["ceiling_cap"] is None


def test_comics_snipes_no_linked_fmv_has_null_anchor_fields(api):
    """A row with no linked fmv at all (needs_linking) has nothing to
    aggregate the anchor from — flag_reason/ungraded_anchor(_n) stay NULL,
    same as fmv_low/fmv_high, so the frontend's plain `—` path is untouched."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "712000002", "max_bid": 50.0})
    _set_bid_fields(db_path, "712000002",
                    auction_end_at="2099-01-01T00:00:00+00:00")

    row = api.get("/api/comics/snipes").json()[0]
    assert row["needs_linking"] is True
    assert row["flag_reason"] is None
    assert row["ungraded_anchor"] is None
    assert row["ungraded_anchor_n"] is None


# --- /api/comics/history ---


def test_comics_history_empty_on_fresh_db(api):
    r = api.get("/api/comics/history")
    assert r.status_code == 200
    assert r.json() == []


def test_comics_history_returns_recently_ended_snipes(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "200000001", "max_bid": 475.0})
    _set_bid_fields(db_path, "200000001",
                    auction_end_at="2025-01-01T00:00:00+00:00",  # within last 7 days from "now"? no — adjust
                    status="WON",
                    winning_bid=412.0)
    # Re-set auction_end_at to 1 day ago in SQLite's "now"
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET auction_end_at = datetime('now', '-1 day') WHERE item_id=?",
        ("200000001",),
    )
    raw.commit()
    raw.close()
    _link_comic(db_path, "200000001",
                title="Spider-Man", issue="300", year=1988,
                grade=9.4, fmv_low=300.0, fmv_high=500.0)

    rows = api.get("/api/comics/history").json()
    assert len(rows) == 1
    assert rows[0]["item_id"] == "200000001"
    assert rows[0]["status"] == "WON"
    assert rows[0]["winning_bid"] == 412.0
    assert rows[0]["max_bid_numeric"] == 475.0
    assert rows[0]["cond_grade"] == 9.4


def test_comics_history_dedups_by_max_id_per_item(api):
    """Two rows for the same item_id (re-snipe after purge) → one in history."""
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at) "
        "VALUES (?, ?, 'PURGED', datetime('now', '-2 days'))",
        ("200000002", 100.0),
    )
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at) "
        "VALUES (?, ?, 'LOST', datetime('now', '-1 day'))",
        ("200000002", 120.0),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/history").json()
    matching = [r for r in rows if r["item_id"] == "200000002"]
    assert len(matching) == 1
    # Latest row should be the LOST one (higher id).
    assert matching[0]["status"] == "LOST"


def test_comics_history_includes_resolved_at_fallback_for_null_auction_end(api):
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at, resolved_at) "
        "VALUES (?, ?, 'LOST', NULL, datetime('now', '-2 days'))",
        ("200000003", 50.0),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/history").json()
    assert any(r["item_id"] == "200000003" for r in rows)


def test_comics_history_excludes_active_snipes(api):
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "200000004", "max_bid": 50.0})
    _set_bid_fields(db_path, "200000004",
                    auction_end_at="2099-01-01T00:00:00+00:00")  # far future

    rows = api.get("/api/comics/history").json()
    assert all(r["item_id"] != "200000004" for r in rows)


def test_comics_history_excludes_purged_within_window(api):
    """BUI-50: a removed (PURGED) snipe whose auction ended within the 7-day
    window must not appear in recently-ended (it would render a false 'won')."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "200000005", "max_bid": 50.0})
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='PURGED', winning_bid=12.0, "
        "auction_end_at=datetime('now', '-1 day') WHERE item_id=?",
        ("200000005",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/history").json()
    assert all(r["item_id"] != "200000005" for r in rows)


def test_comics_history_purged_does_not_shadow_legit_loss(api):
    """BUI-50: filtering PURGED inside the MAX(id) dedup subquery (not just the
    outer query) means a later add-then-remove (PURGED, higher id) for the same
    item does not hide the earlier legitimate LOST row."""
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    # Lower id: a real loss. Higher id: re-added then removed (PURGED).
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at) "
        "VALUES (?, ?, 'LOST', datetime('now', '-2 days'))",
        ("200000006", 120.0),
    )
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, winning_bid, auction_end_at) "
        "VALUES (?, ?, 'PURGED', ?, datetime('now', '-1 day'))",
        ("200000006", 120.0, 10.0),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/history").json()
    matching = [r for r in rows if r["item_id"] == "200000006"]
    assert len(matching) == 1
    assert matching[0]["status"] == "LOST"


def test_comics_history_excludes_removed_within_window(api):
    """BUI-49: a 'REMOVED' (renamed tombstone) bid within the 7-day window must
    not appear in recently-ended, same as the legacy 'PURGED' value."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "200000015", "max_bid": 50.0})
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='REMOVED', winning_bid=12.0, "
        "auction_end_at=datetime('now', '-1 day') WHERE item_id=?",
        ("200000015",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/history").json()
    assert all(r["item_id"] != "200000015" for r in rows)


def test_comics_history_removed_does_not_shadow_legit_loss(api):
    """BUI-49: the dedup-subquery tombstone filter covers 'REMOVED' too — a
    later add-then-remove (REMOVED, higher id) does not hide the earlier LOST."""
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at) "
        "VALUES (?, ?, 'LOST', datetime('now', '-2 days'))",
        ("200000016", 120.0),
    )
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, winning_bid, auction_end_at) "
        "VALUES (?, ?, 'REMOVED', ?, datetime('now', '-1 day'))",
        ("200000016", 120.0, 10.0),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/history").json()
    matching = [r for r in rows if r["item_id"] == "200000016"]
    assert len(matching) == 1
    assert matching[0]["status"] == "LOST"


def test_comics_history_exposes_flag_reason_and_ungraded_anchor(api):
    """BUI-712, history side of the parity requirement: an ended snipe whose
    linked fmv never priced still carries the anchor + flag_reason."""
    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at) "
        "VALUES (?, ?, 'LOST', datetime('now', '-1 day'))",
        ("712000003", 234.50),
    )
    raw.commit()
    raw.close()
    _link_comic(db_path, "712000003",
                title="Invincible", issue="7", year=2004, grade=9.6,
                fmv_low=None, fmv_high=None, flag_reason="too_sparse",
                ungraded_anchor=25.0, ungraded_anchor_n=7)

    rows = api.get("/api/comics/history").json()
    matching = [r for r in rows if r["item_id"] == "712000003"]
    assert len(matching) == 1
    row = matching[0]
    assert row["flag_reason"] == "too_sparse"
    assert row["ungraded_anchor"] == 25.0
    assert row["ungraded_anchor_n"] == 7
    assert row["value_pct"] is None


def test_comics_snipes_and_history_expose_the_same_fmv_field_set(api):
    """BUI-712 endpoint-parity test: /api/comics/snipes and /api/comics/history
    both go through _build_comics_row, so a field added to one must appear on
    the other in the same commit — this is the BUI-50-class drift the ticket
    calls out by name. Builds one active row and one ended row and asserts
    both response shapes carry the identical key set, field-by-field, not just
    a spot-check on one endpoint."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "712000004", "max_bid": 100.0})
    _set_bid_fields(db_path, "712000004",
                    auction_end_at="2099-01-01T00:00:00+00:00")
    _link_comic(db_path, "712000004",
                title="Invincible", issue="10", year=2004, grade=9.4,
                fmv_low=None, fmv_high=None, flag_reason="one_sided",
                ungraded_anchor=315.0, ungraded_anchor_n=9)

    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at) "
        "VALUES (?, ?, 'LOST', datetime('now', '-1 day'))",
        ("712000005", 100.0),
    )
    raw.commit()
    raw.close()
    _link_comic(db_path, "712000005",
                title="Invincible", issue="11", year=2004, grade=9.4,
                fmv_low=None, fmv_high=None, flag_reason="one_sided",
                ungraded_anchor=315.0, ungraded_anchor_n=9)

    snipe_row = api.get("/api/comics/snipes").json()[0]
    history_rows = api.get("/api/comics/history").json()
    history_row = [r for r in history_rows if r["item_id"] == "712000005"][0]

    assert set(snipe_row.keys()) == set(history_row.keys())
    for field in ("flag_reason", "ungraded_anchor", "ungraded_anchor_n",
                  "fmv_low", "fmv_high", "value_pct"):
        assert field in snipe_row and field in history_row
    assert snipe_row["ungraded_anchor"] == history_row["ungraded_anchor"] == 315.0
    assert snipe_row["ungraded_anchor_n"] == history_row["ungraded_anchor_n"] == 9
    assert snipe_row["flag_reason"] == history_row["flag_reason"] == "one_sided"


def test_restricted_status_mirror_serializes_as_blocked_on_both_endpoints(api):
    """BUI-1116: Gixen's "AUCTION RESTRICTED" text must reach the dashboard as
    `blocked_reason` on BOTH /snipes and /history (endpoint parity); a normal
    row stays None so it still renders outbid/missed."""
    db_path = os.environ["DB_PATH"]
    text = "AUCTION RESTRICTED: BIDDER HAS UNPAID ITEMS"
    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at, status_mirror) "
        "VALUES ('1116000001', 10.0, 'LOST', datetime('now', '-1 day'), ?)", (text,))
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at, status_mirror) "
        "VALUES ('1116000002', 10.0, 'LOST', datetime('now', '-1 day'), NULL)")
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status, auction_end_at, status_mirror) "
        "VALUES ('1116000003', 10.0, 'PENDING', datetime('now', '+1 day'), ?)",
        (text.lower(),))
    raw.commit()
    raw.close()
    hist = {r["item_id"]: r for r in api.get("/api/comics/history").json()}
    assert hist["1116000001"]["blocked_reason"] == text
    assert hist["1116000002"]["blocked_reason"] is None
    snipes = {r["item_id"]: r for r in api.get("/api/comics/snipes").json()}
    assert snipes["1116000003"]["blocked_reason"] == text.lower()  # case-insensitive


# --- /api/comics/outcomes (BUI-286) ------------------------------------------


def _create_comic_and_fmv(api, *, title, issue, year, grade, locg_id=None,
                          locg_variant_id=None, fmv_low=None, fmv_high=None,
                          certifier=None, label=None):
    """POST /api/comics to create a comic+fmv row, return (comic_id, fmv_id).

    `certifier`/`label` (BUI-935, optional) let a caller create a second,
    slab-market `fmv` row for the SAME (title, issue, year) identity — the
    comic row is reused (upsert_comic dedupes on identity), while `upsert_fmv`
    keys on (comic_id, grade, certifier, label), so two calls at the same
    `grade` with different certifiers yield two distinct fmv rows.
    """
    body = {"title": title, "issue": issue, "year": year, "grade": grade}
    if locg_id is not None:
        body["locg_id"] = locg_id
    if locg_variant_id is not None:
        body["locg_variant_id"] = locg_variant_id
    if fmv_low is not None:
        body["fmv_low"] = fmv_low
    if fmv_high is not None:
        body["fmv_high"] = fmv_high
    if certifier is not None:
        body["certifier"] = certifier
    if label is not None:
        body["label"] = label
    row = api.post("/api/comics", json=body).json()
    return row["comic_id"], row["fmv_id"]


def _link_bid_to_fmv(db_path, item_id, fmv_id, *, is_primary=True):
    """Insert a bid_fmvs junction row for an existing bid + fmv (mirrors the
    linking half of `_link_comic` without recreating the comic/fmv rows)."""
    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    try:
        bid = raw.execute(
            "SELECT id FROM bids WHERE item_id=?", (item_id,)
        ).fetchone()
        if is_primary:
            raw.execute("UPDATE bid_fmvs SET is_primary=0 WHERE bid_id=?", (bid["id"],))
            raw.execute("UPDATE bids SET fmv_id=? WHERE id=?", (fmv_id, bid["id"]))
        raw.execute(
            "INSERT OR REPLACE INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, ?)",
            (bid["id"], fmv_id, 1 if is_primary else 0),
        )
        raw.commit()
    finally:
        raw.close()


def test_comics_outcomes_empty_on_fresh_db(api):
    r = api.get("/api/comics/outcomes", params={"locg_id": 1, "grade": 9.0})
    assert r.status_code == 200
    assert r.json() == []


def test_comics_outcomes_requires_an_identity_filter(api):
    """Neither locg_id nor title+issue given → [], not every outcome ever."""
    r = api.get("/api/comics/outcomes", params={"grade": 9.0})
    assert r.status_code == 200
    assert r.json() == []


def test_comics_outcomes_returns_wins_and_losses_together(api):
    """R2 invariant: a combined WON+LOST query, not a wins-only path."""
    db_path = os.environ["DB_PATH"]
    comic_id, fmv_id = _create_comic_and_fmv(
        api, title="Amazing Fantasy", issue="15", year=1962, grade=9.0,
        locg_id=9001,
    )
    api.post("/api/bids", json={"item_id": "300000001", "max_bid": 80.0})
    api.post("/api/bids", json={"item_id": "300000002", "max_bid": 100.0})
    _link_bid_to_fmv(db_path, "300000001", fmv_id)
    _link_bid_to_fmv(db_path, "300000002", fmv_id)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='LOST', winning_bid=90.0, "
        "auction_end_at=datetime('now', '-5 days') WHERE item_id=?",
        ("300000001",),
    )
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=100.0, "
        "auction_end_at=datetime('now', '-3 days') WHERE item_id=?",
        ("300000002",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes",
                   params={"locg_id": 9001, "grade": 9.0}).json()
    statuses = {r["status"] for r in rows}
    prices = {r["price"] for r in rows}
    assert statuses == {"LOST", "WON"}
    assert prices == {90.0, 100.0}


def test_comics_outcomes_excludes_null_price_ended_and_removed_tombstone(api):
    db_path = os.environ["DB_PATH"]
    comic_id, fmv_id = _create_comic_and_fmv(
        api, title="Detective Comics", issue="27", year=1939, grade=6.0,
        locg_id=9002,
    )
    for item_id in ("300000010", "300000011"):
        api.post("/api/bids", json={"item_id": item_id, "max_bid": 50.0})
        _link_bid_to_fmv(db_path, item_id, fmv_id)
    raw = sqlite3.connect(db_path)
    # ENDED with NULL winning_bid (R3: no trustworthy price).
    raw.execute(
        "UPDATE bids SET status='ENDED', winning_bid=NULL, "
        "auction_end_at=datetime('now', '-2 days') WHERE item_id=?",
        ("300000010",),
    )
    # REMOVED tombstone with a winning_bid present.
    raw.execute(
        "UPDATE bids SET status='REMOVED', winning_bid=12.0, "
        "auction_end_at=datetime('now', '-2 days') WHERE item_id=?",
        ("300000011",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes",
                   params={"locg_id": 9002, "grade": 6.0}).json()
    assert rows == []


def test_comics_outcomes_grade_window_filters_out_of_band_rows(api):
    db_path = os.environ["DB_PATH"]
    _, fmv_in = _create_comic_and_fmv(
        api, title="Batman", issue="1", year=1940, grade=9.5, locg_id=9003,
    )
    _, fmv_out = _create_comic_and_fmv(
        api, title="Batman", issue="1", year=1940, grade=10.0, locg_id=9003,
    )
    for item_id, fmv_id, price in (
        ("300000020", fmv_in, 500.0), ("300000021", fmv_out, 600.0),
    ):
        api.post("/api/bids", json={"item_id": item_id, "max_bid": price})
        _link_bid_to_fmv(db_path, item_id, fmv_id)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=500.0, "
        "auction_end_at=datetime('now', '-1 day') WHERE item_id=?",
        ("300000020",),
    )
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=600.0, "
        "auction_end_at=datetime('now', '-1 day') WHERE item_id=?",
        ("300000021",),
    )
    raw.commit()
    raw.close()

    # target 9.0, window 0.5 → grade 9.5 (diff 0.5) in, grade 10.0 (diff 1.0) out.
    rows = api.get("/api/comics/outcomes",
                   params={"locg_id": 9003, "grade": 9.0, "window": 0.5}).json()
    assert [r["price"] for r in rows] == [500.0]


def test_comics_outcomes_excludes_stale_beyond_recency_window(api):
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Action Comics", issue="1", year=1938, grade=8.0,
        locg_id=9004,
    )
    for item_id in ("300000030", "300000031"):
        api.post("/api/bids", json={"item_id": item_id, "max_bid": 50.0})
        _link_bid_to_fmv(db_path, item_id, fmv_id)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=200.0, "
        "auction_end_at=datetime('now', '-10 days') WHERE item_id=?",
        ("300000030",),
    )
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=210.0, "
        "auction_end_at=datetime('now', '-200 days') WHERE item_id=?",
        ("300000031",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes",
                   params={"locg_id": 9004, "grade": 8.0, "days": 180}).json()
    assert [r["price"] for r in rows] == [200.0]


def test_comics_outcomes_excludes_secondary_lot_member(api):
    """A lot's winning_bid prices the whole lot, not one book — only the
    primary-linked comic is a valid per-book comp."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Fantastic Four", issue="1", year=1961, grade=7.0,
        locg_id=9005,
    )
    api.post("/api/bids", json={"item_id": "300000040", "max_bid": 300.0})
    _link_bid_to_fmv(db_path, "300000040", fmv_id, is_primary=False)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=350.0, "
        "auction_end_at=datetime('now', '-1 day') WHERE item_id=?",
        ("300000040",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes",
                   params={"locg_id": 9005, "grade": 7.0}).json()
    assert rows == []


def test_comics_outcomes_resolves_by_title_issue_year_when_no_locg_id(api):
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Incredible Hulk", issue="181", year=1974, grade=9.0,
    )
    api.post("/api/bids", json={"item_id": "300000050", "max_bid": 400.0})
    _link_bid_to_fmv(db_path, "300000050", fmv_id)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='LOST', winning_bid=450.0, "
        "auction_end_at=datetime('now', '-1 day') WHERE item_id=?",
        ("300000050",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes",
                   params={"title": "Incredible Hulk", "issue": "181",
                           "year": 1974, "grade": 9.0}).json()
    assert [r["price"] for r in rows] == [450.0]


# --- purge-durable first-party comps (BUI-660) -------------------------------


def test_comics_outcomes_admits_purge_swept_won_and_lost_bids(api):
    """AE5/U5: seed WON and LOST bids with winning_bid + a primary FMV link,
    run the completed-bids purge (the REAL POST /api/purge, not a raw-SQL
    stand-in), and assert /api/comics/outcomes returns the same rows before
    and after — the acceptance criterion this ticket exists to satisfy. 89
    first-party comps were already destroyed by exactly this sweep before
    bids.prior_status existed."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Uncanny X-Men", issue="141", year=1981, grade=9.2,
        locg_id=9100,
    )
    _add_resolved_bid(api, db_path, "800000001", fmv_id,
                       status="WON", winning_bid=300.0)
    _add_resolved_bid(api, db_path, "800000002", fmv_id,
                       status="LOST", winning_bid=280.0)

    before = api.get("/api/comics/outcomes",
                     params={"locg_id": 9100, "grade": 9.2}).json()
    assert {r["price"] for r in before} == {300.0, 280.0}
    assert {r["status"] for r in before} == {"WON", "LOST"}

    r = api.post("/api/purge", json={"sibling_ids": []})
    assert r.status_code == 200

    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    swept = raw.execute(
        "SELECT item_id, status, prior_status FROM bids "
        "WHERE item_id IN ('800000001','800000002')"
    ).fetchall()
    raw.close()
    assert {r["status"] for r in swept} == {"REMOVED"}  # the sweep did fire
    assert {r["prior_status"] for r in swept} == {"WON", "LOST"}

    after = api.get("/api/comics/outcomes",
                    params={"locg_id": 9100, "grade": 9.2}).json()
    assert {r["price"] for r in after} == {300.0, 280.0}
    # The reported status is the pre-tombstone one, never the literal REMOVED
    # stored on the row — _EFFECTIVE_STATUS_SQL.
    assert {r["status"] for r in after} == {"WON", "LOST"}


def test_comics_outcomes_excludes_removed_row_with_null_prior_status(api):
    """AE9: a REMOVED row whose prior_status is NULL (swept before this fix
    existed, or written by any path that never records prior_status) stays
    excluded — the fix fabricates no history for it."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Iron Man", issue="1", year=1968, grade=8.0, locg_id=9101,
    )
    _add_resolved_bid(api, db_path, "800000003", fmv_id,
                       status="WON", winning_bid=200.0)
    raw = sqlite3.connect(db_path)
    # Simulates a pre-fix sweep / any raw write that bypasses both
    # mark_bids_purged and update_bid_status — prior_status is left NULL.
    raw.execute(
        "UPDATE bids SET status='REMOVED' WHERE item_id=?", ("800000003",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes",
                   params={"locg_id": 9101, "grade": 8.0}).json()
    assert rows == []


def test_comics_outcomes_excludes_removed_row_tombstoned_from_pending(api):
    """A BUI-371 classification-site tombstone (from PENDING — prior_status
    ends up 'PENDING') stays excluded: PENDING is never in the WON/LOST
    admit set, so _RESOLVED_STATUS_CLAUSE correctly keeps it out."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Thor", issue="337", year=1983, grade=9.0, locg_id=9102,
    )
    api.post("/api/bids", json={"item_id": "800000004", "max_bid": 50.0})
    _link_bid_to_fmv(db_path, "800000004", fmv_id)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='REMOVED', prior_status='PENDING', "
        "winning_bid=45.0, auction_end_at=datetime('now', '-1 day') "
        "WHERE item_id=?",
        ("800000004",),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes",
                   params={"locg_id": 9102, "grade": 9.0}).json()
    assert rows == []


# --- /api/comics/calibration (BUI-288) ---------------------------------------


def _add_resolved_bid(api, db_path, item_id, fmv_id, *, status, winning_bid,
                       is_primary=True, days_ago=1):
    """Create a bid, link it to fmv_id, and resolve it days_ago days in the
    past. Shares the same fixture shape as the /api/comics/outcomes tests
    above (POST /api/bids + _link_bid_to_fmv + a raw status/winning_bid/
    auction_end_at UPDATE)."""
    api.post("/api/bids", json={"item_id": item_id, "max_bid": winning_bid})
    _link_bid_to_fmv(db_path, item_id, fmv_id, is_primary=is_primary)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status=?, winning_bid=?, "
        "auction_end_at=datetime('now', ?) WHERE item_id=?",
        (status, winning_bid, f"-{days_ago} days", item_id),
    )
    raw.commit()
    raw.close()


def test_calibration_empty_on_fresh_db(api):
    r = api.get("/api/comics/calibration")
    assert r.status_code == 200
    assert r.json() == []


def test_calibration_ranks_by_overshoot_descending(api):
    """Overshoot ranking: an issue whose losses cleared ~20-30% above
    fmv_high ranks above one whose losses cleared only slightly above it."""
    db_path = os.environ["DB_PATH"]
    _, high_overshoot_fmv = _create_comic_and_fmv(
        api, title="Giant-Size X-Men", issue="1", year=1975, grade=9.0,
        fmv_high=100.0,
    )
    _, low_overshoot_fmv = _create_comic_and_fmv(
        api, title="Iron Fist", issue="14", year=1977, grade=9.0,
        fmv_high=100.0,
    )
    # ~25% overshoot.
    for i, price in enumerate((120.0, 125.0, 130.0)):
        _add_resolved_bid(api, db_path, f"400000{i}", high_overshoot_fmv,
                           status="LOST", winning_bid=price)
    # ~5% overshoot — still > fmv_high, but far less than the first book.
    for i, price in enumerate((103.0, 104.0, 105.0)):
        _add_resolved_bid(api, db_path, f"400001{i}", low_overshoot_fmv,
                           status="LOST", winning_bid=price)

    report = api.get("/api/comics/calibration").json()
    comic_ids = [row["comic_id"] for row in report]
    high_comic_id, low_comic_id = comic_ids[0], comic_ids[1]
    titles_by_comic = {row["comic_id"]: row["title"] for row in report}
    assert titles_by_comic[high_comic_id] == "Giant-Size X-Men"
    assert titles_by_comic[low_comic_id] == "Iron Fist"
    assert report[0]["overshoot"] > report[1]["overshoot"] > 1


def test_calibration_above_fmv_loss_rate(api):
    """3 of 4 losses above fmv_high -> 75%."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Amazing Spider-Man", issue="129", year=1973, grade=8.0,
        fmv_high=100.0,
    )
    for i, price in enumerate((130.0, 125.0, 115.0, 90.0)):
        _add_resolved_bid(api, db_path, f"40002{i}", fmv_id,
                           status="LOST", winning_bid=price)

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 1
    row = report[0]
    assert row["loss_count"] == 4
    assert row["above_fmv_loss_count"] == 3
    assert row["above_fmv_loss_rate"] == 75.0


def test_calibration_r4_guard_high_loss_count_below_fmv_not_flagged(api):
    """R4 (critical): losing a LOT is not the signal. A book with many losses
    that all cleared at/below fmv_high must not surface at all, however high
    the loss count is."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Fantastic Four", issue="48", year=1966, grade=7.0,
        fmv_high=100.0,
    )
    prices = (95.0, 90.0, 85.0, 80.0, 75.0, 70.0, 65.0, 60.0, 55.0, 50.0)
    for i, price in enumerate(prices):
        _add_resolved_bid(api, db_path, f"40003{i}", fmv_id,
                           status="LOST", winning_bid=price)

    report = api.get("/api/comics/calibration").json()
    assert report == []


def test_calibration_excludes_null_price_tombstone_and_unpriced_fmv(api):
    """Consistent with get_first_party_outcomes: NULL winning_bid, the
    REMOVED tombstone, and an unpriced (NULL fmv.high) book are all excluded
    rather than erroring or dividing by zero."""
    db_path = os.environ["DB_PATH"]
    _, priced_fmv = _create_comic_and_fmv(
        api, title="Detective Comics", issue="27", year=1939, grade=6.0,
        fmv_high=1000.0,
    )
    _, unpriced_fmv = _create_comic_and_fmv(
        api, title="Action Comics", issue="1", year=1938, grade=6.0,
    )
    assert unpriced_fmv is not None

    # ENDED with NULL winning_bid (no trustworthy price).
    _add_resolved_bid(api, db_path, "400040", priced_fmv,
                       status="LOST", winning_bid=1200.0)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='ENDED', winning_bid=NULL WHERE item_id=?",
        ("400040",),
    )
    raw.commit()
    raw.close()

    # REMOVED tombstone with a winning_bid present.
    _add_resolved_bid(api, db_path, "400041", priced_fmv,
                       status="LOST", winning_bid=1300.0)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET status='REMOVED' WHERE item_id=?", ("400041",),
    )
    raw.commit()
    raw.close()

    # A resolved loss above fmv_high, but fmv.high is NULL (unpriced/flagged).
    _add_resolved_bid(api, db_path, "400042", unpriced_fmv,
                       status="LOST", winning_bid=500.0)

    # One genuine, trustworthy above-FMV loss so the priced book would
    # otherwise surface if the exclusions above failed to apply.
    report_before = api.get("/api/comics/calibration").json()
    assert report_before == []

    # FIX 3 default min_losses=2: two genuine losses are needed to surface at
    # all (a single loss is a bidding-war outlier, not a persistent pattern),
    # so add a second one here — this test's intent (the exclusions above
    # don't count toward the total) is unchanged.
    _add_resolved_bid(api, db_path, "400043", priced_fmv,
                       status="LOST", winning_bid=1300.0)
    _add_resolved_bid(api, db_path, "400044", priced_fmv,
                       status="LOST", winning_bid=1250.0)
    report_after = api.get("/api/comics/calibration").json()
    assert len(report_after) == 1
    assert report_after[0]["title"] == "Detective Comics"
    assert report_after[0]["loss_count"] == 2


def test_calibration_win_context_not_ranked_and_win_only_book_excluded(api):
    """A book won well below fmv_high is not admitted (its win margin is
    <= 1, so `win_backed` is False; BUI-543 only admits a zero-loss book when
    the margin exceeds 1), and once losses arrive `contested_win_margin`
    remains context only — it never affects the loss-based `overshoot`
    ranking value."""
    db_path = os.environ["DB_PATH"]
    _, win_only_fmv = _create_comic_and_fmv(
        api, title="Batman", issue="1", year=1940, grade=9.0, fmv_high=500.0,
    )
    _add_resolved_bid(api, db_path, "400050", win_only_fmv,
                       status="WON", winning_bid=200.0)

    report = api.get("/api/comics/calibration").json()
    assert report == []

    # Now give the same book two above-FMV losses (FIX 3 default min_losses=2
    # requires at least two to surface — a single loss is a bidding-war
    # outlier, not a persistent pattern) plus its below-FMV win. It should
    # surface on the losses alone, with the win reported as context (and NOT
    # affecting the overshoot ranking value, which is loss-only).
    _add_resolved_bid(api, db_path, "400051", win_only_fmv,
                       status="LOST", winning_bid=600.0)
    _add_resolved_bid(api, db_path, "400052", win_only_fmv,
                       status="LOST", winning_bid=650.0)
    report = api.get("/api/comics/calibration").json()
    assert len(report) == 1
    row = report[0]
    assert row["loss_count"] == 2
    assert row["overshoot"] == statistics.median([600.0 / 500.0, 650.0 / 500.0])
    assert row["win_count"] == 1
    assert row["contested_win_margin"] == 200.0 / 500.0
    assert row["win_backed"] is False
    assert row["loss_backed"] is True


def test_calibration_zero_loss_high_win_margin_surfaces(api):
    """BUI-543: the actual gap this ticket fixes — a book with ZERO losses
    but a confirmed win-based exceedance (contested_win_margin > 1) must
    surface, even though it never clears the loss-based min_losses gate."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Giant-Size X-Men", issue="1", year=1975, grade=9.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400080", fmv_id,
                       status="WON", winning_bid=150.0)  # margin 1.5, no losses

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 1
    row = report[0]
    assert row["win_count"] == 1
    assert row["contested_win_margin"] == 1.5
    assert row["loss_count"] == 0
    assert row["overshoot"] is None
    assert row["above_fmv_loss_count"] == 0
    assert row["above_fmv_loss_rate"] is None
    assert row["win_backed"] is True
    assert row["loss_backed"] is False


def test_calibration_zero_loss_low_win_margin_does_not_surface(api):
    """BUI-543: zero-loss admission requires the win margin to actually
    exceed 1 — a below-fmv_high win with no losses is still a bargain, not
    evidence of underpricing, and must not surface (mirrors the R4 guard on
    the loss side: existence, not just a win, is not the signal)."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Giant-Size X-Men", issue="2", year=1975, grade=9.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400081", fmv_id,
                       status="WON", winning_bid=60.0)  # margin 0.6, no losses

    report = api.get("/api/comics/calibration").json()
    assert report == []


def test_calibration_win_backed_outranks_loss_backed_regardless_of_magnitude(api):
    """BUI-543: win-backed rows headline unconditionally — a win-backed row
    with a modest margin must still outrank a loss-only row with a much
    bigger overshoot, since the win-based signal is exact/uncensored and the
    loss-based one is a censored, confounded upper bound."""
    db_path = os.environ["DB_PATH"]
    _, win_backed_fmv = _create_comic_and_fmv(
        api, title="Fantastic Four", issue="1", year=1961, grade=8.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400082", win_backed_fmv,
                       status="WON", winning_bid=110.0)  # margin 1.1, zero losses

    _, loss_backed_fmv = _create_comic_and_fmv(
        api, title="Uncanny X-Men", issue="142", year=1980, grade=9.0,
        fmv_high=100.0,
    )
    for i, price in enumerate((400.0, 450.0)):  # overshoot ~4.25, far bigger
        _add_resolved_bid(api, db_path, f"40008{3 + i}", loss_backed_fmv,
                           status="LOST", winning_bid=price)

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 2
    assert report[0]["title"] == "Fantastic Four"
    assert report[0]["win_backed"] is True
    assert report[1]["title"] == "Uncanny X-Men"
    assert report[1]["loss_backed"] is True


def test_calibration_both_win_backed_and_loss_backed_true_when_both_qualify(api):
    """BUI-543: a row can independently clear both admit gates at once — both
    booleans reflect that rather than one suppressing the other."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Detective Comics", issue="27", year=1939, grade=6.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400090", fmv_id,
                       status="WON", winning_bid=150.0)  # margin 1.5
    _add_resolved_bid(api, db_path, "400091", fmv_id,
                       status="LOST", winning_bid=120.0)
    _add_resolved_bid(api, db_path, "400092", fmv_id,
                       status="LOST", winning_bid=130.0)

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 1
    assert report[0]["win_backed"] is True
    assert report[0]["loss_backed"] is True


def test_calibration_win_backed_with_subthreshold_loss_shows_context(api):
    """BUI-543 covers not just zero losses but any count below min_losses —
    a single (subthreshold) loss must still surface as context alongside a
    qualifying win margin, without itself flipping loss_backed to True."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Detective Comics", issue="27", year=1939, grade=6.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400095", fmv_id,
                       status="WON", winning_bid=150.0)  # margin 1.5
    _add_resolved_bid(api, db_path, "400096", fmv_id,
                       status="LOST", winning_bid=110.0)  # 1 loss, below min_losses=2

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 1
    row = report[0]
    assert row["win_backed"] is True
    assert row["loss_backed"] is False
    assert row["loss_count"] == 1
    assert row["overshoot"] == 110.0 / 100.0  # shown as context only


def test_calibration_single_loss_below_min_losses_does_not_surface(api):
    """FIX 3: a single loss — even at a huge overshoot — must not surface.
    A lone bidding-war outlier is not a persistent pattern; min_losses (default
    2) requires a second qualifying loss before the book is trusted as signal."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Detective Comics", issue="27", year=1939, grade=6.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400070", fmv_id,
                       status="LOST", winning_bid=500.0)  # 5x overshoot

    report = api.get("/api/comics/calibration").json()
    assert report == []


def test_calibration_two_losses_above_fmv_high_surfaces(api):
    """FIX 3: once a second qualifying (above-fmv_high) loss lands, the book
    clears both the min_losses gate and the overshoot gate and surfaces."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Detective Comics", issue="27", year=1939, grade=6.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400071", fmv_id,
                       status="LOST", winning_bid=500.0)
    _add_resolved_bid(api, db_path, "400072", fmv_id,
                       status="LOST", winning_bid=520.0)

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 1
    assert report[0]["loss_count"] == 2
    assert report[0]["overshoot"] > 1


def test_calibration_min_losses_query_param_overrides_default(api):
    """FIX 3: min_losses is caller-tunable via the query param — a stricter
    floor (e.g. 3) suppresses a book that clears the default gate of 2."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Detective Comics", issue="27", year=1939, grade=6.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400073", fmv_id,
                       status="LOST", winning_bid=500.0)
    _add_resolved_bid(api, db_path, "400074", fmv_id,
                       status="LOST", winning_bid=520.0)

    default_report = api.get("/api/comics/calibration").json()
    assert len(default_report) == 1

    stricter_report = api.get(
        "/api/comics/calibration", params={"min_losses": 3}
    ).json()
    assert stricter_report == []


def test_calibration_performs_no_write_to_fmv_table(api):
    """R5: the report is diagnostic-only — running it must not mutate the
    fmv table (no upsert/UPDATE fires)."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="X-Men", issue="1", year=1963, grade=8.5, fmv_high=200.0,
    )
    # FIX 3 default min_losses=2: two losses needed to surface at all.
    _add_resolved_bid(api, db_path, "400060", fmv_id,
                       status="LOST", winning_bid=260.0)
    _add_resolved_bid(api, db_path, "400061", fmv_id,
                       status="LOST", winning_bid=270.0)

    def _dump_fmv_table():
        raw = sqlite3.connect(db_path)
        raw.row_factory = sqlite3.Row
        rows = [dict(r) for r in raw.execute("SELECT * FROM fmv ORDER BY id")]
        raw.close()
        return rows

    before = _dump_fmv_table()
    report = api.get("/api/comics/calibration").json()
    after = _dump_fmv_table()

    assert report != []  # sanity: the report actually ran its aggregation
    assert before == after


def test_calibration_report_fields_match_skill_doc(api):
    """FIX 8 (canary): the fields `.claude/commands/comic/calibration-report.md`
    documents/parses in its "Response shape" example must match the keys
    `calibration_report()` ACTUALLY returns. A future field rename on either
    side (server or doc) fails this test instead of biting an agent reading
    the skill at runtime — the same drift class test_skill_contracts.py's
    other contract tests already guard against for other skills."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Amazing Spider-Man", issue="129", year=1973, grade=8.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "400090", fmv_id,
                       status="LOST", winning_bid=120.0)
    _add_resolved_bid(api, db_path, "400091", fmv_id,
                       status="LOST", winning_bid=125.0)
    _add_resolved_bid(api, db_path, "400092", fmv_id,
                       status="WON", winning_bid=40.0)

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 1
    actual_fields = set(report[0].keys())

    doc_path = (
        Path(__file__).resolve().parents[3]
        / ".claude" / "commands" / "comic" / "calibration-report.md"
    )
    doc_text = doc_path.read_text()
    match = re.search(r"## Response shape.*?```json\s*(\{.*?\})\s*```",
                      doc_text, re.DOTALL)
    assert match, "calibration-report.md's Response shape JSON example is missing"
    documented_fields = set(json.loads(match.group(1)).keys())

    assert documented_fields == actual_fields, (
        f"calibration-report.md documents {documented_fields} but "
        f"calibration_report() actually returns {actual_fields} — a field "
        "was renamed/added/removed on one side without the other"
    )


def test_calibration_report_carries_certifier_and_label(api):
    """BUI-935: once a slab `fmv` row exists, `grade` alone no longer names a
    row uniquely — a raw and a slab row at the SAME (comic, grade) are
    otherwise indistinguishable in the payload. `certifier`/`label` must ride
    along on every admitted row, sourced from the linked `fmv` row (never
    inferred), so a raw row reports the raw sentinel ('none'/'universal')
    and a slab row reports its actual certifier/label."""
    db_path = os.environ["DB_PATH"]
    _, raw_fmv_id = _create_comic_and_fmv(
        api, title="Fantastic Four", issue="1", year=1961, grade=9.6,
        fmv_high=100.0,
    )
    _, slab_fmv_id = _create_comic_and_fmv(
        api, title="Fantastic Four", issue="1", year=1961, grade=9.6,
        fmv_high=1000.0, certifier="cgc", label="signature_series",
    )
    assert raw_fmv_id != slab_fmv_id  # same comic+grade, two distinct markets

    # Two above-fmv losses each clears the default min_losses=2 admit gate.
    _add_resolved_bid(api, db_path, "400100", raw_fmv_id,
                       status="LOST", winning_bid=120.0)
    _add_resolved_bid(api, db_path, "400101", raw_fmv_id,
                       status="LOST", winning_bid=130.0)
    _add_resolved_bid(api, db_path, "400102", slab_fmv_id,
                       status="LOST", winning_bid=1200.0)
    _add_resolved_bid(api, db_path, "400103", slab_fmv_id,
                       status="LOST", winning_bid=1300.0)

    report = api.get("/api/comics/calibration").json()
    assert len(report) == 2
    raw_row = next(row for row in report if row["fmv_high"] == 100.0)
    slab_row = next(row for row in report if row["fmv_high"] == 1000.0)
    assert raw_row["certifier"] == "none"
    assert raw_row["label"] == "universal"
    assert slab_row["certifier"] == "cgc"
    assert slab_row["label"] == "signature_series"


def test_calibration_inherits_purge_durability(api):
    """BUI-660 acceptance: 'calibration_report inherits the fix — verify
    rather than assume.' Two losses that clear above fmv_high must keep
    surfacing here after the completed-bids purge sweeps them to REMOVED —
    calibration_report reads the same _RESOLVED_STATUS_CLAUSE/
    _EFFECTIVE_STATUS_SQL as get_first_party_outcomes, not a second,
    divergent definition of 'a resolved auction'."""
    db_path = os.environ["DB_PATH"]
    _, fmv_id = _create_comic_and_fmv(
        api, title="Daredevil", issue="181", year=1982, grade=9.0,
        fmv_high=100.0,
    )
    _add_resolved_bid(api, db_path, "800000010", fmv_id,
                       status="LOST", winning_bid=150.0)
    _add_resolved_bid(api, db_path, "800000011", fmv_id,
                       status="LOST", winning_bid=160.0)

    before = api.get("/api/comics/calibration").json()
    assert len(before) == 1
    assert before[0]["loss_count"] == 2

    r = api.post("/api/purge", json={"sibling_ids": []})
    assert r.status_code == 200

    after = api.get("/api/comics/calibration").json()
    assert len(after) == 1
    assert after[0]["loss_count"] == 2
    assert after[0]["overshoot"] == before[0]["overshoot"]


# --- JS outcome() (v2-comics.html) -------------------------------------------


def test_outcome_purged_never_renders_won():
    """BUI-50 defense-in-depth: a leaked PURGED row must never be painted 'won'
    by the winning_bid<=max_bid heuristic, even when the stale snapshot is low."""
    html = _run_outcome({
        "status": "PURGED",
        "winning_bid": 10.0,   # stale pre-removal snapshot, well below max
        "max_bid_numeric": 120.0,
    })
    assert 'pill won' not in html  # never the green "won" pill
    assert "removed" in html


def test_outcome_removed_never_renders_won():
    """BUI-49: the renamed tombstone 'REMOVED' is handled exactly like 'PURGED'
    — never the 'won' pill, even when the stale snapshot is below max_bid."""
    html = _run_outcome({
        "status": "REMOVED",
        "winning_bid": 10.0,
        "max_bid_numeric": 120.0,
    })
    assert 'pill won' not in html
    assert "removed" in html


def test_outcome_won_still_renders_won():
    """Guard: the new PURGED branch doesn't disturb a genuine WON row."""
    html = _run_outcome({
        "status": "WON", "winning_bid": 100.0, "max_bid_numeric": 120.0,
    })
    assert 'pill won' in html


def test_outcome_lost_still_renders_outbid():
    """Guard: a genuine LOST row still renders 'outbid'."""
    html = _run_outcome({
        "status": "LOST", "winning_bid": 130.0, "max_bid_numeric": 120.0,
    })
    assert 'pill lost' in html
    assert "outbid" in html


def test_is_ended_terminal_status_without_end_date():
    """BUI-83: a terminal status with no end_date_iso (auction_end_at never
    captured) and a non-'ENDED' relative time still counts as ended — the case
    the old heuristic missed, leaving the row pinned in Active."""
    for status in ("WON", "LOST", "ENDED", "FAILED"):
        assert _run_is_ended(
            {"status": status, "end_date_iso": None, "time_to_end": "—"}
        ), status


def test_is_ended_pending_future_is_active():
    assert not _run_is_ended(
        {"status": "PENDING", "end_date_iso": "2099-01-01T00:00:00+00:00"}
    )


def test_is_ended_pending_past_end_date_is_ended():
    assert _run_is_ended(
        {"status": "PENDING", "end_date_iso": "2000-01-01T00:00:00+00:00"}
    )


def test_is_ended_pending_relative_ended_is_ended():
    assert _run_is_ended(
        {"status": "PENDING", "end_date_iso": None, "time_to_end": "ENDED"}
    )


def test_is_ended_pending_relative_time_remaining_is_active():
    assert not _run_is_ended(
        {"status": "PENDING", "end_date_iso": None, "time_to_end": "2h"}
    )


def test_comics_snipes_triggers_fresh_sync(api):
    """/api/comics/snipes calls _ensure_fresh_sync just like /api/snipes does.

    Patches at the import site (gixen_overlay.routes) because the route binds
    the symbol at module load.
    """
    with patch("gixen_overlay.routes._ensure_fresh_sync") as mock_sync, \
         patch("gixen_overlay.routes._spawn_fallback_task") as mock_spawn:
        r = api.get("/api/comics/snipes")
        assert r.status_code == 200
        assert mock_sync.called
        assert mock_spawn.called


# ---------------------------------------------------------------------------
# POST /api/comics/verify  (PER-99)
# ---------------------------------------------------------------------------


def test_verify_fully_linked(api):
    """A bid with comic + fmv (populated low/high) + junction + bids.fmv_id."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000001", "max_bid": 100.0})
    _link_comic(db_path, "300000001",
                title="Amazing Spider-Man", issue="300", year=1988,
                grade=9.2, fmv_low=800.0, fmv_high=1000.0)

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000001", "grade": 9.2}],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["summary"] == {"total": 1, "fully_linked": 1, "issues": 0}
    row = body["results"][0]
    assert row["verdict"] == "fully_linked"
    assert row["missing"] == []
    assert row["comic_id"] > 0
    assert row["fmv_id"] > 0
    assert row["bid_fmv_id"] == row["fmv_id"]
    # BUI-507: fully_linked carries no guidance — nothing to act on.
    assert row["guidance"] == ""


def test_verify_resolves_newest_bid_not_oldest(api):
    """BUI-152: an item_id can have an older terminal/tombstoned bids row plus a
    newer live re-add. The verify lookup had no ORDER BY, so fetchone() returned
    the OLDEST (unlinked) row and mis-verdicted a fully-linked live snipe. Assert
    verify resolves the newest row (ORDER BY id DESC)."""
    db_path = os.environ["DB_PATH"]
    item_id = "300000077"

    # Older row: a REMOVED tombstone, unlinked (no bid_fmvs, fmv_id NULL).
    api.post("/api/bids", json={"item_id": item_id, "max_bid": 50.0})
    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    old_id = raw.execute("SELECT id FROM bids WHERE item_id=?", (item_id,)).fetchone()["id"]
    raw.execute("UPDATE bids SET status='REMOVED' WHERE id=?", (old_id,))

    # Newer row: a fresh PENDING re-add for the same eBay item.
    raw.execute(
        "INSERT INTO bids (item_id, max_bid, status) VALUES (?, ?, 'PENDING')",
        (item_id, 100.0),
    )
    new_id = raw.execute(
        "SELECT id FROM bids WHERE item_id=? ORDER BY id DESC LIMIT 1", (item_id,)
    ).fetchone()["id"]
    assert new_id > old_id

    # Fully link comic + fmv + junction + fmv_id to the NEWER bid only.
    raw.execute("INSERT OR IGNORE INTO comics (title, issue, year) VALUES ('Hulk','181',1974)")
    cid = raw.execute("SELECT id FROM comics WHERE issue='181'").fetchone()["id"]
    raw.execute("INSERT INTO fmv (comic_id, grade, low, high) VALUES (?, 9.2, 50, 70)", (cid,))
    fid = raw.execute("SELECT id FROM fmv WHERE comic_id=? AND grade=9.2", (cid,)).fetchone()["id"]
    raw.execute("UPDATE bids SET fmv_id=? WHERE id=?", (fid, new_id))
    raw.execute("INSERT INTO bid_fmvs (bid_id, fmv_id, is_primary) VALUES (?, ?, 1)", (new_id, fid))
    raw.commit()
    raw.close()

    r = api.post("/api/comics/verify", json={"items": [{"item_id": item_id, "grade": 9.2}]})
    assert r.status_code == 200
    row = r.json()["results"][0]
    # Resolves the newest (linked) row, not the older REMOVED one → fully_linked.
    assert row["verdict"] == "fully_linked", row


# ---------------------------------------------------------------------------
# on_bid_write_committed — comic identity carried in the add payload
# (BUI-619/U5). These use the real `api` fixture (the real overlay plugin
# registered via the production entry-point path), so they exercise the
# hookimpl exactly as `POST /api/bids` invokes it, not a bare unit call.
# ---------------------------------------------------------------------------


def test_add_bid_with_payload_identity_links_without_explicit_link_call(api):
    """The bids -> bid_fmvs -> fmv -> comics chain must be provably
    populated for a book added with payload identity and NO explicit
    link-fmv call — the on_bid_write_committed hookimpl alone must do it.
    Stands in for a live /comic:verify run (not runnable from a test) by
    driving the same GET/POST endpoints /comic:verify itself calls."""
    comic_resp = api.post("/api/comics", json={
        "title": "Daredevil", "issue": "1", "year": 1964,
        "grade": 9.4, "fmv_low": 1200.0, "fmv_high": 1500.0,
    })
    assert comic_resp.status_code == 200
    comic_id = comic_resp.json()["comic_id"]

    r = api.post("/api/bids", json={
        "item_id": "619200001", "max_bid": 1300.0,
        "comic_identities": [{"comic_id": comic_id, "grade": 9.4}],
    })
    assert r.status_code == 200

    verify = api.post("/api/comics/verify", json={
        "items": [{"item_id": "619200001", "grade": 9.4}],
    })
    assert verify.status_code == 200
    row = verify.json()["results"][0]
    assert row["verdict"] == "fully_linked", row
    assert row["comic_id"] == comic_id
    assert row["missing"] == []


def test_add_bid_with_locg_id_identity_links_without_explicit_link_call(api):
    """The catalog-id (locg_id) identity form must resolve + link too, not
    just comic_id — and must not draw an unpriced advisory (U4 territory,
    but the link itself is this unit's job)."""
    comic_resp = api.post("/api/comics", json={
        "title": "Fantastic Four", "issue": "1", "year": 1961,
        "grade": 6.0, "fmv_low": 2000.0, "fmv_high": 3000.0,
        "locg_id": 424242,
    })
    assert comic_resp.status_code == 200

    r = api.post("/api/bids", json={
        "item_id": "619200002", "max_bid": 2200.0,
        "comic_identities": [{"locg_id": 424242, "grade": 6.0}],
    })
    assert r.status_code == 200

    verify = api.post("/api/comics/verify", json={
        "items": [{"item_id": "619200002", "grade": 6.0}],
    })
    assert verify.status_code == 200
    assert verify.json()["results"][0]["verdict"] == "fully_linked"


def test_add_bid_no_identity_leaves_bid_unlinked(api):
    """An add with no comic_identities entry must not spuriously create a
    link out of nothing — the hookimpl is a no-op on an empty list."""
    r = api.post("/api/bids", json={"item_id": "619200003", "max_bid": 50.0})
    assert r.status_code == 200

    verify = api.post("/api/comics/verify", json={
        "items": [{"item_id": "619200003", "grade": None}],
    })
    assert verify.status_code == 200
    row = verify.json()["results"][0]
    assert row["verdict"] != "fully_linked"


def test_add_time_link_then_explicit_link_fmv_call_is_idempotent(api):
    """Double-linking — the add-time hook link plus the CLI's legacy
    post-add link-fmv call (kept for old-server compatibility) — must
    converge on exactly one bid_fmvs junction row, never a duplicate or a
    500 from the second call."""
    comic_resp = api.post("/api/comics", json={
        "title": "Iron Man", "issue": "1", "year": 1968,
        "grade": 8.5, "fmv_low": 400.0, "fmv_high": 600.0,
    })
    comic_id = comic_resp.json()["comic_id"]

    add_resp = api.post("/api/bids", json={
        "item_id": "619200004", "max_bid": 450.0,
        "comic_identities": [{"comic_id": comic_id, "grade": 8.5}],
    })
    assert add_resp.status_code == 200

    link_resp = api.post(
        "/api/bids/619200004/link-fmv", json={"comic_id": comic_id, "grade": 8.5},
    )
    assert link_resp.status_code == 200

    db_path = os.environ["DB_PATH"]
    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    junctions = raw.execute(
        "SELECT bf.* FROM bid_fmvs bf JOIN bids b ON b.id=bf.bid_id WHERE b.item_id=?",
        ("619200004",),
    ).fetchall()
    raw.close()
    assert len(junctions) == 1
    assert junctions[0]["is_primary"] == 1


def test_add_bid_with_unresolvable_identity_still_commits(api):
    """AE4 (U5 slice — the advisory half is U4/BUI-620, out of scope here):
    identity supplied but resolution fails (no comic exists at that
    comic_id/grade) → the snipe still commits, it's just left unlinked. A
    resolution failure inside on_bid_write_committed must never turn into a
    failed or delayed bid write (KTD1)."""
    r = api.post("/api/bids", json={
        "item_id": "619200005", "max_bid": 50.0,
        "comic_identities": [{"comic_id": 999999, "grade": 9.9}],
    })
    assert r.status_code == 200
    assert r.json()["created"] is True

    verify = api.post("/api/comics/verify", json={
        "items": [{"item_id": "619200005", "grade": 9.9}],
    })
    assert verify.status_code == 200
    assert verify.json()["results"][0]["verdict"] != "fully_linked"


def test_verify_no_bid(api):
    """item_id that never made it into the bids table."""
    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "999999999", "grade": 9.2}],
    })
    assert r.status_code == 200
    row = r.json()["results"][0]
    assert row["verdict"] == "no_bid"
    assert row["missing"] == ["bids row"]
    assert row["guidance"] == (
        "Snipe never landed in the DB. Confirm `COMICS_SERVER_URL` was set "
        "during `/comic:snipe-add` and the snipe is on Gixen."
    )


def test_verify_no_comic_when_bid_has_no_links(api):
    """Bid exists but no bid_fmvs junction — `/comic:fmv` step never ran."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000002", "max_bid": 50.0})

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000002", "grade": 9.2}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "no_comic"
    assert "bid_fmvs junction" in row["missing"]
    assert row["guidance"] == (
        "No comic linked. Run `POST /api/extract-comics` or re-run "
        "`/comic:snipe-add` with `--locg-id` set."
    )


def test_verify_no_comic_when_locg_id_unknown(api):
    """locg_id passed but no comic row matches — every link is missing."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000003", "max_bid": 50.0})

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000003", "grade": 9.2, "locg_id": 999999}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "no_comic"
    assert "comics row" in row["missing"]
    assert row["guidance"] == (
        "No comic linked. Run `POST /api/extract-comics` or re-run "
        "`/comic:snipe-add` with `--locg-id` set."
    )


def test_verify_fmv_stub(api):
    """Comic + fmv at grade exist, but fmv.low/high are NULL (`/comic:fmv` never ran)."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000004", "max_bid": 50.0})
    _link_comic(db_path, "300000004",
                title="Spawn", issue="9", year=1993,
                grade=9.4, fmv_low=None, fmv_high=None)

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000004", "grade": 9.4}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "fmv_stub"
    assert "fmv.low" in row["missing"]
    assert "fmv.high" in row["missing"]
    assert row["guidance"] == "Run `/comic:fmv` for this comic at the missing grade(s)."


def test_verify_needs_manual_flagged_book_is_distinct_from_fmv_stub(api):
    """BUI-132: a needs_manual book (BUI-86) has NULL low/high *by design* and a
    structured flag_reason. It must verdict `needs_manual`, NOT `fmv_stub` — the
    latter would advise re-running /comic:fmv, a no-op for an unpriceable book."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000044", "max_bid": 50.0})
    _link_comic(db_path, "300000044",
                title="Fantastic Four", issue="63", year=1967,
                grade=9.6, fmv_low=None, fmv_high=None, flag_reason="one_sided")

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000044", "grade": 9.6}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "needs_manual"
    assert row["flag_reason"] == "one_sided"
    assert row["missing"] == []
    # BUI-507: guidance is templated with the row's own flag_reason.
    assert row["guidance"] == (
        "This book is flagged `needs_manual` (reason: `one_sided`) — its "
        "comp pool can't be auto-priced. Hand-price it via grade-curve "
        "interpolation or the CGC proxy (see "
        "`docs/conventions/fmv-math-spec.md` §7/§7a), or skip. Do NOT re-run "
        "`/comic:fmv` — it will just re-flag it."
    )


def test_verify_no_fmv_at_grade(api):
    """Comic exists with fmv at a different grade — caller asked for 9.8."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000005", "max_bid": 50.0})
    _link_comic(db_path, "300000005",
                title="Hulk", issue="181", year=1974,
                grade=9.0, fmv_low=300.0, fmv_high=500.0)

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000005", "grade": 9.8}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "no_fmv_at_grade"
    assert row["missing"] == ["fmv row at grade 9.8"]
    assert row["guidance"] == (
        "The bid's grade doesn't have an FMV row yet. Run `/comic:fmv` at "
        "this grade."
    )


def test_verify_partial_when_bids_fmv_id_missing(api):
    """Junction exists with populated fmv, but bids.fmv_id is NULL."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000006", "max_bid": 50.0})
    _link_comic(db_path, "300000006",
                title="X-Men", issue="266", year=1990,
                grade=9.6, fmv_low=40.0, fmv_high=60.0)
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE bids SET fmv_id = NULL WHERE item_id = ?", ("300000006",))
    raw.commit()
    raw.close()

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000006", "grade": 9.6}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "partial"
    assert "bids.fmv_id" in row["missing"]
    assert row["guidance"] == (
        "Junction or `bids.fmv_id` is out of sync. Surface to user for "
        "manual reconciliation."
    )


def test_verify_partial_when_bids_fmv_id_mismatches(api):
    """bids.fmv_id points at a different fmv than the one matched by grade."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000007", "max_bid": 50.0})
    # Primary fmv at grade 8.0
    _link_comic(db_path, "300000007",
                title="ASM", issue="252", year=1984,
                grade=8.0, fmv_low=100.0, fmv_high=150.0, is_primary=True)
    # Second fmv at grade 9.2 — but not flagged as primary
    _link_comic(db_path, "300000007",
                title="ASM", issue="252", year=1984,
                grade=9.2, fmv_low=400.0, fmv_high=500.0, is_primary=False)

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000007", "grade": 9.2}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "partial"
    assert any("bids.fmv_id" in m for m in row["missing"])
    assert row["guidance"] == (
        "Junction or `bids.fmv_id` is out of sync. Surface to user for "
        "manual reconciliation."
    )


def test_verify_locg_id_mismatch_is_partial(api):
    """locg_id passed differs from what's on the comic row — surfaces in `missing`."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000008", "max_bid": 50.0})
    _link_comic(db_path, "300000008",
                title="ASM", issue="300", year=1988,
                grade=9.2, fmv_low=800.0, fmv_high=1000.0)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE comics SET locg_id = ? WHERE title = ? AND issue = ?",
        (11111, "ASM", "300"),
    )
    raw.commit()
    raw.close()

    r = api.post("/api/comics/verify", json={
        "items": [{"item_id": "300000008", "grade": 9.2, "locg_id": 22222}],
    })
    row = r.json()["results"][0]
    assert row["verdict"] == "partial"
    assert any("locg_id" in m for m in row["missing"])
    assert row["guidance"] == (
        "Junction or `bids.fmv_id` is out of sync. Surface to user for "
        "manual reconciliation."
    )


def test_verify_summary_counts(api):
    """Mixed batch: summary reports total/fully_linked/issues correctly."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "300000010", "max_bid": 50.0})
    _link_comic(db_path, "300000010",
                title="Good", issue="1", year=1990,
                grade=9.0, fmv_low=10.0, fmv_high=20.0)
    api.post("/api/bids", json={"item_id": "300000011", "max_bid": 50.0})
    _link_comic(db_path, "300000011",
                title="Stub", issue="1", year=1990,
                grade=9.0, fmv_low=None, fmv_high=None)

    r = api.post("/api/comics/verify", json={
        "items": [
            {"item_id": "300000010", "grade": 9.0},
            {"item_id": "300000011", "grade": 9.0},
            {"item_id": "999000000", "grade": 9.0},
        ],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["summary"] == {"total": 3, "fully_linked": 1, "issues": 2}
    verdicts = [r["verdict"] for r in body["results"]]
    assert verdicts == ["fully_linked", "fmv_stub", "no_bid"]


def test_verify_every_verdict_has_guidance(api):
    """BUI-507 coverage guard: every verdict `_verify_one` can emit must map to
    a non-None `guidance` string in the response — no KeyError, no silent
    `None` hole for a future verdict added without updating the mapping.
    `fully_linked` is deliberately `""` (nothing to act on); every other
    verdict here must be a non-empty string."""
    from gixen_overlay.routes import _VERDICT_GUIDANCE, _guidance_for

    all_verdicts = [
        "fully_linked", "needs_manual", "fmv_stub",
        "partial", "no_fmv_at_grade", "no_comic", "no_bid",
    ]
    for verdict in all_verdicts:
        guidance = _guidance_for(verdict, flag_reason="one_sided")
        assert guidance is not None, f"{verdict} has no guidance"
        if verdict == "fully_linked":
            assert guidance == ""
        else:
            assert guidance != "", f"{verdict} has empty guidance"

    # Every static (non-templated) verdict is present in the dict directly —
    # guards the "no KeyError hole" requirement independent of _guidance_for's
    # branching logic.
    for verdict in all_verdicts:
        if verdict == "needs_manual":
            continue
        assert verdict in _VERDICT_GUIDANCE


# ---------------------------------------------------------------------------
# GET /api/seller-reliability (BUI-78)
# ---------------------------------------------------------------------------


def _seed_graded_bid(api, item_id, seller, seller_grade, photo_grade, status="PENDING"):
    """Create a bid then set its seller + grades + status directly."""
    api.post("/api/bids", json={"item_id": item_id, "max_bid": 50.0})
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET seller=?, seller_grade=?, photo_grade=?, status=? WHERE item_id=?",
        (seller, seller_grade, photo_grade, status, item_id),
    )
    raw.commit()
    raw.close()


def test_seller_reliability_avg_and_sample(api):
    # sellera: +1.0, +2.0, +1.5 -> avg 1.5 over n=3
    _seed_graded_bid(api, "800000001", "sellera", 9.0, 8.0)
    _seed_graded_bid(api, "800000002", "sellera", 9.2, 7.2)
    _seed_graded_bid(api, "800000003", "sellera", 9.0, 7.5)
    r = api.get("/api/seller-reliability", params={"seller": "sellera"})
    assert r.status_code == 200
    body = r.json()
    assert body["seller"] == "sellera"
    assert body["sample_size"] == 3
    assert body["avg_deviation"] == pytest.approx(1.5)


def test_seller_reliability_excludes_missing_grade_and_tombstones(api):
    _seed_graded_bid(api, "800000010", "sellerb", 9.0, 8.0)              # +1.0, counts
    _seed_graded_bid(api, "800000011", "sellerb", 9.0, None)            # missing photo grade
    _seed_graded_bid(api, "800000012", "sellerb", 5.0, 1.0, status="REMOVED")  # tombstone
    r = api.get("/api/seller-reliability", params={"seller": "sellerb"})
    assert r.status_code == 200
    body = r.json()
    assert body["sample_size"] == 1
    assert body["avg_deviation"] == pytest.approx(1.0)


def test_seller_reliability_unknown_seller_zero_sample(api):
    r = api.get("/api/seller-reliability", params={"seller": "nobody-here"})
    assert r.status_code == 200
    body = r.json()
    assert body["seller"] == "nobody-here"
    assert body["sample_size"] == 0
    assert body["avg_deviation"] is None


def test_seller_reliability_missing_param_422(api):
    assert api.get("/api/seller-reliability").status_code == 422


def test_seller_reliability_overlong_param_422(api):
    r = api.get("/api/seller-reliability", params={"seller": "x" * 129})
    assert r.status_code == 422


def test_seller_reliability_case_insensitive(api):
    _seed_graded_bid(api, "800000020", "beatlebluecat", 9.0, 7.0)  # +2.0
    r = api.get("/api/seller-reliability", params={"seller": "BeatleBlueCat"})
    assert r.status_code == 200
    body = r.json()
    assert body["sample_size"] == 1
    assert body["avg_deviation"] == pytest.approx(2.0)


def test_seller_reliability_matches_mixedcase_stored_seller(api):
    """Legacy/sync rows may store a mixed-case seller; the lowercased query must
    still match them (WHERE LOWER(seller) = ?)."""
    api.post("/api/bids", json={"item_id": "800000030", "max_bid": 50.0})
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET seller='MixedCaseSeller', seller_grade=9.0, photo_grade=8.0 WHERE item_id=?",
        ("800000030",),
    )
    raw.commit()
    raw.close()
    r = api.get("/api/seller-reliability", params={"seller": "mixedcaseseller"})
    assert r.status_code == 200
    assert r.json()["sample_size"] == 1


def test_readd_over_sync_seller_normalizes_key(api):
    """Web-added (sync) row carries a mixed-case store name; a buy-flow re-add
    with grades must normalize the seller to the username so the advisory finds it."""
    api.post("/api/bids", json={"item_id": "800000031", "max_bid": 50.0})
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET seller='Beatle Blue Cat Collectibles' WHERE item_id=?",
        ("800000031",),
    )
    raw.commit()
    raw.close()
    # Buy-flow re-add (existing PENDING -> modify path) supplies the username + grades.
    r = api.post("/api/bids", json={
        "item_id": "800000031", "max_bid": 60.0,
        "seller": "beatlebluecat", "seller_grade": 9.0, "photo_grade": 7.0,
    })
    assert r.status_code == 200
    adv = api.get("/api/seller-reliability", params={"seller": "beatlebluecat"})
    assert adv.json()["sample_size"] == 1
    assert adv.json()["avg_deviation"] == pytest.approx(2.0)


def test_comics_snipes_exposes_removal_pending(api):
    """BUI-716 parity: /api/comics/snipes must carry removal_pending exactly
    as gixen-cli's /api/snipes does — the dashboard renders these rows as
    "removal pending", so a drift here re-opens the endpoint-parity class
    (BUI-50) for the new field."""
    db_path = os.environ["DB_PATH"]
    api.post("/api/bids", json={"item_id": "716000001", "max_bid": 50.0})
    api.post("/api/bids", json={"item_id": "716000002", "max_bid": 50.0})
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE bids SET removal_requested_at='2026-08-09T00:22:08+00:00' "
        "WHERE item_id='716000001'"
    )
    raw.commit()
    raw.close()

    snipes = api.get("/api/comics/snipes").json()
    by_id = {s["item_id"]: s for s in snipes}
    assert by_id["716000001"]["removal_pending"] is True
    assert by_id["716000002"]["removal_pending"] is False


# ---------------------------------------------------------------------------
# BUI-925 — every read path carries the full price identity
# ---------------------------------------------------------------------------


def _seed_raw_and_slab(api, *, title="AE5 Comic", issue="1", year=1964,
                       grade=9.8, raw_high=100.0, slab_high=1000.0,
                       raw_low=None, slab_low=None):
    """One comic with a raw band and a CGC band at the SAME grade.

    Returns `(comic_id, raw_fmv_id, slab_fmv_id)`. `raw_low=None` seeds the
    raw side as an UNPRICED stub, which is how the nastiest shape in this
    ticket arises: the book a caller asks about has no raw price, and the
    only priced row on file is a slab's.
    """
    raw = api.post("/api/comics", json={
        "title": title, "issue": issue, "year": year, "grade": grade,
        "fmv_low": raw_high / 2 if raw_low is None else raw_low,
        "fmv_high": raw_high,
    })
    assert raw.status_code == 200
    comic_id = raw.json()["comic_id"]
    slab = api.post("/api/comics", json={
        "title": title, "issue": issue, "year": year, "grade": grade,
        "fmv_low": slab_high / 2 if slab_low is None else slab_low,
        "fmv_high": slab_high, "certifier": "cgc",
    })
    assert slab.status_code == 200
    assert slab.json()["comic_id"] == comic_id, (
        "a slab price must live on the SAME comics row as the raw copy — "
        "forking `comics` identity is the shape BUI-579 had to remediate"
    )
    return comic_id, raw.json()["fmv_id"], slab.json()["fmv_id"]


def test_upsert_comic_certified_row_lands_beside_the_raw_row(api):
    """`(comic, 9.8, cgc)` is a DIFFERENT row from `(comic, 9.8, none)`."""
    comic_id, raw_fmv_id, slab_fmv_id = _seed_raw_and_slab(api)
    assert raw_fmv_id != slab_fmv_id

    raw_rows = api.get("/api/comics", params={"title": "AE5 Comic"}).json()
    assert [r["fmv_id"] for r in raw_rows] == [raw_fmv_id]
    assert raw_rows[0]["fmv_high"] == 100.0
    assert raw_rows[0]["certifier"] == "none"
    assert raw_rows[0]["label"] == "universal"

    slab_rows = api.get(
        "/api/comics", params={"title": "AE5 Comic", "certifier": "cgc"}
    ).json()
    assert [r["fmv_id"] for r in slab_rows] == [slab_fmv_id]
    assert slab_rows[0]["fmv_high"] == 1000.0
    assert slab_rows[0]["certifier"] == "cgc"


def test_upsert_comic_response_echoes_certifier_and_label(api):
    r = api.post("/api/comics", json={
        "title": "Echo Comic", "issue": "1", "year": 1970, "grade": 9.4,
        "fmv_low": 50.0, "fmv_high": 90.0, "certifier": "cgc",
    })
    assert r.status_code == 200
    assert r.json()["certifier"] == "cgc"
    assert r.json()["label"] == "universal"


def test_upsert_comic_response_echoes_raw_sentinels_when_omitted(api):
    """An old client that never heard of the field still gets a defined echo,
    and it says `none` — which is what its write actually did."""
    r = api.post("/api/comics", json={
        "title": "Echo Raw", "issue": "1", "year": 1970, "grade": 9.4,
        "fmv_low": 50.0, "fmv_high": 90.0,
    })
    assert r.status_code == 200
    assert r.json()["certifier"] == "none"
    assert r.json()["label"] == "universal"


def test_upsert_comic_unknown_certifier_returns_422(api):
    r = api.post("/api/comics", json={
        "title": "PSA Comic", "issue": "1", "year": 1970, "grade": 9.4,
        "fmv_low": 50.0, "fmv_high": 90.0, "certifier": "psa",
    })
    assert r.status_code == 422
    assert not api.get("/api/comics", params={"title": "PSA Comic"}).json(), (
        "a 422 must discard the WHOLE upsert — no comics row either"
    )


def test_upsert_comic_unknown_label_returns_422(api):
    r = api.post("/api/comics", json={
        "title": "Label Comic", "issue": "1", "year": 1970, "grade": 9.4,
        "certifier": "cgc", "label": "purple",
    })
    assert r.status_code == 422


@pytest.mark.parametrize("reason", [
    "ladder_too_thin", "ladder_non_monotone", "outside_ladder",
    "label_signature_series", "label_qualified", "label_restored",
    "label_conserved", "certifier_other", "no_certifier_pool",
    "graded_mode_unavailable",
])
def test_upsert_comic_accepts_the_graded_needs_manual_reasons(api, reason):
    """BUI-593's failure mode, re-armed for the graded reasons: a reason the
    producer can emit and the validator rejects 422s the ENTIRE upsert, so
    the book is priced nowhere."""
    r = api.post("/api/comics", json={
        "title": f"Flag {reason}", "issue": "1", "year": 1970, "grade": 9.4,
        "certifier": "cgc", "fmv_flag_reason": reason,
    })
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("basis", [
    "direct", "interpolated", "ladder", "proxy", "lone_sale",
])
def test_upsert_comic_accepts_every_pricing_basis(api, basis):
    """BUI-593's failure mode again, on the basis column (BUI-952 added
    `lone_sale`). Two gates can reject it and both discard the WHOLE upsert:
    the pydantic vocabulary, and the CHECK constraint under it — so a priced
    four-figure slab would be stored nowhere. Parametrized over the whole
    vocabulary, not just the new value, so adding the next one without its
    migration fails here rather than in production."""
    r = api.post("/api/comics", json={
        "title": f"Basis {basis}", "issue": "1", "year": 1970, "grade": 4.5,
        "certifier": "cgc", "fmv_low": 1000.0, "fmv_high": 1000.0,
        "pricing_basis": basis,
    })
    assert r.status_code == 200, r.text
    rows = api.get("/api/comics", params={"title": f"Basis {basis}",
                                          "certifier": "cgc"}).json()
    assert rows and rows[0]["pricing_basis"] == basis


def _ceiling_body(**over):
    body = {"title": "Ceiling Book", "issue": "1", "year": 1970, "grade": 6.0,
            "fmv_flag_reason": "one_sided", "pricing_basis": "ceiling",
            "fmv_ceiling_cap": 60.0, "fmv_confidence": "low"}
    body.update(over)
    return body


def test_upsert_comic_stores_and_serves_a_ceiling_cap(api):
    """BUI-1028: the cap rides its own column on a FLAGGED row. low/high stay
    NULL, so every reader that treats them as a fair value ignores it."""
    r = api.post("/api/comics", json=_ceiling_body())
    assert r.status_code == 200, r.text
    rows = api.get("/api/comics", params={"title": "Ceiling Book"}).json()
    (row,) = rows
    assert row["fmv_ceiling_cap"] == 60.0
    assert row["pricing_basis"] == "ceiling"
    assert row["fmv_flag_reason"] == "one_sided"
    assert row["fmv_low"] is None and row["fmv_high"] is None
    # A later flagged write with no cap clears it; a priced write has none.
    api.post("/api/comics", json=_ceiling_body(
        fmv_ceiling_cap=None, pricing_basis=None))
    (row,) = api.get("/api/comics", params={"title": "Ceiling Book"}).json()
    assert row["fmv_ceiling_cap"] is None and row["pricing_basis"] != "ceiling"


def test_every_row_serves_the_ceiling_cap_key_as_null_when_absent(api):
    api.post("/api/comics", json={
        "title": "Plain Book", "issue": "1", "year": 1970, "grade": 6.0,
        "fmv_low": 10.0, "fmv_high": 20.0})
    (row,) = api.get("/api/comics", params={"title": "Plain Book"}).json()
    assert "fmv_ceiling_cap" in row and row["fmv_ceiling_cap"] is None


@pytest.mark.parametrize("over", [
    {"fmv_ceiling_cap": None},                      # basis without a cap
    {"pricing_basis": None},                        # cap without the basis
    {"fmv_flag_reason": None},                      # cap with no refusal
    {"fmv_low": 50.0, "fmv_high": 80.0},            # cap beside a price
    {"fmv_ceiling_cap": 0},
    {"fmv_ceiling_cap": -10},
])
def test_upsert_comic_rejects_a_malformed_ceiling_row(api, over):
    r = api.post("/api/comics", json=_ceiling_body(**over))
    assert r.status_code == 422, r.text
    assert api.get("/api/comics", params={"title": "Ceiling Book"}).json() == []


def test_upsert_comic_unknown_pricing_basis_returns_422(api):
    r = api.post("/api/comics", json={
        "title": "Basis vibes", "issue": "1", "year": 1970, "grade": 4.5,
        "certifier": "cgc", "pricing_basis": "vibes",
    })
    assert r.status_code == 422


def test_list_comics_unknown_certifier_returns_422_not_an_empty_list(api):
    """An empty list reads as "this book has no price on file" — which is
    indistinguishable from the truth and sends the caller off to fetch one."""
    r = api.get("/api/comics", params={"certifier": "CGC"})
    assert r.status_code == 422


def test_list_comics_serves_the_certifier_key_on_every_row(api):
    """The key's PRESENCE is the graded client's deploy-order probe: an old
    server drops the query parameter silently, so the only safe gate is
    whether `certifier` comes back at all (plan KTD "Deploy-order guard")."""
    api.post("/api/comics", json={
        "title": "Probe Comic", "issue": "1", "year": 1970, "grade": 9.4,
        "fmv_low": 10.0, "fmv_high": 20.0,
    })
    rows = api.get("/api/comics", params={"title": "Probe Comic"}).json()
    assert rows and all(
        "certifier" in r and "label" in r and "pricing_basis" in r
        for r in rows
    )


def test_link_fmv_404s_on_the_wrong_certifier_never_the_other_row_ae5(api):
    """AE5: link-fmv for `{comic_id, 9.8, cbcs}` with only a CGC row at 9.8
    returns 404 — it must never hand back the CGC row's id."""
    comic_id, _raw, slab_fmv_id = _seed_raw_and_slab(
        api, title="AE5 CBCS", grade=9.8,
    )
    api.post("/api/bids", json={"item_id": "925000001", "max_bid": 500.0})
    r = api.post("/api/bids/925000001/link-fmv", json={
        "comic_id": comic_id, "grade": 9.8, "certifier": "cbcs",
    })
    assert r.status_code == 404
    assert "certifier=cbcs" in r.json()["detail"]
    # And nothing was linked — a 404 that still wrote a junction row would be
    # the same defect wearing a different status code.
    raw = sqlite3.connect(os.environ["DB_PATH"])
    linked = raw.execute(
        "SELECT COUNT(*) FROM bid_fmvs bf JOIN bids b ON b.id = bf.bid_id "
        "WHERE b.item_id = '925000001'"
    ).fetchone()[0]
    raw.close()
    assert linked == 0
    assert slab_fmv_id is not None


def test_link_fmv_certified_request_lands_on_the_slab_row(api):
    comic_id, raw_fmv_id, slab_fmv_id = _seed_raw_and_slab(
        api, title="Link CGC", grade=9.8,
    )
    api.post("/api/bids", json={"item_id": "925000002", "max_bid": 500.0})
    r = api.post("/api/bids/925000002/link-fmv", json={
        "comic_id": comic_id, "grade": 9.8, "certifier": "cgc",
    })
    assert r.status_code == 200
    assert r.json()["fmv_id"] == slab_fmv_id != raw_fmv_id


def test_link_fmv_without_a_certifier_lands_on_the_raw_row(api):
    comic_id, raw_fmv_id, slab_fmv_id = _seed_raw_and_slab(
        api, title="Link Raw", grade=9.8,
    )
    api.post("/api/bids", json={"item_id": "925000003", "max_bid": 80.0})
    r = api.post("/api/bids/925000003/link-fmv", json={
        "comic_id": comic_id, "grade": 9.8,
    })
    assert r.status_code == 200
    assert r.json()["fmv_id"] == raw_fmv_id != slab_fmv_id


def test_link_fmv_by_series_issue_is_certifier_scoped_too(api):
    """The title strategies are the fallback that keeps link-fmv working when
    `locg_id` was never populated — so they carry the identity as well."""
    _comic_id, raw_fmv_id, slab_fmv_id = _seed_raw_and_slab(
        api, title="Link Series", issue="7", year=1975, grade=8.5,
    )
    api.post("/api/bids", json={"item_id": "925000004", "max_bid": 500.0})
    r = api.post("/api/bids/925000004/link-fmv", json={
        "series": "link series", "issue": "7", "year": 1975, "grade": 8.5,
        "certifier": "cgc",
    })
    assert r.status_code == 200
    assert r.json()["fmv_id"] == slab_fmv_id != raw_fmv_id


def test_extract_comics_raw_title_never_auto_links_to_a_slab_price(api):
    """The nastiest shape: the raw row is an unpriced stub and the CGC row is
    priced. A raw-titled bid must link to NOTHING rather than inherit the
    slab band — this path fires on every bid write, so it is the widest way a
    bid could acquire a price it was never priced against.
    """
    api.post("/api/bids", json={"item_id": "925000010", "max_bid": 40.0})
    # Priced CGC row, no raw price at all.
    slab = api.post("/api/comics", json={
        "title": "Autolink", "issue": "1", "year": 1980,
        "grade": 9.0, "fmv_low": 500.0, "fmv_high": 900.0, "certifier": "cgc",
    })
    assert slab.status_code == 200
    # Guard the guard: `parse_title` yields the first word as the series, so
    # the title below must parse to exactly the seeded book. Without this the
    # test could pass by linking to a different, unpriced comics row and
    # prove nothing about the certifier filter.
    assert parse_title("Autolink #1 1980 VF/NM").series == "Autolink"

    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET ebay_title=? WHERE item_id=?",
        ("Autolink #1 1980 VF/NM", "925000010"),
    )
    raw.commit()
    raw.close()

    assert api.post("/api/extract-comics").status_code == 200
    row = next(s for s in api.get("/api/comics/snipes").json()
               if s["item_id"] == "925000010")
    assert row["cond_grade"] == 9.0, (
        "the auto-link did not reach the seeded book at all — the test would "
        "then pass for the wrong reason"
    )
    assert row["fmv_high"] is None, (
        "a raw-titled bid picked up the CGC band — this is the defect"
    )
    assert row["certifier"] == "none"


def test_extract_comics_cgc_title_links_to_the_cgc_row(api):
    """The other direction: a `CGC` token in the title puts the auto-link on
    the certified row, so the dashboard band matches the book."""
    api.post("/api/bids", json={"item_id": "925000011", "max_bid": 800.0})
    slab = api.post("/api/comics", json={
        "title": "Slabtest", "issue": "1", "year": 1980,
        "grade": 9.0, "fmv_low": 500.0, "fmv_high": 900.0, "certifier": "cgc",
    })
    assert slab.status_code == 200
    assert parse_title("Slabtest #1 1980 CGC 9.0").series == "Slabtest"

    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET ebay_title=? WHERE item_id=?",
        ("Slabtest #1 1980 CGC 9.0", "925000011"),
    )
    raw.commit()
    raw.close()

    assert api.post("/api/extract-comics").status_code == 200
    row = next(s for s in api.get("/api/comics/snipes").json()
               if s["item_id"] == "925000011")
    assert row["fmv_high"] == 900.0
    assert row["certifier"] == "cgc"


def test_verify_raw_row_linked_to_a_certified_item_is_no_fmv_at_certifier(api):
    """Without this verdict the row below verifies `fully_linked` — the one
    verdict that tells the buy flow the cap is backed by a real price for
    this book, while the number came from the raw market."""
    comic_id, raw_fmv_id, _slab = _seed_raw_and_slab(
        api, title="Verify Comic", grade=9.2,
    )
    api.post("/api/bids", json={"item_id": "925000020", "max_bid": 800.0})
    linked = api.post("/api/bids/925000020/link-fmv", json={
        "comic_id": comic_id, "grade": 9.2,
    })
    assert linked.json()["fmv_id"] == raw_fmv_id

    body = api.post("/api/comics/verify", json={"items": [
        {"item_id": "925000020", "grade": 9.2, "certifier": "cgc"}
    ]}).json()
    result = body["results"][0]
    assert result["verdict"] == "no_fmv_at_certifier"
    assert result["found_certifier"] == "none"
    assert "cgc" in result["guidance"] and "none" in result["guidance"]
    assert body["summary"]["issues"] == 1


def test_verify_certified_item_on_its_own_slab_row_is_fully_linked(api):
    comic_id, _raw, slab_fmv_id = _seed_raw_and_slab(
        api, title="Verify Slab", grade=9.2,
    )
    api.post("/api/bids", json={"item_id": "925000021", "max_bid": 800.0})
    linked = api.post("/api/bids/925000021/link-fmv", json={
        "comic_id": comic_id, "grade": 9.2, "certifier": "cgc",
    })
    assert linked.json()["fmv_id"] == slab_fmv_id

    result = api.post("/api/comics/verify", json={"items": [
        {"item_id": "925000021", "grade": 9.2, "certifier": "cgc"}
    ]}).json()["results"][0]
    assert result["verdict"] == "fully_linked"


def test_verify_legacy_item_with_no_certifier_still_verifies_raw(api):
    """Backward compatibility: every pre-BUI-924 fmv row is `none`, so a
    payload that names no certifier verifies exactly as it did before."""
    comic_id, raw_fmv_id, _slab = _seed_raw_and_slab(
        api, title="Verify Legacy", grade=9.2,
    )
    api.post("/api/bids", json={"item_id": "925000022", "max_bid": 80.0})
    assert api.post("/api/bids/925000022/link-fmv", json={
        "comic_id": comic_id, "grade": 9.2,
    }).json()["fmv_id"] == raw_fmv_id
    result = api.post("/api/comics/verify", json={"items": [
        {"item_id": "925000022", "grade": 9.2}
    ]}).json()["results"][0]
    assert result["verdict"] == "fully_linked"


def test_verify_needs_manual_guidance_names_the_graded_reason(api):
    """A graded refusal must not be advised "re-run /comic:fmv" or "use the
    CGC proxy" — neither applies to a slab."""
    api.post("/api/bids", json={"item_id": "925000023", "max_bid": 800.0})
    flagged = api.post("/api/comics", json={
        "title": "Ladder Comic", "issue": "1", "year": 1964, "grade": 9.2,
        "certifier": "cgc", "fmv_flag_reason": "ladder_too_thin",
    })
    comic_id = flagged.json()["comic_id"]
    api.post("/api/bids/925000023/link-fmv", json={
        "comic_id": comic_id, "grade": 9.2, "certifier": "cgc",
    })
    result = api.post("/api/comics/verify", json={"items": [
        {"item_id": "925000023", "grade": 9.2, "certifier": "cgc"}
    ]}).json()["results"][0]
    assert result["verdict"] == "needs_manual"
    assert "ladder_too_thin" in result["guidance"]
    assert "grade rungs" in result["guidance"]


def test_verify_too_sparse_guidance_says_a_rerun_can_price_it(api):
    """BUI-1046: a thin pool fills later, so verify must not say "Do NOT
    re-run" for too_sparse (n=0 rows moved here from fmv_stub in BUI-1029)."""
    api.post("/api/bids", json={"item_id": "925000031", "max_bid": 50.0})
    comic_id = api.post("/api/comics", json={
        "title": "Sparse Comic", "issue": "1", "year": 1970, "grade": 6.0,
        "fmv_flag_reason": "too_sparse",
    }).json()["comic_id"]
    api.post("/api/bids/925000031/link-fmv", json={"comic_id": comic_id, "grade": 6.0})
    result = api.post("/api/comics/verify", json={"items": [
        {"item_id": "925000031", "grade": 6.0}
    ]}).json()["results"][0]
    assert result["verdict"] == "needs_manual"
    assert "too_sparse" in result["guidance"]
    assert "re-run `/comic:fmv` later" in result["guidance"]
    assert "Do NOT" not in result["guidance"]


def _certified_bid_with_price(api, item_id, *, title, certifier, grade=9.2,
                              high=1000.0, max_bid=800.0):
    """A bid linked to an fmv row at `certifier`, with `bids.certifier` set."""
    api.post("/api/bids", json={"item_id": item_id, "max_bid": max_bid})
    payload = {
        "title": title, "issue": "1", "year": 1964, "grade": grade,
        "fmv_low": high / 2, "fmv_high": high,
    }
    if certifier != "none":
        payload["certifier"] = certifier
    comic_id = api.post("/api/comics", json=payload).json()["comic_id"]
    link = {"comic_id": comic_id, "grade": grade}
    if certifier != "none":
        link["certifier"] = certifier
    assert api.post(f"/api/bids/{item_id}/link-fmv", json=link).status_code == 200
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET certifier=?, grade=? WHERE item_id=?",
        (certifier, grade, item_id),
    )
    raw.commit()
    raw.close()
    return comic_id


def test_snipes_and_history_rows_both_carry_the_certifier_in_parity(api):
    """The BUI-50 parity rule applied to the new fields: a `9.2` on the
    dashboard means two different prices depending on these, so the grade
    must never ship without them — on either endpoint."""
    _certified_bid_with_price(
        api, "925000030", title="Parity Slab", certifier="cgc",
    )
    _certified_bid_with_price(
        api, "925000031", title="Parity Raw", certifier="none", high=100.0,
        max_bid=80.0,
    )

    snipes = {r["item_id"]: r for r in api.get("/api/comics/snipes").json()}
    assert snipes["925000030"]["certifier"] == "cgc"
    assert snipes["925000030"]["label"] == "universal"
    assert snipes["925000031"]["certifier"] == "none"

    # Resolve both so they move into the history window.
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=50.0, "
        "auction_end_at=datetime('now','-1 day') "
        "WHERE item_id IN ('925000030','925000031')"
    )
    raw.commit()
    raw.close()

    history = {r["item_id"]: r for r in api.get("/api/comics/history").json()}
    assert history["925000030"]["certifier"] == "cgc"
    assert history["925000030"]["label"] == "universal"
    assert history["925000031"]["certifier"] == "none"
    assert set(snipes["925000030"]) == set(history["925000030"]), (
        "snipes and history rows must stay field-for-field identical — both "
        "go through _build_comics_row (BUI-50)"
    )


def test_seller_reliability_ignores_a_certified_bid(api):
    """A certified book carries a third party's grade, not the seller's own
    claim, so it has no deviation to contribute."""
    _seed_graded_bid(api, "925000040", "slabseller", 9.0, 8.0)  # +1.0, raw
    _seed_graded_bid(api, "925000041", "slabseller", 5.0, 9.8)  # would skew
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET certifier='cgc' WHERE item_id='925000041'"
    )
    raw.commit()
    raw.close()

    body = api.get(
        "/api/seller-reliability", params={"seller": "slabseller"}
    ).json()
    assert body["sample_size"] == 1
    assert body["avg_deviation"] == pytest.approx(1.0)


def test_seller_reliability_still_counts_a_legacy_bid_with_no_certifier(api):
    """`certifier` is NOT NULL DEFAULT 'none', so every pre-migration row is
    inside the new filter rather than silently dropped out of it. Written
    with an explicit NULL-free legacy-shaped insert to prove the default
    does the work."""
    api.post("/api/bids", json={"item_id": "925000042", "max_bid": 50.0})
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET seller='legacyseller', seller_grade=9.0, "
        "photo_grade=7.0 WHERE item_id='925000042'"
    )
    stored = raw.execute(
        "SELECT certifier FROM bids WHERE item_id='925000042'"
    ).fetchone()[0]
    raw.commit()
    raw.close()
    assert stored == "none"

    body = api.get(
        "/api/seller-reliability", params={"seller": "legacyseller"}
    ).json()
    assert body["sample_size"] == 1
    assert body["avg_deviation"] == pytest.approx(2.0)


def test_first_party_outcomes_exclude_a_certified_win(api):
    """A CGC 9.2 win at $900 merged into a raw 9.2 book's comp pool would
    drag its band up by the whole slab premium."""
    _certified_bid_with_price(
        api, "925000050", title="Outcome Comic", certifier="none", high=100.0,
        max_bid=80.0,
    )
    # A CGC win on the SAME book at the same grade.
    api.post("/api/bids", json={"item_id": "925000051", "max_bid": 900.0})
    slab = api.post("/api/comics", json={
        "title": "Outcome Comic", "issue": "1", "year": 1964, "grade": 9.2,
        "fmv_low": 500.0, "fmv_high": 1000.0, "certifier": "cgc",
    })
    comic_id = slab.json()["comic_id"]
    api.post("/api/bids/925000051/link-fmv", json={
        "comic_id": comic_id, "grade": 9.2, "certifier": "cgc",
    })
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=?, certifier=?, "
        "auction_end_at=datetime('now','-2 days') WHERE item_id=?",
        (900.0, "cgc", "925000051"),
    )
    raw.execute(
        "UPDATE bids SET status='WON', winning_bid=?, "
        "auction_end_at=datetime('now','-3 days') WHERE item_id=?",
        (60.0, "925000050"),
    )
    raw.commit()
    raw.close()

    rows = api.get("/api/comics/outcomes", params={
        "title": "Outcome Comic", "issue": "1", "grade": 9.2,
    }).json()
    assert [r["price"] for r in rows] == [60.0]

    slab_rows = api.get("/api/comics/outcomes", params={
        "title": "Outcome Comic", "issue": "1", "grade": 9.2,
        "certifier": "cgc",
    }).json()
    assert [r["price"] for r in slab_rows] == [900.0]


def test_comps_ingest_carries_certifier_label_and_page_quality(api):
    r = api.post("/api/comics/comps", json={
        "comic_id": None,
        "comps": [{
            "pool": "slab", "provider": "sold-comps.com", "product_id": "p1",
            "provenance": "live", "price": 900.0, "grade": 9.2,
            "certifier": "cgc", "label": "signature_series",
            "page_quality": "ow_w",
        }],
    })
    assert r.status_code == 200, r.text
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.row_factory = sqlite3.Row
    row = raw.execute(
        "SELECT certifier, label, page_quality FROM comps WHERE product_id='p1'"
    ).fetchone()
    raw.close()
    assert (row["certifier"], row["label"], row["page_quality"]) == (
        "cgc", "signature_series", "ow_w"
    )


def test_comps_ingest_defaults_to_the_raw_sentinels(api):
    """An older `comic-fmv` posts none of the three; they must land as
    statable facts ('none'/'universal'/'unknown'), never NULL."""
    r = api.post("/api/comics/comps", json={
        "comic_id": None,
        "comps": [{
            "pool": "raw", "provider": "sold-comps.com", "product_id": "p2",
            "provenance": "live", "price": 40.0,
        }],
    })
    assert r.status_code == 200, r.text
    raw = sqlite3.connect(os.environ["DB_PATH"])
    raw.row_factory = sqlite3.Row
    row = raw.execute(
        "SELECT certifier, label, page_quality FROM comps WHERE product_id='p2'"
    ).fetchone()
    raw.close()
    assert (row["certifier"], row["label"], row["page_quality"]) == (
        "none", "universal", "unknown"
    )


def test_comps_ingest_unknown_page_quality_422s_the_whole_batch(api):
    r = api.post("/api/comics/comps", json={
        "comic_id": None,
        "comps": [{
            "pool": "slab", "provider": "sold-comps.com", "product_id": "p3",
            "provenance": "live", "page_quality": "off-white-ish",
        }],
    })
    assert r.status_code == 422


@pytest.mark.parametrize("bad", [123, True, ["cgc"], {"a": 1}])
def test_upsert_comic_non_string_certifier_is_a_422_not_a_500(api, bad):
    """A malformed payload must never be a SERVER error on the money path.

    The coercion runs in `mode="before"`, so it sees the raw JSON value; a
    naive `.strip()` there would raise AttributeError and surface as a 500,
    which reads as "the server is broken" rather than "your payload is".
    """
    r = api.post("/api/comics", json={
        "title": "Bad Certifier", "issue": "1", "year": 1970, "grade": 9.4,
        "certifier": bad,
    })
    assert r.status_code == 422


def test_upsert_comic_explicit_null_certifier_means_raw(api):
    """An explicit `null` is not a third state — it is the raw sentinel."""
    r = api.post("/api/comics", json={
        "title": "Null Certifier", "issue": "1", "year": 1970, "grade": 9.4,
        "fmv_low": 10.0, "fmv_high": 20.0,
        "certifier": None, "label": None,
    })
    assert r.status_code == 200
    assert r.json()["certifier"] == "none"
    assert r.json()["label"] == "universal"


def test_link_fmv_non_string_certifier_is_a_422(api):
    api.post("/api/bids", json={"item_id": "925000060", "max_bid": 50.0})
    r = api.post("/api/bids/925000060/link-fmv", json={
        "comic_id": 1, "grade": 9.0, "certifier": 17,
    })
    assert r.status_code == 422


def test_certifier_from_title_is_fail_closed_on_a_cgc_ready_listing():
    """A recorded decision, not an accident (BUI-925).

    "CGC ready" in a raw listing's title makes the auto-link treat the bid as
    certified, so it links to an unpriced CGC stub instead of the book's real
    raw band: the dashboard shows NO price. That is the fail-closed direction
    and it is the trade this path accepts — all it has is `bids.ebay_title`,
    and the alternative failure (a raw bid inheriting a slab band) is the
    several-times-wrong one. The item-specifics precedence that tells "CGC
    9.8" from "CGC ready" lives in `ebay-fetch --identify` (plan U1), which
    this path never runs.
    """
    assert certifier_from_title("ASM #300 CGC ready, would grade 9.6") == "cgc"
    assert certifier_from_title("ASM #300 VF/NM") == "none"
    assert certifier_from_title(None) == "none"
    # Word-bounded: a longer token that merely contains the letters is not a
    # certifier.
    assert certifier_from_title("CGCS Comics store lot") == "none"
