#!/usr/bin/env python3
"""BUI-1244: re-measure the pooled grade-premium curve on the LIVE comps ledger.
DIAGNOSTIC ONLY. No production code is touched.

Inputs: a copy of the comics DB made with `sqlite3 db.sqlite ".backup copy.db"` (never the
live file) and the BUI-1229 PriceCharting test set.

    uv run --project plugins/gixen-overlay python docs/audit/2026-12-24-pooled-curve-live-ledger.py \\
        copy.db test_set.json [--json out.json]

PRE-REGISTERED before the first run. The curve, cells, anchor, and pricing are BUI-1232's
(`2026-10-11-grade-premium-curves.py`), imported unchanged: fitted on PriceCharting sales from
the 12 complete quarters before the sale, scored book left out (LOBO).
  Truth. Every ledger CGC universal sale (not excluded, unique product_id) sold from
    2026-08-01 on. A best-offer row carries LIST price (BUI-1222), so a cut drops them.
  Anchors and the current price. Ledger comps of the same comic sold strictly earlier.
  Books outside the test set have no PriceCharting price tier, so they use the era cell.
  Score. Winkler (alpha 0.5) / price, paired diff curve minus current, book-clustered
    bootstrap (BUI-1229: 2000 reps, seed 1229). Lower is better.
  Headline. LADDER-TIER rows, LOBO point: the lead is to replace the ladder's interpolation
    where it already prices, never to price a refusal.
  GO only if the headline CI is wholly below zero AND the cut without best-offer rows has a
    diff below zero. Everything else is descriptive.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("bui1232", HERE / "2026-10-11-grade-premium-curves.py")
C = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(C)
T = C.T

SCORE_FROM = date(2026, 8, 1)
SPLIT = "2026-10-10"  # last sale the BUI-1232 measure could see


def main() -> int:
    ts = T.load_test_set(sys.argv[2])
    out_json = sys.argv[sys.argv.index("--json") + 1] if "--json" in sys.argv else None
    pc = {b["comic_id"]: b for b in ts["books"]}
    curves = C.Curves(ts, pc)
    conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
    years = dict(conn.execute("SELECT id, year FROM comics"))
    cids = [r[0] for r in conn.execute(
        "SELECT DISTINCT comic_id FROM comps WHERE pool='slab' AND comic_id IS NOT NULL")]
    rows, seen, admitted = [], set(), 0
    for cid in cids:
        ledger = [c for c in T.load_ledger(conn, cid) if c["_date"]]
        admitted += len(ledger)
        era = pc[cid]["era"] if cid in pc else T.era(years.get(cid))
        for s in ledger:
            if s["_date"] < SCORE_FROM or s["product_id"] in seen:
                continue
            seen.add(s["product_id"])
            comps = [c for c in ledger if c["_date"] < s["_date"]]
            sale = {**s, "ask": None, "source": "ledger", "page_quality": s["page_quality"] or "unknown"}
            r = C.price_thin(curves, cid, era, sale, comps, s["_date"])
            rows.append({**r, "bo": s["best_offer"], "pc_book": cid in pc})

    ladder = [r for r in rows if r["basis"] == "ladder"]
    print(f"Ledger: {admitted} admitted sales; scored {len(rows)} sold {SCORE_FROM}.."
          f"{max(r['date'] for r in rows)}, {len({r['comic_id'] for r in rows})} books; "
          f"ladder tier {len(ladder)}. Curves: test set built {ts['meta']['built']}.")
    cuts = {
        "HEADLINE ladder tier": ladder,
        "ladder, no best-offer": [r for r in ladder if not r["bo"]],
        "ladder, test-set books": [r for r in ladder if r["pc_book"]],
        "ladder, other books": [r for r in ladder if not r["pc_book"]],
        f"ladder, sold to {SPLIT}": [r for r in ladder if r["date"] <= SPLIT],
        f"ladder, sold after {SPLIT}": [r for r in ladder if r["date"] > SPLIT],
        **{f"ladder, {e}": [r for r in ladder if r["era"] == e]
           for e in ("silver", "bronze", "copper", "modern", "unknown")},
        "all thin rungs": [r for r in rows if r["thin"]],
    }
    res = {}
    for name, rs in cuts.items():
        for tag in ("lobo", "lobo_band") if name == "HEADLINE ladder tier" else ("lobo",):
            pr = [r for r in rs if r.get(tag) and r["cur"]]
            line = C.paired_line(rs, tag, "cur")
            print(f"{name:<32} rows={len(rs):<5} {line}")
            if pr:
                res[f"{name}|{tag}"] = C.boot(
                    pr, lambda x, tag=tag: C.mean(r[tag]["winkler"] - r["cur"]["winkler"] for r in x))
    print("ladder, current  :", C.method_line(ladder, "cur", "cur_err"))
    print("ladder, curve    :", C.method_line(ladder, "lobo", "lobo_err"))
    levels: dict[str, int] = {}
    for r in ladder:
        if r.get("lobo"):
            levels[r["lobo_level"]] = levels.get(r["lobo_level"], 0) + 1
    print("curve cell used  :", levels)
    head, nobo = res.get("HEADLINE ladder tier|lobo"), res.get("ladder, no best-offer|lobo")
    go = bool(head and nobo and head[2] < 0 and nobo[0] < 0)
    print(f"Verdict: {'GO' if go else 'NO-GO'}")
    if out_json:
        Path(out_json).write_text(json.dumps(rows, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
