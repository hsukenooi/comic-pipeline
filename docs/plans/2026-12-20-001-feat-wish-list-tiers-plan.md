# BUI-1497: Wish-List Tiers Design

Status: draft for Hsu Ken's approval. Evidence: `docs/audit/2026-12-20-wish-list-tier-replay.md`.

## Problem

Every wish-list book gets the same bid rules. Your 2026-12-10 regret review found the losses you regret are the books you wanted more. A low-confidence FMV band cuts the bid to 0.60 or 0.70 x FMV high whatever the book, and that cut sat on 96 of the 150 reviewed losses.

## Decisions

- **Tiers** – Two: **Must-Have** and the default. Untiered books keep today's bids, so nothing changes until you tier a book. A third, lower tier has no evidence behind it, because you marked most losses as fine.
- **Bid Effect** – A Must-Have book bids at least 0.80 x FMV high: `max(today's bid, 0.80 x fmv_high)`, never above `fmv_high`. It skips the FMV-confidence haircut only. The photo-grade haircut stays, since it guards against a misread grade, not thin comps. Rows with no FMV (refused, ceiling-capped, ledger-advisory) get no tier effect.
- **Why 0.80** – The replay flips 128 of 537 past losses at 80% of fair value. At 0.90 the spend doubles and the price drifts to 92% of fair value.
- **Assignment** – You tier by issue or by issue range ("Invincible #1-12"), through one command. The wish list has 97 series and 993 issues. A whole-series rule would tier 122 Invincible issues at once, so ranges are the unit.
- **Hunt List** – A hunt-list book at or above its minimum grade counts as Must-Have, and its ceiling stays the cap. Below the minimum grade it gets the default rules. Only 4 of 22 hunt-list losses met the minimum grade.
- **Advice, Not a Rule** – `comic-fmv` computes the Must-Have bid, and `/comic:buy` shows it at the existing bid gate as `Must-Have: $X (default $Y)`. You approve or override, as today.

## Build

1. **Store** – Add an optional `tier: "must_have"` field to `wish-list.json` items. The LOCG import no longer writes that file (BUI-208), so the field survives the sync, like the BUI-387 `year` stamp.
2. **Server** – Add `POST /api/comics/wish-list/tier` to set or clear the tier by name or issue range. Return `tier` from the wish-list and collection-check reads.
3. **Pricing** – Add a `--tier` input to `comic-fmv`, and apply the floor after `bid_factor`. Stamp `tier_floor=must_have` in the notes and carry `tier` in `--brief`.
4. **Skills** – `/comic:buy` reads the tier from collection-check and passes it to `comic-fmv`. A new `/comic:wishlist-tier` sets tiers. The scan tools sort Must-Have first.
5. **Deploy** – Server first, then the clients, per the repo rule.

## Cost

At 0.80, about $106 a month if 10% of wish-list books are Must-Have, and about $1,060 a month if all of them were. The figures are bounds from the replay, not forecasts.

## Out of Scope

Tier-based digests, auto-tiering by key status, and any change to default-tier bids.
