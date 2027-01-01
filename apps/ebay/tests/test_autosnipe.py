"""comic-autosnipe (BUI-1340): every gate skips, and only clean books are sniped."""

import ast
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import autosnipe
import ebay_watchlist
from autosnipe import Autosnipe, consensus, format_message, load_config

# The real gixen build-batch code, so a file it would reject fails here too.
_spec = importlib.util.spec_from_file_location(
    "gixen_add_batch", Path(__file__).parents[3] / "packages" / "gixen-cli" / "add_batch.py")
add_batch = importlib.util.module_from_spec(_spec)
sys.modules["gixen_add_batch"] = add_batch
_spec.loader.exec_module(add_batch)

NOW = datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)


def iso(hours):
    return (NOW + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def listing(iid, title, *, price=10.0, grade="8.0", hours=48, **extra):
    # parse_item() gives the price as text. test_listing_price_has_the_real_shape
    # holds this to it.
    if not isinstance(price, str):
        price = f"${price:.2f}"
    return {"item_id": iid, "title": title, "listing_type": "Auction",
            "current_price": price, "end_date_iso": iso(hours), "grade": grade,
            "grade_source": "title" if grade else "missing", "condition_defects": [],
            "seller": "s1", "cover_year": 1985, "item_specifics": {"Publisher": "Marvel"},
            **extra}


class Fake:
    """Stands in for every console script; records each call."""

    def __init__(self, watch, listings, *, snipes=(), collection=None, fmv=None,
                 seats=None, add_status="added", fail=None):
        self.watch, self.listings = watch, listings
        self.snipes, self.collection = list(snipes), collection or {}
        self.fmv, self.seats = fmv or {}, seats or {}
        self.add_status, self.fail = add_status, fail or {}
        self.calls = []

    def fetch(self, ids):
        return {i: self.listings[i] for i in ids if i in self.listings}

    def get(self, path):
        self.gets = [*getattr(self, "gets", []), path]
        if isinstance(self.comps, Exception):
            raise self.comps
        return self.comps

    comps: object = ()

    def __call__(self, argv, cwd=None, env=None, timeout=None):
        self.calls.append(argv)
        key = " ".join(argv[:2])
        if key in self.fail:
            return 1, "", self.fail[key]
        if argv[:2] == ["ebay-watchlist", "--type"]:
            return 0, json.dumps(self.watch), ""
        if argv[:2] == ["ebay-watchlist", "--record"]:
            return 0, "", ""
        if argv[:2] == ["gixen", "list"]:
            return 0, json.dumps([s if isinstance(s, dict) else {"item_id": s}
                                  for s in self.snipes]), ""
        if argv[:3] == ["locg", "collection", "check-batch"]:
            items = json.loads(Path(argv[3]).read_text())["items"]
            res = [{"series": i["series"], "issue": i["issue"],
                    "match_status": "not_in_cache", "verdict": "❌ Not in collection",
                    "flags": [], **self.collection.get(i["issue"], {}),
                    **({} if "year" in i else self.collection.get((i["issue"], "undated"), {}))}
                   for i in items]
            return 0, json.dumps({"results": res}), ""
        if argv[0] == "grade-photos":
            wd = Path(argv[argv.index("--workdir") + 1])
            for n, iid in enumerate(argv[1:argv.index("--workdir")], 1):
                d = wd / f"comic-{n}"
                d.mkdir(parents=True, exist_ok=True)
                (d / "img-01.jpg").write_bytes(b"x")
            return 0, "", ""
        if argv[0] == "grade-seats":
            spec = json.loads(Path(argv[1]).read_text())
            books = [dict(self.seats[b["item_id"]], item_id=b["item_id"]) for b in spec["books"]]
            return 0, json.dumps({"books": books}), ""
        if argv[0] == "comic-fmv":
            rows = json.loads(Path(argv[2]).read_text())
            out = []
            for r in rows:
                base = {"item_id": r["item_id"], "comic_id": 1, "fmv_id": 2, "max_bid": 40,
                        "fmv_low": 40, "fmv_high": 50, "flag_reason": None, "source": "computed",
                        "_in": r}
                base.update(self.fmv.get(r["item_id"], {}))
                out.append(json.dumps(base))
            return 0, "table\n" + "\n".join(out), ""
        if argv[:2] == ["gixen", "build-batch"]:
            self.working_list = json.loads(Path(argv[3]).read_text())
            try:
                self.brief = add_batch.parse_brief_rows(Path(argv[2]).read_text())
                self.built = add_batch.build_batch_rows(self.brief, self.working_list, None).rows
            except add_batch.AddBatchError as e:
                return 1, "", f"Error: {e}"
            Path(argv[argv.index("--out") + 1]).write_text(json.dumps(self.built))
            return 0, "", ""
        if argv[:2] == ["gixen", "add-batch"]:
            rows = [{"item_id": w["item_id"], "status": self.add_status} for w in self.working_list]
            Path(argv[argv.index("--json-out") + 1]).write_text(json.dumps({"rows": rows}))
            return 0 if self.add_status == "added" else 1, "", ""
        raise AssertionError(f"unexpected call {argv}")


def make(fake, tmp_path, **cfg):
    cfg.setdefault("AUTOSNIPE_GRADE_CACHE", tmp_path / "grades.json")
    cfg.setdefault("AUTOSNIPE_SKIP_STATE", tmp_path / "skips.json")
    conf = dict(autosnipe.DEFAULTS, **{k: str(v) for k, v in cfg.items()})
    return Autosnipe(conf, run=fake, fetch=fake.fetch, now=NOW, workdir=tmp_path, get=fake.get)


def watch(*ids, hours=48):
    return [{"item_id": i, "title": i, "end_time": iso(hours), "url": f"u/{i}"} for i in ids]


def by_id(s):
    return {b.item_id: b for b in s.books}


def test_clean_book_is_sniped_and_recorded(tmp_path):
    fake = Fake(watch("1"), {"1": listing("1", "Amazing Spider-Man #300 (1988)")})
    s = make(fake, tmp_path)
    s.execute()
    assert [b.item_id for b in s.sniped()] == ["1"]
    assert ["ebay-watchlist", "--record", "1", "--outcome", "sniped"] in fake.calls
    assert (fake.built[0]["seller_grade"], fake.built[0]["grade"]) == (8.0, 8.0)


@pytest.mark.parametrize("singles,lots", [(1, 0), (2, 0), (0, 1), (1, 1), (0, 2), (2, 2)])
def test_every_night_size_passes_the_real_build_batch(tmp_path, singles, lots):
    listings = {f"s{n}": listing(f"s{n}", f"X-Men #{140 + n} (1981)") for n in range(singles)}
    listings |= {f"l{n}": lot_listing(f"l{n}", f"{name} #1-4 Lot of 4 VF 1985")
                 for n, name in zip(range(lots), ("Iron Man", "Daredevil"))}
    fake = Fake(watch(*listings), listings)
    s = make(fake, tmp_path, AUTOSNIPE_SPEND_CAP=1000)
    s.execute()
    assert {b.item_id: b.skip for b in s.books} == dict.fromkeys(listings)
    assert {r["item_id"]: r["max_bid"] for r in fake.built} == {
        i: 40 if i[0] == "s" else 136 for i in listings}
    # A lot covers several comics, so only a single is linked to one.
    assert {r["item_id"] for r in fake.built if "comic_id" in r} == {
        i for i in listings if i[0] == "s"}


def test_dry_run_adds_and_records_nothing(tmp_path):
    fake = Fake(watch("1"), {"1": listing("1", "Amazing Spider-Man #300 (1988)")})
    s = make(fake, tmp_path, AUTOSNIPE_DRY_RUN=1)
    s.execute()
    assert [b.item_id for b in s.sniped()] == ["1"]
    assert not any(c[:2] in (["gixen", "add-batch"], ["ebay-watchlist", "--record"])
                   for c in fake.calls)
    assert "dry run" in format_message(s)


def test_an_item_dropped_during_the_run_is_not_sniped_or_reported(tmp_path):
    fake = Fake(watch("1", "2"), {"1": listing("1", "Iron Man #55 (1973)"),
                                  "2": listing("2", "Amazing Spider-Man #300 (1988)")})
    s = make(fake, tmp_path)
    price = s.price

    def price_then_drop():
        price()
        ebay_watchlist.record_seen(ebay_watchlist.seen_path(), "1", "skipped")
    s.price = price_then_drop
    s.execute()
    assert [r["item_id"] for r in fake.built] == ["2"]
    assert list(by_id(s)) == ["2"]


def test_an_unreadable_drop_list_adds_nothing(tmp_path):
    ebay_watchlist.seen_path().write_text("{not json")
    fake = Fake(watch("1"), {"1": listing("1", "Iron Man #55 (1973)")})
    with pytest.raises(autosnipe.RunError, match="seen-store"):
        make(fake, tmp_path).execute()
    assert not any(c[:2] == ["gixen", "add-batch"] for c in fake.calls)


def test_a_seller_noting_a_serious_spine_roll_is_cut(tmp_path):
    from condition_defects import listing_defect_findings
    found = listing_defect_findings("wrecked by a serious roll at the spine side")
    s = make(Fake(watch("1"), {"1": listing("1", "Iron Man #55 (1973)", condition_defects=found)}),
             tmp_path)
    s.execute()
    b = by_id(s)["1"]
    assert (b.skip_code, b.record) == ("seller_defect", "skipped")
    assert autosnipe.plain_skip(b) == ("Serious spine roll (you cut these)", autosnipe.NOTHING)


def test_already_sniped_and_ended_items_are_dropped(tmp_path):
    w = watch("1") + watch("2", hours=-1)
    fake = Fake(w, {}, snipes=["1"])
    s = make(fake, tmp_path)
    s.execute()
    assert s.books == []


def test_timing_skip_within_min_hours(tmp_path):
    fake = Fake(watch("1", hours=3), {})
    s = make(fake, tmp_path)
    s.execute()
    assert by_id(s)["1"].skip.startswith("Timing")


@pytest.mark.parametrize("title,extra,reason", [
    ("Spider-Man comic lot of 10", {}, "Identify – lot"),
    ("Batman comics", {}, "Identify – series or issue"),
    ("Batman #227 (1970)", {"listing_type": "BIN"}, "Identify – Buy It Now"),
    ("Batman #227 (1970)", {"condition_defects": [{"code": "rust", "phrase": "rusty staple"}]},
     "Grade – seller notes rust"),
    ("Batman #227 (1970)", {"condition_defects": [{"code": "tape", "phrase": "spine tape"}]},
     "Grade – seller notes tape"),
    ("Batman #227 (1970)",
     {"condition_defects": [{"code": "grade_floor", "phrase": "VG-", "source": "grade"}]},
     'Grade – seller grade "VG-" is 3.5 or lower'),
])
def test_identify_and_defect_gates(tmp_path, title, extra, reason):
    fake = Fake(watch("1"), {"1": listing("1", title, **extra)})
    s = make(fake, tmp_path)
    s.execute()
    assert by_id(s)["1"].skip.startswith(reason)


# BUI-1695: identify drops a leading year from the series, so the sniper needs
# the year confirmed, or it would price the book on every volume's sales.
@pytest.mark.parametrize("title", ["2016 Batman #1", "1968 Batman Annual #5"])
def test_an_unconfirmed_leading_year_is_never_priced(tmp_path, title):
    fake = Fake(watch("1"), {"1": listing("1", title, cover_year=None)})
    s = make(fake, tmp_path)
    s.execute()
    b = by_id(s)["1"]
    assert (b.skip_code, b.skip) == (
        "year_unconfirmed", "Identify – the year in the title is not confirmed")
    assert b.record is None and s.sniped() == []
    assert not [c for c in fake.calls if c[0] == "comic-fmv" or c[:2] == ["gixen", "add-batch"]]
    assert "The title starts with a year the listing data does not confirm" in format_message(s)


@pytest.mark.parametrize("title,cover_year,series", [
    ("2016 Batman #1", 2016, "Batman"),
    ("Batman #1 2016", None, "Batman"),
    ("2000 AD #1", None, "2000 AD"),
])
def test_other_years_in_a_title_go_on_to_pricing(tmp_path, title, cover_year, series):
    fake = Fake(watch("1"), {"1": listing("1", title, cover_year=cover_year)})
    s = make(fake, tmp_path)
    s.execute()
    b = by_id(s)["1"]
    assert (b.skip, b.series, b.issue, b.year) == (None, series, "1", cover_year)
    assert [c for c in fake.calls if c[0] == "comic-fmv"] and s.sniped() == [b]


def test_owned_and_flagged_books_are_skipped(tmp_path):
    fake = Fake(watch("1", "2"),
                {"1": listing("1", "X-Men #141 (1981)"), "2": listing("2", "X-Men #142 (1981)")},
                collection={"141": {"match_status": "in_collection"},
                            "142": {"flags": ["Pattern A"]}})
    s = make(fake, tmp_path)
    s.execute()
    b = by_id(s)
    assert b["1"].skip == "Collection – already owned" and b["1"].record == "skipped"
    assert b["2"].skip.startswith("Collection – check flagged")


def test_unreachable_collection_check_stops_the_run(tmp_path):
    fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)")},
                fail={"locg collection": "server unreachable"})
    s = make(fake, tmp_path)
    with pytest.raises(autosnipe.RunError, match="Collection check"):
        s.execute()
    assert not any(c[:2] == ["gixen", "add-batch"] for c in fake.calls)


def test_failed_watchlist_read_is_never_an_empty_list(tmp_path):
    fake = Fake([], {}, fail={"ebay-watchlist --type": "auth expired"})
    with pytest.raises(autosnipe.RunError, match="ebay-watchlist"):
        make(fake, tmp_path).execute()


def test_duplicate_listing_keeps_first_ending(tmp_path):
    w = watch("1", hours=72) + watch("2", hours=24)
    fake = Fake(w, {"1": listing("1", "X-Men #141 (1981)", hours=72),
                    "2": listing("2", "X-Men #141 (1981)", hours=24)})
    s = make(fake, tmp_path)
    s.execute()
    assert by_id(s)["1"].skip.startswith("Duplicate") and not by_id(s)["2"].skip


def won(days_ago):
    return {"status": "WON", "end_date_iso": iso(-24 * days_ago)}


def later_night(tmp_path, title, snipe_title, **row):
    """Watch one single on a night when an earlier night's snipe is in gixen."""
    snipe = {"item_id": "77", "title": snipe_title, "status": "PENDING", **row}
    year = autosnipe.YEAR.search(title)
    fake = Fake(watch("1"), {"1": listing("1", title, cover_year=int(year.group()) if year else None)},
                snipes=[snipe])
    s = make(fake, tmp_path)
    s.execute()
    return s, fake, by_id(s)["1"]


@pytest.mark.parametrize("row,dup", [
    ({"status": "PENDING"}, True),
    ({"status": None}, True),
    (won(2), True),
    (won(29), True),
    ({"status": "WON"}, True),
    ({"status": "WON", "end_date_iso": "soon"}, True),
    (won(31), False),
    ({"status": "LOST", "end_date_iso": iso(-24)}, False),
    ({"status": "ENDED", "end_date_iso": iso(-24)}, True),
    ({"status": "ENDED"}, True),
    ({"status": "ENDED", "end_date_iso": iso(-24 * 31)}, False),
])
def test_copy_on_a_later_night_waits_for_the_first_one(tmp_path, row, dup):
    title = "X-Men #141 (1981)"
    _, fake, b = later_night(tmp_path, title, title, **row)
    assert (b.skip_code == "duplicate") is dup, b.skip
    assert bool(b.skip) is dup
    # Skipped before any grading or pricing, and not recorded, so it comes back.
    assert any(c[0] == "comic-fmv" for c in fake.calls) is not dup
    assert (["ebay-watchlist", "--record", "1", "--outcome", "sniped"] in fake.calls) is not dup
    if dup:
        assert not any(c[:2] == ["ebay-watchlist", "--record"] for c in fake.calls)


def test_second_copy_is_sniped_once_the_first_is_lost(tmp_path):
    title = "X-Men #141 (1981)"
    _, _, b = later_night(tmp_path, title, title)
    assert b.skip_code == "duplicate"
    s, _, b = later_night(tmp_path, title, title, status="LOST")
    assert not b.skip and s.sniped() == [b]


@pytest.mark.parametrize("watched,sniped", [
    ("Amazing Spider-Man #124 (1973)", "Iron Man #124 (1979)"),
    ("Amazing Spider-Man #124", "Iron Man #124"),
    ("Absolute Flash #10 (2025)", "Absolute Green Lantern #10 (2025)"),
    ("X-Men #1 (1991)", "X-Force #1 (1991)"),
    ("Batman #12 (1993)", "Batman Adventures #12 (1993)"),
    ("X-Men #3 (1965)", "X-Men Annual #3 (1965)"),
    ("X-Men Annual #3 (1979)", "X-Men #3 (1979)"),
    ("X-Men #1 (1991)", "X-Men #1 (1963)"),
    ("X-Men #141 (1981)", "X-Men #142 (1981)"),
    ("X-Factor #1 (1986)", "X-Men #1 (1986)"),
    ("Marvel Comics Presents #1 (1988)", "DC Comics Presents #1 (1988)"),
    ("Classic X-Men #1 (1986)", "X-Men #1 (1986)"),
])
def test_a_snipe_on_a_different_book_does_not_block(tmp_path, watched, sniped):
    _, _, b = later_night(tmp_path, watched, sniped)
    assert b.skip_code != "duplicate", b.skip


@pytest.mark.parametrize("watched,sniped", [
    ("Uncanny X-Men #141 (1981)", "The X-Men #141 VF"),
    ("Thor #337 (1983)", "The Mighty Thor #337 (1983)"),
    ("X-Men Annual #3 (1979)", "X-Men Annual 3 1979"),
    ("X-Men #141 (1981)", "X-Men #0141 CGC 9.4"),
    ("Amazing Spider-Man #298 (1988)", "Amazing Spider-Man #298 1988 Newsstand Variant CGC 9.0"),
    ("Amazing Spider-Man #299 (1988)", "Amazing Spider-Man #298-300 Lot of 3 VF 1988"),
])
def test_a_snipe_on_the_same_book_blocks(tmp_path, watched, sniped):
    _, _, b = later_night(tmp_path, watched, sniped)
    assert b.skip_code == "duplicate", b.skip


@pytest.mark.parametrize("watched,sniped", [
    ("Fantastic Four #52 (1966)", "Fantastic Four Vol 1 #52 1966"),
    ("Amazing Spider-Man #300 (1988)", "ASM #300"),
    ("Amazing Spider-Man #300 (1988)", "Amazing Spider-Man (1963) #300 VF"),
    ("X-Men #101 (1976)", "Bronze Age X-Men #101 1976"),
    ("Doctor Strange #1 (1974)", "Dr. Strange #1 1974"),
    ("Amazing Spider-Man #300 (1988)", "Spiderman #300 1988"),
    ("Uncanny X-Men #266 (1990)", "Marvel Key Uncanny X-Men #266 1st Gambit"),
])
def test_seller_wording_does_not_hide_the_same_book(tmp_path, watched, sniped):
    _, _, b = later_night(tmp_path, watched, sniped)
    assert b.skip_code == "duplicate", b.skip


@pytest.mark.parametrize("first,second", [
    ("X-Men #141 (1981)", "Uncanny X-Men #141 (1981)"),
    ("X-Men #141 (1981)", "X-Men #141"),
])
def test_two_copies_on_one_night_need_not_be_named_alike(tmp_path, first, second):
    fake = Fake(watch("1", hours=24) + watch("2"),
                {"1": listing("1", first, hours=24, cover_year=1981),
                 "2": listing("2", second, cover_year=1981 if "(" in second else None)})
    s = make(fake, tmp_path)
    s.execute()
    assert not by_id(s)["1"].skip and by_id(s)["2"].skip_code == "duplicate"


@pytest.mark.parametrize("title", [None, "300  1 Dark Horse"])
@pytest.mark.parametrize("lots", [False, True])
def test_a_snipe_that_names_no_book_is_noted_once(tmp_path, title, lots):
    item = plain_lot() if lots else listing("9", "X-Men #141 (1981)")
    iid = item["item_id"]
    fake = Fake(watch(iid), {iid: item},
                snipes=[{"item_id": "77", "title": title, "status": "PENDING"}])
    s = make(fake, tmp_path)
    s.execute()
    assert not by_id(s)[iid].skip, by_id(s)[iid].skip
    assert [n for n in s.notes if "77" in n] == [
        "could not read a book from the title of snipe 77"]
    assert not s.alerts


@pytest.mark.parametrize("days,dup", [(2, True), (31, False)])
def test_an_ended_snipe_blocks_a_lot_only_while_recent(tmp_path, days, dup):
    snipes = [{"item_id": "77", "title": "Amazing Spider-Man #300 (1988) VF",
               "status": "ENDED", "end_date_iso": iso(-24 * days)}]
    _, _, b = run_lot(tmp_path, plain_lot(), snipes=snipes)
    assert (b.skip_code == "duplicate") is dup


def test_the_items_own_row_never_blocks_it(tmp_path):
    s = make(Fake([], {}), tmp_path)
    s.snipe_rows = [{"item_id": "1", "title": "X-Men #141 (1981)", "status": "PENDING"}]
    b = autosnipe.Book("1", "u/1", "t", NOW, series="X-Men", issue="141", year=1981)
    s.books = [b]
    s.drop_duplicates()
    assert not b.skip


@pytest.mark.parametrize("lots", [False, True])
def test_a_snipe_title_that_cannot_be_read_is_noted(tmp_path, monkeypatch, lots):
    real = autosnipe.snipe_books

    def read(title, **kw):
        if title == "bad":
            raise ValueError("boom")
        return real(title, **kw)

    monkeypatch.setattr(autosnipe, "snipe_books", read)
    item = plain_lot() if lots else listing("9", "X-Men #141 (1981)")
    iid = item["item_id"]
    fake = Fake(watch(iid), {iid: item},
                snipes=[{"item_id": "77", "title": "bad", "status": "PENDING"}])
    s = make(fake, tmp_path)
    s.execute()
    assert not by_id(s)[iid].skip, by_id(s)[iid].skip
    assert [n for n in s.notes if "77" in n] == ["could not read the title of snipe 77: boom"]


def test_ungraded_book_is_photo_graded_and_priced_at_photo_grade(tmp_path):
    seats = {"1": {"seats": [], "policy": {"consensus": {"grade": 6.0, "confidence": "MEDIUM"}}}}
    fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)", grade=None)}, seats=seats)
    s = make(fake, tmp_path)
    s.execute()
    b = by_id(s)["1"]
    assert not b.skip and b.grade == 6.0 and b.grade_confidence == "medium"
    fmv_in = json.loads((tmp_path / "fmv_in.json").read_text())[0]
    assert fmv_in["grade"] == 6.0 and fmv_in["grade_confidence"] == "medium"


def test_stated_grade_over_100_is_graded_anyway(tmp_path):
    seats = {"1": {"seats": [], "policy": {"consensus": {"grade": 7.0, "confidence": "LOW"}}}}
    fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)", price=150)}, seats=seats)
    s = make(fake, tmp_path)
    s.execute()
    assert by_id(s)["1"].skip.startswith("Grade – photo grade 7.0 has low confidence")


@pytest.mark.parametrize("fmv,reason", [
    ({"flag_reason": "too_wide", "max_bid": None}, "FMV – needs manual"),
    ({"source": "ledger-advisory", "max_bid": None, "comic_id": None}, "FMV – live comps"),
    ({"source": "skipped_lookup_error", "max_bid": None}, "FMV – lookup failed"),
    ({"max_bid": 5}, "Price –"),
])
def test_fmv_and_price_gates(tmp_path, fmv, reason):
    fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)")}, fmv={"1": fmv})
    s = make(fake, tmp_path)
    s.execute()
    assert by_id(s)["1"].skip.startswith(reason)


@pytest.mark.parametrize("value,currency", [("41.29", "USD"), ("1234.50", "USD"), ("25", "GBP"),
                                            ("5.00", "CAD")])
def test_listing_price_has_the_real_shape(value, currency):
    import ebay_fetch
    money = {"value": value, "currency": currency}
    raw = {"itemId": "v1|1|0", "title": "X-Men #141 (1981)", "buyingOptions": ["AUCTION"],
           "currentBidPrice": money, "price": money}
    for parsed in (ebay_fetch.parse_item(raw), ebay_fetch.parse_item_summary(raw)):
        book = autosnipe.Book("1", "u", "t", None, listing=parsed)
        if currency == "USD":
            assert parsed["current_price"] == listing("1", "t", price=float(value))["current_price"]
            assert book.price == float(value)
        else:
            assert book.price is None


@pytest.mark.parametrize("text,value", [("$1,234.50", 1234.5), ("$0.99", 0.99), ("$0.00", None),
                                        ("GBP 41.29", None), ("C $41.29", None), ("$", None),
                                        (None, None), ("$nan", None)])
def test_current_bid_text(text, value):
    assert autosnipe.Book("1", "u", "t", None, listing={"current_price": text}).price == value


@pytest.mark.parametrize("price,skipped", [("$39.99", False), ("$40.00", True), ("$1,040.00", True),
                                           ("GBP 90.00", False)])
def test_a_single_at_or_over_the_max_bid_is_skipped(tmp_path, price, skipped):
    fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)", price=price)})
    s = make(fake, tmp_path, AUTOSNIPE_GRADE_OVER=5000)  # the fake max bid is $40
    s.execute()
    assert (by_id(s)["1"].skip_code == "over_max") is skipped
    assert any(c[:2] == ["gixen", "add-batch"] for c in fake.calls) is not skipped
    if skipped:
        assert f"Bidding is at {price.split('.')[0]}, max bid is $40" in format_message(s)


@pytest.mark.parametrize("price,graded", [("$100.00", False), ("$100.01", True),
                                          ("$1,250.00", True)])
def test_a_stated_grade_is_checked_only_over_the_limit(tmp_path, price, graded):
    seat = {"failed": False, "grade": 6.5, "confidence": "HIGH"}
    fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)", price=price)},
                seats={"1": {"seats": [seat, seat]}}, fmv={"1": {"max_bid": 2000}})
    s = make(fake, tmp_path, AUTOSNIPE_SPEND_CAP=5000)
    s.execute()
    assert by_id(s)["1"].grade == (6.5 if graded else "8.0")
    assert any(c[0] == "grade-seats" for c in fake.calls) is graded


def test_spend_cap_keeps_soonest_ending(tmp_path):
    w = watch("1", hours=24) + watch("2", hours=48)
    fake = Fake(w, {"1": listing("1", "X-Men #141 (1981)", hours=24),
                    "2": listing("2", "X-Men #142 (1981)", hours=48)})
    s = make(fake, tmp_path, AUTOSNIPE_SPEND_CAP=50)
    s.execute()
    assert not by_id(s)["1"].skip and by_id(s)["2"].skip.startswith("Spend cap")


def test_failed_add_is_reported_and_not_recorded(tmp_path):
    fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)")}, add_status="failed")
    s = make(fake, tmp_path)
    s.execute()
    assert s.failed_adds() and by_id(s)["1"].skip == "Snipe add – failed"
    assert not any(c[:2] == ["ebay-watchlist", "--record"] for c in fake.calls)


def test_consensus_rules():
    assert consensus(None) == "grading did not return a result"
    assert consensus({"adjudicator": {"grade": 5.5, "confidence": "Medium"}}) == (5.5, "MEDIUM")
    assert consensus({"split": 1.5, "adjudicator_failed": True}).startswith("graders split")
    seats = [{"grade": 6.0, "confidence": "HIGH"}, {"grade": 5.0, "confidence": "MEDIUM-LOW"},
             {"grade": 6.5, "confidence": "MEDIUM"}]
    assert consensus({"seats": seats}) == (6.0, "MEDIUM-LOW")
    assert consensus({"seats": [{"failed": True}, seats[0]]}).startswith("too few")


def test_message_escapes_and_lists_reasons(tmp_path):
    fake = Fake(watch("1", "2", hours=48), {
        "1": listing("1", "X-Men #141 (1981)"),
        "2": listing("2", "Tom & Jerry <b> lot of 5 comics")})
    s = make(fake, tmp_path)
    s.execute()
    msg = format_message(s)
    assert "Watchlist Sniper" in msg and "Sniped (1)" in msg and "max bid $40, ends" in msg
    assert "Needs You (1)" in msg and "Tom &amp; Jerry &lt;b&gt;" in msg
    assert "Lot of 5 books. Next: price it with /comic:buy." in msg
    assert "Identify" not in msg


def test_config_file_and_env_precedence(tmp_path):
    p = tmp_path / "env"
    p.write_text("# comment\nAUTOSNIPE_DRY_RUN=1\nAUTOSNIPE_SPEND_CAP=200\n")
    cfg = load_config(p, environ={"AUTOSNIPE_SPEND_CAP": "75"})
    assert cfg["AUTOSNIPE_DRY_RUN"] == "1" and cfg["AUTOSNIPE_SPEND_CAP"] == "75"


def test_main_reports_a_failed_run(tmp_path, monkeypatch):
    def boom(self):
        raise autosnipe.RunError("gixen list failed (exit 1): down")
    monkeypatch.setattr(Autosnipe, "execute", boom)
    out = tmp_path / "msg.txt"
    rc = autosnipe.main(["--config", str(tmp_path / "none"), "--message-out", str(out),
                         "--json-out", str(tmp_path / "s.json")])
    assert rc == 1 and "Run failed: gixen list failed" in out.read_text()
    assert json.loads((tmp_path / "s.json").read_text())["error"].startswith("gixen list")


GOOD = {"seats": [], "policy": {"consensus": {"grade": 6.0, "confidence": "MEDIUM"}}}


def ungraded(*ids, hours=48):
    return {i: listing(i, f"X-Men #{140 + n} (1981)", grade=None, hours=hours)
            for n, i in enumerate(ids, 1)}


def grade_calls(fake):
    return [c for c in fake.calls if c[0] in ("grade-photos", "grade-seats")]


def test_grade_is_cached_and_reused_next_night(tmp_path):
    cache = tmp_path / "grades.json"
    (tmp_path / "n1").mkdir()
    (tmp_path / "n2").mkdir()
    first = Fake(watch("1"), ungraded("1"), seats={"1": GOOD})
    s1 = make(first, tmp_path / "n1", AUTOSNIPE_GRADE_CACHE=cache)
    s1.execute()
    assert grade_calls(first) and not by_id(s1)["1"].grade_cached
    second = Fake(watch("1"), ungraded("1"))
    s2 = make(second, tmp_path / "n2", AUTOSNIPE_DRY_RUN=1, AUTOSNIPE_GRADE_CACHE=cache)
    s2.execute()
    b = by_id(s2)["1"]
    assert grade_calls(second) == [] and b.grade_cached and not b.skip
    assert b.grade == 6.0 and b.grade_confidence == "medium"
    assert s2.summary()["books"][0]["grade_cached"] is True


@pytest.mark.parametrize("seat,cached", [
    ({"split": True}, True),
    ({"seats": [{"grade": 5.0, "confidence": "HIGH"}]}, False),
])
def test_only_real_verdicts_are_cached(tmp_path, seat, cached):
    s = make(Fake(watch("1"), ungraded("1"), seats={"1": seat}), tmp_path)
    s.execute()
    assert by_id(s)["1"].skip.startswith("Grade")
    assert ("1" in json.loads((tmp_path / "grades.json").read_text())) is cached


@pytest.mark.parametrize("grade,cut", [(3.5, True), (3.0, True), (4.0, False)])
def test_photo_grade_floor(tmp_path, grade, cut):
    """BUI-1496: a photo grade at or below 3.5 is cut, and recorded as decided."""
    seat = {"seats": [], "policy": {"consensus": {"grade": grade, "confidence": "MEDIUM"}}}
    s = make(Fake(watch("1"), ungraded("1"), seats={"1": seat}), tmp_path, AUTOSNIPE_DRY_RUN=1)
    s.execute()
    b = by_id(s)["1"]
    if cut:
        assert b.skip == f"Grade – photo grade {grade:.1f} is 3.5 or lower" and b.record == "skipped"
    else:
        assert not b.skip


def test_photo_floor_applies_to_a_cached_grade(tmp_path):
    (tmp_path / "grades.json").write_text(json.dumps(
        {"1": {"grade": 3.0, "confidence": "HIGH", "rules": 2, "end": iso(96)}}))
    fake = Fake(watch("1"), ungraded("1"))
    s = make(fake, tmp_path, AUTOSNIPE_DRY_RUN=1)
    s.execute()
    assert grade_calls(fake) == []
    assert by_id(s)["1"].skip == "Grade – photo grade 3.0 is 3.5 or lower"


@pytest.mark.parametrize("seats", [
    [{"grade": 6.0, "confidence": "HIGH", "rule_defects": ["tape"], "rule_note": "tape – spine"},
     {"grade": 6.0, "confidence": "HIGH", "rule_defects": []}],
    [{"grade": 6.0, "confidence": "HIGH", "rule_defects": []},
     {"grade": 6.0, "confidence": "HIGH", "rule_defects": ["missing_piece"],
      "rule_note": "missing piece – back cover corner"}],
    [{"grade": 6.0, "confidence": "HIGH", "rule_defects": []},
     {"grade": 6.0, "confidence": "HIGH", "rule_defects": ["spine_roll"],
      "rule_note": "serious spine roll – full length"}],
])
def test_any_seat_reporting_a_rule_defect_cuts_the_book(tmp_path, seats):
    s = make(Fake(watch("1"), ungraded("1"), seats={"1": {"seats": seats}}), tmp_path)
    s.execute()
    b = by_id(s)["1"]
    assert b.skip.startswith("Grade – grader reports ") and "in the photos" in b.skip
    assert b.record == "skipped"
    assert "A condition problem" not in autosnipe.plain_skip(b)[0]
    cached = json.loads((tmp_path / "grades.json").read_text())["1"]
    assert cached["skip"].startswith("grader reports ")


def test_a_failed_seat_rule_note_is_ignored(tmp_path):
    seats = [{"failed": True, "rule_defects": ["tape"]},
             {"grade": 6.0, "confidence": "HIGH", "rule_defects": []},
             {"grade": 6.0, "confidence": "HIGH", "rule_defects": []}]
    s = make(Fake(watch("1"), ungraded("1"), seats={"1": {"seats": seats}}), tmp_path,
             AUTOSNIPE_DRY_RUN=1)
    s.execute()
    assert not by_id(s)["1"].skip


@pytest.mark.parametrize("adj_rules,cut", [([], False), (["missing_piece"], True)])
def test_the_adjudicator_rule_line_replaces_the_seats(tmp_path, adj_rules, cut):
    seats = [{"grade": 6.0, "confidence": "HIGH", "rule_defects": ["tape"], "rule_note": "tape – spine"},
             {"grade": 4.5, "confidence": "HIGH", "rule_defects": []}]
    adj = {"grade": 5.0, "confidence": "MEDIUM", "rule_defects": adj_rules,
           "rule_note": "missing piece – corner" if adj_rules else "none"}
    s = make(Fake(watch("1"), ungraded("1"), seats={"1": {"seats": seats, "adjudicator": adj}}),
             tmp_path, AUTOSNIPE_DRY_RUN=1)
    s.execute()
    b = by_id(s)["1"]
    if cut:
        assert b.skip.startswith("Grade – grader reports missing piece")
    else:
        assert not b.skip and b.grade == 5.0


@pytest.mark.parametrize("rules", [{}, {"rules": True}])
def test_a_grade_cached_before_a_new_defect_check_is_graded_again(tmp_path, rules):
    (tmp_path / "grades.json").write_text(json.dumps(
        {"1": {"grade": 6.0, "confidence": "HIGH", **rules, "end": iso(96)}}))
    fake = Fake(watch("1"), ungraded("1"), seats={"1": GOOD})
    s = make(fake, tmp_path, AUTOSNIPE_DRY_RUN=1)
    s.execute()
    assert grade_calls(fake) and not by_id(s)["1"].grade_cached
    assert json.loads((tmp_path / "grades.json").read_text())["1"]["rules"] == 2


def test_expired_cache_entries_are_pruned(tmp_path):
    (tmp_path / "grades.json").write_text(json.dumps(
        {"old": {"grade": 5.0, "confidence": "HIGH", "end": iso(-1)}}))
    s = make(Fake(watch("1"), ungraded("1"), seats={"1": GOOD}), tmp_path)
    s.execute()
    assert set(json.loads((tmp_path / "grades.json").read_text())) == {"1"}


def test_unreadable_cache_grades_again(tmp_path):
    (tmp_path / "grades.json").write_text("{not json")
    fake = Fake(watch("1"), ungraded("1"), seats={"1": GOOD})
    s = make(fake, tmp_path)
    s.execute()
    assert grade_calls(fake) and not by_id(s)["1"].skip
    assert any("grade cache unreadable" in n for n in s.notes)


def test_grading_cap_grades_soonest_ending_first(tmp_path):
    w = watch("1", hours=72) + watch("2", hours=24)
    books = {**ungraded("1", hours=72), **{"2": listing("2", "X-Men #150 (1981)", grade=None, hours=24)}}
    (tmp_path / "grades.json").write_text(json.dumps(
        {"3": {"grade": 7.0, "confidence": "HIGH", "rules": 2, "end": iso(96)}}))
    w += watch("3", hours=96)
    books["3"] = listing("3", "X-Men #160 (1981)", grade=None, hours=96)
    fake = Fake(w, books, seats={"2": GOOD})
    s = make(fake, tmp_path, AUTOSNIPE_GRADE_MAX=1)
    s.execute()
    b = by_id(s)
    assert b["1"].skip == "Grade – over the 1-book grading cap for one run"
    assert not b["2"].skip and not b["3"].skip and b["3"].grade_cached
    assert "1" not in json.loads((tmp_path / "grades.json").read_text())


# ---------- BUI-1558: report once, in plain words ----------

LOT = "Spider-Man comic lot of 10"


def night(tmp_path, monkeypatch, fake, *argv, **cfg):
    """One run of main() against the fake; returns (exit code, message)."""
    cfg.setdefault("AUTOSNIPE_GRADE_CACHE", tmp_path / "grades.json")
    cfg.setdefault("AUTOSNIPE_SKIP_STATE", tmp_path / "skips.json")
    (tmp_path / "work").mkdir(exist_ok=True)
    s = make(fake, tmp_path / "work", **cfg)
    monkeypatch.setattr(autosnipe, "Autosnipe", lambda _cfg: s)
    out = tmp_path / "msg.txt"
    rc = autosnipe.main(["--config", str(tmp_path / "none"), "--message-out", str(out), *argv])
    return rc, out.read_text()


def lot(price=10.0, title=LOT, **kw):
    return Fake(watch("1"), {"1": listing("1", title, price=price)}, **kw)


def test_a_repeat_skip_sends_nothing(tmp_path, monkeypatch):
    rc, msg = night(tmp_path, monkeypatch, lot(), "--quiet-ok")
    assert rc == 0 and "<b>Watchlist Sniper</b>" in msg and "Needs You (1)" in msg
    assert night(tmp_path, monkeypatch, lot(), "--quiet-ok") == (0, "")
    assert night(tmp_path, monkeypatch, lot()) == (0, "Watchlist Sniper: nothing new tonight.")


def test_a_new_skip_is_sent_without_the_repeats(tmp_path, monkeypatch):
    night(tmp_path, monkeypatch, lot(), "--quiet-ok")
    fake = Fake(watch("1", "2"), {"1": listing("1", LOT),
                                  "2": listing("2", "Batman #227 (1970)", condition_defects=[
                                      {"code": "loose_staple", "phrase": "Top staple is loose"}])})
    _, msg = night(tmp_path, monkeypatch, fake, "--quiet-ok")
    assert "Needs You (1)" in msg and "Loose staple (you cut these)" in msg
    assert "loose_staple" not in msg and "Top staple" not in msg and "u/1" not in msg


def test_a_price_or_reason_change_is_sent_again(tmp_path, monkeypatch):
    night(tmp_path, monkeypatch, lot(), "--quiet-ok")
    assert "Needs You (1)" in night(tmp_path, monkeypatch, lot(price=12.0), "--quiet-ok")[1]
    _, msg = night(tmp_path, monkeypatch, lot(price=12.0, title="Batman comics"), "--quiet-ok")
    assert "Not clear which comic this is" in msg


def test_an_over_max_skip_repeats_only_when_the_bid_moves(tmp_path, monkeypatch):
    def sent(price):
        fake = Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)", price=price)})
        return "Bidding is at" in night(tmp_path, monkeypatch, fake, "--quiet-ok")[1]
    assert [sent(p) for p in ("$41.29", "$41.29", "$43.50", "$43.50")] == [True, False, True, False]


def test_ending_soon_does_not_repeat_a_reported_book(tmp_path, monkeypatch):
    night(tmp_path, monkeypatch, lot(), "--quiet-ok")
    assert night(tmp_path, monkeypatch, Fake(watch("1", hours=3), {}), "--quiet-ok") == (0, "")


def test_state_is_forgotten_when_the_auction_ends(tmp_path, monkeypatch):
    path = tmp_path / "skips.json"
    path.write_text(json.dumps({"old": {"code": "lot", "end": iso(-1)},
                                "live": {"code": "lot", "end": iso(5)}}))
    night(tmp_path, monkeypatch, lot(), "--quiet-ok")
    assert set(json.loads(path.read_text())) == {"1", "live"}


def test_a_dry_run_writes_no_state(tmp_path, monkeypatch):
    _, msg = night(tmp_path, monkeypatch, lot(), "--quiet-ok", AUTOSNIPE_DRY_RUN=1)
    assert "dry run" in msg and not (tmp_path / "skips.json").exists()


def test_an_unwritten_message_marks_nothing_reported(tmp_path, monkeypatch):
    (tmp_path / "msg.txt").mkdir()
    with pytest.raises(OSError):
        night(tmp_path, monkeypatch, lot())
    assert not (tmp_path / "skips.json").exists()


@pytest.mark.parametrize("junk", [b"{not json", b"[1]", b'{"1": 7}', b"\xff\xfe"])
def test_corrupted_state_reports_the_skip(tmp_path, monkeypatch, junk):
    (tmp_path / "skips.json").write_bytes(junk)
    rc, msg = night(tmp_path, monkeypatch, lot(), "--quiet-ok")
    assert rc == 0 and "Needs You (1)" in msg


def test_a_failed_snipe_always_sends(tmp_path, monkeypatch):
    def fake():
        return Fake(watch("1"), {"1": listing("1", "X-Men #141 (1981)")}, add_status="failed")
    for _ in range(2):
        rc, msg = night(tmp_path, monkeypatch, fake(), "--quiet-ok")
        assert rc == 2 and "The snipe was not added. Next: check Gixen." in msg


def test_a_failed_run_sends_claims_no_snipes_and_keeps_state(tmp_path, monkeypatch):
    fake = Fake(watch("1", "2"), {"1": listing("1", "X-Men #141 (1981)"), "2": listing("2", LOT)},
                fail={"locg collection": "server unreachable"})
    rc, msg = night(tmp_path, monkeypatch, fake, "--quiet-ok")
    assert rc == 1 and "Run failed" in msg and "Sniped" not in msg
    assert not (tmp_path / "skips.json").exists()


def test_grading_failure_alert_sends_on_a_repeat_night(tmp_path, monkeypatch):
    def fake():
        return Fake(watch("1"), ungraded("1"), fail={"grade-seats " + str(
            tmp_path / "work" / "seats.json"): "boom"})
    for _ in range(2):
        _, msg = night(tmp_path, monkeypatch, fake(), "--quiet-ok")
        assert "Photo grading failed. Check the log." in msg and "boom" not in msg


def test_cached_photo_defect_is_worded_without_the_grader_note(tmp_path):
    (tmp_path / "grades.json").write_text(json.dumps({"1": {
        "skip": 'grader reports tape in the photos: "tape - spine"', "end": iso(96)}}))
    s = make(Fake(watch("1"), ungraded("1")), tmp_path)
    s.execute()
    msg = format_message(s)
    assert "Tape in the photos (you cut these)" in msg and "spine" not in msg


def test_every_skip_code_has_a_plain_sentence():
    tree = ast.parse(Path(autosnipe.__file__).read_text())
    codes = set(autosnipe.GRADE_SKIP_CODES.values()) | {c for _, c in autosnipe.REJECT_CODES}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "drop":
            codes |= {n.value for n in ast.walk(node.args[0])
                      if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    codes |= {"listing_rejected", "grading_failed"}
    assert {"lot", "not_comic", "add_failed", "over_max"} <= codes
    assert codes <= set(autosnipe.SKIP_MESSAGES)


def test_an_unmapped_code_gets_a_generic_sentence():
    b = autosnipe.Book("1", "u", "t", None)
    b.drop("brand_new_code", "debug")
    assert autosnipe.plain_skip(b) == autosnipe.UNKNOWN_SKIP


@pytest.mark.parametrize("title,words", [
    ("Batman trading card #1", "Not a comic. Next: remove it from your watchlist."),
    ("Spider-Man comic lot of 12", "Lot of 12 books. Next: price it with /comic:buy."),
])
def test_identify_skips_read_plainly(tmp_path, title, words):
    s = make(Fake(watch("1"), {"1": listing("1", title)}), tmp_path)
    s.execute()
    assert words in format_message(s)


# ---------- lots (BUI-1559) ----------

LOT_TITLE = "Amazing Spider-Man #1-4 lot VF (1985)"


def lot_listing(iid="9", title=LOT_TITLE, *, published="1985", **extra):
    specifics = {"Publisher": "Marvel", **({"Publication Year": published} if published else {})}
    return listing(iid, title, grade=extra.pop("grade", "VF"), item_specifics=specifics, **extra)


def run_lot(tmp_path, item=None, cfg=None, **fake_kw):
    fake = Fake(watch("9"), {"9": item or lot_listing()}, **fake_kw)
    s = make(fake, tmp_path, **(cfg or {}))
    s.execute()
    return s, fake, by_id(s)["9"]


def test_priced_lot_builds_one_snipe(tmp_path):
    s, fake, b = run_lot(tmp_path, collection={"2": {"match_status": "in_collection"}})
    assert not b.skip, b.skip
    # 0.85 x (3 unowned x $40) = $102.
    assert b.fmv["max_bid"] == 102 and b.owned == ["2"]
    assert [w["item_id"] for w in fake.working_list] == ["9"]
    assert [r for r in fake.brief if r["item_id"] == "9"] == [
        {"item_id": "9", "comic_id": None, "max_bid": 102, "flag_reason": None}]
    sent = json.loads((tmp_path / "fmv_in.json").read_text())
    assert [r["item_id"] for r in sent] == ["lot:9:1", "lot:9:3", "lot:9:4"]
    assert all(r["year"] == 1985 and r["grade"] == "VF" for r in sent)
    msg = format_message(s)
    assert "Lot of 4: Amazing Spider-Man #1, #2, #3, #4 (1985)" in msg and "you own #2" in msg
    assert not any(c[0] == "grade-seats" for c in fake.calls)


@pytest.mark.parametrize("row", [
    {"flag_reason": "too_wide"}, {"source": "ledger-advisory"}, {"source": "skipped_lookup_error"},
    {"max_bid": None}, {"comic_id": None},
])
def test_lot_with_one_unpriced_book_is_skipped(tmp_path, row):
    _, fake, b = run_lot(tmp_path, fmv={"lot:9:3": row})
    assert b.skip_code in ("needs_manual", "no_price") and "#3" in b.skip
    assert not any(c[:2] == ["gixen", "add-batch"] for c in fake.calls)


@pytest.mark.parametrize("owned,code", [(["1"], None), (["1", "2"], "lot_owned")])
def test_lot_owned_half_boundary(tmp_path, owned, code):
    _, _, b = run_lot(tmp_path, collection={n: {"match_status": "in_collection"} for n in owned})
    assert b.skip_code == code


@pytest.mark.parametrize("key,verdict,code", [
    ("2", {"match_status": "ambiguous_cross_volume"}, "maybe_owned"),
    ("2", {"flags": ["Pattern A"]}, "maybe_owned"),
    ("2", {"match_status": "in_collection", "flags": ["printing"]}, "maybe_owned"),
    ("2", {"verdict": "Not in cache (cache 20 days stale)"}, "collection_stale"),
    (("2", "undated"), {"match_status": "in_collection"}, "maybe_owned"),
])
def test_lot_uncertain_collection_verdict_skips(tmp_path, key, verdict, code):
    _, _, b = run_lot(tmp_path, collection={key: verdict})
    assert b.skip_code == code


@pytest.mark.parametrize("title,extra,code", [
    ("Amazing Spider-Man #1-13 lot VF (1985)", {}, "lot_size"),
    ("Lot of 5 Amazing Spider-Man #1-4 VF (1985)", {}, "lot_count"),
    ("Amazing Spider-Man #1-4 VF (1985) 6 comics", {}, "lot_count"),
    ("Amazing Spider-Man #1, 2, 2 lot VF (1985)", {}, "lot"),
    ("Amazing Spider-Man 1-4 lot VF (1985)", {}, "lot"),
    ("Amazing Spider-Man #1-4 + Venom #1 lot VF (1985)", {}, "lot"),
    ("Amazing Spider-Man & Venom #1-4 lot VF (1985)", {}, "lot"),
    ("Amazing Spider-Man #1-4 lot you pick VF (1985)", {}, "lot"),
    ("Amazing Spider-Man comic lot VF (1985)", {}, "lot"),
    ("Amazing Spider-Man #1-4 lot VF (1985)", {"grade": None}, "lot_grade"),
    ("Amazing Spider-Man #1-4 lot VG to FN (1985)", {"grade": "FN"}, "lot_grade"),
    ("Amazing Spider-Man #1-4 lot VG-FN (1985)", {"grade": "FN"}, "lot_grade"),
    ("Amazing Spider-Man #1-4 lot mixed grades (1985)", {}, "lot_grade"),
    ("Amazing Spider-Man #1-4 lot VF", {"cover_year": None}, "lot_year"),
    ("Amazing Spider-Man #1-4 lot VF 1963 1999", {"cover_year": None}, "lot_year"),
    (LOT_TITLE, {"certifier": "cgc"}, "slab"),
    (LOT_TITLE, {"condition_defects": [{"code": "rust", "phrase": "rust"}]}, "seller_defect"),
])
def test_lot_gates(tmp_path, title, extra, code):
    _, fake, b = run_lot(tmp_path, lot_listing(title=title, **extra))
    assert b.skip_code == code, b.skip
    assert not any(c[:2] == ["gixen", "add-batch"] for c in fake.calls)


def test_lot_current_bid_and_spend_cap_apply_to_the_whole_lot(tmp_path):
    for price, code in (("$135.99", None), ("$136.00", "over_max"), ("$1,136.00", "over_max")):
        _, _, b = run_lot(tmp_path, lot_listing(price=price))  # max bid is $136
        assert b.skip_code == code
    _, _, b = run_lot(tmp_path, cfg={"AUTOSNIPE_SPEND_CAP": 135})
    assert b.skip_code == "spend_cap"


@pytest.mark.parametrize("lot_hours,single_hours,dropped", [(24, 48, "1"), (48, 24, "9")])
def test_mixed_batch_keeps_one_snipe_per_book(tmp_path, lot_hours, single_hours, dropped):
    w = watch("9", hours=lot_hours) + watch("1", hours=single_hours) + watch("2")
    fake = Fake(w, {"9": lot_listing(hours=lot_hours),
                    "1": listing("1", "The Amazing Spider-Man #3 (1985)", hours=single_hours),
                    "2": listing("2", "X-Men #141 (1981)")})
    s = make(fake, tmp_path)
    s.execute()
    assert by_id(s)[dropped].skip_code == "duplicate"
    assert sorted(x["item_id"] for x in fake.working_list) == sorted({"1", "2", "9"} - {dropped})
    assert sum(c[0] == "comic-fmv" for c in fake.calls) == 1


PLAIN = "Amazing Spider-Man #298-300 Lot of 3 VF 1988"


def plain_lot(title=PLAIN, **extra):
    extra.setdefault("published", "1988")
    extra.setdefault("cover_year", None)
    return lot_listing(title=title, **extra)


@pytest.mark.parametrize("title,extra", [
    (PLAIN, {}),
    (PLAIN, {"published": None}),
    ("Marvel Amazing Spider-Man #298-300 Bronze Age Key Comics Lot VF 8.0 (1988)", {"grade": "VF"}),
    (PLAIN, {"condition_description": "All three are VF."}),
])
def test_plain_lot_still_prices(tmp_path, title, extra):
    _, _, b = run_lot(tmp_path, plain_lot(title, **extra))
    assert not b.skip, b.skip


@pytest.mark.parametrize("title,extra", [
    ("Incredible Hulk #180-182 (no 181) VG lot 1974", {"grade": "VG", "published": "1974"}),
    ("Incredible Hulk #180-182 without 181 VG lot 1974", {"grade": "VG", "published": "1974"}),
    ("Amazing Spider-Man #298-300 (300 not included) VF 1988 lot", {}),
    ("ASM #298-300 Lot F-NM 1988", {"grade": "NM"}),
    ("ASM #298-300 Lot G-VF 1988", {}),
    ("ASM #298-300 Lot F to VF 1988", {}),
    ("ASM #298-300 Lot VF 1988 300 is F", {}),
    ("ASM #298-300 Lot VF, G 1988", {}),
    ("ASM #298-300 Lot NM G+ 1988", {"grade": "NM"}),
    ("ASM #298-300 Lot F/VF 1988", {}),
    ("Amazing Spider-Man (1963) #1-4 lot NM", {"grade": "NM", "published": "2018"}),
    ("Amazing Spider-Man (1963) #300-302 lot VF", {}),
    ("Amazing Spider-Man (1963) #300-302 lot VF", {"published": None}),
    ("Amazing Spider-Man #1-3 Annual lot VF 1964", {"published": "1964"}),
    ("X-Men Annuals #3-5 lot VF 1988", {}),
    ("X-Men Specials #3-5 lot VF 1988", {}),
    ("Lot VF 1988 Amazing Spider-Man #298-300",
     {"condition_description": "Grades range from GD to VF. #300 is a 4.0"}),
    (PLAIN, {"description_snippet": "#300 is a 4.0"}),
    (PLAIN, {"condition_description": "Ranges GD to VF"}),
    (PLAIN, {"description_snippet": "#299 is only good."}),
    (PLAIN, {"description_snippet": "#300 not included."}),
    ("Marvel Milestone Editions X-Men #1-3 lot VF 1991", {"published": "1991"}),
    ("JC Penney Amazing Spider-Man #298-300 lot VF 1988", {}),
    ("Amazing Spider-Man #298-300 Mexican lot VF 1988", {}),
    ("Amazing Spider-Man #298-300 covers only lot VF 1988", {}),
    ("Amazing Spider-Man #298-300 lot VF 1988 water damaged", {}),
])
def test_lot_that_cannot_be_read_for_certain_is_skipped(tmp_path, title, extra):
    _, fake, b = run_lot(tmp_path, plain_lot(title, **extra))
    assert b.skip
    assert not any(c[:2] == ["gixen", "add-batch"] for c in fake.calls)


@pytest.mark.parametrize("single,lot_title,dup", [
    ("Wolverine #1 (1982)", "Wolverine Limited Series #1-4 lot VF 1982", True),
    ("Secret Wars #8 (1984)", "Marvel Super Heroes Secret Wars #8-10 lot VF 1984", True),
    ("Wolverine #1 (1988)", "Wolverine Limited Series #1-4 lot VF 1982", False),
    ("Thor #1 (1982)", "Wolverine Limited Series #1-4 lot VF 1982", False),
])
def test_same_run_overlap_in_one_night(tmp_path, single, lot_title, dup):
    year = single[-5:-1]
    fake = Fake(watch("1", hours=24) + watch("9"),
                {"1": listing("1", single, hours=24, cover_year=int(year)),
                 "9": lot_listing(title=lot_title, published=lot_title[-4:], cover_year=None)})
    s = make(fake, tmp_path)
    s.execute()
    assert not by_id(s)["1"].skip
    assert (by_id(s)["9"].skip_code == "duplicate") is dup, by_id(s)["9"].skip


@pytest.mark.parametrize("status,dup", [("PENDING", True), ("WON", True), ("LOST", False)])
def test_lot_overlapping_an_existing_snipe_is_skipped(tmp_path, status, dup):
    snipes = [{"item_id": "77", "title": "Amazing Spider-Man #300 (1988) VF", "status": status}]
    _, _, b = run_lot(tmp_path, plain_lot(), snipes=snipes)
    assert (b.skip_code == "duplicate") is dup


@pytest.mark.parametrize("add_status,dup", [("added", True), ("indeterminate", True), ("failed", False)])
def test_later_run_never_bids_again_on_a_sniped_lot_book(tmp_path, add_status, dup):
    run_lot(tmp_path, plain_lot(), add_status=add_status)
    fake = Fake(watch("1"), {"1": listing("1", "Amazing Spider-Man #300 (1988)", cover_year=1988)})
    s = make(fake, tmp_path)
    s.execute()
    assert (by_id(s)["1"].skip_code == "duplicate") is dup


def test_unreadable_lots_file_stops_the_run(tmp_path):
    (tmp_path / "lots.json").write_text("{nope")
    with pytest.raises(autosnipe.RunError, match="sniped lots"):
        run_lot(tmp_path, plain_lot())


# The seller's text outside the title is read too (BUI-1559).
CLEAN_BODY = (
    "Up for auction is a lot of 3 comics: Amazing Spider-Man #298, #299 and #300, all VF. "
    "Please see the photos for condition. Each comic ships bagged and boarded in a sturdy box. "
    "Shipping is $5.00 and we combine shipping. Returns accepted within 30 days. "
    "Check out our other listings! All sales final, good luck bidding and have a good day.")


@pytest.mark.parametrize("field", ["description_text", "condition_description",
                                   "description_snippet"])
def test_lot_with_a_clean_body_still_prices(tmp_path, field):
    _, _, b = run_lot(tmp_path, plain_lot(**{field: CLEAN_BODY}))
    assert not b.skip, b.skip


@pytest.mark.parametrize("note", [
    "Issue 299 is not included", "grades: 298 VF, 299 VG", "grades: 298 vf, 299 vg",
    "Does not include issue 299", "These are reprints", "Facsimile editions",
    "issue 299 has no cover", "Covers only", "Mexican editions", "Grades vary",
    "Lot has 2 comics", "Price is for each comic", "2nd print", "You get two books",
    "Includes #298 and #301", "Books are in good condition", "299 is a 6.0",
    "These have been trimmed", "Low grade copies",
    "299 not incl.", "Only 298 and 300", "298 and 300 only", "299 is a reader",
    "299 is NOT in this lot", "You will receive one comic", "299 lacks the centerfold",
    "Doesn't include 299", "299 isn’t in this lot",
])
@pytest.mark.parametrize("field", ["description_text", "condition_description",
                                   "description_snippet"])
def test_lot_whose_text_disagrees_is_skipped(tmp_path, field, note):
    _, fake, b = run_lot(tmp_path, plain_lot(**{field: note}))
    assert b.skip_code in {"lot_words", "lot_grade", "lot_count"}, b.skip
    assert not any(c[:2] == ["gixen", "add-batch"] for c in fake.calls)


def test_lot_with_cut_off_text_is_skipped(tmp_path):
    _, _, b = run_lot(tmp_path, plain_lot(description_text=CLEAN_BODY, text_truncated=True))
    assert b.skip_code == "lot_words"


@pytest.mark.parametrize("word", [
    "Replica", "Restored", "Trimmed", "Dutch", "Low Grade", "Coverless", "Reproduction",
    "Japanese", "Color Touch", "Damaged",
])
def test_lot_condition_word_before_the_issues_is_skipped(tmp_path, word):
    title = f"{word} Amazing Spider-Man #298-300 lot VF 1988"
    _, fake, b = run_lot(tmp_path, plain_lot(title))
    assert b.skip
    assert not any(c[:2] == ["gixen", "add-batch"] for c in fake.calls)


def test_a_decimal_grade_before_lot_is_not_a_count(tmp_path):
    _, _, b = run_lot(tmp_path, plain_lot("Amazing Spider-Man #298-300 8.5 Lot 1988", grade="8.5"))
    assert not b.skip, b.skip


def test_single_book_ignores_the_body(tmp_path):
    item = listing("9", "Amazing Spider-Man #300 (1988)",
                   description_text="Reprint. Grades vary. #1 seller.")
    _, _, b = run_lot(tmp_path, item)
    assert not b.skip, b.skip


def test_body_text_is_opt_in_and_bounded():
    import ebay_fetch
    data = {"itemId": "v1|1|0", "title": "X", "description": "<p>Issue &amp; more</p>"}
    assert "description_text" not in ebay_fetch.parse_item(data)
    parsed = ebay_fetch.parse_item(data, with_body=True)
    assert (parsed["description_text"], parsed["text_truncated"]) == ("Issue & more", False)
    for key in ("description", "conditionDescription"):
        long = {**data, key: "a " * ebay_fetch.BODY_TEXT_MAX}
        assert ebay_fetch.parse_item(long, with_body=True)["text_truncated"]


def test_report_lines_are_markdown_in_singapore_time_and_skip_what_needs_nothing(tmp_path):
    """BUI-1680: the lines the Comics morning report shows."""
    fake = Fake(watch("1", "2", hours=48), {
        "1": listing("1", "X-Men #141 (1981)"),
        "2": listing("2", "Tom [A] <b> lot of 5 comics")})
    s = make(fake, tmp_path)
    s.execute()
    sniped, needs = autosnipe.report_lines(s, [b for b in s.books if b.skip])
    end = by_id(s)["1"].end.astimezone(autosnipe.SGT)
    assert sniped["key"] == "sniped:1" and "](https://www.ebay.com/itm/1) – sniped, max bid $40" in sniped["line"]
    assert f"ends {end:%a %b %-d, %-I:%M %p} Singapore time." in sniped["line"]
    assert needs["key"] == "watch:2" and "(A)" in needs["line"]
    assert "not sniped: Lot of 5 books. Next: price it with /comic:buy." in needs["line"]
    by_id(s)["2"].skip_code = "owned"
    assert [r["key"] for r in autosnipe.report_lines(s, [by_id(s)["2"]])] == ["sniped:1"]


# BUI-1687: a book the pricer refuses comes with its research.
IRON_MAN = {"cover_year": None, "item_specifics": {"Publisher": "Marvel", "Publication Year": "1973"}}


def sale(iid, price, grade, sold="Jul 12, 2026", **extra):
    return {"product_id": iid, "price": price, "grade": grade, "sold_date": sold,
            "certifier": "none", **extra}


def refused(tmp_path, *, proposal=None, comps=(), price=56.0, **fmv):
    fake = Fake(watch("1"), {"1": listing("1", "THE INVINCIBLE IRON MAN #55", grade="4.0",
                                          price=price, **IRON_MAN)},
                fmv={"1": {"max_bid": None, "flag_reason": "one_sided", "comic_id": 745,
                           "proposal": proposal, **fmv}})
    fake.comps = comps
    s = make(fake, tmp_path, AUTOSNIPE_GRADE_OVER=1000)
    s.execute()
    lines = autosnipe.report_lines(s, [b for b in s.books if b.skip])
    return fake, s, lines[0]["line"] if lines else None


def test_the_unconfirmed_publication_year_goes_only_to_the_pricer(tmp_path):
    fake, s, _ = refused(tmp_path)
    row = json.loads((tmp_path / "fmv_in.json").read_text())[0]
    assert row["publication_year"] == 1973 and "year" not in row
    assert "year" not in json.loads((tmp_path / "items.json").read_text())["items"][0]
    assert by_id(s)["1"].year is None


def test_a_refused_book_is_reported_with_its_research(tmp_path):
    fake, s, line = refused(
        tmp_path, proposal={"path": "ceiling_cap", "max_bid": 165, "evidence": "0.70 x $238"},
        comps=[sale("9001", 6.52, 9.0), sale("9002", 238.35, 4.5), sale("9002", 238.35, 4.5),
               sale("9003", 110, 3.0), sale("9004", 129, 3.5), sale("9005", 99, None)])
    assert "comic_id=745" in fake.gets[0] and "pool=raw" in fake.gets[0]
    end = by_id(s)["1"].end.astimezone(autosnipe.SGT)
    assert f"Bidding is at $56, ends {end:%a %b %-d, %-I:%M %p} Singapore time. Seller grade 4.0. " in line
    assert ("Closest of 4 stored sales: [$238](https://www.ebay.com/itm/9002) at 4.5 (Jul 12, 2026); "
            "[$129](https://www.ebay.com/itm/9004) at 3.5") in line
    assert "$7" not in line
    assert line.endswith("Suggested max $165: 0.70 x $238. Next: say snipe at $165, or drop it.")
    assert "Suggested max $165" in format_message(s)


def test_a_photo_grade_is_reported_with_its_confidence(tmp_path):
    _, s, _ = refused(tmp_path)
    b = by_id(s)["1"]
    b.photo_grade, b.grade_confidence = 4, "medium-low"
    assert "Photo grade 4.0 (medium-low confidence)" in autosnipe.skip_line(b)[0]


@pytest.mark.parametrize("fmv,why", [
    ({"proposal": {"path": "skip", "max_bid": None, "evidence": "only one sale at 4.0"}},
     "only one sale at 4.0"),
    ({}, "the sales are too thin or mixed"),
    ({"flag_reason": None, "source": "ledger-advisory"}, "the live sales lookup failed tonight"),
    ({"flag_reason": None, "source": "skipped_lookup_error", "comic_id": None},
     "the comics server could not price it tonight"),
])
def test_no_suggested_max_says_why(tmp_path, fmv, why):
    _, _, line = refused(tmp_path, **fmv)
    assert f"No suggested max: {why}. Next: leave it, or price it with /comic:buy." in line


def test_bidding_past_the_suggested_max_needs_nothing(tmp_path):
    _, s, line = refused(tmp_path, price=170.0,
                         proposal={"path": "ceiling_cap", "max_bid": 165, "evidence": "x"})
    assert by_id(s)["1"].skip_code == "needs_manual" and line is None


def test_unreadable_sales_do_not_stop_the_run(tmp_path):
    _, s, line = refused(tmp_path, comps=RuntimeError("down"))
    assert "The stored sales could not be read." in line
    assert any("stored sales not read for 1" in n for n in s.notes)


def test_a_slab_is_compared_with_its_own_certifier():
    rows = [sale("1", 500, 9.0, certifier="cbcs"), sale("2", 600, 9.2, certifier="cgc")]
    assert [r["product_id"] for r in autosnipe.closest_sales(rows, 9.0, "cgc")[0]] == ["2"]


def test_a_cap_for_one_book_is_not_offered_for_the_lot(tmp_path):
    fake = Fake(watch("1"), {"1": lot_listing("1", "Iron Man #1-4 Lot of 4 VF 1985")},
                fmv={"lot:1:3": {"max_bid": 20, "flag_reason": "one_sided",
                                 "proposal": {"path": "ceiling_cap", "max_bid": 20, "evidence": "x"}}})
    s = make(fake, tmp_path)
    s.execute()
    line = autosnipe.report_lines(s, s.books)[-1]["line"]
    assert "No suggested max: only #3 has a rough cap, $20." in line
