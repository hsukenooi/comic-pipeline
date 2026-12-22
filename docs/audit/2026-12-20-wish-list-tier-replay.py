#!/usr/bin/env python3
"""BUI-1497: replay a Must-Have bid rule over past lost auctions.
DIAGNOSTIC ONLY. No production code is touched.

Inputs are dumps taken over HTTP (never the sqlite file):

    comics-api GET '/api/comics/accuracy?include_rows=true' > rows.json
    comics-api GET /api/comics/hunt-list > hunt.json

Then:

    python3 docs/audit/2026-12-20-wish-list-tier-replay.py rows.json hunt.json [--through 2026-12-10]

Method: take every LOST row with a closing price and an FMV band that ended on or
before --through. For each candidate Must-Have factor f, a loss "could flip" when
f x fmv_high >= closing price + one eBay bid increment. That is an upper bound: the
winner's max bid is unknown and may sit above the closing price. Spend on a flip is
the closing price plus one increment, a lower bound for the same reason. eBay is a
second-price auction, so a higher max bid adds no cost on auctions already won.
"""
import argparse
import json
import statistics as st

FACTORS = {"0.80 x high (skip haircut)": 0.80, "0.90 x high": 0.90, "1.00 x high": 1.00}


def inc(p: float) -> float:
    return 0.5 if p < 25 else 1 if p < 100 else 2.5 if p < 250 else 5 if p < 500 else 10 if p < 1000 else 25


def mid(r: dict) -> float:
    return (r["low"] + r["high"]) / 2


def flips(rows: list[dict], f: float) -> list[dict]:
    return [r for r in rows if f * r["high"] >= r["price"] + inc(r["price"])]


def report(rows: list[dict], label: str) -> None:
    print(f"\n== {label}: n={len(rows)}")
    for name, f in FACTORS.items():
        w = flips(rows, f)
        paid = sum(r["price"] + inc(r["price"]) for r in w)
        worth = sum(mid(r) for r in w)
        above = sum(r["price"] + inc(r["price"]) > mid(r) for r in w)
        med = st.median(r["price"] for r in w) if w else 0
        print(
            f"  {name:28s} flips {len(w):3d} ({len(w) / len(rows) * 100:.0f}%)  "
            f"spend >= ${paid:,.0f} for ${worth:,.0f} at mid ({paid / worth * 100 if worth else 0:.0f}%)  "
            f"{above} above mid  median close ${med:.0f}"
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("rows")
    ap.add_argument("hunt")
    ap.add_argument("--through", default="2026-12-10")
    a = ap.parse_args()
    rows = json.load(open(a.rows))["rows"]
    hunt = {b["comic_id"]: b for b in json.load(open(a.hunt))["books"]}
    lost = [
        r
        for r in rows
        if r["status"] == "LOST"
        and None not in (r["price"], r["low"], r["high"])
        and r["ended"][:10] <= a.through
    ]
    below = [r for r in lost if r["price"] < mid(r)]
    report(below, f"losses below the band midpoint through {a.through}")
    report(lost, f"all losses through {a.through}")
    h = [r for r in lost if r["comic_id"] in hunt]
    hg = [r for r in h if r["grade"] >= hunt[r["comic_id"]]["min_grade"]]
    print(f"\nhunt-list losses {len(h)}; at or above the hunt min grade {len(hg)}; flip at 0.80: {len(flips(hg, 0.80))}")
    months = sorted({r["ended"][:7] for r in lost})
    print(f"months {months[0]} to {months[-1]} ({len(months)})")


if __name__ == "__main__":
    main()
