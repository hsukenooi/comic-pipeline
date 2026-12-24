"""Work out a wish's series and release date from what is already known (BUI-1633).

The bought-wish cleanup (:mod:`locg.bought_wishes`) needs both fields to match a
wish exactly, and a wish added by hand arrives with only a title and cover year.
Each field is filled only when the evidence settles it, and is otherwise left out.

* **Series** – the one series the site files this exact masthead under whose
  years fit the cover year. Known issue numbers must not contradict it.
* **Release date** – the site's own date for the same title in that series. Failing
  that, Metron's store date, which matches the site's only for modern books: on
  2026-12-24 it agreed on 68 of 69 issues from 2000 on (the miss was a
  first-of-month date) but on 9 of 14 from the 1990s. Metron has almost none
  before that. A cover date is never used, because the site stores on-sale dates.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Any, Iterable, Optional

from locg.collection_cache import _coerce_year, is_quarantined, series_year_range
from locg.parsing import normalize_issue_key, split_series_issue_for_ownership

FIRST_TRUSTED_STORE_YEAR = 2000

_PLAIN_TITLE_RE = re.compile(r"#\S+\s*$")


def _split(title: str) -> tuple[str, Optional[str]]:
    masthead, issue = split_series_issue_for_ownership(title or "")
    return masthead.strip().lower(), normalize_issue_key(issue) if issue else None


def _number(issue: Optional[str]) -> Optional[int]:
    return int(issue) if issue and issue.isdigit() else None


class SiteCatalog:
    """The site's rows, by the masthead their titles carry."""

    def __init__(self, comics: Iterable[dict[str, Any]]) -> None:
        self._by_masthead: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for row in comics:
            # Only the site's own rows: a win's date and series are our estimate.
            if row.get("source") != "locg_export" or is_quarantined(row):
                continue
            if not row.get("series_name") or not row.get("release_date"):
                continue
            masthead, issue = _split(row.get("full_title") or "")
            if issue:
                self._by_masthead[masthead][row["series_name"]].append(row)

    def series_for(self, title: str, year: Any) -> Optional[str]:
        cover_year = _coerce_year(year)
        masthead, issue = _split(title)
        if cover_year is None or issue is None:
            return None
        matches = []
        for series, rows in self._by_masthead.get(masthead, {}).items():
            years = series_year_range(series)
            # The site's years are on-sale years, which can be a year behind the
            # cover's. Two volumes that meet there are left undecided.
            if years and years[0] <= cover_year and cover_year - 1 <= years[1]:
                matches.append((series, rows))
        if len(matches) != 1 or _out_of_order(issue, cover_year, matches[0][1]):
            return None
        return matches[0][0]

    def date_for(self, title: str, series: str, year: Any) -> Optional[str]:
        dates = {
            row["release_date"]
            for row in self._by_masthead.get(_split(title)[0], {}).get(series, [])
            if (row.get("full_title") or "").lower() == title.lower()
            and _on_sale_year_fits(row["release_date"], year)
        }
        return dates.pop() if len(dates) == 1 else None


def _on_sale_year_fits(released: str, year: Any) -> bool:
    """A book goes on sale in its cover year or late in the year before."""
    cover_year, on_sale = _coerce_year(year), _coerce_year(released)
    return cover_year is not None and on_sale in (cover_year - 1, cover_year)


def _out_of_order(issue: str, cover_year: int, rows: list[dict[str, Any]]) -> bool:
    """True when known issues show this number wasn't on sale around then, as with
    a "#1" from the year one volume ended and the next began."""
    number = _number(issue)
    if number is None:
        return False
    for row in rows:
        other = _number(_split(row["full_title"])[1])
        released = _coerce_year(row["release_date"])
        # A later printing or variant comes out long after its issue number's turn.
        if other is None or released is None or not _PLAIN_TITLE_RE.search(row["full_title"]):
            continue
        # A January cover goes on sale in September at the earliest.
        if (other < number and released > cover_year) or (
            other > number and row["release_date"] < f"{cover_year - 1}-09"
        ):
            return True
    return False


def trusted_store_date(title: str, year: Any, store_date: Optional[str]) -> Optional[str]:
    """``store_date`` when it can stand in for the site's release date, else None."""
    if not store_date or not _PLAIN_TITLE_RE.search(title):
        return None  # another printing or cover has its own date
    try:
        parsed = date.fromisoformat(store_date)
    except ValueError:
        return None
    # The first of the month is how Metron writes "some day that month".
    if parsed.year < FIRST_TRUSTED_STORE_YEAR or parsed.day == 1:
        return None
    return store_date if _on_sale_year_fits(store_date, year) else None


def missing_details(
    wish: dict[str, Any], catalog: SiteCatalog, store_date: Optional[str] = None
) -> dict[str, str]:
    """The fields ``wish`` lacks that can be filled with confidence. Never
    includes a field the wish already has."""
    title, year = (wish.get("name") or "").strip(), wish.get("year")
    found: dict[str, str] = {}
    series = wish.get("series_name") or catalog.series_for(title, year)
    if series and not wish.get("series_name"):
        found["series_name"] = series
    if not wish.get("release_date"):
        released = (catalog.date_for(title, series, year) if series else None) or (
            trusted_store_date(title, year, store_date)
        )
        if released:
            found["release_date"] = released
    return found
