"""Floor bid and 0.70 ceiling cap on past refused sales (BUI-1568).

DIAGNOSTIC ONLY. Opens ~/.comics-server/db.sqlite with mode=ro; nothing is
written and no provider is called. Gates are pre-registered in
docs/audit/2026-12-22-floor-bid-and-70-ceiling.md (committed before this
script).

Reuses BUI-1028's script unchanged (population, ceiling rows, exposure,
bootstrap, floor_clean, thresholds) and, through it, BUI-1025's ceiling pool
and BUI-1005's harness. Adds the floor pool and the 0.70 arm.

    uv run --python 3.12 docs/audit/2026-12-22-floor-bid-and-70-ceiling.py \\
        [--as-of 2026-12-22T00:00] [--cases N]
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "o1028", ROOT / "docs" / "audit" / "2026-10-01-sold-comp-ceiling-oos.py")
O = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(O)
H, fmv_math = O.H, O.fmv_math

CUTOFF = O.CUTOFF
RUN_1028 = "2026-09-30T17:04"  # BUI-1028's pin
# name -> (factor, minimum sales at the floor rung)
FLOOR_ARMS = {"F@0.80/1": (0.80, 1), "F@0.80/2": (0.80, 2),
              "F@1.00/1": (1.00, 1), "F@1.00/2": (1.00, 2)}
ARMS = (*FLOOR_ARMS, "B@0.70")


def key(c: dict) -> tuple:
    # load_comps dedups on exactly this, so it identifies one sale.
    return c["comic_id"], c["grade"], round(c["price"], 2), c["sold_date"]


def floor_pool(train: list[dict], target: dict) -> list[dict]:
    """The below-target pool, or [] when the pool is empty or reaches g."""
    g, y, d = target["grade"], target["price"], target["d"]
    clean = [c for c in train
             if not (abs(c["price"] - y) < 0.01 and abs((d - c["d"]).days) <= 7)]
    assert all(c["d"] < d for c in clean)  # strictly before the held-out sale
    pool, _ = fmv_math.build_pool([H.as_comp(c) for c in clean], g)
    return pool if pool and all(c["grade"] < g for c in pool) else []


def build_rows(comps: list[dict], targets: list[dict]) -> list[dict]:
    rows, _ = O.build_rows(comps, targets)
    by_book: dict[int, list[dict]] = defaultdict(list)
    for c in comps:
        by_book[c["comic_id"]].append(c)
    by_key = {key(c): c for c in targets}
    for r in rows:
        target = by_key[key(r)]
        train, _ = H.training(by_book[r["comic_id"]], target)
        full = fmv_math.compute_fmv([H.as_comp(t) for t in train], r["grade"])
        r["basis"] = full.get("bid_basis")
        r["legacy"] = (fmv_math.clean_round(full["bid_factor"] * full["fmv_high"])
                       if r["flag"] is None and r["accepted"] is not None else None)
        r["B@0.70"] = O.floor_clean(0.70 * r["ceil_B"]) if "ceil_B" in r else None
        for name in FLOOR_ARMS:
            r[name] = None
        r["below"] = False
        if r["flag"] != "one_sided":
            continue
        pool = floor_pool(train, target)
        if not pool:
            continue
        r["below"] = True
        top = max(c["grade"] for c in pool)
        rung = [c["price"] for c in pool if c["grade"] == top]
        r["floor"], r["rung_grade"], r["rung_n"] = median(rung), top, len(rung)
        r["train"] = sorted((t["grade"], t["price"], t["sold_date"]) for t in train)
        for name, (factor, min_n) in FLOOR_ARMS.items():
            if len(rung) >= min_n:
                r[name] = O.floor_clean(factor * r["floor"])
                assert r[name] <= r["floor"] + 1e-9, (r, name)
    return rows


def score(rows: list[dict], names: tuple, label: str, gate: bool = True) -> dict:
    refused = [r for r in rows if r["flag"] in H.SHAPE_REFUSALS]
    accepted = [r for r in rows if r["flag"] is None and r["accepted"] is not None]
    acc = O.exposure(accepted, "accepted")
    leg = O.exposure(accepted, "legacy")
    below = sum(r["below"] for r in refused)
    print(f"\n## {label}: sales {len(rows)}, refused {len(refused)}, below-target "
          f"{below}, accepted {len(accepted)} from {acc['books']} books; "
          f"bid basis {dict(Counter(r['basis'] for r in accepted))}")
    print(f"flags {dict(Counter(r['flag'] or 'priced' for r in rows))}")
    print("| Arm | Capped | Books | Mean over $ | P90 over $ | Over rate | Wins (cap>=price) "
          "| Mean $ when over | Total over $ | Median cap/price | $0 | Cov | Cov below |")
    out = {}
    stats = {n: O.exposure(refused, n) for n in names}
    stats.update({"accepted": acc, "accepted-legacy": leg})
    for name, s in stats.items():
        col = {"accepted-legacy": "legacy"}.get(name, name)
        src = accepted if name.startswith("accepted") else refused
        capped = [r for r in src if r[col] is not None]
        if not capped:
            print(f"| {name} | 0 |")
            continue
        over = [O.over_usd(r, col) for r in capped]
        n_over = sum(o > 0 for o in over)
        wins = sum(r[col] >= r["price"] for r in capped)
        arm = not name.startswith("accepted")
        cov = len(capped) / len(refused) if arm else None
        cov_b = len(capped) / below if arm and name in FLOOR_ARMS and below else None
        print(f"| {name} | {s['capped']} | {s['books']} | {s['mean_over_usd']:.2f} | "
              f"{s['p90_over_usd']:.2f} | {s['overpay_rate']:.1%} | {wins} "
              f"({wins / len(capped):.1%}) | "
              f"{sum(over) / n_over if n_over else 0:.2f} | {sum(over):.0f} | "
              f"{s['cap_ratio_median']:.2f} | {s['zero_caps']} | "
              f"{'-' if cov is None else f'{cov:.1%}'} | "
              f"{'-' if cov_b is None else f'{cov_b:.1%}'} |")
    for name in names:
        s = stats[name]
        if not s["capped"]:
            continue
        cov = s["capped"] / len(refused)
        res = {"capped": s["capped"], "books": s["books"], "accepted": acc["capped"]}
        for tag, col, yard in (("prod", "accepted", acc), ("legacy", "legacy", leg)):
            gap = O.boot_mean_gap(refused, name, accepted, col)
            limit = O.E1_UB_REL_MARGIN * yard["mean_over_usd"]
            g = {"E1": s["mean_over_usd"] <= yard["mean_over_usd"] and gap[2] <= limit,
                 "E2": s["p90_over_usd"] <= yard["p90_over_usd"],
                 "T1": cov >= O.T1_MIN_CAPPED_SHARE,
                 "T5": s["cap_ratio_median"] >= O.T5_MIN_MEDIAN_CAP_RATIO}
            res[tag] = all(g.values())
            fails = ",".join(k for k, v in g.items() if not v) or "none"
            tail = "" if gate else " (description only)"
            print(f"{name} vs {tag}: E1 gap {gap[0]:+.2f} [{gap[1]:+.2f}, {gap[2]:+.2f}] "
                  f"limit {limit:+.2f}; fails {fails}{tail}")
        out[name] = res
    return out


def populations(comps: list[dict]) -> tuple[list[dict], list[dict]]:
    """BUI-1028's in-sample and OOS rows, built exactly as its main() does."""
    pre = [c for c in comps if (c["first_seen_at"] or "") < CUTOFF]
    pre_idx: dict[int, list[dict]] = defaultdict(list)
    for c in pre:
        pre_idx[c["comic_id"]].append(c)
    post = [c for c in comps if (c["first_seen_at"] or "") >= CUTOFF]
    targets = [c for c in post
               if not any(abs(p["price"] - c["price"]) < 0.01
                          and abs((p["d"] - c["d"]).days) <= 7
                          for p in pre_idx[c["comic_id"]])]
    print(f"post-cutoff comps {len(post)}, copies dropped {len(post) - len(targets)}")
    return build_rows(pre, pre), build_rows(comps, targets)


def met(rows: list[dict], name: str) -> bool:
    capped = [r for r in rows if r["flag"] in H.SHAPE_REFUSALS and r[name] is not None]
    n_acc = sum(1 for r in rows if r["flag"] is None and r["accepted"] is not None)
    return (len(capped) >= O.MIN_OOS_CAPPED and n_acc >= O.MIN_OOS_ACCEPTED
            and len({r["comic_id"] for r in capped}) >= O.MIN_OOS_BOOKS)


def main() -> int:
    as_of = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    if "--as-of" in sys.argv:
        as_of = sys.argv[sys.argv.index("--as-of") + 1]
    conn = sqlite3.connect(f"file:{H.DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    comps, stats = H.load_comps(conn)
    conn.close()
    print(f"CUTOFF={CUTOFF}; RUN_AS_OF={as_of}; all graded raw comps: {stats}")

    def pinned(ts: str) -> list[dict]:
        return [c for c in comps if (c["first_seen_at"] or "") < ts]

    print(f"\n# Harness check, pinned to {RUN_1028}")
    rep_in, rep_oos = populations(pinned(RUN_1028))
    for label, rows in (("In-sample", rep_in), ("OOS", rep_oos)):
        score(rows, ("B@0.60",), f"Repro {label}")

    print(f"\n# Today, pinned to {as_of}")
    rows_in, rows_oos = populations(pinned(as_of))
    days = Counter(r["first_seen_at"][:10] for r in rows_oos)
    print(f"OOS first-seen days {dict(sorted(days.items()))}")
    names = (*ARMS, "B@0.60")
    res_in = score(rows_in, names, "In-sample")
    ok = {n: met(rows_oos, n) for n in names}
    print(f"\nOOS minimum met: {ok}")
    res_oos = score(rows_oos, names, "Out-of-sample")
    score([r for r in rows_oos if r["first_seen_at"] >= RUN_1028], names,
          f"OOS first seen >= {RUN_1028} only (ungated)", gate=False)

    print("\n## Verdicts (B@0.60 is ungated for this ticket)")
    for n in ARMS:
        for tag in ("prod", "legacy"):
            if not ok[n]:
                v = "INCONCLUSIVE"
            else:
                v = "SHIP" if res_in[n][tag] and res_oos[n][tag] else "CANCEL"
            print(f"{n} [{tag}]: {v}")

    if "--cases" in sys.argv:
        k = int(sys.argv[sys.argv.index("--cases") + 1])
        below = [r for r in rows_oos if r["below"]]
        below.sort(key=lambda r: r["F@1.00/1"] - r["price"])
        picks = below[-3:] + below[:: max(1, len(below) // k)][:k]
        for r in picks:
            print(f"\nbook {r['comic_id']} g {r['grade']} sold {r['sold_date']} "
                  f"${r['price']} floor {r['floor']}@{r['rung_grade']} n={r['rung_n']} caps "
                  f"{[r[n] for n in FLOOR_ARMS]}\n  train {r['train'][-12:]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
