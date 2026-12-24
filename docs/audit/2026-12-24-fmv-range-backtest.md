# FMV range backtest: how narrow can half-right ranges get? (BUI-1636, BUI-1637)

**Date:** 2026-12-24. **Source:** `docs/audit/2026-12-24-fmv-range-backtest.py` (`snapshot`, `limit`, `ideas`, `holdout`, `split`, `live`). Live DB opened read-only, no provider calls, no writes. **Target:** 50% of auctions in range (45% to 55%) at a median width of 30% or less.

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

## What the remaining error is made of (BUI-1636, development set)

`split` divides the variance of today's midpoint error. "Width" is what would catch 50% of auctions around today's midpoint.

| Cause | All 578 auctions | 126 auctions with a range middle of $50 and up |
|---|---|---|
| Today | 45% width | 41% width |
| Too few comps | 27% [19-39] | 28% [17-54] |
| Grade, seller against photo | 7% [3-11] | 8% [4-17] |
| Auction luck and copy differences | 66% [52-75] | 64% [33-77] |
| **Width with both fixed** | **37%** | **33%** |

- **More comps is the bigger lever, and it runs out early.** On books of $50 and up, the width is 48% with 0 to 3 graded comps near the grade (55 auctions) and 33% with 4 to 7 (38), then 39% with 8 or more (33). Those groups are small.
- **Grade is the smaller lever.** Seller and photo grades differ by 0.76 on average (standard deviation, 51 books). The split assumes each side causes half of that. If the seller caused all of it, the share would double.
- **Two methods agree on the floor.** Fixing both causes leaves 33% on $50 and up, and our repeat auctions gave 34%.
- **"Luck" is a leftover, not a measurement.** It includes condition differences between copies with the same stated grade. Groups of books already differ: with four or more graded comps, width for 50% is 31% [23-39] for grades 6.0 and under (91 auctions) and 47% [31-58] for 9.0 and up (135). Price also matters: 9.0 and up at $50 and more needs 27% [20-58] (24). So 33% is not a proven floor.
- **Limits of the estimate:** the comps share uses only books with three or more comps, so it is low for thinner ones. The luck share also holds any error the other two rows miss.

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
- **The held-back set is used up.** Judge new ideas on auctions that end after 2026-12-24.
- **Not tested:** the current bid near the close (BUI-1646). We don't store bid snapshots.

## Midpoint ideas (second round)

Rules were on the tickets before scoring. Development auctions were split by book into a building half and a checking half, scored once with a 99% interval. "Miss" is the average log error, in points. Source for the first two: `2026-12-24-fmv-midpoint-ideas.py`.

| Idea | Checked on | Result | Verdict |
|---|---|---|---|
| Steeper grade adjustment for 9.0 and up (BUI-1649) | 83 auctions | Miss 26.9 to 27.5 [-2.0, +3.1]. Building half had shown 35.0 to 32.6 | Drop |
| Blend the same seller's last sale of the book (BUI-1650) | 6 auctions | Too few to score | Drop until 60 repeats exist |
| Damage words in the description (BUI-1651) | 117 unseen ledger listings, 10 sellers | Defect books 5 points lower [49 lower, 6 higher], rule needed 15 | Drop |
| Measure luck from near-identical copies (BUI-1653) | 21 pairs | 100 needed | No answer |

About 1,900 ended listings with descriptions, photos, and bid counts are saved in `/Volumes/Work/Data/fmv-listings/`. The daily scan now saves each priced auction's details to `~/.comics-server/priced-listings.jsonl` (BUI-1646).

## The live decision (BUI-1642)

`live` compares the frozen candidate with the range `comic-fmv` showed, on raw auctions first priced from 2026-12-25 on, bid on or not (BUI-1638). It looks once, at the first 200 scored auctions by end date, or later if needed to reach 5 sellers and 80 auctions outside the largest seller.

- **Ship** if all four hold: the mean Winkler score, capped at 3 per auction, falls by at least 0.03. Its 95% interval, resampled by book, excludes zero. It also falls outside the largest seller. At least 45% of auctions land in range.
- **Drop** otherwise.

The capped mean replaces the median here because it is steadier: on the development set the same gain needs about 185 auctions for an 80% chance of detection, against about 1,040 with the median. The choice was made on development data, before any live auction.
