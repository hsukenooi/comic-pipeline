# FMV range backtest: how narrow can half-right ranges get? (BUI-1636, BUI-1637)

**Date:** 2026-12-24. **Source:** `docs/audit/2026-12-24-fmv-range-backtest.py` (`snapshot`, `limit`, `ideas`, `holdout`). Live DB opened read-only, no provider calls, no writes. **Target:** 50% of auctions in range (45% to 55%) at a median width of 30% or less.

**Answer:** one change passes, a learned correction on top of today's range. It keeps about 55% of auctions in range while the median width falls from 67% to 45% on past auctions, and from 51% to 42% on held-back ones. 30% across every book sits at the edge of what the sales allow. It looks reachable first on books above $100.

## Limit (BUI-1636)

Two sales of the same book at the same stated grade differ on their own. Half that spread is error no midpoint can remove. The table shows the width that catches 50% of sales with a perfect midpoint, one vote per book and grade, sales within 90 days, 95% bootstrap interval.

| Sales | Groups | Width for 50% |
|---|---|---|
| **Our auctions, same book and grade (any gap)** | **29** | **34% [22-54]** |
| Ledger auctions, all | 425 | 61% [55-66] |
| Ledger Buy It Now, all | 906 | 48% [44-51] |
| Ledger auctions under $10 | 62 | 87% [66-112] |
| Ledger auctions $10-20 / $20-50 | 94 / 147 | 62% / 67% |
| Ledger auctions $50-100 | 67 | 51% [41-68] |
| Ledger auctions $100 and up | 55 | 37% [25-53] |

Our auctions are tighter because five sellers supply most of them. 29 groups can't say whether 30% is just inside or just outside the limit. The ledger mixes sellers and grading habits, so its limit is the looser one.

## Method

- **Point in time:** a target sees only comps sold before its bid was added, never its own listing. Learned numbers use only auctions that ended before that day.
- **Development set:** auctions that ended before 2026-10-07 (678 raw). **Held back:** 81 from that day on, scored once, for one frozen candidate.
- **Pass rule (set on the tickets before these runs):** median Winkler score per dollar falls by at least 0.03, the 95% book-clustered interval excludes zero, and refusals don't rise. Then not worse on the held-back set. Quick looks at clean titles, sale format, and ungraded sales came before the rule.
- **Two baselines:** pool changes compare with today's code on the same ledger pools. Learned changes compare with the range on file at bid time, widened to today's 40% floor.

## Results (development set)

| Idea | Paired n | In range | Median width | Winkler, before to after | Verdict |
|---|---|---|---|---|---|
| Round to $1 steps (BUI-1639) | 337 | 57% | 51% | 0.744 to 0.750 [-0.069, +0.046] | Fails alone, needed by the winner |
| Clean comp titles (BUI-1640) | 321 | 57% | 56% | 0.744 to 0.732 [-0.080, +0.024] | Drop |
| Raise auction comps 35% (BUI-1641) | 337 | 59% | 55% | 0.744 to 0.710 [-0.128, +0.017] | Drop |
| Learned width (BUI-1643) | 456 | 55% | 47% | 0.744 to 0.708 [-0.123, +0.016] | Fails alone |
| **Seller shift + learned width + $1 steps (BUI-1642)** | 456 | 55% | 45% | **0.744 to 0.667 [-0.159, -0.002]** | **Keep** |
| Blend five estimates (BUI-1645) | 456 | 53% | 45% | 0.744 to 0.667 [-0.155, -0.004] | Drop: no better than the simpler winner |
| Blend + ungraded sales (BUI-1644) | 456 | 54% | 46% | 0.744 to 0.687 [-0.150, -0.002] | Drop: worse than the blend without them |

The winner in today's $5 and up steps loses its margin (0.691 [-0.135, +0.027]), so finer rounding ships with it. It beats today in all three time periods.

## Held-back auctions (one run, 76 scoreable)

| Method | In range | Above | Below | Median width | Winkler |
|---|---|---|---|---|---|
| Today | 62% | 24% | 14% | 51% | 0.625 |
| **Candidate** | **55%** | 26% | 18% | **42%** | **0.584** |

The gap is -0.040 [-0.174, +0.127]: not worse, which is the rule, but too few auctions to prove better.

## Caveats

- **The midpoint barely improves.** At a fixed 30% width, 36% of development auctions land inside against 33% to 34% today. Most of the gain is putting width where it's needed.
- **The pass is narrow.** The interval ends at -0.002 after about 10 scored variants and roughly 30 exploratory ones, so some of the gain may be luck. The live test decides.
- **Seller concentration.** The gain is clear for comics4less (209 auctions) and unproven for everyone else (247).
- **Books over $50** catch only 43% (96 auctions), below the 45% floor.
- **Not tested:** the current bid near the close (BUI-1646). We don't store bid snapshots.
