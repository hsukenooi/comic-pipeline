# BUI-1497: Must-Have Bid Rule Replay

Date: 2026-12-20. Analysis only, no production code. Script: `2026-12-20-wish-list-tier-replay.py`. Data: `/api/comics/accuracy?include_rows=true` and `/api/comics/hunt-list`, dumped 2026-12-20, losses through 2026-12-10 (the regret-review cutoff).

## Verdict

A Must-Have tier should bid at least **0.80 x FMV high**, skipping the low-confidence haircut. That flips about a quarter of past losses at 80% of fair value. A higher factor doubles the spend and drifts toward paying fair value.

## Method

- **Population.** 537 lost auctions with a closing price and an FMV band, May to November 2026. 150 of them closed below the band midpoint (the regret-review set).
- **Flip.** A loss flips when factor x FMV high is at least the closing price plus one eBay increment. This is an upper bound, because the winner's max bid is unknown.
- **Spend.** The closing price plus one increment, a lower bound for the same reason. eBay is second-price, so a higher max bid costs nothing on auctions already won.
- **Caveat.** The replay prices every book as Must-Have. Real spend scales with the share of books you tier Must-Have.

## Results

| Rule | Flips (of 537) | Of the 150 below midpoint | Spend | Paid as % of mid | Flips paid above mid |
|---|---|---|---|---|---|
| 0.80 x high | 128 (24%) | 107 | $7,421 | 80% | 24 |
| 0.90 x high | 227 (42%) | 143 | $16,455 | 92% | 92 |
| 1.00 x high | 297 (55%) | 150 | $21,139 | 95% | 157 |

- **0.80 is the knee.** 107 of its 128 flips are below-midpoint closes. Moving to 0.90 adds 99 flips, most of them above midpoint.
- **The haircut does the damage.** 88 of the 128 flips at 0.80 had a low-confidence band (`confidence: low`).
- **Spend if every book were Must-Have.** About $1,060 a month at 0.80. At a 10% Must-Have share, about $106 a month.
- **The hunt list is a different problem.** 22 losses were hunt-list books, but only 4 met the hunt minimum grade, and none flips at 0.80. Hunt-list bids run on the hunt ceiling, not on FMV high.
- **The losses are still wanted.** 117 of the 150 are still on the wish list. 11 were later won in another copy.
