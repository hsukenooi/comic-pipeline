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

## Results

**Source:** `uv run --python 3.12 docs/audit/2026-12-22-floor-bid-and-70-ceiling.py --as-of 2026-12-22T06:49`, live comics DB opened read-only (`mode=ro`). No provider calls, no writes.

| Arm | Verdict | Why |
|---|---|---|
| F@0.80/1 (floor, one sale) | **CANCEL** | Fails E1 on both halves and T1 out of sample |
| F@0.80/2 (floor, two sales) | **CANCEL** | Fails E1 and T1 on both halves |
| F@1.00/1 | **CANCEL** | Fails E1 and E2 on both halves, and T1 out of sample |
| F@1.00/2 | **CANCEL** | Fails E1, E2, and T1 on both halves |
| B@0.70 (ceiling) | **SHIP** | Passes every gate on both halves |

**Ship no floor bid. Raise the ceiling cap from 0.60 to 0.70.** No verdict changes under BUI-1028's older yardstick. Every arm meets the sample minimum, so none is INCONCLUSIVE.

### Scores

The OOS half has 5,579 held-out sales and 1,552 shape refusals. "Wins" counts capped sales where the cap reaches the realized price. "Overpay" is `max(0, cap − price)`, the room a cap leaves above the price the book sold for. In a second-price auction you usually pay less than your cap, so this measures exposure, not money spent. All amounts are dollars.

| Half | Arm | Capped | Wins | Mean overpay / capped | P90 (all capped) | Mean when over | Total overpay | Median cap/price | $0 caps | T1 coverage |
|---|---|---|---|---|---|---|---|---|---|---|
| OOS | F@0.80/1 | 307 | 64 (20.8%) | 12.11 | 15.01 | 60.94 | 3,718 | 0.54 | 33 | 19.8% |
| OOS | F@0.80/2 | 130 | 27 (20.8%) | 10.41 | 16.00 | 52.07 | 1,354 | 0.51 | 23 | 8.4% |
| OOS | F@1.00/1 | 307 | 99 (32.2%) | 18.49 | 26.01 | 59.13 | 5,676 | 0.71 | 25 | 19.8% |
| OOS | F@1.00/2 | 130 | 46 (35.4%) | 16.31 | 26.01 | 47.12 | 2,120 | 0.67 | 17 | 8.4% |
| OOS | **B@0.70** | 1,059 | 288 (27.2%) | 5.49 | 11.00 | 21.28 | 5,810 | 0.67 | 94 | 68.2% |
| OOS | B@0.60 (shipped) | 1,059 | 205 (19.4%) | 3.56 | 7.01 | 19.13 | 3,769 | 0.56 | 116 | 68.2% |
| OOS | Accepted path | 3,447 | 1,935 (56.1%) | 10.22 | 25.00 | 19.02 | 35,215 | 1.00 | 2 | |
| In | F@0.80/1 | 274 | 80 (29.2%) | 10.95 | 19.00 | 37.99 | 3,001 | 0.62 | 42 | 23.8% |
| In | F@0.80/2 | 128 | 38 (29.7%) | 16.00 | 16.00 | 53.90 | 2,048 | 0.62 | 17 | 11.1% |
| In | F@1.00/1 | 274 | 111 (40.5%) | 15.91 | 29.00 | 40.37 | 4,360 | 0.82 | 35 | 23.8% |
| In | F@1.00/2 | 128 | 54 (42.2%) | 22.25 | 34.00 | 54.76 | 2,848 | 0.86 | 12 | 11.1% |
| In | **B@0.70** | 751 | 198 (26.4%) | 7.48 | 13.49 | 30.05 | 5,619 | 0.63 | 151 | 65.2% |
| In | B@0.60 (shipped) | 751 | 158 (21.0%) | 5.47 | 8.00 | 27.56 | 4,107 | 0.51 | 161 | 65.2% |
| In | Accepted path | 2,383 | 1,431 (60.1%) | 15.15 | 25.50 | 26.30 | 36,109 | 1.07 | 0 | |

E1 gap (arm minus accepted path, mean overpay, 95% book-clustered CI):

| Arm | OOS gap (limit +1.02) | In-sample gap (limit +1.52) |
|---|---|---|
| F@0.80/1 | +1.89 (−5.80 to +12.92), fails | −4.20 (−17.97 to +6.99), fails |
| F@0.80/2 | +0.20 (−7.85 to +10.16), fails | +0.85 (−14.82 to +18.29), fails |
| F@1.00/1 | +8.27 (−1.64 to +21.99), fails | +0.76 (−13.50 to +13.78), fails |
| F@1.00/2 | +6.10 (−4.56 to +19.52), fails | +7.10 (−10.71 to +28.00), fails |
| B@0.70 | −4.73 (−6.59 to −2.77), passes | −7.67 (−16.53 to −2.79), passes |
| B@0.60 | −6.66 (−8.47 to −4.76), passes | −9.68 (−19.34 to −4.54), passes |

### What B@0.70 buys over B@0.60

On the same 1,059 OOS refused sales, 0.70 wins 83 more auctions (288 against 205) and adds $2,041 of total overpay. In-sample it wins 40 more and adds $1,511. Its mean and P90 overpay stay well under the accepted path's on both halves.

### Why the floor bid fails

- **A few sales dominate the mean:** the three worst OOS sales are $2,127 of F@0.80/1's $3,718 total overpay. Without them its mean falls from $12.11 to $5.23. That is a post-hoc reading and changes no verdict. An independent review removed the books behind each half's three worst floor sales: both 80% arms then pass E1, E2, and T5 on both halves, and only T1 blocks them. Read the cancel as "not shown safe on this ledger", not as proof that floor bids lose money.
- **Some of those are mixed-up books:** modern variants filed under a vintage book. A $2.69 sale of a 2025 *Giant-Size X-Men* #1 variant was capped from a $1,899 sale of the original. It would get a $1,500 cap (F@0.80) or $1,875 (F@1.00). Modern *Amazing Spider-Man* #25 variants sit under the 1965 issue the same way. A floor bid turns one wrong comp into a large bid.
- **T1 cannot pass out of sample:** the below-target group is only 19.8% of OOS shape refusals (23.8% in-sample), under the 20% floor. The one-sale arms cap all of that group and the two-sale arms 42% to 47% of it. E1 fails on its own, so dropping T1 changes no verdict.

### Ungated: comps first seen after 2026-09-30T17:04

4,818 held-out sales, 1,349 shape refusals. The results point the same way.

| Arm | Capped | Wins | Mean overpay | P90 | Total overpay | E1 gap (CI) |
|---|---|---|---|---|---|---|
| F@0.80/1 | 260 | 55 (21.2%) | 8.17 | 16.41 | 2,125 | −2.36 (−6.68 to +2.84) |
| F@0.80/2 | 110 | 25 (22.7%) | 12.26 | 17.52 | 1,349 | +1.73 (−7.14 to +13.35) |
| F@1.00/1 | 260 | 82 (31.5%) | 13.76 | 29.00 | 3,579 | +3.23 (−2.47 to +10.61) |
| F@1.00/2 | 110 | 39 (35.5%) | 19.06 | 29.00 | 2,096 | +8.53 (−3.43 to +24.25) |
| B@0.70 | 929 | 246 (26.5%) | 5.21 | 10.00 | 4,843 | −5.32 (−7.46 to −3.00) |
| B@0.60 | 929 | 175 (18.8%) | 3.50 | 5.05 | 3,247 | −7.04 (−9.09 to −4.89) |
| Accepted path | 2,978 | 1,709 (57.4%) | 10.53 | 25.00 | 31,361 | |

## Harness Check

B@0.60 pinned to `2026-09-30T17:04` against BUI-1028's published numbers, using BUI-1028's yardstick formula.

| Measure | Published | Reproduced |
|---|---|---|
| OOS arm: capped, books, mean, P90, rate, cap/price, $0 | 131, 49, 3.90, 11.91, 22.1%, 0.58, 16 | Identical |
| OOS accepted: sales, mean, P90, rate | 464, 8.44, 20.00, 45.9% | Identical |
| In-sample arm: capped, mean, P90, rate, cap/price, $0 | 752, 5.46, 8.00, 19.8%, 0.51, 161 | 751, 5.47, 8.00, 19.8%, 0.51, 161 |
| In-sample accepted: sales, mean, P90, rate | 2,398, 15.30, 26.00, 56.9% | 2,383, 15.19, 25.50, 56.9% |
| E1 gap, OOS and in-sample | −4.55, −9.84 | −4.55, −9.72 |

The in-sample half differs slightly, by 15 accepted sales and one capped sale. The cause is 14 pre-cutoff rows excluded from the ledger on 2026-10-11 (13 `manual`, 1 `multibook_lot`). Restoring them gives exactly 752 capped sales, 2,398 accepted sales, and means of $5.46 and $15.30.

## Review Notes

- **Order:** the gates section was committed (`c661e3b`) before the scorer existed or ran. No gate changed afterward.
- **Leakage:** every floor pool uses only sales dated strictly before the held-out sale (asserted), minus near-copies. OOS copies of pre-cutoff sales are dropped (24). A copy whose date drifted more than 7 days would survive.
- **Rounding:** every cap is floored, and the script asserts no floor cap exceeds its floor.
- **Hand checks:** seven floor cases reproduce by hand, for example a median of $9.00 and $17.60 at 7.0 is $13.30, so both factors floor to $10.

## Caveats

- The OOS half is a set of fetch batches, not a calendar sample, so it leans toward books someone chose to re-price.
- The accepted path moved to a median-based bid for confident tiers (BUI-1219). That barely changes its exposure here (mean $10.22 against $10.06).
- The ledger mixes volumes and variants under some books. This inflates overpay for every arm and the yardstick, and the floor arms most. Fix that before anyone measures a floor bid again.

## Next Step

Implementation is a separate change. `CEILING_BID_FACTOR` is currently tied to `INTERPOLATED_BID_FACTOR`, so give it its own 0.70 value and leave the interpolated factor at 0.60. Do not build a floor bid.
