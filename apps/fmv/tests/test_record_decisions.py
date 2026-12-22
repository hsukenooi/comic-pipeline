"""BUI-1569: proposals for refused books, and recording what the user decided.

The save itself is tested against the real server in
`plugins/gixen-overlay/tests/test_fmv_proposals.py`; this file covers the
proposal text and everything that must stop an unapproved bid.
"""

import copy
import json
from json import dumps

import pytest
from click.testing import CliRunner

import fmv_cli
import fmv_runner
import record_decisions

CEILING = {"cap": 60, "reason": "capped", "ceiling": 110.0, "rung_grade": 7.0,
           "rung_n": 2, "n_above": 3, "factor": 0.6}


def _fmv(**kw):
    return {"flag_reason": "one_sided", "fmv_low": None, "fmv_high": None,
            "max_bid": None, "n": 3, "cv_pct": "44%", "confidence": "LOW", **kw}


WRITTEN = "2026-12-22T01:02:03.000004+00:00"

CAPPED = _fmv(max_bid=60, ceiling_cap=60, pricing_basis="ceiling",
              ceiling=CEILING)


def _row(item_id="1", fmv=None, source="fresh", **kw):
    row = {"input": {"item_id": item_id, "title": "X", "issue": "1",
                     "year": 1970, "grade": 6.0},
           "fmv": copy.deepcopy(CAPPED if fmv is None else fmv),
           "db_row": {"id": 7, "fmv_provenance": "machine",
                      "fmv_ceiling_cap": 60.0, "fmv_updated_at": WRITTEN,
                      "fmv_flag_reason": "one_sided", "fmv_notes": "n",
                      "fmv_comps": 3},
           # One stored row per auction, unless a test says otherwise.
           "comic_id": 7, "fmv_id": 70 + int(item_id or 0), "run_id": "run",
           "source": source, **kw}
    row["proposal"] = fmv_runner._build_proposal(row)
    return row


# ─── Proposals ────────────────────────────────────────────────────────────────

def test_a_capped_refusal_proposes_its_cap_with_evidence():
    assert _row()["proposal"] == {
        "path": "ceiling_cap", "max_bid": 60, "curated": False,
        "old_cap": False,
        "evidence": "0.60 x $110, the median of 2 sales at 7, the lowest "
                    "grade at or above this one; 3 sales at or above"}


@pytest.mark.parametrize("fmv,words", [
    (_fmv(ceiling={"cap": None, "reason": "one_sided_below"}),
     "every sale is below the target grade"),
    (_fmv(ceiling={"cap": None, "reason": "one_comp_above"}),
     "only one sale at or above"),
    (_fmv(ceiling={**CEILING, "cap": None, "reason": "zero_cap",
                   "ceiling": 4.0}), "rounds down to $0 (0.60 x $4)"),
    (_fmv(ceiling=CEILING), "could not be saved"),
    (_fmv(), "ceiling cap is turned off"),
    (_fmv(flag_reason="too_sparse",
          ceiling={"cap": None, "reason": "not_shape_refusal"}),
     "fewer than two usable sales"),
    (_fmv(variant_dropped="Newsstand"), "base cover"),
    (_fmv(flag_reason="ladder_non_monotone", graded=True,
          exact_sales_detail=[{"price": 700, "sold_date": "2026-09-17"}]),
     "out of order; exact=$700@2026-09-17"),
    (_fmv(flag_reason="too_sparse", active_ask_low=95.0, active_ask_n=3),
     "asks from $95 (n3), not a sold price"),
])
def test_an_uncapped_refusal_proposes_skip_and_says_why(fmv, words):
    proposal = _row(fmv=fmv)["proposal"]
    assert proposal["path"] == "skip" and proposal["max_bid"] is None
    assert words in proposal["evidence"]


def test_every_flag_reason_has_words():
    import re
    from pathlib import Path
    models = (Path(__file__).parents[3] / "plugins" / "gixen-overlay" / "src"
              / "gixen_overlay" / "models.py").read_text()
    block = re.search(r"FMV_FLAG_REASONS = \((.*?)\n\)", models, re.S).group(1)
    reasons = set(re.findall(r'"(\w+)"', block))
    assert {"one_sided", "outside_ladder"} <= reasons
    # Retired: the client no longer emits it (BUI-930).
    assert reasons - {"graded_mode_unavailable"} == set(fmv_runner._REFUSAL_WORDS)


@pytest.mark.parametrize("row", [
    {"fmv": {"fmv_low": 10, "fmv_high": 20, "max_bid": 15}, "source": "fresh"},
    {"fmv": {"fmv_low": 10, "fmv_high": 20, "max_bid": None,
             "ledger_advisory": True}, "source": "ledger-advisory"},
    {"fmv": None, "source": "skipped_lookup_error"},
    {"fmv": None, "source": "error"},
])
def test_only_a_refusal_gets_a_proposal(row):
    assert fmv_runner._build_proposal(row) is None


def test_a_curated_row_with_no_cap_stays_refused_and_unbid():
    fmv = fmv_runner._fmv_from_db_row({
        "fmv_low": None, "fmv_high": None, "fmv_flag_reason": "too_sparse",
        "fmv_provenance": "hand"})
    assert fmv["flag_reason"] == "too_sparse" and fmv["max_bid"] is None
    row = _row(fmv=fmv, source=fmv_runner.SOURCE_HAND_PRICED)
    assert row["proposal"]["path"] == "skip"
    fmv_runner._print_table([row])


# ─── Recording ────────────────────────────────────────────────────────────────

@pytest.fixture
def server(monkeypatch):
    """A comics server that accepts everything; `calls` records the writes."""
    class Server:
        calls: list = []
        status = 200
        body: object = None
        error: Exception | None = None
    s = Server()
    s.calls = []

    def post(url, *, json, timeout):
        assert url == "http://s" + record_decisions.PROPOSALS_PATH
        if s.error:
            raise s.error
        resp = record_decisions.requests.Response()
        resp.status_code, resp.url = s.status, url
        body = s.body if s.body is not None else {
            "logged": len(json["proposals"]), "duplicates": 0,
            "saved": [x["fmv_id"] for x in json["saves"] if x["cap"]],
            "restored": []}
        resp._content = dumps(body).encode()
        if s.status == 200:
            s.calls.append(json)
        return resp
    monkeypatch.setattr(record_decisions.requests, "post", post)
    return s


@pytest.fixture
def record(tmp_path, server):
    out = tmp_path / "overrides.json"

    def go(rows, decisions, *extra):
        # A leftover from an earlier run, holding approvals nobody gave now.
        out.write_text('{"1": {"max_bid": 999}}')
        (tmp_path / "r.json").write_text(json.dumps(rows))
        (tmp_path / "d.json").write_text(
            decisions if isinstance(decisions, str) else json.dumps(decisions))
        res = CliRunner().invoke(fmv_cli.cli, [
            "--record-decisions", str(tmp_path / "d.json"),
            "--results", str(tmp_path / "r.json"),
            "--overrides-out", str(out), "--server-url", "http://s", *extra])
        return res, (json.loads(out.read_text()) if out.exists() else None)
    return go


def _approve(item_id="1", max_bid=60):
    return {"item_id": item_id, "decision": "approve", "max_bid": max_bid}


def test_every_kind_of_decision(record, server):
    skip = _fmv(flag_reason="too_sparse")
    priced = {"fmv_low": 10, "fmv_high": 20, "max_bid": 15}
    res, overrides = record(
        [_row("1"), _row("2"), _row("3"), _row("4", skip), _row("5", skip),
         _row("6", priced), _row("7", priced)],
        [_approve("1"),
         {"item_id": "2", "decision": "change", "max_bid": 75, "group": 3},
         {"item_id": "3", "decision": "skip"},
         {"item_id": "4", "decision": "approve"},
         {"item_id": "5", "decision": "change", "max_bid": 20.5},
         {"item_id": "6", "decision": "change", "max_bid": 18}])
    assert res.exit_code == 0, res.output
    assert overrides == {
        "1": {"max_bid": 60}, "2": {"max_bid": 75, "group": 3},
        "3": {"skip": True}, "4": {"skip": True}, "5": {"max_bid": 20.5},
        "6": {"max_bid": 18}}
    (call,) = server.calls
    assert call["run_id"] == "run"
    seen = {"provenance": "machine", "ceiling_cap": 60.0,
            "flag_reason": "one_sided", "notes": "n", "comps": 3,
            "updated_at": WRITTEN}
    assert {x["year"] for x in call["saves"] if x["cap"]} == {1970}
    assert [(x["fmv_id"], x["cap"], x.get("seen")) for x in call["saves"]] == [
        (71, 60, seen), (72, 75, seen), (73, None, None), (74, None, None),
        (75, 20.5, seen)]
    log = call["proposals"]
    # The priced rows are bid choices, not refusals: neither saved nor logged.
    assert [(p["item_id"], p["path"], p["proposed_max_bid"], p["decision"],
             p["final_max_bid"]) for p in log] == [
        ("1", "ceiling_cap", 60, "approve", 60),
        ("2", "ceiling_cap", 60, "change", 75),
        ("3", "ceiling_cap", 60, "skip", None),
        ("4", "skip", None, "approve", None),
        ("5", "skip", None, "change", 20.5)]


ADVISORY = {"fmv_low": 10, "fmv_high": 20, "max_bid": None,
            "ledger_advisory": True}


@pytest.mark.parametrize("rows,decisions,words", [
    ([_row("1"), _row("2")], [_approve("1")], "no decision: 2 (X #1 (1970))"),
    ([_row()], [], "no decision"),
    ([_row()], [_approve(max_bid=90)], "approved $90"),
    ([_row()], [{"item_id": "1", "decision": "approve"}], "proposes $60"),
    ([_row(fmv=_fmv())], [_approve()], "proposes Skip"),
    ([_row()], [_approve(), _approve()], "twice"),
    ([_row(), _row()], [_approve()], "twice"),
    ([_row()], [_approve(), _approve("9")], "not in the results"),
    ([_row()], [{"item_id": "1", "decision": "change"}], "needs a max_bid"),
    ([_row()], [{"item_id": "1", "decision": "yes"}], "must be one of"),
    ([_row()], [{"item_id": "1", "decision": "skip", "max_bid": 5}],
     "takes no max_bid"),
    ([_row()], [{"item_id": "1", "decision": "change", "maxbid": 5}],
     "unknown key"),
    *[([_row()], [{"item_id": "1", "decision": "change", "max_bid": bad}],
       "positive") for bad in (0, -5, True, "75", float("nan"), float("inf"))],
    ([{**_row(), "proposal": None}], [_approve()], "no proposal"),
    ([{**_row(), "proposal": None}], [{"item_id": "1", "decision": "skip"}],
     "no proposal"),
    ([_row(None)], [], "no item_id"),
    ([{**_row(), "comic_id": None, "fmv_id": None}], [_approve()],
     "stored no row"),
    ([{"input": {"item_id": "1"}, "fmv": None,
       "source": "skipped_lookup_error"}],
     [{"item_id": "1", "decision": "change", "max_bid": 50}], "never priced"),
    ([_row(fmv=ADVISORY, source="ledger-advisory")],
     [{"item_id": "1", "decision": "approve"}], "ledger-advisory"),
    ([_row()], "not json", "cannot read"),
    ([_row("1"), {**_row("2"), "run_id": "other"}],
     [_approve("1"), _approve("2")], "not from one comic-fmv run"),
    ([{**_row(), "run_id": None}], [_approve()], "not from one comic-fmv run"),
    # Priced against a server that does not report the stored state.
    ([{**_row(), "db_row": {"id": 7}}], [_approve()], "Deploy the comics"),
])
def test_bad_input_writes_nothing_and_leaves_no_overrides(
        record, server, rows, decisions, words):
    res, overrides = record(rows, decisions)
    assert res.exit_code == 1
    assert words in res.output
    assert overrides is None and server.calls == []


@pytest.mark.parametrize("status,body,words", [
    (404, {"detail": "Not Found"}, "deploy it first"),
    (405, {}, "deploy it first"),
    (200, [], "deploy it first"),
    (200, {"logged": 1, "duplicates": 0}, "deploy it first"),
    (200, {"logged": 0, "duplicates": 0, "saved": []}, "unexpected answer"),
    (409, {"detail": "X #1: the stored price changed"}, "X #1: the stored"),
    (422, {"detail": "bad"}, "nothing was saved or logged: bad"),
    (500, {}, "did not confirm"),
])
def test_a_server_failure_is_loud_and_leaves_no_overrides(
        record, server, status, body, words):
    server.status, server.body = status, body
    res, overrides = record([_row()], [_approve()])
    assert res.exit_code == 1 and words in res.output
    assert overrides is None


def test_an_unreachable_server_leaves_no_overrides(record, server):
    server.error = record_decisions.requests.ConnectionError("down")
    res, overrides = record([_row()], [_approve()])
    assert res.exit_code == 1 and "did not confirm" in res.output
    assert overrides is None


@pytest.mark.parametrize("missing", ["--record-decisions", "--results"])
def test_a_missing_input_file_removes_the_old_overrides(tmp_path, missing):
    f, out = tmp_path / "f.json", tmp_path / "overrides.json"
    f.write_text("[]")
    out.write_text('{"1": {"max_bid": 999}}')
    paths = {"--record-decisions": str(f), "--results": str(f),
             missing: str(tmp_path / "nope.json")}
    res = CliRunner().invoke(fmv_cli.cli, [
        *(x for pair in paths.items() for x in pair),
        "--overrides-out", str(out), "--server-url", "http://s"])
    assert res.exit_code == 1 and "cannot read" in res.output
    assert not out.exists()


def test_probe_checks_without_writing(record, server):
    res, overrides = record([_row()], [_approve()], "--probe")
    assert res.exit_code == 0 and "PROBE" in res.output
    assert server.calls == []
    assert overrides == {"1": {"max_bid": 999}}  # not ours to touch


def test_cli_refuses_a_partial_or_mixed_call(tmp_path):
    f = tmp_path / "f.json"
    f.write_text("[]")
    for args in (["--record-decisions", str(f)],
                 ["--results", str(f), "--batch", str(f)],
                 ["--record-decisions", str(f), "--results", str(f),
                  "--overrides-out", "o", "--batch", str(f)]):
        assert CliRunner().invoke(fmv_cli.cli, args).exit_code == 2


def test_overrides_out_cannot_destroy_an_input(tmp_path):
    f = tmp_path / "f.json"
    f.write_text("[]")
    code = record_decisions.run_record_decisions(
        results_path=str(f), decisions_path=str(f), overrides_path=str(f),
        server_url="http://s")
    assert code == 1 and f.read_text() == "[]"
