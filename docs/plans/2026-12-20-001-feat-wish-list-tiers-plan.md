# BUI-1497: Wish-List Tiers Design

Status: draft for Hsu Ken's approval. Evidence: `docs/audit/2026-12-20-wish-list-tier-replay.md` and the tier sheet (https://claude.ai/artifact/UV4LGxDLCktHrbTg84xL2Q, revision 15).

## Problem

Every wish-list book gets the same bid rules. Your 2026-12-10 regret review found the losses you regret are the books you wanted more. A low-confidence FMV band cuts the bid to 0.60 or 0.70 x FMV high whatever the book, and that cut sat on 96 of the 150 reviewed losses.

## Tiers

Every wish-list book has one of three tiers. You reviewed them in the sheet on 2026-12-22.

| Tier | Books | What It Means | Bid Rule |
|---|---|---|---|
| **Must-Have** | 50 | Big, costly keys you would regret losing | Bid FMV high |
| **Want** | 183 | Mid-price keys, early Silver Age runs, artist runs | Bid at least 0.80 x FMV high |
| **Fill-In** | 721 | Run filler | Today's rules, unchanged |

The server holds 1,014 entries. The other 60 are drops and duplicates, which leave in `BUI-1539: Remove Seven Duplicate Uncanny X-Men Entries from the Wish List`.

## Tier Rules From Your Review

- **Must-Have Is Big Keys Only** – First appearances and #1s of major characters, at Silver Age key prices.
- **Hunt-List Status Is Not a Tier** – You moved ASM #134 to Fill-In and X-Men #96 and #108 to Want, all hunt-list books.
- **Keys Around $50 to $80 Raw Are Want** – Examples are Cap #100, Hulk #180, FF #12, and ASM #20.
- **Modern Run Issues Are Fill-In** – Unless they are a first appearance, such as Ultimate Fallout #4 (1st Miles Morales).
- **New Books Default to Fill-In** – A book added later is Fill-In until you set its tier.

## Bid Rules

- **Must-Have** – The bid is FMV high. It skips the FMV-confidence haircut and the BUI-1219 median cap. The photo-grade haircut and the hunt-list ceiling still apply.
- **Want** – The bid is `max(today's bid, 0.80 x fmv_high)`, never above FMV high. It skips the FMV-confidence haircut only.
- **Fill-In** – No change.
- **No FMV** – Refused, ceiling-capped, and ledger-advisory rows get no tier effect.
- **Advice, Not a Rule** – `/comic:buy` shows the tier bid at the existing bid gate, such as `Must-Have: $X (default $Y)`. You approve or override, as today.

## Evidence

The replay matched past losses to today's tiers by title, over 8 months. It excludes one modern Daredevil #1 loss that shares a name with the 1964 key. A loss "flips" when the tier bid beats the close plus one increment. That is an upper bound.

| Tier | Losses | Rule | Books Won | Spend | Price vs. FMV Mid |
|---|---|---|---|---|---|
| Must-Have | 11 | 1.00 x high | 7 of 7 | $5,159 | 94% |
| Must-Have | 11 | 0.90 x high | 5 of 7 | $4,234 | 91% |
| Want | 107 | 0.80 x high | 25 | $1,905 | 84% |
| Want | 107 | 0.90 x high | 45 | $3,349 | 93% |

- **Why FMV High for Must-Have** – It wins every Must-Have book you lost, at 94% of fair value. A won book leaves the list, so this spend happens once.
- **Why 0.80 for Want** – It wins 25 books for about $240 a month at 84% of fair value. At 0.90 the price drifts to 93%.

## Build

1. **Store** – Add an optional `tier` field (`must_have`, `want`, or `fill_in`) to `wish-list.json` items. The LOCG import no longer writes that file (BUI-208), so the field survives the sync, like the BUI-387 `year` stamp.
2. **Server** – Add `POST /api/comics/wish-list/tier` to set tiers in bulk, keyed by name plus year or series. Names alone collide: the list holds two entries named The Avengers #1 (1963 and 2018). Return `tier` from the wish-list and collection-check reads.
3. **Load** – Load the reviewed sheet's tiers once through the new endpoint.
4. **Pricing** – Add a `--tier` input to `comic-fmv`. Apply the tier floor after `bid_factor`, stamp `tier_floor=<tier>` in the notes, and carry `tier` in `--brief`.
5. **Skills** – `/comic:buy` reads the tier from collection-check, passes it to `comic-fmv`, and shows it at the bid gate. `/comic:wishlist-add` takes an optional tier. The scan tools sort Must-Have first.
6. **Deploy** – Server first, then the clients, per the repo rule.

## Out of Scope

Tier-based digests, auto-tiering new books by key status, and any change to Fill-In bids.
