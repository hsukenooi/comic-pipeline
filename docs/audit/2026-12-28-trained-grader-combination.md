# Trained Grader Plus r3 (BUI-1452)

Tested 2026-12-28. The result is a fail. Averaging r3 (the best prompt grader) with the trained DINOv3 model (Meta's image model) changes the score by -0.3 points. The 95% interval is -4.7 to +4.4. The pass mark was +5.0 with the interval above 0. The mark was committed and posted on BUI-1452 before scoring.

## Scores

321 graded books, 4,000 training books. "Within 1.0" is the share graded within one CGC point.

| Grader | Within 1.0 | Against r3 | Over-Read | Bias |
|---|---|---|---|---|
| **r3 Alone** | 73.5% | – | 16.8% | -0.30 |
| **Trained Model Alone** | 61.7% | -11.8 (-18.1 to -5.3) | 30.2% | +0.03 |
| **Average of Both (Primary)** | 73.2% | **-0.3 (-4.7 to +4.4)** | 19.9% | -0.24 |
| **Weighted Blend, Cross-Fitted** | 74.8% | +1.2 (-3.4 to +5.6) | 24.3% | 0.00 |
| **CLIP Model Alone** | 60.1% | Not tested | 29.3% | -0.03 |
| **Average of r3 and CLIP** | 74.5% | +0.9 (-3.4 to +5.6) | 18.4% | -0.26 |
| **No Photos (Series, Issue, Year)** | 42.7% | – | 45.8% | +0.76 |

- **Image Signal** – The trained model beats the no-photo guess by 19.0 points (12.8 to 25.9). It reads condition, but adds nothing measurable to r3.
- **Over-Read** – All three combinations over-grade more books than r3 does. An over-grade raises the bid.
- **DINOv3 Against CLIP (Older Image Model)** – +1.6 points (-4.4 to +7.5), against the same +5.0 mark. Fail. The head and crops were developed on DINOv3, which favors it.
- **Limit** – 321 books can't rule out a gain of up to about 4 points from averaging.

## The Earlier 69.2%

A post-hoc run on 2026-11-30 scored the same model design at 69.2% on the same books. Its training books could share sellers and issues with the graded books. This run drops every training book with a known seller, cert, or issue in common, and scores 61.7%. The two training sets also differ in grade mix, so overlap may not explain the whole drop.

## Method

- **Graded Books** – The 330 dev, val, F01, and F02 books r3 graded. 321 have usable photos. None trained the model. The dev books trained the box finder (positions, not grades).
- **r3 Tuning** – 49 of the 321 are the sample r3 was chosen on. Without them, r3 and the average both score 72.1%.
- **Unknown Sellers** – 50 of the 330 graded books have no recorded seller, so seller overlap can't be ruled out for them. Without them, r3 scores 73.5% and the average 73.9%.
- **Not Blind** – The 2026-11-30 run had already shown +1.2 for the average.
- **Untouched** – The 50 test slabs (BUI-1447) were not read. No paid calls and no model-graded batches.

## What the 639 Lookups Would Settle

- **Cost** – 639 sold-comps.com calls, about a third of the 2,000 in one month's Starter plan. The last recorded balance was 1,881, on 2026-11-30. Today's balance was not read.
- **Settles** – How the trained model alone scores on about 350 to 480 new books (projection from 2026-11-30, pass mark 66%).
- **Does Not Settle** – Whether it helps r3. That needs r3 to grade the new books too, which costs model tokens.

## Recommendation

Skip the lookups and close BUI-1451 and BUI-1452. BUI-1447 would then have no trained model to score. Hsu Ken decides.

## Source

`slab-loop/` on the Mac Mini: `eval/2026-12-28-preregistration-combine.md` (77119e0), `tools/combine.py`, `eval/2026-12-28-combine.json` (4a792c5), `eval/2026-12-28-combine-clip.json`, and `STATUS.md` for the earlier runs.
