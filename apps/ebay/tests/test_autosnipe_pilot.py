"""The one-book pilot (BUI-1566): off by default, and never more than one copy."""

import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

import autosnipe
import ebay_watchlist
import autosnipe_pilot
from autosnipe_pilot import Pilot, parse_setting

sys.path.insert(0, str(Path(__file__).parent))
from test_autosnipe import NOW, Fake, by_id, iso, listing, make, watch  # noqa: E402

SETTING = "Amazing Spider-Man #149 (1975) | 6.0 | 40"
TITLE = "Amazing Spider-Man #149 (Marvel 1975)"
KEY = "amazingspiderman #149 (1975)"
FMV = {"max_bid": 45, "fmv_low": 45, "fmv_high": 70, "median": 50}


def seats(grade=6.5, confidence="HIGH", **extra):
    seat = {"failed": False, "grade": grade, "confidence": confidence, **extra}
    return {"seats": [seat, dict(seat)]}


def copy(iid, *, title=TITLE, price="$10.00", hours=20, shipping=5.0, **extra):
    return listing(iid, title, price=price, hours=hours, grade=None,
                   **{"cover_year": 1975, "shipping": shipping, "country": "US", **extra})


class World(Fake):
    """The console scripts plus the comics server's snipe records."""

    def __init__(self, copies=(), watched=(), **kw):
        kw.setdefault("seats", {})
        for c in copies:
            kw["seats"].setdefault(c["item_id"], seats())
            kw.setdefault("fmv", {}).setdefault(c["item_id"], FMV)
        super().__init__(watch(*[w["item_id"] for w in watched]),
                         {x["item_id"]: x for x in [*copies, *watched]}, **kw)
        self.found, self.bids, self.added = list(copies), [], []
        self.land_group = None   # force a wrong group on the next add
        self.tamper = None       # a change to every built row
        self.on_list = None      # called at each gixen list

    def get(self, path):
        assert path == "/api/bids"
        return json.loads(json.dumps(self.bids))

    def row(self, iid, status="PENDING", *, group=10, hours=20, title=TITLE, **extra):
        row = {"item_id": iid, "title": title, "status": status, "prior_status": None,
               "snipe_group": group, "end_date_iso": iso(hours), "max_bid": 32,
               "winning_bid": None, "ebay_bid_checked_at": None, "ebay_bid_status": None, **extra}
        self.bids = [r for r in self.bids if r["item_id"] != iid] + [row]
        return row

    def __call__(self, argv, cwd=None, env=None, timeout=None):
        if argv[:2] == ["gixen", "list"] and self.on_list:
            self.on_list()
        if argv[:2] == ["gixen", "remove"]:
            self.calls.append(argv)
            return 0, "", ""
        rc, out, err = super().__call__(argv, cwd=cwd, env=env, timeout=timeout)
        if rc == 0 and argv[:2] == ["gixen", "build-batch"] and self.tamper:
            rows = [{**r, **self.tamper} for r in self.built]
            Path(argv[argv.index("--out") + 1]).write_text(json.dumps(rows))
        if argv[:2] == ["gixen", "add-batch"]:
            for r in json.loads(Path(argv[2]).read_text()):
                self.added.append(r)
                if self.add_status == "added":
                    x = self.listings[r["item_id"]]
                    self.row(r["item_id"], title=x["title"], end_date_iso=x["end_date_iso"],
                             group=self.land_group or r.get("group", 0))
        return rc, out, err


def pilot_run(world, tmp_path, *, days=0, clock=None, **cfg):
    """One night. State stays in tmp_path, so a second call is a later night."""
    cfg.setdefault("AUTOSNIPE_PILOT", SETTING)
    s = make(world, tmp_path, **cfg)
    s.now = NOW + timedelta(days=days)
    s.pilot = Pilot(s, search=lambda keyword: world.found, fetch=world.fetch, get=world.get,
                    clock=clock or (lambda: 0.0))
    s.execute()
    message = autosnipe.format_message(s, news=[], quiet_ok=True)
    s.pilot.commit()
    return s, message


def drops(s):
    return {b.item_id: b.skip for b in s.pilot.books}


def state(tmp_path):
    return json.loads((tmp_path / "pilot.json").read_text())


# ---------- the switch ----------

def test_off_by_default(tmp_path):
    book = listing("1", TITLE, cover_year=1975)
    world = World(watched=[book])
    s = make(world, tmp_path)
    s.execute()
    assert s.pilot is None and "pilot" not in s.summary()
    assert [r["item_id"] for r in world.added] == ["1"] and "group" not in world.added[0]
    assert not (tmp_path / "pilot.json").exists()


@pytest.mark.parametrize("raw", ["ASM 149", "Amazing Spider-Man #149 (1975) | 6.0",
                                 "Amazing Spider-Man #149 (1975) | six | 40",
                                 "Amazing Spider-Man #149 (1975) | 6.0 | 0",
                                 "Amazing Spider-Man #149 (1975) | 6.0 | nan",
                                 "Amazing Spider-Man #149 (1975) | 60 | 40"])
def test_a_bad_setting_is_reported_once_and_the_watched_run_goes_on(tmp_path, raw):
    def world():
        return World([copy("9")], [listing("1", "Iron Man #128 (1979)")])
    w = world()
    s, message = pilot_run(w, tmp_path, AUTOSNIPE_PILOT=raw)
    assert "its setting is not valid" in message
    assert [r["item_id"] for r in w.added] == ["1"]
    _, message = pilot_run(world(), tmp_path, AUTOSNIPE_PILOT=raw)
    assert "not valid" not in message


def test_setting():
    assert parse_setting(SETTING) == ("Amazing Spider-Man", "149", 1975, 6.0, 40.0)


# ---------- price ----------

@pytest.mark.parametrize("shipping,bid", [(0, 37), (5, 32), (4.04, 32), (4.03, 33), (37.5, -1)])
def test_all_in_never_passes_the_deal_price(tmp_path, shipping, bid):
    p = make(World(), tmp_path, AUTOSNIPE_PILOT=SETTING).pilot
    got = p.max_bid(shipping)
    assert max(got, 0) == max(bid, 0)
    assert got <= 0 or (got + shipping) * 1.08 <= 40 < (got + 1 + shipping) * 1.08


def test_snipes_at_the_fixed_price_in_a_group(tmp_path):
    world = World([copy("1", hours=9)])
    s, message = pilot_run(world, tmp_path)
    assert [(r["item_id"], r["max_bid"], r["group"]) for r in world.added] == [("1", 32, 10)]
    assert ('Sniping <a href="https://www.ebay.com/itm/1">ASM #149</a> (photo grade 6.5) at $32, '
            "ends in 9h") in message
    assert not any("--record" in c for c in world.calls)
    assert s.sniped() == []


@pytest.mark.parametrize("fmv,bid", [({"max_bid": 28}, 28), ({"median": 39}, None),
                                     ({"fmv_low": 30, "fmv_high": 48}, None),
                                     ({"fmv_low": None}, None),
                                     ({"flag_reason": "too_wide"}, None),
                                     ({"source": "ledger-advisory"}, None),
                                     ({"source": "skipped_lookup_error"}, None),
                                     ({"max_bid": None}, None)])
def test_fmv_only_lowers_or_skips(tmp_path, fmv, bid):
    world = World([copy("1")], fmv={"1": {**FMV, **fmv}})
    pilot_run(world, tmp_path)
    assert [r["max_bid"] for r in world.added] == ([bid] if bid else [])


# ---------- listing gates ----------

@pytest.mark.parametrize("extra", [
    {"shipping": None}, {"country": "GB"}, {"country": None}, {"price": "$32.00"},
    {"price": "GBP 5.00"}, {"cover_year": None, "title": "Amazing Spider-Man #149"},
    {"cover_year": 1989}, {"title": "Spectacular Spider-Man #149 (1975)"},
    {"title": "Amazing Spider-Man #150 (1975)"}, {"title": "Amazing Spider-Man #149 (1975) Facsimile"},
    {"title": "Marvel Tales #149 (1975) Amazing Spider-Man"},
    {"title": "Amazing Spider-Man #148-149 lot of 2 (1975)"},
    {"title": "Amazing Spider-Man #149 (1975) UK Pence"}, {"variant": "Mark Jewelers"},
    {"certifier": "cgc"}, {"description_text": "This is a reprint."}, {"text_truncated": True},
    {"listing_type": "BIN"}, {"hours": 3}, {"grade": "VG 4.0"},
    {"condition_defects": [{"code": "rust", "phrase": "rusty staples"}]}])
def test_an_unsure_listing_is_skipped_before_grading(tmp_path, extra):
    item = {**copy("1", **{k: v for k, v in extra.items() if k != "grade"}),
            **({"grade": extra["grade"]} if "grade" in extra else {})}
    world = World([item])
    _, message = pilot_run(world, tmp_path)
    assert world.added == [] and message == ""
    assert not any(c[0] == "grade-photos" for c in world.calls)


@pytest.mark.parametrize("verdict", [
    seats(5.5), seats(8.0, "LOW"), seats(8.0, rule_defects=["tape"]), {"seats": []},
    {"seats": [], "split": True}])
def test_photo_grade_gates(tmp_path, verdict):
    world = World([copy("1")], seats={"1": verdict})
    s, _ = pilot_run(world, tmp_path)
    assert world.added == [] and drops(s)["1"]


@pytest.mark.parametrize("stated,sent", [("8.0", 8.0), ("VF 8.0", 8.0), ("Fine+", 6.5),
                                         ("nice copy", None)])
def test_a_stated_grade_does_not_skip_the_photo_grade(tmp_path, stated, sent):
    world = World([{**copy("1"), "grade": stated}])
    s, _ = pilot_run(world, tmp_path)
    assert s.pilot.books[0].photo_grade == 6.5
    assert (world.added[0].get("seller_grade"), world.added[0]["grade"]) == (sent, 6.5)


@pytest.mark.parametrize("answer", [
    {"match_status": "in_collection"}, {"match_status": "ambiguous"}, {"flags": ["x"]},
    {"verdict": "cache 15 days stale"}])
def test_collection_doubt_adds_nothing_and_says_so_once(tmp_path, answer):
    for undated in (False, True):
        folder = tmp_path / str(undated)
        folder.mkdir()
        key = ("149", "undated") if undated else "149"
        world = World([copy("1")], collection={key: answer})
        _, first = pilot_run(world, folder)
        _, second = pilot_run(world, folder)
        assert world.added == [] and "ASM #149" in first and second == ""


# ---------- caps shared with the watched books ----------

def test_grading_cap_is_shared_and_soonest_first(tmp_path):
    watched = [listing("w", "Iron Man #128 (1979)", grade=None)]
    world = World([copy("late", hours=40), copy("soon", hours=20)], watched,
                  seats={"w": seats(8.0)})
    s, _ = pilot_run(world, tmp_path, AUTOSNIPE_GRADE_MAX=2)
    assert [r["item_id"] for r in world.added] == ["w", "soon"]
    assert "grading cap" in drops(s)["late"]


def test_spend_cap_is_shared(tmp_path):
    world = World([copy("a", hours=20), copy("b", hours=30)],
                  [listing("w", "Iron Man #128 (1979)")])
    pilot_run(world, tmp_path, AUTOSNIPE_SPEND_CAP=75)  # the watched book takes 40
    assert [r["item_id"] for r in world.added] == ["w", "a"]


def test_no_time_left_grades_nothing(tmp_path):
    ticks = iter([0.0])
    world = World([copy("1")])
    s, _ = pilot_run(world, tmp_path, clock=lambda: next(ticks, 200.0))
    assert not any(c[0] == "grade-photos" for c in world.calls)
    assert "no time left" in " ".join(s.pilot.notes)


# ---------- one copy ----------

def test_same_group_on_a_later_night(tmp_path):
    world = World([copy("1", hours=60)])
    pilot_run(world, tmp_path)
    world.found = [copy("2", hours=80)]
    world.listings["2"], world.seats["2"], world.fmv["2"] = world.found[0], seats(), FMV
    _, message = pilot_run(world, tmp_path, days=1)
    assert [(r["item_id"], r["group"]) for r in world.added] == [("1", 10), ("2", 10)]
    assert "itm/2" in message and "itm/1" not in message


def test_group_skips_numbers_in_use(tmp_path):
    world = World([copy("1")])
    world.row("7", title="Thor #126", group=10)
    world.row("8", "WON", title="X-Men #101", group=9, hours=-48)
    pilot_run(world, tmp_path)
    assert world.added[0]["group"] == 8


def test_another_snipe_in_a_live_pilot_group_holds_the_pilot(tmp_path):
    world = World([copy("1", hours=60)])
    pilot_run(world, tmp_path)
    world.row("7", title="Thor #126", group=10, hours=50)
    world.found = [copy("2", hours=80)]
    world.listings["2"], world.seats["2"], world.fmv["2"] = world.found[0], seats(), FMV
    _, message = pilot_run(world, tmp_path, days=1)
    assert len(world.added) == 1 and "also holds another snipe" in message


def test_auctions_ending_close_together_get_one_snipe(tmp_path):
    world = World([copy("a", hours=20), copy("b", hours=20.9), copy("c", hours=21)])
    s, _ = pilot_run(world, tmp_path)
    assert [r["item_id"] for r in world.added] == ["a", "c"]
    assert "too close" in drops(s)["b"]


def night_two(tmp_path, world=None, **row):
    """Night one snipes item 1. Night two finds item 2, with item 1's row as given."""
    world = world or World([copy("1", hours=20)])
    pilot_run(world, tmp_path)
    world.row("1", **{"hours": 20, **row})
    world.found = [copy("2", hours=80)]
    world.listings["2"], world.seats["2"], world.fmv["2"] = world.found[0], seats(), FMV
    s, message = pilot_run(world, tmp_path, days=1)
    return world, s, message


def test_a_confirmed_win_stops_the_pilot_for_good(tmp_path):
    world, _, message = night_two(tmp_path, status="WON", winning_bid=31.0,
                                  ebay_bid_checked_at=iso(21), ebay_bid_status="WINNING")
    assert len(world.added) == 1 and "ASM #149 won at $31, pilot stopped." in message
    # The win is swept, then even forgotten by the server: still stopped, and not said again.
    for rows in ([dict(world.bids[0], status="REMOVED", prior_status="WON")], []):
        world.bids = rows
        _, message = pilot_run(world, tmp_path, days=2)
        assert len(world.added) == 1 and message == ""


def test_a_win_takes_the_live_siblings_off_gixen(tmp_path):
    world = World([copy("1", hours=20), copy("3", hours=70)])
    world, _, _ = night_two(tmp_path, world, status="WON", ebay_bid_checked_at=iso(21))
    assert [c for c in world.calls if c[:2] == ["gixen", "remove"]] == [["gixen", "remove", "3"]]


@pytest.mark.parametrize("row", [
    {"status": "WON"},                                      # eBay has not confirmed it
    {"status": "PENDING"},                                  # ended, no result yet
    {"status": "PENDING", "hours": 24.5},                   # ends within the hour
    {"status": "ENDED"}, {"status": "SOMETHING"}, {"status": "PENDING", "group": 0, "hours": 60},
    {"status": "REMOVED", "prior_status": None}])
def test_an_unknown_result_adds_nothing(tmp_path, row):
    world, s, _ = night_two(tmp_path, **row)
    assert len(world.added) == 1 and s.pilot.outcome.startswith("paused")


@pytest.mark.parametrize("row", [
    {"status": "LOST"}, {"status": "LOST", "prior_status": "LOST"}, {"status": "FAILED"},
    {"status": "REMOVED", "prior_status": "PENDING"}])
def test_a_known_loss_or_removal_carries_on(tmp_path, row):
    world, _, _ = night_two(tmp_path, **row)
    assert [(r["item_id"], r["group"]) for r in world.added] == [("1", 10), ("2", 10)]


def test_a_reversed_win_carries_on_in_a_new_group(tmp_path):
    world, _, _ = night_two(tmp_path, status="LOST", ebay_bid_status="OUTBID")
    assert [(r["item_id"], r["group"]) for r in world.added] == [("1", 10), ("2", 9)]


def test_a_removed_copy_is_never_sniped_again(tmp_path):
    world = World([copy("1", hours=60)])
    pilot_run(world, tmp_path)
    world.row("1", "REMOVED", prior_status="PENDING", hours=60)
    pilot_run(world, tmp_path, days=1)
    assert len(world.added) == 1


@pytest.mark.parametrize("title,status,held", [
    ("Amazing Spider-Man  149 1st clone", "PENDING", True),
    ("Amazing Spider-Man  149 1st clone", "WON", True),
    ("ASM #149 Fine", "PENDING", True), ("Amazing Spider-Man #148-150 lot", "PENDING", True),
    ("The Amazing Spider-Man (1963) #149", "PENDING", True), (None, "PENDING", True),
    ("Amazing Spider-Man  149 1st clone", "LOST", False),
    ("Iron Man  149 1981", "WON", False), ("Spectacular Spider-Man #149 1989", "WON", False),
    ("Amazing Spider-Man #1490", "WON", False)])
def test_another_snipe_that_may_be_this_book_holds_the_pilot(tmp_path, title, status, held):
    world = World([copy("1")])
    world.row("7", status, title=title, group=0)
    pilot_run(world, tmp_path)
    assert bool(world.added) is not held


def test_a_sniped_lot_with_the_book_holds_the_pilot(tmp_path):
    world = World([copy("1")])
    (tmp_path / "lots.json").write_text(json.dumps({"L": {
        "series": "Amazing Spider-Man", "year": 1975, "issues": ["148", "149"], "end": iso(30)}}))
    pilot_run(world, tmp_path)
    assert world.added == []


def test_a_win_during_the_run_is_seen_before_the_next_add(tmp_path):
    world = World([copy("a", hours=20), copy("b", hours=30)])

    def win():
        if world.added:
            world.row("a", "WON", ebay_bid_checked_at=iso(0))
    world.on_list = win
    pilot_run(world, tmp_path)
    assert [r["item_id"] for r in world.added] == ["a"]


def test_an_uncertain_add_stops_and_holds_later_nights(tmp_path):
    world = World([copy("1"), copy("2", hours=30)], add_status="indeterminate")
    _, message = pilot_run(world, tmp_path)
    assert len(world.added) == 1 and "may or may not have" in message
    world.add_status = "added"
    _, message = pilot_run(world, tmp_path, days=0)
    assert len(world.added) == 1 and message == ""


def test_a_failed_add_is_forgotten(tmp_path):
    world = World([copy("1")], add_status="failed")
    pilot_run(world, tmp_path)
    assert state(tmp_path)["books"][KEY]["attempts"] == {}


def test_a_snipe_outside_its_group_is_removed(tmp_path):
    world = World([copy("1"), copy("2", hours=30)])
    world.land_group = 3
    _, message = pilot_run(world, tmp_path)
    assert len(world.added) == 1 and ["gixen", "remove", "1"] in world.calls
    assert "Sniping" not in message


@pytest.mark.parametrize("change", [{"max_bid": 99}, {"group": 1}])
def test_a_changed_bid_or_group_is_never_sent(tmp_path, change):
    world = World([copy("1")])
    world.tamper = change
    pilot_run(world, tmp_path)
    assert world.added == []


def test_a_reversed_win_in_a_live_group_holds_the_pilot(tmp_path):
    world = World([copy("1", hours=20), copy("3", hours=70)])
    world, s, message = night_two(tmp_path, world, status="LOST", ebay_bid_status="OUTBID")
    assert [r["item_id"] for r in world.added] == ["1", "3"]
    assert "paused" in s.pilot.outcome and "or a win" in message


# ---------- isolation, overlap, dry run ----------

@pytest.mark.parametrize("break_it", ["search", "get", "fetch"])
def test_a_pilot_failure_leaves_the_watched_run_alone(tmp_path, break_it):
    world = World([copy("9")], [listing("1", "Iron Man #128 (1979)")])
    s = make(world, tmp_path, AUTOSNIPE_PILOT=SETTING)

    def boom(*a):
        raise RuntimeError("eBay is down")
    parts = {"search": lambda k: world.found, "fetch": world.fetch, "get": world.get, break_it: boom}
    s.pilot = Pilot(s, clock=lambda: 0.0, **parts)
    s.execute()
    message = autosnipe.format_message(s)
    assert by_id(s)["1"].status == "added" and [r["item_id"] for r in world.added] == ["1"]
    assert "pilot failed tonight" in message and "Run failed" not in message


def test_unreadable_state_adds_nothing(tmp_path):
    (tmp_path / "pilot.json").write_text("{nope")
    world = World([copy("1")])
    _, message = pilot_run(world, tmp_path)
    assert world.added == [] and "unreadable" in message
    assert (tmp_path / "pilot.json").read_text() == "{nope"


def test_a_watched_copy_goes_through_the_pilot(tmp_path):
    watched = {**copy("w", hours=30), "grade": "VF 8.0"}
    world = World([copy("1", hours=20)], [watched], seats={"w": seats()}, fmv={"w": FMV})
    s, _ = pilot_run(world, tmp_path)
    assert [(r["item_id"], r["group"]) for r in world.added] == [("1", 10), ("w", 10)]
    assert by_id(s)["w"].skip_code == "pilot_book" and s.sniped() == []


def test_a_watched_copy_is_not_sniped_after_the_win(tmp_path):
    world = World([], [listing("w", TITLE, cover_year=1975)])
    (tmp_path / "pilot.json").write_text(json.dumps(
        {"books": {KEY: {"attempts": {}, "won": {"item_id": "1"}}}, "told": ["won:1"]}))
    _, message = pilot_run(world, tmp_path)
    assert world.added == [] and message == ""


def test_a_dry_run_adds_and_saves_nothing(tmp_path):
    world = World([copy("1")])
    _, message = pilot_run(world, tmp_path, AUTOSNIPE_DRY_RUN=1)
    assert "Would snipe" in message and world.added == []
    assert not (tmp_path / "pilot.json").exists()


def test_failed_checks_are_in_the_summary_only(tmp_path):
    world = World([copy("1"), copy("2", hours=30)], seats={"1": seats(4.0), "2": seats(5.0)})
    s, message = pilot_run(world, tmp_path)
    assert message == "" and s.books == []
    assert [b["item_id"] for b in s.summary()["pilot"]["books"]] == ["1", "2"]
    json.dumps(s.summary())


def test_main_says_a_paused_pilot_once(tmp_path, monkeypatch):
    out = tmp_path / "msg.txt"
    for said in (True, False):
        world = World([copy("1")], collection={"149": {"match_status": "in_collection"}})
        s = make(world, tmp_path, AUTOSNIPE_PILOT=SETTING)
        s.pilot = Pilot(s, search=lambda k: world.found, fetch=world.fetch, get=world.get,
                        clock=lambda: 0.0)
        monkeypatch.setattr(autosnipe, "Autosnipe", lambda cfg, s=s: s)
        rc = autosnipe.main(["--config", str(tmp_path / "none"), "--message-out", str(out),
                             "--json-out", str(tmp_path / "out.json")])
        assert rc == 0 and ("You already own ASM #149" in out.read_text()) is said
        assert json.loads((tmp_path / "out.json").read_text())["pilot"]["outcome"].startswith("paused")


@pytest.mark.parametrize("stop", ["price_books", "grade"])
def test_a_dry_run_that_stops_midway_still_reports_the_watched_books(tmp_path, monkeypatch, stop):
    def out_of_time(self):
        raise autosnipe_pilot.Pause("out of time")
    monkeypatch.setattr(Pilot, stop, out_of_time)
    world = World([copy("1")], [listing("w", "Iron Man #128 (1979)")])
    s, message = pilot_run(world, tmp_path, AUTOSNIPE_DRY_RUN=1)
    assert "Iron Man #128" in message and "ASM" not in message
    assert "ended before" in drops(s)["1"]


@pytest.mark.parametrize("part", ["lines", "_summary", "save_state"])
def test_a_reporting_error_never_loses_the_watched_message(tmp_path, monkeypatch, part):
    def boom(self):
        raise KeyError("max_bid")
    world = World([], [listing("w", "Iron Man #128 (1979)")])
    s = make(world, tmp_path, AUTOSNIPE_PILOT=SETTING)
    s.pilot = Pilot(s, search=lambda k: [], fetch=world.fetch, get=world.get, clock=lambda: 0.0)
    monkeypatch.setattr(Pilot, part, boom)
    monkeypatch.setattr(autosnipe, "Autosnipe", lambda cfg: s)
    out = tmp_path / "msg.txt"
    rc = autosnipe.main(["--config", str(tmp_path / "none"), "--message-out", str(out),
                         "--json-out", str(tmp_path / "out.json")])
    assert rc == 0 and "Iron Man #128" in out.read_text()
    assert json.loads((tmp_path / "out.json").read_text())["books"][0]["status"] == "added"


def test_a_pilot_that_cannot_start_leaves_the_watched_run_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(autosnipe_pilot, "parse_setting", lambda raw: 1 / 0)
    s = make(World([], [listing("w", "Iron Man #128 (1979)")]), tmp_path, AUTOSNIPE_PILOT=SETTING)
    s.execute()
    assert s.pilot is None and by_id(s)["w"].status == "added"
    assert "pilot could not start" in autosnipe.format_message(s)


@pytest.mark.parametrize("used,searched", [(320.0, True), (340.0, False), (500.0, False)])
def test_no_search_without_time_for_its_network_calls(tmp_path, used, searched):
    ticks, calls = iter([0.0]), []
    world = World()
    s = make(world, tmp_path, AUTOSNIPE_PILOT=SETTING)
    s.pilot = Pilot(s, search=lambda k: calls.append(k) or [], fetch=world.fetch, get=world.get,
                    clock=lambda: next(ticks, used))
    s.execute()
    assert bool(calls) is searched


def test_a_dropped_copy_is_never_sniped(tmp_path):
    ebay_watchlist.record_seen(ebay_watchlist.seen_path(), "1", "skipped")
    world = World([copy("1")])
    pilot_run(world, tmp_path)
    assert world.added == []


def test_a_copy_dropped_during_the_run_is_not_added(tmp_path):
    world = World([copy("1")])
    calls = []

    def on_list():  # the second read is the pilot's, just before its add
        calls.append(1)
        if len(calls) == 2:
            ebay_watchlist.record_seen(ebay_watchlist.seen_path(), "1", "skipped")
    world.on_list = on_list
    s, _ = pilot_run(world, tmp_path)
    assert world.added == [] and drops(s) == {"1": "Pilot – dropped during the run"}
