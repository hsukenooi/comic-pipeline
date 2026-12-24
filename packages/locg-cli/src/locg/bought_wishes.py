"""Take a book off the wish list when it is bought (BUI-1624).

record-win and the import each call :func:`owned_snapshot` before they write and
:func:`retire_bought_wishes` after. Only books that became owned in between are
considered, so wishes for books owned earlier are never swept.

A wish is removed only on an exact match with one bought row: same title, same
series apart from the "(Vol. N)" label, same release date. Anything looser is
listed for review. Loose matching once removed 114 wishes by mistake (BUI-259).

A wish with no release date matches on title and series alone, which Hsu Ken
approved (BUI-1647), but only when nothing suggests another book: its cover year
fits, and the site lists that title and series under a single date. A date the
site has since replaced counts as the same book, on either side.

One other edition counts: a newsstand copy takes the regular edition off the
list, because the difference doesn't matter to Hsu Ken (BUI-1634). No other
cover, variant or printing does.

Off unless ``WISH_REMOVE_WHEN_BOUGHT`` is on. While off, the same matches are
reported as ``would_remove`` and nothing is written.
"""
from __future__ import annotations

import json
import logging
import os
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any, Iterable, NamedTuple, Optional

from locg.collection_cache import (
    CollectionCache,
    _normalize_series_key,
    identity_series_key,
    is_quarantined,
    owned_match_keys,
)
from locg.collection_io import (
    _VOL_ANNOTATION_RE,
    _is_established_row,
    _is_owned,
    _is_placeholder_release_date,
    _release_dates_compatible_either_way,
)
from locg.parsing import normalize_issue_key, split_series_issue_for_ownership
from locg.wish_details import _on_sale_year_fits

logger = logging.getLogger(__name__)

SETTING = "WISH_REMOVE_WHEN_BOUGHT"
AUDIT_TYPE = "wish_removed_bought"

_NEWSSTAND = " Newsstand Edition"
# The site often dates a newsstand copy by its cover, up to four months after the
# regular edition went on sale.
_NEWSSTAND_MAX_DAYS_LATER = 150


def removal_enabled() -> bool:
    """Read the setting fresh. Anything but a clear yes means off."""
    return os.environ.get(SETTING, "").strip().lower() in {"1", "true", "yes", "on"}


def _series(row: dict[str, Any]) -> str:
    """The series as the identity key spells it, without its volume label. The
    start year stays, so two volumes of one title remain different."""
    folded = identity_series_key(row.get("series_name") or "")
    return " ".join(_VOL_ANNOTATION_RE.sub(" ", folded).split())


def _issue(title: str) -> tuple[str, Optional[str]]:
    series, issue = split_series_issue_for_ownership(title or "")
    return series.strip(), normalize_issue_key(issue) if issue else None


class OwnedSnapshot(NamedTuple):
    """What was owned before a write, under the keys a rename can't hide."""

    confirmed_only: bool
    keys: frozenset[tuple[str, ...]]


def _owned_keys(row: dict[str, Any]) -> list[tuple[str, ...]]:
    """Keys that each say "this is the same book". An import can rewrite a
    row's title, series or date, but one of these survives any single change."""
    title, series = row.get("full_title") or "", _series(row)
    released, issue = row.get("release_date") or "", _issue(row.get("full_title") or "")[1] or ""
    keys = [("title+series", title, series)]
    if released:
        keys += [("title+date", title, released), ("series+date", series, released, issue)]
    return keys


def _counts_as_owned(row: dict[str, Any], confirmed_only: bool) -> bool:
    return _is_owned(row) and (not confirmed_only or _is_established_row(row))


def owned_snapshot(
    comics: Iterable[dict[str, Any]], *, confirmed_only: bool = False
) -> OwnedSnapshot:
    """``confirmed_only`` leaves out wins the site hasn't listed yet. The import
    uses it: a win gets its real release date only when the export confirms it,
    so that is the first moment an exact match is possible.
    """
    return OwnedSnapshot(confirmed_only, frozenset(
        key for row in comics if _counts_as_owned(row, confirmed_only)
        for key in _owned_keys(row)
    ))


def _is_newsstand_copy_of(wish: dict[str, Any], row: dict[str, Any]) -> bool:
    return (row.get("full_title") or "") == (wish.get("name") or "") + _NEWSSTAND


def _same_release(wish: dict[str, Any], row: dict[str, Any]) -> bool:
    if wish["release_date"] == row["release_date"]:
        return True
    if not _is_newsstand_copy_of(wish, row):
        return False
    try:
        later = date.fromisoformat(row["release_date"]) - date.fromisoformat(wish["release_date"])
    except ValueError:
        return False
    return 0 <= later.days <= _NEWSSTAND_MAX_DAYS_LATER


class SiteDates(NamedTuple):
    """The site's release dates for each (title, series): the ones its latest
    export listed, and older ones it has since dropped."""

    current: dict[tuple[str, str], set[str]]
    dropped: dict[tuple[str, str], set[str]]


def _site_dates(comics: Iterable[dict[str, Any]]) -> SiteDates:
    """The site sometimes moves a release date, and an import before BUI-554 then
    kept the old row beside the new one. Quarantined rows count, because a second
    date is a reason to hold back."""
    rows = [r for r in comics if r.get("source") == "locg_export" and r.get("release_date")]
    latest = max((r.get("last_seen_in_export_at") or "" for r in rows), default="")
    dates = SiteDates({}, {})
    for row in rows:
        listed = (row.get("last_seen_in_export_at") or "") == latest
        key = (row.get("full_title") or "", _series(row))
        (dates.current if listed else dates.dropped).setdefault(key, set()).add(
            row["release_date"])
    return dates


def _site_moved_the_date(wish: dict[str, Any], row: dict[str, Any], dates: SiteDates) -> bool:
    """True when ``wish`` holds a date the site has replaced with ``row``'s."""
    key = (wish["name"], _series(wish))
    return (
        row.get("full_title") == wish["name"]
        and wish["release_date"] in dates.dropped.get(key, ())
        and dates.current.get(key) == {row["release_date"]}
        and _release_dates_compatible_either_way(wish, row)
    )


def _mismatch(
    wish: dict[str, Any], row: dict[str, Any], dates: SiteDates
) -> Optional[str]:
    """Why buying ``row`` doesn't settle ``wish``, or None when it does."""
    undated = not wish.get("release_date")
    newsstand = _is_newsstand_copy_of(wish, row)
    if not newsstand and (wish.get("name") or "") != (row.get("full_title") or ""):
        return "title differs (another printing, cover or series name)"
    if not wish.get("series_name"):
        return "wish has no series"
    if undated and not wish.get("year"):
        return "wish has no release date or cover year"
    if (
        not row.get("release_date")
        or _is_placeholder_release_date(row)
        # Its date isn't compared exactly, so wait for the site to list the book.
        or ((newsstand or undated) and not _is_established_row(row))
    ):
        return "the bought book has no confirmed release date yet"
    if _series(wish) != _series(row) or not (
        undated or _same_release(wish, row) or _site_moved_the_date(wish, row, dates)
    ):
        return "another volume or release date"
    if undated:
        if not _on_sale_year_fits(row["release_date"], wish["year"]):
            return "wish has no release date, and its cover year doesn't fit"
        titles = {wish["name"], row["full_title"]}
        if any(len(dates.current.get((title, _series(row)), ())) > 1 for title in titles):
            return "wish has no release date, and the site lists more than one"
    publishers = {p for p in (wish.get("publisher_name"), row.get("publisher_name")) if p}
    return "publisher differs" if len(publishers) > 1 else None


def _same_issue(wish: dict[str, Any], row: dict[str, Any]) -> bool:
    """Loose test for the review list: same issue number in the same series,
    whatever the volume, printing or cover."""
    wish_series, wish_issue = _issue(wish.get("name") or "")
    row_series, row_issue = _issue(row.get("full_title") or "")
    if wish_issue is None or row_issue is None:
        return (wish.get("name") or "").lower() == (row.get("full_title") or "").lower()
    return wish_issue == row_issue and (
        _normalize_series_key(wish_series) in owned_match_keys(row_series, row_issue)
    )


def _plan(
    items: list[dict[str, Any]], before: OwnedSnapshot, comics: list[dict[str, Any]]
) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
    """``({wish index: bought row}, review list)``."""
    remove: dict[int, dict[str, Any]] = {}
    review: dict[int, dict[str, Any]] = {}
    dates = _site_dates(comics)

    def hold(i: int, row: dict[str, Any], reason: str) -> None:
        review.setdefault(i, {
            "wish": items[i].get("name"),
            "series_name": items[i].get("series_name"),
            "release_date": items[i].get("release_date"),
            "bought": row.get("full_title"),
            "reason": reason,
        })

    for row in comics:
        if not _counts_as_owned(row, before.confirmed_only) or is_quarantined(row):
            continue
        keys = _owned_keys(row)
        if all(key in before.keys for key in keys):
            continue
        owned_earlier = any(key in before.keys for key in keys)
        exact = []
        for i, wish in enumerate(items):
            if not _same_issue(wish, row):
                continue
            reason = _mismatch(wish, row, dates)
            if reason is None:
                exact.append(i)
            elif not owned_earlier:
                hold(i, row, reason)
        same_name = Counter(items[i].get("name") for i in exact)
        for i in exact:
            if items[i].get("forced"):
                hold(i, row, "added on purpose with force")
            elif owned_earlier:
                hold(i, row, "an edition of this issue was already owned")
            elif same_name[items[i].get("name")] > 1:
                hold(i, row, "more than one wish matches")
            else:
                remove[i] = row
    return remove, [entry for i, entry in review.items() if i not in remove]


def retire_bought_wishes(
    before: OwnedSnapshot, cache: CollectionCache, *, trigger: str
) -> dict[str, Any]:
    """Remove, or while the setting is off only report, the wishes just bought.

    Returns ``{enabled, removed, would_remove, review}``; the first two lists
    hold whole wish entries. Never raises: the purchase is already recorded, so
    a problem here is returned as ``error`` instead of failing it.
    """
    from locg.commands import (
        WISH_WRITE_LOCK,
        _read_wish_list_cache_items,
        _resolve_wish_list_path,
        _write_wish_list_cache,
    )

    result: dict[str, Any] = {
        "enabled": removal_enabled(), "removed": [], "would_remove": [], "review": [],
    }
    try:
        path = _resolve_wish_list_path(cache)
        with WISH_WRITE_LOCK:
            items = _read_wish_list_cache_items(path)
            remove, result["review"] = _plan(items, before, cache.load().get("comics", []))
            wishes = [items[i] for i in remove]
            if not result["enabled"]:
                result["would_remove"] = wishes
            elif wishes:
                # Logged before the write, so no wish can vanish unrecorded.
                for i, row in remove.items():
                    cache.append_audit({
                        "type": AUDIT_TYPE,
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "command": trigger,
                        "details": {
                            "wish": items[i],
                            "bought": {
                                field: row.get(field) for field in
                                ("full_title", "series_name", "release_date", "gixen_item_id")
                            },
                        },
                    })
                _write_wish_list_cache(
                    [item for i, item in enumerate(items) if i not in remove], path)
                result["removed"] = wishes
    except Exception as exc:  # noqa: BLE001  # the purchase is already on disk
        logger.exception("wish cleanup after %s failed", trigger)
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def last_removed_wishes(cache: CollectionCache, name: str) -> list[dict[str, Any]]:
    """The latest logged entry per series for wishes removed under ``name``."""
    latest: dict[Any, dict[str, Any]] = {}
    if cache.audit_path.exists():
        for line in cache.audit_path.read_text().splitlines():
            if AUDIT_TYPE not in line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            wish = (record.get("details") or {}).get("wish") or {}
            if record.get("type") == AUDIT_TYPE and wish.get("name") == name:
                latest[wish.get("series_name")] = wish
    return list(latest.values())
