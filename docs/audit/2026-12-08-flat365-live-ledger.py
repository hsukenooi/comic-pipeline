#!/usr/bin/env python3
"""BUI-1244: re-measure flat365 vs the shipped slab recency weights on the LIVE comps ledger.
DIAGNOSTIC ONLY. No production code is touched.

Input is a dump of the ledger taken over HTTP (never the sqlite file):

    curl -s "http://localhost:8080/api/comics/comps/all?pool=slab&after_id=<last id>&limit=1000"

keyset-paged until an empty page, rows concatenated into one JSON list. Then:

    uv run --project plugins/gixen-overlay python docs/audit/2026-12-08-flat365-live-ledger.py \\
        /tmp/bui-1244/ledger.json [--json out.json]

Pre-registered method: admit non-excluded CGC universal slab sales (excluded_code null),
deduped on product_id. Score every sale dated SCORE_FROM..latest. Each is priced with
`fmv_math.graded_fmv` as of the day before, from ledger comps of the same comic_id dated
strictly earlier (same-day sales and the sale itself never price it). Truth is the ledger
price (a best-offer row carries LIST price, BUI-1222), reported on all rows and on a split
without best-offer rows. Score is Winkler (DEFAULT_ALPHA) / price; the diff is PAIRED
(flat365 minus shipped), book-clustered bootstrap, 2000 reps, seed 1244.
GO only if the diff CI is entirely below zero AND coverage drops by no more than 1 point.
"""

from __future__ import annotations

import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "fmv" / "src"))
import fmv_math  # noqa: E402
from gixen_overlay.band_compare import DEFAULT_ALPHA, winkler_score  # noqa: E402

REPS, SEED = 2000, 1244
SCORE_FROM = date(2026, 8, 1)
SPLIT = date(2026, 10, 13)  # last measure's data horizon (BUI-1260)
FRESH, STALE_MAX = fmv_math.GRADED_FRESH_MAX_AGE_DAYS, fmv_math.GRADED_STALE_MAX_AGE_DAYS
STALE_W = fmv_math.GRADED_STALE_WEIGHT


def prod_w(a):
    return 1.0 if a <= FRESH else STALE_W if a <= STALE_MAX else None


def flat_w(cap):
    return lambda a: 1.0 if a <= cap else None


SCHEMES = {"shipped": prod_w, "flat365": flat_w(365)}
REF, CAND = "shipped", "flat365"


def price_with(wfn, hist, grade, d, pq):
    as_of = d - timedelta(days=1)
    orig = fmv_math.graded_comp_weight
    fmv_math.graded_comp_weight = lambda a: None if a is None else wfn(a)
    try:
        return fmv_math.graded_fmv(hist, grade, certifier="cgc", label="universal",
                                   as_of=as_of, page_quality=None if pq == "unknown" else pq)
    finally:
        fmv_math.graded_comp_weight = orig


def score(res, y):
    lo, hi = res.get("fmv_low"), res.get("fmv_high")
    if lo is None or hi is None or not y:
        return None
    return {"w": winkler_score(lo, hi, y, DEFAULT_ALPHA) / y, "bias": ((lo + hi) / 2 - y) / y}


def boot_mean(by_book):
    books = list(by_book)
    est = mean(v for b in books for v in by_book[b])
    rng = random.Random(SEED)
    reps = sorted(mean(v for b in (rng.choice(books) for _ in books) for v in by_book[b])
                  for _ in range(REPS))
    return est, (reps[int(0.025 * REPS)], reps[int(0.975 * REPS) - 1])


def by_book(rows, f):
    g = {}
    for r in rows:
        g.setdefault(r["comic_id"], []).append(f(r))
    return g


def report(rows, label):
    n = len(rows)
    if not n:
        print(f"[{label}] n=0")
        return None
    out = {"n": n, "books": len({r["comic_id"] for r in rows})}
    for s in SCHEMES:
        pr = [r for r in rows if r[s]]
        out[s] = {"cov": len(pr) / n}
        if pr:
            w, ci = boot_mean(by_book(pr, lambda r, s=s: r[s]["w"]))
            out[s].update(winkler=w, ci=ci, bias=mean(r[s]["bias"] for r in pr))
    both = [r for r in rows if r[REF] and r[CAND]]
    d = ci = None
    if both:
        d, ci = boot_mean(by_book(both, lambda r: r[CAND]["w"] - r[REF]["w"]))
    out.update(diff=d, diff_ci=ci, n_paired=len(both))
    print(f"[{label}] sales={n} books={out['books']} paired={len(both)}")
    for s in SCHEMES:
        o = out[s]
        if "winkler" in o:
            print(f"  {s:<8} coverage {o['cov']:.1%}  Winkler {o['winkler']:.3f} "
                  f"[{o['ci'][0]:.3f}, {o['ci'][1]:.3f}]  bias {o['bias']:+.3f}")
        else:
            print(f"  {s:<8} coverage {o['cov']:.1%}  nothing priced")
    if d is not None:
        print(f"  paired diff {CAND} - {REF}: {d:+.4f} [{ci[0]:+.4f}, {ci[1]:+.4f}]")
    return out


def main() -> int:
    src = sys.argv[1]
    out_json = sys.argv[sys.argv.index("--json") + 1] if "--json" in sys.argv else None
    raw = json.loads(Path(src).read_text())
    seen, ledger, undated = set(), [], 0
    for r in raw:
        if (r.get("pool") != "slab" or r.get("certifier") != "cgc" or r.get("label") != "universal"
                or r.get("excluded_code") is not None or r.get("grade") is None
                or not fmv_math._is_graded_price(r.get("price"))):
            continue
        if r["product_id"] in seen:
            continue
        seen.add(r["product_id"])
        when = fmv_math._graded_comp_date(r)
        if when is None:
            undated += 1
            continue
        ledger.append({**r, "_date": when})
    last = max(c["_date"] for c in ledger)
    print(f"Ledger dump rows={len(raw)}; admitted (cgc universal, not excluded, dated, unique "
          f"product_id)={len(ledger)}, undated dropped={undated}; sales dated "
          f"{SCORE_FROM}..{last}. Bootstrap {REPS} reps over books, seed {SEED}.")
    assert all(prod_w(a) == fmv_math.graded_comp_weight(a) for a in (0, 60, 90, 91, 200, 365, 366))

    hist_by = {}
    for c in ledger:
        hist_by.setdefault(c["comic_id"], []).append(c)
    rows = []
    for cid, hist in hist_by.items():
        for s in hist:
            if s["_date"] < SCORE_FROM:
                continue
            pool = [c for c in hist if c["_date"] < s["_date"]]  # strictly earlier
            row = {"comic_id": cid, "date": s["_date"], "bo": s.get("best_offer") == 1}
            for name, wfn in SCHEMES.items():
                row[name] = score(price_with(wfn, pool, s["grade"], s["_date"],
                                             s.get("page_quality") or "unknown"), s["price"])
            rows.append(row)
    print(f"Scored sales={len(rows)}, priced by shipped={sum(1 for r in rows if r[REF])}, "
          f"by {CAND}={sum(1 for r in rows if r[CAND])}\n")
    res = {"all": report(rows, "all rows")}
    res["no_best_offer"] = report([r for r in rows if not r["bo"]], "excluding best-offer rows")
    res["to_1013"] = report([r for r in rows if r["date"] <= SPLIT], f"sold up to {SPLIT}")
    res["after_1013"] = report([r for r in rows if r["date"] > SPLIT], f"sold after {SPLIT}")
    a = res["all"]
    drop = (a[REF]["cov"] - a[CAND]["cov"]) * 100
    go = a["diff_ci"] is not None and a["diff_ci"][1] < 0 and drop <= 1.0
    print(f"\nHeadline coverage drop {drop:+.2f} points; verdict: {'GO' if go else 'NO-GO'}")
    if out_json:
        Path(out_json).write_text(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
