#!/usr/bin/env python3
"""Backtest FMV range ideas against our own resolved raw auctions (BUI-1637).
DIAGNOSTIC ONLY, read-only: no provider calls, no writes to the comics DB.

    uv run --no-project --with numpy python docs/audit/2026-12-24-fmv-range-backtest.py \\
        snapshot|limit|ideas|holdout|split|live --cache DIR

`snapshot` saves the ledger (live DB, `mode=ro`) and the accuracy report rows
(`comics-api`) to DIR, so later runs score identical data. The other modes read
that snapshot.

Point in time: a target sees only comps SOLD before its bid was added, never its
own listing, and every learned number is fitted on auctions that ENDED before
that day. The ledger learned of some comps later, so it can hold more comps than
the fetch that ran at the time.

DEV is every auction that ended before CUT. HOLDOUT is the rest. Only `holdout`
scores it, and it scores the one frozen candidate. It has been used once, so no
new idea may be judged on it.

`split` (BUI-1636) divides the remaining error into its causes. `live` (BUI-1642,
BUI-1655) decides the two waiting methods on auctions priced from LIVE_START on,
whether or not a bid followed. It says only "wait" until a sample is complete, so
nobody stops early on a lucky run.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps/fmv/src"))
import fmv_math  # noqa: E402

CUT = date(2026, 10, 7)
LIVE_START = date(2026, 12, 25)
# Each live sample: the first LIVE_N auctions, by end date, or later if needed to
# have LIVE_OUTSIDE_TOP_SELLER outside the largest seller. $100 and up: LIVE_TOP_N.
LIVE_N, LIVE_OUTSIDE_TOP_SELLER, LIVE_TOP_N = 80, 30, 30
DB = os.path.expanduser("~/.comics-server/db.sqlite")
MONTHS = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}
FORMATS = {"auction": "A", "auctionWithBIN": "A", "buyItNow": "B", "buy_it_now": "B",
           "accepts_offers": "O"}
# Titles that name something other than one raw first-print copy.
BAD = re.compile(r"""\b(cgc|cbcs|pgx|slab(?:bed)?|graded|psa|egs|lot|set|run|bundle|collection|reprint|facsimile|replica|true believers|omnibus|tpb|trade paperback|hardcover|hc|gn|graphic novel|poster|print by|art print|figure|legends|hasbro|toy|statue|card|sticker|pin|t-?shirt|magnet|virgin|foil|exclusive|variant|ratio|1:\d+|sketch|signed|signature|autograph(?:ed)?|coa|sdcc|nycc|2nd print(?:ing)?|3rd print(?:ing)?|second print(?:ing)?|third print(?:ing)?|4th print|pick|choose|choice|you pick|u-pick|coverless|incomplete|missing|no cover|cover only|page only|digital|uk price|pence|whitman|price variant|canadian|mexican|foreign|spanish|german|french|italian|dollar general|milestone|marvel tales|epic collection|masterworks|essential|treasury|ashcan|promo|error|restored|married|detached|remainder|remarked|custom|homage)\b""", re.I)
SELLERS = ["comics4less", "timemachinecomics", "comichunterlv", "qualitycomix", "tuners36",
           "beatlebluecat"]


# ---- data -------------------------------------------------------------------

def parse_day(s: str | None) -> date | None:
    if not s:
        return None
    if m := re.match(r"(\d{4})-(\d\d)-(\d\d)", s):
        return date(*map(int, m.groups()))
    if m := re.match(r"(\w{3}) (\d+), (\d{4})", s):
        return date(int(m[3]), MONTHS[m[1]], int(m[2]))
    return None


def snapshot(cache: Path) -> None:
    report = json.loads(subprocess.run(
        ["comics-api", "GET", "/api/comics/accuracy?include_rows=true"],
        check=True, capture_output=True, text=True).stdout)
    acc = report["rows"]
    live = report.get("priced_auctions", {}).get("rows", [])
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    bids = {r["id"]: dict(r) for r in c.execute(
        "SELECT id, seller, added_at, seller_grade, photo_grade FROM bids")}
    for r in acc:
        b = bids[r["bid_id"]]
        r.update(seller=b["seller"], added_at=b["added_at"])
    grades = [(b["seller_grade"], b["photo_grade"]) for b in bids.values()
              if b["seller_grade"] is not None and b["photo_grade"] is not None]
    comps = [dict(r) for r in c.execute(
        "SELECT comic_id, product_id, title, price, sold_date, grade, buying_format, tier, "
        "best_offer FROM comps WHERE pool='raw' AND excluded_code IS NULL AND price > 0 "
        "ORDER BY id")]
    comics = [dict(r) for r in c.execute("SELECT id, title, issue, year FROM comics")]
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "snap.json").write_text(json.dumps(
        dict(acc=acc, comps=comps, comics=comics, live=live, grades=grades)))
    print(f"saved {len(comps)} comps, {len(acc)} scored auctions, {len(live)} priced auctions")


def is_clean(title: str, book: dict) -> bool:
    """True when the title looks like one raw copy of this book (BUI-1640)."""
    t = unicodedata.normalize("NFKC", title or "").lower()
    name = unicodedata.normalize("NFKC", book["title"] or "").lower()
    if BAD.search(t):
        return False
    issue = str(book["issue"] or "").strip().lower()
    if issue.isdigit():
        nums = {n.lstrip("0") for n in re.findall(r"(?<![\d.$])(\d{1,4})(?![\d]|\.\d)", t)}
        if issue.lstrip("0") not in nums:
            return False
        if len({n.lstrip("0") for n in re.findall(r"#\s*(\d{1,4})", t)}) > 1:
            return False
    if re.search(r"#\s*\d+\s*(?:-|–|&|,|\+)\s*#?\d+", re.sub(r"\d\.\d|\d{4}s?", "", t)):
        return False
    years = [int(v) for v in re.findall(r"(?<!\d)(19[3-9]\d|20[0-2]\d)(?!\d)", t)]
    if (book["year"] and years and issue not in map(str, years)
            and min(abs(v - book["year"]) for v in years) > 1):
        return False
    if "annual" in t and "annual" not in name:
        return False
    return not (re.search(r"giant.?size", t) and not re.search(r"giant.?size", name))


def load(cache: Path) -> tuple[list[dict], dict, list[dict]]:
    d = json.loads((cache / "snap.json").read_text())
    comics = {c["id"]: c for c in d["comics"]}
    comps, ids, twins = [], set(), set()
    for r in d["comps"]:
        r["d"] = parse_day(r["sold_date"])
        if r["d"] is None or r["tier"] in ("no-variant", "broader") or r["comic_id"] not in comics:
            continue
        key = (r["comic_id"], r["product_id"])
        twin = (r["comic_id"], re.sub(r"\W+", "", r["title"].lower())[:60], round(r["price"], 2))
        if key in ids or twin in twins:
            continue
        ids.add(key)
        twins.add(twin)
        r["f"] = "O" if r["best_offer"] else FORMATS.get(r["buying_format"], "U")
        r["ok"] = is_clean(r["title"], comics[r["comic_id"]])
        comps.append(r)
    ours = [r for r in d["acc"] if r["certifier"] == "none" and r["price"]]
    by, own = defaultdict(list), defaultdict(list)
    for c in comps:
        by[c["comic_id"]].append(c)
    for r in ours:
        r["d"], r["e"] = parse_day(r["added_at"]), parse_day(r["ended"])
        r["y"] = math.log(r["price"])
        own[r["comic_id"]].append(r)
    for r in ours:
        # (log price, grade, format, age in days, clean title); "P" = our own past auction
        r["comps"] = [
            (math.log(c["price"]), c["grade"], c["f"], (r["d"] - c["d"]).days, c["ok"])
            for c in by[r["comic_id"]]
            if 0 < (r["d"] - c["d"]).days <= 180 and c["product_id"] != r["item_id"]
        ] + [
            (o["y"], o["grade"], "P", max(1, (r["d"] - o["e"]).days), True)
            for o in own[r["comic_id"]] if o["e"] < r["d"] and o["item_id"] != r["item_id"]]
    return comps, comics, sorted(ours, key=lambda r: r["d"])


# ---- scoring ----------------------------------------------------------------

def winkler(b, y: float) -> float:
    """BUI-979's Winkler score at alpha 0.5, per dollar of price. Lower is better."""
    return ((b[1] - b[0]) + 4 * max(0, b[0] - y, y - b[1])) / y


def summary(name: str, R: list[dict], B: list, base: list | None = None) -> None:
    ix = [i for i in range(len(R)) if B[i]]
    y = np.array([R[i]["price"] for i in ix])
    lo, hi = np.array([B[i] for i in ix]).T
    m = (lo + hi) / 2
    s = (f"{name:36s} n={len(ix):3d} in={100 * np.mean((lo <= y) & (y <= hi)):.0f} "
         f"above={100 * np.mean(y > hi):.0f} below={100 * np.mean(y < lo):.0f} "
         f"width={100 * np.median((hi - lo) / m):.0f} "
         f"in_at_30={100 * np.mean(abs(y / m - 1) <= .15):.0f} "
         f"wk={np.median([winkler(B[i], R[i]['price']) for i in ix]):.3f}")
    if base:
        j = [i for i in ix if base[i]]
        a = np.array([winkler(B[i], R[i]["price"]) for i in j])
        b = np.array([winkler(base[i], R[i]["price"]) for i in j])
        book = np.array([R[i]["comic_id"] for i in j])
        u = np.unique(book)
        rows = {k: np.where(book == k)[0] for k in u}
        rg = np.random.default_rng(0)
        bs = []
        for _ in range(400):
            q = np.concatenate([rows[k] for k in rg.choice(u, len(u))])
            bs.append(np.median(a[q]) - np.median(b[q]))
        s += (f" | paired {len(j)}: {np.median(b):.3f} -> {np.median(a):.3f}, "
              f"{np.median(a) - np.median(b):+.3f} "
              f"[{np.percentile(bs, 2.5):+.3f}, {np.percentile(bs, 97.5):+.3f}]")
    print(s, flush=True)


# ---- arms -------------------------------------------------------------------

def production(r: dict, step: int | None = None, clean: bool = False, auction_shift: float = 0.0):
    """Today's compute_fmv on the ledger pool, with one knob changed."""
    old = fmv_math._clean_step
    if step:
        fmv_math._clean_step = lambda v: step
    try:
        q = fmv_math.compute_fmv([
            dict(price=math.exp(lp + (auction_shift if f == "A" else 0)), grade=g,
                 sold_date=str(r["d"] - timedelta(days=age)))
            for lp, g, f, age, ok in r["comps"]
            if (age <= 90 or f == "P") and (ok or not clean)], r["grade"])
    finally:
        fmv_math._clean_step = old
    return (max(q["fmv_low"], 0), q["fmv_high"]) if q["fmv_high"] else None


def group_estimate(r: dict, formats: str, ungraded: bool):
    x, w = [], []
    for lp, g, f, age, ok in r["comps"]:
        if not ok or f not in formats or (g is None) != ungraded:
            continue
        d = 0 if ungraded else r["grade"] - g
        x.append(lp + .12 * d)
        w.append(math.exp(-abs(d)) * .5 ** (age / 120))
    if not x:
        return None, 0
    i = np.argsort(x)
    x, w = np.array(x)[i], np.array(w)[i]
    return float(np.interp(w.sum() / 2, np.cumsum(w) - w / 2, x)), float(w.sum())


def ridge(A, y, lam: float = 3.0):
    P = np.eye(A.shape[1]) * lam
    P[0, 0] = .3
    w = np.ones(len(y))
    for _ in range(8):  # Huber-style reweighting
        b = np.linalg.solve((A * w[:, None]).T @ A + P, (A * w[:, None]).T @ y)
        w = np.minimum(1, .3 / np.maximum(np.abs(y - A @ b), 1e-6))
    return b


class Learned:
    """Walk-forward refit of one or more midpoints, a shrunk seller shift, and a
    width learned from past absolute errors, scaled so half of them land inside."""

    def __init__(self, R, shown, recon):
        self.R, self.shown, self.est = R, shown, []
        for r, h, p in zip(R, shown, recon):
            e = {"h": math.log(sum(h) / 2) if h else None, "p": math.log(sum(p) / 2) if p else None}
            w = {}
            for k, (f, u) in dict(a=("A", 0), b=("BOU", 0), o=("P", 0),
                                  ua=("A", 1), ub=("BOU", 1)).items():
                e[k], w[k] = group_estimate(r, f, bool(u))
            self.est.append((e, w))

    def x(self, i, use):
        e, w = self.est[i]
        av = [e[k] for k in use if e[k] is not None]
        if not av:
            return None
        c = float(np.median(av))
        v = [1, c - 3.5, (self.R[i]["grade"] - 7) / 3]
        for k in use:
            t = 1 if k in "hp" else min(1, w[k] / 1.5) ** .5
            v.append(np.clip(e[k] - c, -1, 1) * t if e[k] is not None else 0)
        return c, np.array(v)

    def z(self, i, p, use):
        e, _ = self.est[i]
        v = [e[k] for k in use if e[k] is not None]
        b = self.shown[i]
        half = (b[1] - b[0]) / (b[1] + b[0]) if b else .3
        r = self.R[i]
        return np.array([1, p - 3.5, min(1, np.std(v)) if len(v) > 1 else .25, min(1, half),
                         (r["grade"] - 7) / 3] + [float(r["seller"] == s) for s in SELLERS])

    def run(self, use, seller=True, min_train=60, min_width=40, k0=10, lam_w=8.0):
        R = self.R
        xs = [self.x(i, use) for i in range(len(R))]
        pred, out, fits, widths = {}, [None] * len(R), {}, {}
        for i, r in enumerate(R):
            if xs[i] is None:
                continue
            tr = [j for j in range(len(R)) if R[j]["e"] < r["d"] and xs[j] is not None]
            if len(tr) < min_train:
                continue
            if len(tr) not in fits:
                A = np.array([xs[j][1] for j in tr])
                y = np.array([R[j]["y"] - xs[j][0] for j in tr])
                b = ridge(A, y)
                res = defaultdict(list)
                for j, v in zip(tr, y - A @ b):
                    res[R[j]["seller"]].append(v)
                fits[len(tr)] = b, {s: np.median(v) * len(v) / (len(v) + k0)
                                    for s, v in res.items()}
            b, shift = fits[len(tr)]
            pred[i] = xs[i][0] + xs[i][1] @ b + (shift.get(r["seller"], 0) if seller else 0)
            past = [j for j in pred if j != i and R[j]["e"] < r["d"]]
            if len(past) < min_width:
                continue
            if len(past) not in widths:
                Z = np.array([self.z(j, pred[j], use) for j in past])
                a = np.array([abs(R[j]["y"] - pred[j]) for j in past])
                P = np.eye(Z.shape[1]) * lam_w
                P[0, 0] = .01
                th = np.linalg.solve(Z.T @ Z + P, Z.T @ np.log(np.maximum(a, .03)))
                widths[len(past)] = th, np.median(a / np.exp(Z @ th))
            th, q = widths[len(past)]
            h = min(max(q * math.exp(self.z(i, pred[i], use) @ th), .05), 1.2)
            out[i] = math.exp(pred[i] - h), math.exp(pred[i] + h)
        return out


def dollars(b):
    """$1 steps (BUI-1639)."""
    return (max(0, round(b[0])), max(round(b[0]) + 1, round(b[1]))) if b else None


# ---- modes ------------------------------------------------------------------

def limit(comps, comics, R) -> None:
    """How far apart do two sales of one book at one grade land? For independent
    sales, median |log ratio| / sqrt(2) is the error a perfect midpoint would
    still have, and twice that is the width that catches half of them."""
    rg = np.random.default_rng(1)

    def show(name, v):
        if len(v) < 8:
            print(f"{name:34s} too few groups ({len(v)})")
            return
        f = 100 * math.sqrt(2)
        bs = [np.median(rg.choice(v, len(v))) for _ in range(1000)]
        print(f"{name:34s} groups={len(v):4d} width for 50% = {f * np.median(v):.0f}% "
              f"[{f * np.percentile(bs, 2.5):.0f}-{f * np.percentile(bs, 97.5):.0f}]")

    g = defaultdict(list)
    for c in comps:
        if c["ok"] and c["grade"] is not None and c["d"] < CUT:
            g[c["comic_id"], c["grade"]].append(c)
    level = {k: np.median([c["price"] for c in x]) for k, x in g.items()}

    def pairs(fmt, sel):
        v = []
        for k, x in g.items():
            if sel(k):
                a = [abs(math.log(p["price"] / q["price"])) for i, p in enumerate(x)
                     for q in x[i + 1:] if p["f"] == q["f"] == fmt
                     and abs((p["d"] - q["d"]).days) <= 90]
                if a:
                    v.append(np.median(a))
        return v

    def yr(k):
        return comics[k[0]]["year"] or -1

    show("ledger auctions", pairs("A", lambda k: True))
    show("ledger Buy It Now", pairs("B", lambda k: True))
    for lo, hi in ((0, 10), (10, 20), (20, 50), (50, 100), (100, 1e9)):
        show(f"ledger auctions ${lo}-{hi:.0f}", pairs("A", lambda k: lo <= level[k] < hi))
    for lo, hi in ((0, 1970), (1970, 1985), (1985, 2000), (2000, 3000)):
        show(f"ledger auctions {lo}-{hi - 1}", pairs("A", lambda k: lo <= yr(k) < hi))
    o = defaultdict(list)
    for r in R:
        if r["e"] < CUT:
            o[r["comic_id"], r["grade"]].append(r["y"])
    show("our auctions, same book and grade", [
        np.median([abs(a - b) for i, a in enumerate(x) for b in x[i + 1:]])
        for x in o.values() if len(x) > 1])


def split(R, grades) -> None:
    """Share of today's midpoint error, as variance, that each cause explains.
    Variances come from medians (median absolute error / 0.6745), so a few wild
    auctions do not set them. Thin comps: resample a book's comps within 1.5
    grades and watch the median move (books with 3 or more). Grade: half the
    squared gap between a seller's grade and our photo grade, at LOG_PER_GRADE.
    What is left is auction luck plus differences between copies."""
    LOG_PER_GRADE = .165  # median slope inside a book, grades 4 to 9
    rg = np.random.default_rng(0)
    gap = np.array([p - s for s, p in grades])
    E = []
    for r in R:
        if r["band_source"] != "history":
            continue
        k = [c for c in r["comps"] if c[1] is not None and c[4] and c[2] != "P"
             and abs(c[1] - r["grade"]) <= 1.5]
        noise = None
        if len(k) >= 3:
            a = np.array([c[0] for c in k])
            w = np.array([math.exp(-abs(c[1] - r["grade"])) for c in k])
            noise = np.std([np.median(rg.choice(a, len(a), p=w / w.sum())) for _ in range(80)])
        m = math.log((r["low"] + r["high"]) / 2)
        E.append((m, r["y"] - m, noise, len(k)))

    def parts(x, g):
        e = np.array([v[1] for v in x])
        total = (np.median(np.abs(e - np.median(e))) / .6745) ** 2
        thin = np.median([v[2] for v in x if v[2] is not None]) ** 2
        grade = np.std(g) ** 2 / 2 * LOG_PER_GRADE ** 2
        return total, thin, grade, total - thin - grade

    def width(v):
        return 200 * .6745 * math.sqrt(max(v, 0))

    for floor in (0, 50):
        x = [v for v in E if v[0] >= math.log(max(floor, .01))]
        total, thin, grade, left = parts(x, gap)
        bs = []
        for _ in range(400):
            t, *p = parts([x[i] for i in rg.integers(0, len(x), len(x))],
                          rg.choice(gap, len(gap)))
            bs.append([v / t for v in p])
        lo, hi = np.percentile(bs, [2.5, 97.5], axis=0) * 100
        print(f"range middle ${floor}+  n={len(x)}  width for 50% today = {width(total):.0f}%")
        for i, (name, v) in enumerate((("too few comps", thin), ("grade", grade),
                                       ("luck and copy differences", left))):
            print(f"  {name:26s} {100 * v / total:3.0f}% [{lo[i]:.0f} to {hi[i]:.0f}]"
                  + (f"  width if fixed = {width(total - v):.0f}%" if i < 2
                     else f"  width if both are fixed = {width(v):.0f}%"))
        for a, z in ((0, 4), (4, 8), (8, 999)):
            e = np.array([v[1] for v in x if a <= v[3] < z])
            if len(e) >= 15:
                print(f"  {a}-{z - 1} graded comps near the grade: n={len(e)} width for 50% = "
                      f"{200 * np.median(np.abs(e - np.median(e))):.0f}%")


def first_n(T: list[dict], size: int) -> list[dict] | None:
    """The shortest run of auctions, by end date, that is big and mixed enough."""
    for n in range(size, len(T) + 1):
        if n - max(Counter(r["seller"] for r in T[:n]).values()) >= LIVE_OUTSIDE_TOP_SELLER:
            return T[:n]
    return None


def paired(name: str, X: list[dict], new: list, today: list) -> tuple[float, float, float, float]:
    """In-range share, mean fall in Winkler (capped at 3), its lower 95% limit
    resampled by book, and the same fall outside the largest seller."""
    price = np.array([r["price"] for r in X])
    lo, hi = np.array(new).T
    gain = np.array([min(3, winkler(t, p)) - min(3, winkler(b, p))
                     for t, b, p in zip(today, new, price)])
    book = np.array([r["comic_id"] or -i for i, r in enumerate(X, 1)])
    groups = [np.where(book == k)[0] for k in np.unique(book)]
    rg = np.random.default_rng(0)
    low, high = np.percentile(
        [gain[np.concatenate([groups[k] for k in rg.integers(0, len(groups), len(groups))])].mean()
         for _ in range(2000)], [2.5, 97.5])
    top = Counter(r["seller"] for r in X).most_common(1)[0][0]
    rest = gain[[r["seller"] != top for r in X]]
    hit = float(np.mean((lo <= price) & (price <= hi)))
    out = float(rest.mean()) if len(rest) else 0.0
    print(f"{name}: n={len(X)} in range {100 * hit:.0f}%, "
          f"width {100 * np.median((hi - lo) / ((hi + lo) / 2)):.0f}%, "
          f"mean capped Winkler falls {gain.mean():+.3f} [{low:+.3f}, {high:+.3f}], "
          f"outside {top} {out:+.3f}")
    return hit, float(gain.mean()), float(low), out


def narrow(r: dict) -> tuple:
    """BUI-1655: today's middle, 30% wide."""
    m = (r["low"] + r["high"]) / 2
    return dollars((.85 * m, 1.15 * m))


def live(acc: list[dict], rows: list[dict]) -> dict[str, str]:
    """The switch-over rules, set 2026-12-25 before any live auction had ended.
    Groups go by the top of the range we SHOWED, never by the final price.

    seller (BUI-1642): $50 to $99 tops decide. $100 and up keeps today's range
    whatever happens here: on past auctions this method cut in-range from 66% to
    34% there. Under $50 can only block it.
    narrow (BUI-1655): $50 and up with five or more comps. It reaches $100 and up
    only if it also holds on enough of those auctions by themselves.
    """
    T = []
    for r in rows:
        if (r["final_status"] == "sold" and not r["flag_reason"] and r["low"] is not None
                and r["high"]
                and r["source"] != "ledger-advisory"
                and (parse_day(r["first_priced_at"]) or CUT) >= LIVE_START):
            T.append(dict(r, d=parse_day(r["priced_at"]), y=math.log(r["price"]),
                          e=parse_day(r["end_date"]) or parse_day(r["priced_at"]),
                          band_source="history", target=True,
                          n=r["comps"] or 0, comps=[]))  # the frozen method reads no comps
    T.sort(key=lambda r: (r["e"], r["item_id"]))
    verdict = {}

    def sample(name, pool, size):
        X = first_n(pool, size)
        if X is None:
            most = max(Counter(r["seller"] for r in pool).values(), default=0)
            print(f"{name}: wait, {len(pool)} of {size} auctions, "
                  f"{len(pool) - most} of {LIVE_OUTSIDE_TOP_SELLER} outside the top seller")
            verdict[name] = "wait"
        return X

    def shown(X):
        return [(r["low"], r["high"]) for r in X]

    X = sample("seller", [r for r in T if 50 <= r["high"] < 100], LIVE_N)
    if X:
        cheap = [r for r in T if r["high"] < 50 and r["e"] <= X[-1]["e"]]
        score = X + cheap
        ids = {r["item_id"] for r in score}
        R = sorted([r for r in acc if r["item_id"] not in ids] + score, key=lambda r: r["d"])
        out = Learned(R, [(r["low"], r["high"]) if r["band_source"] == "history" else None
                          for r in R], [None] * len(R)).run(["h"])
        cand = {r["item_id"]: dollars(b) for r, b in zip(R, out) if r.get("target") and b}
        X, cheap = ([r for r in v if r["item_id"] in cand] for v in (X, cheap))
        hit, gain, low, rest = paired("seller", X, [cand[r["item_id"]] for r in X], shown(X))
        worse = bool(cheap) and paired("seller, under $50", cheap,
                                       [cand[r["item_id"]] for r in cheap], shown(cheap))[1] < 0
        ok = hit >= .45 and gain >= .03 and low > 0 and rest > 0 and not worse
        verdict["seller"] = "ship" if ok else "drop"

    enough = [r for r in T if r["high"] >= 50 and r["n"] >= 5]
    X = sample("narrow", enough, LIVE_N)
    if X:
        hit, gain, *_ = paired("narrow", X, [narrow(r) for r in X], shown(X))
        verdict["narrow"] = "ship" if hit >= .45 and gain > 0 else "drop"
    X = [r for r in enough if r["high"] >= 100][:LIVE_TOP_N]
    if len(X) < LIVE_TOP_N:
        print(f"narrow, $100 and up: wait, {len(X)} of {LIVE_TOP_N} auctions")
        verdict["narrow $100+"] = "wait"
    elif verdict["narrow"] != "wait":
        hit, gain, *_ = paired("narrow, $100 and up", X, [narrow(r) for r in X], shown(X))
        verdict["narrow $100+"] = ("ship" if verdict["narrow"] == "ship" and hit >= .40
                                   and gain > 0 else "drop")
    else:
        verdict["narrow $100+"] = "wait"
    print(", ".join(f"{k}: {v}" for k, v in verdict.items()))
    return verdict


def main() -> int:
    mode, cache = sys.argv[1], Path(sys.argv[sys.argv.index("--cache") + 1])
    if mode == "snapshot":
        snapshot(cache)
        return 0
    comps, comics, R = load(cache)
    if mode == "limit":
        limit(comps, comics, R)
        return 0
    if mode == "live":
        live(R, json.loads((cache / "snap.json").read_text()).get("live", []))
        return 0
    if mode in ("ideas", "split"):
        R = [r for r in R if r["e"] < CUT]
    if mode == "split":
        split(R, json.loads((cache / "snap.json").read_text())["grades"])
        return 0
    shown = [(r["low"], r["high"]) if r["band_source"] == "history" else None for r in R]
    # "Today": the range on file at bid time, with the 40% floor every new range gets.
    today = [fmv_math.apply_width_floor(int(round(b[0])), int(round(b[1])))[:2] if b else None
             for b in shown]
    L = Learned(R, shown, [production(r, 1, True) for r in R])
    cand = [dollars(b) for b in L.run(["h"])]
    if mode == "holdout":
        keep = [r["e"] >= CUT for r in R]
        cand = [b if k else None for b, k in zip(cand, keep)]
        today = [b if c else None for b, c in zip(today, cand)]
        summary("today", R, today)
        summary("frozen candidate", R, cand, today)
        return 0
    P = [production(r) for r in R]
    print("## Pool changes, against today's code on the same ledger pools")
    summary("today's code", R, P)
    summary("BUI-1639 $1 steps", R, [production(r, 1) for r in R], P)
    summary("BUI-1640 clean titles", R, [production(r, clean=True) for r in R], P)
    summary("BUI-1641 auctions x1.35", R, [production(r, auction_shift=.3) for r in R], P)
    summary("  + clean titles, $1 steps", R, [production(r, 1, True, .3) for r in R], P)
    print("## Learned changes, against the range on file with today's floor")
    summary("today", R, today)
    blend = ["h", "p", "a", "b", "o"]
    summary("BUI-1643 width", R, [dollars(b) for b in L.run(["h"], seller=False)], today)
    summary("BUI-1642 seller + width", R, cand, today)
    summary("BUI-1645 blend + seller + width", R, [dollars(b) for b in L.run(blend)], today)
    summary("BUI-1644 blend + ungraded", R,
            [dollars(b) for b in L.run(blend + ["ua", "ub"])], today)
    summary("candidate in today's $5+ steps", R,
            [(fmv_math.clean_round(b[0]), max(5, fmv_math.clean_round(b[1]))) if b else None
             for b in cand], today)
    print("## Candidate by slice")
    for lo, hi in ((0, 20), (20, 50), (50, 1e9)):
        summary(f"range middle ${lo}-{hi:.0f}", R,
                [b if b and lo <= sum(b) / 2 < hi else None for b in cand], today)
    for s in ("comics4less", None):
        summary(s or "other sellers", R,
                [b if b and (r["seller"] == "comics4less") == bool(s) else None
                 for b, r in zip(cand, R)], today)
    for a, z in ((date(2026, 5, 1), date(2026, 7, 20)), (date(2026, 7, 20), date(2026, 8, 5)),
                 (date(2026, 8, 5), CUT)):
        summary(f"ended {a} to {z}", R,
                [b if b and a <= r["e"] < z else None for b, r in zip(cand, R)], today)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
