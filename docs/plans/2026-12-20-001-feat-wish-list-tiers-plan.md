# BUI-1497: Wish-List Tiers Design

Status: approved by Hsu Ken on 2026-12-22, with one 80% minimum for Must-Have and Want. Evidence: `docs/audit/2026-12-20-wish-list-tier-replay.md` and the tier sheet (https://claude.ai/artifact/UV4LGxDLCktHrbTg84xL2Q, revision 16).

## Problem

Every wish-list book gets the same bid rules. Your 2026-12-10 regret review found the losses you regret are the books you wanted more. A low-confidence FMV band cuts the bid to 0.60 or 0.70 x FMV high whatever the book, and that cut sat on 96 of the 150 reviewed losses.

## Tiers

Every wish-list book has one of three tiers. You reviewed them in the sheet on 2026-12-22.

| Tier | Books | What It Means | Bid Rule |
|---|---|---|---|
| **Must-Have** | 50 | Big, costly keys you would regret losing | Same as Want, shown first |
| **Want** | 182 | Mid-price keys, early Silver Age runs, artist runs | The higher of 0.80 x FMV high and today's bid |
| **Fill-In** | 718 | Run filler | Today's bid (0.60 to 0.80 x FMV high, or the median sale) |

The server held 1,014 entries. On 2026-12-22, 60 dropped or duplicate entries came off, which leaves 954. The other 4 are books already owned, tracked in `BUI-1539: Remove Seven Duplicate Uncanny X-Men Entries from the Wish List`.

## Tier Rules From Your Review

- **Must-Have Is Big Keys Only** – First appearances and #1s of major characters, at Silver Age key prices.
- **Hunt-List Status Is Not a Tier** – You moved ASM #134 to Fill-In and X-Men #96 and #108 to Want, all hunt-list books.
- **Keys Around $50 to $80 Raw Are Want** – Examples are Cap #100, Hulk #180, FF #12, and ASM #20.
- **Modern Run Issues Are Fill-In** – Unless they are a first appearance, such as Ultimate Fallout #4 (1st Miles Morales).
- **New Books Default to Fill-In** – A book added later is Fill-In until you set its tier.

## Bid Rules

Each rule sets the maximum bid. FMV high is the top of the fair-value range.

| Case | Fill-In (Today) | Must-Have and Want |
|---|---|---|
| Good price data (MEDIUM tier or better) | Median sale, up to FMV high | Median sale or 0.80 x high, whichever is higher |
| Thin price data, no photo grade | 0.80 x high | 0.80 x high |
| Thin price data, solid photo grade | 0.60 or 0.70 x high | 0.80 x high |
| Interpolated price (no direct sales) | 0.60 x high | 0.80 x high |
| Shaky photo grade (medium-low or low) | 0.60 or 0.70 x high | Same as Fill-In |

- **Must-Have Is About Attention, Not Price** – Hsu Ken is patient and waits for deals. Must-Have books sort first in the scans and `/comic:buy`.
- **Shaky Photo Grade Wins Over Tier** – The tier lifts a bid cut for thin price data. It never lifts a bid cut because the photos don't support the grade. The replay does not model this cut, so its results are optimistic.
- **Raw Books Only** – Certified slabs and CGC-proxy prices get no tier effect. Hunt-list ceilings apply to slabs, so they never meet a tier bid.
- **Stored FMV Never Changes** – The minimum applies to the bid shown for this run, not to the saved price.
- **No FMV** – Refused, ceiling-capped, and ledger-advisory rows get no tier effect.
- **Advice, Not a Rule** – `/comic:buy` shows the tier bid at the existing bid gate, such as `Must-Have: $X (default $Y)` when the two differ. You approve or override, as today.

## Evidence

The replay matched past losses to today's tiers by title, over 8 months. It excludes one modern Daredevil #1 loss that shares a name with the 1964 key. A loss "flips" when the tier bid beats the close plus one increment. That is an upper bound.

| Tier | Losses | Rule | Auctions Won | Won Above FMV Mid |
|---|---|---|---|---|
| Must-Have | 11 | 0.80 x high | 3 | 0 |
| Must-Have | 11 | 1.00 x high | 10 | 5 |
| Want | 107 | 0.80 x high | 26 | 3 |
| Want | 107 | 1.00 x high | 69 | 38 |

- **Why Not 1.00 for Must-Have** – Half of the extra wins cost more than fair value. Three of the 7 lost books came up again, and each later closed cheaper against fair value.
- **Why Keep a Minimum** – Batman #227 closed at 74% and 69% of fair value on thin price data. A deal like that should not be lost to the thin-data cut.

## Build

1. **Store** – Add an optional `tier` field (`must_have`, `want`, or `fill_in`) to `wish-list.json` items. The LOCG import no longer writes that file (BUI-208), so the field survives the sync, like the BUI-387 `year` stamp.
2. **Server** – Add `POST /api/comics/wish-list/tier` to set tiers in bulk, keyed by name, plus series when two entries share one. Names alone can collide: the list holds two entries named The Avengers #1 (1963 and 2018). Return `tier` from the wish-list and collection-check reads.
3. **Load** – Load the reviewed sheet's tiers once through the new endpoint.
4. **Pricing** – Add a `wish_tier` key to each `comic-fmv` batch row. Apply the minimum after the FMV is saved, and carry `wish_tier` and `default_max_bid` in `--brief`.
5. **Skills** – `/comic:buy` reads the tier from collection-check, passes it to `comic-fmv`, and shows it at the bid gate. `/comic:wishlist-add` takes an optional tier. The scan tools sort Must-Have first.
6. **Deploy** – Server first, then the clients, per the repo rule.

## Out of Scope

Tier-based digests, auto-tiering new books by key status, and any change to Fill-In bids.
