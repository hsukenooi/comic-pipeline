"""BUI-1569: record what the user decided about each refused book.

`comic-fmv` proposes; this command records. It reads the `--out` results file
and a decisions file, then, in this order:

  1. checks every decision, before any write;
  2. checks the comics server can store the log (deploy the server first);
  3. saves each approved or changed cap on the refused `fmv` row;
  4. logs every proposal, skips included, for later scoring;
  5. writes the overrides file `gixen build-batch --overrides` reads.

The overrides file is what lets a refused book be bid, so it comes last and
any stale copy is removed first: a failed step leaves nothing to bid from.
Every step is safe to repeat, so the fix for a failure is to re-run.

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
    return f"{inp.get('title', '?')} #{inp.get('issue', '?')}"


def _decide(item_id: str, row: dict, decision: dict) -> dict:
    """Check one decision against its row. Returns `{decision, final, save}`:
    `final` is the approved number (None when skipped), `save` whether it must
    be written to the comics server."""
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
        return {"decision": "skip", "final": None, "save": False}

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

    save = False
    if refused and final is not None:
        # An unchanged curated cap is already stored, with its own note.
        save = not (kind == "approve" and proposal.get("curated"))
        if not _row_ids(row)[1]:
            raise DecisionError(
                f"item_id {item_id} ({_label(row)}): comic-fmv stored no row "
                "for this book (a --probe results file?), so its price cannot "
                "be saved; re-run comic-fmv without --probe, or skip it")
    return {"decision": kind, "final": final, "save": save}


def _row_ids(row: dict) -> tuple[int | None, int | None]:
    """The row's `(comic_id, fmv_id)`, from wherever its source keeps them
    (the same rule as `_brief_row`)."""
    if "comic_id" in row:
        return row.get("comic_id"), row.get("fmv_id")
    db_row = row.get("db_row") or {}
    return db_row.get("id"), db_row.get("fmv_id")


def _identity(row: dict) -> dict:
    """The book to write as. A curated row was found by the guard, possibly
    through `locg_id`, so the stored title, issue, year, and variant are the
    write's key, not the batch's spelling of them."""
    book = dict(row.get("input") or {})
    if row.get("source") == fmv_runner.SOURCE_HAND_PRICED:
        db_row = row.get("db_row") or {}
        for key in ("title", "issue", "year", "variant"):
            book[key] = db_row.get(key)
    return book


def _note(row: dict, verdict: dict) -> str:
    offered = row["proposal"]["max_bid"]
    final = _money(verdict["final"])
    if verdict["decision"] == "approve":
        lead = f"ceiling cap {final} accepted as proposed"
    elif offered is None:
        lead = f"bid cap {final} set by the user; the tool proposed Skip"
    else:
        lead = f"bid cap changed by the user from {_money(offered)} to {final}"
    old = ((row.get("db_row") or {}).get("fmv_notes")
           if row.get("source") == fmv_runner.SOURCE_HAND_PRICED
           else fmv_runner._build_notes(row["fmv"]))
    return f"curated (BUI-1569): {lead}" + (f" | {old}" if old else "")


def _save_body(row: dict, verdict: dict) -> dict:
    """The `POST /api/comics` body. The book stays REFUSED: low/high are null
    and the number goes in `fmv_ceiling_cap`, so no report reads a deliberately
    low cap as a fair value."""
    book, fmv = _identity(row), row["fmv"]
    anchor = fmv.get("ungraded_anchor") or {}
    db_row = row.get("db_row") or {}
    body = {
        "title": book["title"],
        "issue": str(book["issue"]),
        "year": book.get("year"),
        "grade": book["grade"],
        "fmv_low": None,
        "fmv_high": None,
        "fmv_comps": fmv.get("n"),
        "fmv_confidence": fmv_runner._confidence_to_db_label(
            fmv.get("confidence") or "LOW"),
        "fmv_notes": _note(row, verdict),
        "fmv_flag_reason": fmv["flag_reason"],
        "fmv_ungraded_anchor": anchor.get(
            "median", db_row.get("fmv_ungraded_anchor")),
        "fmv_ungraded_anchor_n": anchor.get(
            "n", db_row.get("fmv_ungraded_anchor_n")),
        "fmv_provenance": fmv_runner._PROVENANCE_HAND,
        "pricing_basis": fmv_runner._CEILING_BASIS,
        "fmv_ceiling_cap": verdict["final"],
        **fmv_runner._price_identity_kwargs(book),
    }
    for key in ("locg_id", "locg_variant_id", "variant"):
        if book.get(key):
            body[key] = book[key]
    return body


def _check_target(server_url: str, item_id: str, row: dict) -> None:
    """Refuse a save that would not land on the refused row `comic-fmv` wrote,
    or that would wipe a price stored since the results file was made."""
    book = _identity(row)
    identity = fmv_runner._write_identity(book)
    if identity is None:
        raise DecisionError(f"item_id {item_id}: no title/issue to save under")
    title, issue, variant = identity
    try:
        stored = fmv_runner._db_lookup_by_identity(
            server_url, title=title, issue=issue, grade=book["grade"],
            variant=variant, **fmv_runner._price_identity_kwargs(book))
    except fmv_runner._DbLookupFailed as e:
        raise DecisionError(f"item_id {item_id}: {e}") from e
    fmv_id = _row_ids(row)[1]
    match = [r for r in stored if r.get("fmv_id") == fmv_id]
    if not match:
        raise DecisionError(
            f"item_id {item_id} ({_label(row)}): the stored row fmv_id "
            f"{fmv_id} no longer matches this book; re-run comic-fmv")
    if match[0].get("fmv_low") is not None or match[0].get("fmv_high") is not None:
        raise DecisionError(
            f"item_id {item_id} ({_label(row)}): the comics server now holds a "
            "price for this book, so the results file is out of date; re-run "
            "comic-fmv")


def _check_server(server_url: str) -> None:
    url = f"{server_url}{PROPOSALS_PATH}"
    try:
        resp = requests.get(url, params={"limit": 1}, timeout=15)
        resp.raise_for_status()
        body = resp.json()
    except (requests.RequestException, ValueError) as e:
        raise DecisionError(
            f"the comics server cannot log proposals ({e}). If it is running, "
            "it predates BUI-1569: deploy it first (./scripts/deploy.sh)") from e
    if not isinstance(body, dict) or not isinstance(body.get("proposals"), list):
        raise DecisionError(
            f"unexpected answer from {url}: the comics server predates "
            "BUI-1569; deploy it first (./scripts/deploy.sh)")


def _log_row(item_id: str, row: dict, verdict: dict) -> dict:
    book, proposal = _identity(row), row["proposal"]
    comic_id, fmv_id = _row_ids(row)
    return {
        "item_id": item_id, "comic_id": comic_id, "fmv_id": fmv_id,
        "grade": book.get("grade"),
        "certifier": fmv_runner._book_certifier(book),
        "label": fmv_runner._book_label(book),
        "flag_reason": row["fmv"]["flag_reason"],
        "path": proposal["path"],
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
    """Run the five steps above. Returns the overrides. Raises DecisionError,
    with no overrides file on disk, when any step fails."""
    if Path(overrides_path).resolve() in (Path(results_path).resolve(),
                                          Path(decisions_path).resolve()):
        raise DecisionError("--overrides-out must not be an input file")
    if not probe:
        Path(overrides_path).unlink(missing_ok=True)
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
    if probe:
        return overrides

    saves = [i for i in refused if verdicts[i]["save"]]
    if refused:
        _check_server(server_url)
    for i in saves:
        _check_target(server_url, i, rows[i])
    for i in saves:
        stored = fmv_runner._post_json(
            f"{server_url}/api/comics", _save_body(rows[i], verdicts[i]),
            what=f"curated price for {_label(rows[i])}", hard_fail=False)
        if stored is None:
            raise DecisionError(f"item_id {i}: the curated price was not saved")
        if fmv_runner._extract_ids(stored) != _row_ids(rows[i]):
            raise DecisionError(
                f"item_id {i}: the curated price landed on (comic_id, fmv_id) "
                f"{fmv_runner._extract_ids(stored)}, not "
                f"{_row_ids(rows[i])}; check that row by hand")
    if refused:
        log = [_log_row(i, r, verdicts[i]) for i, r in refused.items()]
        answer = fmv_runner._post_json(
            f"{server_url}{PROPOSALS_PATH}", {"proposals": log},
            what="proposal log", hard_fail=False)
        if (answer is None or answer.get("logged", 0)
                + answer.get("duplicates", 0) != len(log)):
            raise DecisionError("the proposals were not logged")
    Path(overrides_path).write_text(json.dumps(overrides, indent=2))
    click.echo(f"recorded {len(refused)} refused book(s): {len(saves)} curated "
               f"price(s) saved, {len(refused)} proposal(s) logged; "
               f"overrides in {overrides_path}")
    return overrides


def run_record_decisions(*, results_path: str, decisions_path: str,
                         overrides_path: str, server_url: str | None,
                         probe: bool = False) -> int:
    """CLI entry. Returns the exit code."""
    # `_post_json` honours this flag too, so a probe cannot write even by
    # mistake.
    fmv_runner._PROBE_MODE = bool(probe)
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
