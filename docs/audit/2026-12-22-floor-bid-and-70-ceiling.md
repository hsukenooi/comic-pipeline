---
title: "Floor bid and a 70% ceiling cap on past refused sales (BUI-1568)"
date: 2026-12-22
---

# Floor bid and a 70% ceiling cap on past refused sales (BUI-1568)

**Date:** 2026-12-22. **Follows:** `docs/audit/2026-10-01-sold-comp-ceiling-oos.md` (BUI-1028), which shipped a 0.60 ceiling cap, rejected 0.80 and 1.00, and never measured 0.70 or a floor bid.

## Gates (declared before scoring)

This section is committed before the scorer exists; the commit history shows the order. BUI-1028's populations (cutoff `2026-09-30T01:00` UTC), copy-drop rule, training rule, sample minimum, bootstrap (seed 1028, 1,000 reps, book-clustered), and gates carry over unchanged.

### Arms

- **Floor bid** (F@0.80/1, F@0.80/2, F@1.00/1, F@1.00/2): applies to a `one_sided` refusal whose pool sits entirely below the target grade. The floor is the median price of the highest grade rung in that pool. The cap is the factor times the floor. `/1` and `/2` are the minimum number of sales at that rung.
- **Floor pool:** built like the ceiling pool: comps sold strictly before the held-out sale, minus any comp within $0.01 and 7 days of it at any grade, then `build_pool` for the target.
- **Ceiling at 0.70** (B@0.70): BUI-1028's variant B and pool, factor 0.70.
- Every cap is floored to the clean step (`floor_clean`). A cap that floors to $0 counts as capped and loses.

### Gates and decision, per arm

- **Minimum sample, per arm:** at least 100 out-of-sample (OOS) capped sales from at least 30 books, and at least 100 OOS accepted sales. An arm that misses it is **INCONCLUSIVE, which means do not ship**. Its OOS numbers are shown as description only, with no pass or fail.
- **E1:** mean overpay dollars per capped sale is at most the accepted path's, and the upper 95% CI bound on the gap is at most +10% of the accepted mean.
- **E2:** P90 of overpay dollars over all capped sales is at most the accepted path's.
- **T1:** the arm caps at least 20% of all shape refusals (`one_sided` plus `too_wide`).
- **T5:** median cap / realized price is at least 0.50.
- **SHIP** an arm that meets the minimum and passes every gate on OOS and in-sample. **CANCEL** an arm that meets the minimum and fails any gate on either half.
- If two floor arms pass, ship the higher factor; at the same factor, the two-sale minimum.

### Yardstick

The gated yardstick is the accepted path's own `max_bid` from today's `compute_fmv` (no `grade_confidence`) on the accepted sales of the same population, as BUI-1028 defines it. BUI-1219 (2026-10-10) since moved confident raw books to a median-based bid. So each arm is also reported, ungated, against BUI-1028's formula (`bid_factor × fmv_high`), and any verdict that would flip is stated next to the verdict.

### Ungated reports

- OOS sales first seen after `2026-09-30T17:04` only, because the earlier batch motivated testing 70%.
- Coverage of the below-target group, and B@0.60 (the shipped cap) on today's data.
- Harness check: B@0.60 pinned to `2026-09-30T17:04` against BUI-1028's published numbers.
