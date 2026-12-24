# BUI-1244: Pooled grade-premium curve on the live comps ledger

Date: 2026-12-24. Analysis only, no production code. Script: `2026-12-24-pooled-curve-live-ledger.py`. Data: a `sqlite3 .backup` copy of the comics DB taken 2026-12-24, and the BUI-1229 PriceCharting (PC) test set built 2026-10-13.

## Verdict: NO-GO

Keep the ladder interpolation. On ladder-tier sales, the curve's paired Winkler diff is **-0.106 [-0.377, +0.092]**. The CI spans zero, so the curve isn't shown to price better. With the flat365 NO-GO (PR #787), both BUI-1244 leads are closed.

## Method (pre-registered)

- **Curve.** BUI-1232's, imported unchanged: pooled by era and price tier, fitted on the 12 complete quarters before each sale, scored book left out.
- **Scored sales.** Every ledger CGC universal sale from 2026-08-01 to 2026-12-21: 2,970 sales, 231 books. The ladder tier prices 605 of them.
- **Anchors and current price.** Ledger comps of the same comic, sold strictly earlier.
- **Score.** Winkler (alpha 0.5) over price, curve minus current, book-clustered bootstrap, 2,000 reps, seed 1229. Lower is better.
- **Rule.** GO only if the ladder-tier CI is wholly below zero and the cut without best-offer sales also favors the curve. Refusals are never priced, per the ticket.

## Results (ladder tier)

| Cut | Paired sales / books | Curve / current | Diff [95% CI] |
|---|---|---|---|
| **Headline** | 509 / 96 | 0.899 / 1.005 | **-0.106 [-0.377, +0.092]** |
| Excluding best-offer | 370 / 87 | 0.935 / 1.096 | -0.161 [-0.531, +0.091] |
| Test-set books | 248 / 38 | 0.863 / 0.802 | +0.061 [-0.097, +0.202] |
| Other books | 261 / 58 | 0.933 / 1.198 | -0.265 [-0.747, +0.074] |
| Sold to 2026-10-10 | 314 / 73 | 0.927 / 1.120 | -0.193 [-0.597, +0.095] |
| Sold after 2026-10-10 | 195 / 77 | 0.854 / 0.820 | +0.034 [-0.147, +0.185] |

- **The sign flips between cuts.** The curve looks worse on newer sales and on the books it was built around.
- **The curve trims big misses, not typical ones.** Its mean is lower, but its median Winkler is worse (0.709 against 0.400). The share of sales missed by more than 15% is about equal (56% against 55%).
- **The old measure agrees.** BUI-1232's script, re-run on this ledger copy with PC sold prices as truth, gives +0.007 [-0.231, +0.235] on ladder-tier rows (210 sales, 37 books). On PC's own deep history the curve still wins, -0.355 [-0.566, -0.154], and that win still doesn't show on the ledger.

## Caveats

- **One secondary variant does clear zero.** The curve with an IQR band scores -0.208 [-0.478, -0.003]. It wasn't the registered headline, it only just clears, and it is one of several cuts. It isn't grounds for a GO.
- **Best-offer truth is the list price** (BUI-1222), so the table also shows the cut without those sales.
- **Books outside the test set have no PC price tier.** They use the era curve, or all books when the year is unknown.
- **The test set ends 2026-10-10.** Fourth-quarter sales use curves fitted through September, as the method requires.
