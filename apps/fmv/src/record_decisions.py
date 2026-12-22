"""BUI-1569: record what the user decided about each refused book.

`comic-fmv` proposes; this command records. It reads the `--out` results file
and a decisions file, then, in this order:

  1. checks every decision, before any write;
  2. in one server transaction, saves each approved or changed cap on the
     refused `fmv` row and logs every proposal, skips included (deploy the
     server first);
  3. writes the overrides file `gixen build-batch --overrides` reads.

The overrides file is what lets a refused book be bid, so it comes last and
any stale copy is removed first: a failed step leaves nothing to bid from.
Every step is safe to repeat, so the fix for a failure is to re-run.

Recording the same results file again replaces what it saved before: a new
number overwrites the old one, and a skip puts back what the row held. A row
that changed for any other reason refuses the save. The server decides which
case it is (`_apply_curated_cap` in the overlay's `db.py`).

Decisions file: a JSON list, one object per decided book.

    {"item_id": "123", "decision": "approve", "max_bid": 60}  the number shown
    {"item_id": "123", "decision": "approve"}                 a Skip proposal
    {"item_id": "123", "decision": "change", "max_bid": 75}
    {"item_id": "123", "decision": "skip"}

Every refused book needs one. A priced or `ledger-advisory` row may have one
too (`change`, `skip`, or `group`): it only reaches the overrides file,
because a bid choice on a priced book is not a curated price.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import click
import requests

import fmv_runner

DECISIONS = ("approve", "change", "skip")
PROPOSALS_PATH = "/api/comics/fmv-proposals"
_DECISION_KEYS = {"item_id", "decision", "max_bid", "group"}


class DecisionError(Exception):
    """The inputs, or the server, do not allow recording these decisions."""


def _money(value: Any) -> str:
    return "Skip" if value is None else f"${value:g}"


def _read_list(path: str, what: str) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise DecisionError(f"cannot read the {what} file {path}: {e}") from e
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise DecisionError(f"the {what} file must be a JSON list of objects")
    return data


def _index(rows: list[dict], what: str, get_id) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in rows:
        raw = get_id(row)
        if raw is None or str(raw).strip() == "":
            continue
        item_id = str(raw)
        if item_id in out:
            raise DecisionError(f"item_id {item_id} appears twice in the {what} file")
        out[item_id] = row
    return out


def _number(value: Any, item_id: str) -> float | int:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise DecisionError(f"item_id {item_id}: max_bid must be a positive "
                            f"number, got {value!r}")
    return fmv_runner._whole(value)


def _label(row: dict) -> str:
    inp = row.get("input") or {}
    return (f"{inp.get('title', '?')} #{inp.get('issue', '?')} "
            f"({inp.get('year') or 'no year'})")


def _decide(item_id: str, row: dict, decision: dict) -> dict:
    """Check one decision against its row. Returns `{decision, final}`:
    `final` is the approved number, None when skipped."""
    unknown = set(decision) - _DECISION_KEYS
    if unknown:
        raise DecisionError(f"item_id {item_id}: unknown key(s) {sorted(unknown)}")
    kind = decision.get("decision")
    if kind not in DECISIONS:
        raise DecisionError(f"item_id {item_id}: decision must be one of "
                            f"{', '.join(DECISIONS)}, got {kind!r}")
    number = decision.get("max_bid")
    if number is not None:
        number = _number(number, item_id)

    if kind == "skip":
        if number is not None:
            raise DecisionError(f"item_id {item_id}: a skip takes no max_bid")
        return {"decision": "skip", "final": None}

    fmv = row.get("fmv") or {}
    refused = bool(fmv.get("flag_reason"))
    proposal = row.get("proposal") or {}
    if row.get("fmv") is None:
        raise DecisionError(
            f"item_id {item_id} ({_label(row)}) was never priced "
            f"(source {row.get('source')!r}), so only skip is allowed; fix the "
            "failure and re-run comic-fmv")
    if refused:
        if "max_bid" not in proposal:
            raise DecisionError(
                f"item_id {item_id}: the results file has no proposal for this "
                "refused book; re-run comic-fmv with the current version")
        offered = proposal["max_bid"]
    elif fmv.get("ledger_advisory"):
        offered = None
        if kind == "approve":
            raise DecisionError(f"item_id {item_id}: a ledger-advisory row has "
                                "no proposed number to approve")
    else:
        offered = fmv.get("max_bid")

    if kind == "approve":
        # The approval names the number the user saw. A results file replaced
        # after the table was shown must not turn it into a different bid.
        if number != offered:
            raise DecisionError(
                f"item_id {item_id}: approved {_money(number)} but the results "
                f"file proposes {_money(offered)}; approve must repeat the "
                "proposed max_bid (omit it for a Skip), or use change")
        final = offered
    else:
        if number is None:
            raise DecisionError(f"item_id {item_id}: change needs a max_bid")
        final = number
        if refused and final == offered:
            kind = "approve"

    if refused and final is not None and not _row_ids(row)[1]:
        raise DecisionError(
            f"item_id {item_id} ({_label(row)}): comic-fmv stored no row "
            "for this book (a --probe results file?), so its price cannot "
            "be saved; re-run comic-fmv without --probe, or skip it")
    return {"decision": kind, "final": final}


def _row_ids(row: dict) -> tuple[int | None, int | None]:
    """The row's `(comic_id, fmv_id)`, from wherever its source keeps them
    (the same rule as `_brief_row`)."""
    if "comic_id" in row:
        return row.get("comic_id"), row.get("fmv_id")
    db_row = row.get("db_row") or {}
    return db_row.get("id"), db_row.get("fmv_id")


def _note(row: dict, verdict: dict, auctions: int) -> str:
    """The new first part of `fmv.notes`; the server keeps the old notes after
    it."""
    offered = row["proposal"]["max_bid"]
    final = _money(verdict["final"])
    if verdict["decision"] == "approve":
        lead = f"ceiling cap {final} accepted as proposed"
    elif offered is None:
        lead = f"bid cap {final} set by the user; the tool proposed Skip"
    else:
        lead = f"bid cap changed by the user from {_money(offered)} to {final}"
    if auctions > 1:
        lead += f" (lowest of the {auctions} approved for this book)"
    return f"curated (BUI-1569): {lead}"


def _saves(refused: dict[str, dict], verdicts: dict[str, dict]
           ) -> tuple[list[dict], list[str]]:
    """One save per stored row, plus a line for each book approved at more than
    one number.

    Two auctions of one book share a row, which holds one cap: the LOWEST
    approved number, so it can never raise a later bid. A skip beside an
    approval does not count. When every auction is skipped the cap is null,
    which undoes a number saved from this same results file.
    """
    by_row: dict[int, list[str]] = {}
    for item_id, row in refused.items():
        fmv_id = _row_ids(row)[1]
        if fmv_id is not None:
            by_row.setdefault(fmv_id, []).append(item_id)
    saves, lines = [], []
    for fmv_id, items in by_row.items():
        approved = sorted((i for i in items if verdicts[i]["final"] is not None),
                          key=lambda i: verdicts[i]["final"])
        if not approved:
            saves.append({"fmv_id": fmv_id, "cap": None})
            continue
        # The run may write the row once per auction; the last write is what
        # it left stored.
        newest = max((refused[i].get("db_row") or {} for i in items),
                     key=lambda d: d.get("fmv_updated_at") or "")
        lowest = approved[0]
        if not newest.get("fmv_updated_at"):
            raise DecisionError(
                f"item_id {lowest} ({_label(refused[lowest])}): the results "
                "file does not say when its stored row was written. Deploy the "
                "comics server (./scripts/deploy.sh), then re-run comic-fmv")
        saves.append({
            "fmv_id": fmv_id, "cap": verdicts[lowest]["final"],
            # The auction's year, not the stored row's: it says which volume
            # the user was looking at.
            "year": fmv_runner._coerce_year(
                (refused[lowest].get("input") or {}).get("year")),
            "note": _note(refused[lowest], verdicts[lowest], len(approved)),
            "seen": {k: newest.get(f"fmv_{k}")
                     for k in ("provenance", "ceiling_cap", "flag_reason",
                               "notes", "comps", "updated_at")}})
        numbers = [_money(verdicts[i]["final"]) for i in approved]
        if len(set(numbers)) > 1:
            lines.append(
                f"{_label(refused[lowest])}: approved at {', '.join(numbers)} "
                f"for {len(approved)} auctions. Each auction bids its own "
                f"number; the lowest, {numbers[0]}, is the saved cap.")
    return saves, lines


def _post(server_url: str, body: dict) -> dict:
    """Save and log in one call. The server does both or neither."""
    url = f"{server_url}{PROPOSALS_PATH}"
    deploy = ("the comics server predates BUI-1569: deploy it first "
              "(./scripts/deploy.sh)")
    try:
        resp = requests.post(url, json=body, timeout=30)
        if resp.status_code in (404, 405):
            raise DecisionError(deploy)
        if resp.status_code in (409, 422):
            raise DecisionError(f"nothing was saved or logged: {_detail(resp)}")
        resp.raise_for_status()
        answer = resp.json()
    except (requests.RequestException, ValueError) as e:
        raise DecisionError(f"the comics server did not confirm the save: {e}"
                            ) from e
    if (not isinstance(answer, dict) or "saved" not in answer
            or answer.get("logged", 0) + answer.get("duplicates", 0)
            != len(body["proposals"])):
        raise DecisionError(f"unexpected answer from {url}: {deploy}")
    return answer


def _detail(resp: requests.Response) -> Any:
    try:
        return resp.json()["detail"]
    except (ValueError, KeyError, TypeError):
        return resp.text


def _log_row(item_id: str, row: dict, verdict: dict) -> dict:
    book, proposal = row.get("input") or {}, row["proposal"]
    comic_id, fmv_id = _row_ids(row)
    return {
        "item_id": item_id, "comic_id": comic_id, "fmv_id": fmv_id,
        "grade": book.get("grade"),
        "certifier": fmv_runner._book_certifier(book),
        "label": fmv_runner._book_label(book),
        "flag_reason": row["fmv"]["flag_reason"],
        "path": proposal["path"],
        "source": "curated" if proposal.get("curated") else "tool",
        "proposed_max_bid": proposal["max_bid"],
        "final_max_bid": verdict["final"],
        "decision": verdict["decision"],
        "evidence": proposal.get("evidence"),
    }


def _override(verdict: dict, decision: dict, refused: bool) -> dict:
    out: dict = {}
    if verdict["decision"] == "skip" or (refused and verdict["final"] is None):
        out["skip"] = True
    elif refused or verdict["decision"] == "change":
        out["max_bid"] = verdict["final"]
    if decision.get("group") is not None and "skip" not in out:
        out["group"] = decision["group"]
    return out


def record(*, results_path: str, decisions_path: str, overrides_path: str,
           server_url: str | None, probe: bool = False) -> dict[str, dict]:
    """Run the three steps above. Returns the overrides. Raises DecisionError,
    with no overrides file on disk, when any step fails."""
    if Path(overrides_path).resolve() in (Path(results_path).resolve(),
                                          Path(decisions_path).resolve()):
        raise DecisionError("--overrides-out must not be an input file")
    if not probe:
        try:
            Path(overrides_path).unlink(missing_ok=True)
        except OSError as e:
            raise DecisionError(f"cannot replace {overrides_path}: {e}") from e
    results = _read_list(results_path, "results")
    decisions = _index(_read_list(decisions_path, "decisions"), "decisions",
                       lambda d: d.get("item_id"))
    if not server_url:
        raise DecisionError("COMICS_SERVER_URL must be set")

    rows = _index(results, "results",
                  lambda r: (r.get("input") or {}).get("item_id"))
    unknown = sorted(set(decisions) - set(rows))
    if unknown:
        raise DecisionError(f"decision(s) for item_id(s) not in the results "
                            f"file: {', '.join(unknown)}")
    refused_rows = [r for r in results if (r.get("fmv") or {}).get("flag_reason")]
    no_id = [_label(r) for r in refused_rows
             if not (r.get("input") or {}).get("item_id")]
    if no_id:
        raise DecisionError("refused book(s) with no item_id cannot be "
                            f"recorded: {', '.join(no_id)}")
    refused = {i: r for i, r in rows.items()
               if (r.get("fmv") or {}).get("flag_reason")}
    undecided = [f"{i} ({_label(r)})" for i, r in refused.items()
                 if i not in decisions]
    if undecided:
        raise DecisionError(f"{len(undecided)} refused book(s) have no "
                            f"decision: {', '.join(undecided)}")

    verdicts = {i: _decide(i, rows[i], d) for i, d in decisions.items()}
    for i, r in refused.items():
        if not isinstance(r.get("proposal"), dict):
            raise DecisionError(f"item_id {i}: the results file has no proposal "
                                "for this refused book; re-run comic-fmv")
    overrides = {i: o for i, d in decisions.items()
                 if (o := _override(verdicts[i], d, i in refused))}
    # Rows from two runs cannot share one file: a save is recognized, and
    # undone, by the run it came from.
    run_ids = {r.get("run_id") for r in refused.values()}
    if refused and (len(run_ids) != 1 or None in run_ids):
        raise DecisionError("the results file is not from one comic-fmv run; "
                            "re-run comic-fmv and use its --out file as is")
    saves, lines = _saves(refused, verdicts)
    if probe:
        return overrides

    answer: dict = {"saved": [], "restored": []}
    if refused:
        answer = _post(server_url, {
            "run_id": run_ids.pop(), "saves": saves,
            "proposals": [_log_row(i, r, verdicts[i])
                          for i, r in refused.items()]})
    try:
        Path(overrides_path).write_text(json.dumps(overrides, indent=2))
    except OSError as e:
        raise DecisionError(f"cannot write {overrides_path}: {e}") from e
    for line in lines:
        click.echo(line)
    click.echo(f"recorded {len(refused)} refused book(s): "
               f"{len(answer['saved'])} curated price(s) saved, "
               f"{len(answer['restored'])} put back to what was stored before; "
               f"overrides in {overrides_path}")
    return overrides


def run_record_decisions(*, results_path: str, decisions_path: str,
                         overrides_path: str, server_url: str | None,
                         probe: bool = False) -> int:
    """CLI entry. Returns the exit code."""
    try:
        overrides = record(
            results_path=results_path, decisions_path=decisions_path,
            overrides_path=overrides_path, server_url=server_url, probe=probe)
    except DecisionError as e:
        click.echo(f"Error: {e}\nNo overrides file was written. Fix this and "
                   "re-run; repeating a finished step is safe.", err=True)
        return 1
    if probe:
        click.echo("PROBE: decisions are valid; nothing was saved, logged, or "
                   f"written. Overrides would be: {json.dumps(overrides)}")
    return 0
