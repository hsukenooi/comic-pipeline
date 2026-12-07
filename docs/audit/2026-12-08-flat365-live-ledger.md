# BUI-1244: flat365 on the live comps ledger

Date: 2026-12-08. Analysis only, no production code. Script: `2026-12-08-flat365-live-ledger.py`. Data: the live ledger over HTTP (`/api/comics/comps/all?pool=slab`), dumped 2026-12-08.

## Verdict: NO-GO

flat365 does not beat the shipped weights (1.0 to 90 days, 0.5 to 365 days) on the live ledger. The paired Winkler diff is **-0.0019 [-0.0126, +0.0071]**, so the CI spans zero. The earlier PC-history win (-0.018, BUI-1231) does not carry over. `GRADED_STALE_WEIGHT` stays as is. The coverage gate passes: flat365 prices 1.3 points more sales, not fewer. The CI condition alone decides NO-GO.

## Method (pre-registered)

- **Population.** The dump held 3,568 slab rows. Admitted: CGC universal, `excluded_code` null, deduped on `product_id`, all dated (3,443). Scored: every admitted sale dated 2026-08-01 to 2026-12-06 (2,847 sales, 220 books).
- **Pricing.** `fmv_math.graded_fmv` as of the day before the sale, from earlier ledger comps of the same comic (strictly earlier date). The weight function is patched per scheme, the rest runs as shipped (best-offer comps scaled by the shipped accepted-basis rule).
- **Truth.** The ledger price. Best-offer rows carry the list price (BUI-1222), so the table also splits them out.
- **Score.** Winkler (`DEFAULT_ALPHA`) over sale price, paired diff flat365 minus shipped, book-clustered bootstrap, 2,000 reps, seed 1244. Lower is better.
- **Rule.** GO only if the diff CI is entirely below zero and coverage drops by no more than 1 point.

## Results

| Cut | Sales / books | Coverage shipped / flat365 | Winkler shipped / flat365 | Paired diff [95% CI] |
|---|---|---|---|---|
| All rows | 2,847 / 220 | 71.0% / 72.2% | 0.815 / 0.826 | -0.0019 [-0.0126, +0.0071] |
| Excluding best-offer | 1,998 / 202 | 71.2% / 72.5% | 0.898 / 0.907 | +0.0005 [-0.0113, +0.0106] |
| Sold to 2026-10-13 | 1,840 / 207 | 65.4% / 66.5% | 0.859 / 0.865 | -0.0022 [-0.0115, +0.0049] |
| Sold after 2026-10-13 | 1,007 / 146 | 81.0% / 82.7% | 0.751 / 0.767 | -0.0015 [-0.0263, +0.0187] |

- **No cut is separable from zero.** The point estimates are within 0.003 of zero everywhere.
- **The unpaired means rank flat365 slightly worse.** It prices 36 more sales, and those extra sales score worse. The paired diff covers 2,013 sales both schemes priced.
- **Coverage is low in both schemes** (71%). The ledger is thin per book, which dominates any weighting choice.
- **The after-half is new** since the 2026-10-13 measure and tells the same story.

## Caveats

- The other BUI-1231 schemes (half-lives, drift adjustment) were not re-run. flat365 against shipped is the pre-registered headline.
- The ledger window is 4 months, so few comps sit in the 90 to 365 day band that the weights differ on.

## Out of scope

- The pooled grade-premium curve lead needs the PC test set, which was unavailable here.
