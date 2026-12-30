---
name: comic:watchlist
description: Hand live watched eBay auctions to /comic:buy. Reads the eBay watchlist, hides auctions already decided in an earlier /comic:buy run, drops auctions that already have a snipe, separates auctions ending soon as likely too late, and passes the auctions you pick to /comic:buy. Never bids.
---

# Comic Watchlist

Turn the eBay watchlist into `/comic:buy` input without copying URLs by hand. This skill reads and filters. `/comic:buy` keeps its own identify, collection-check, FMV, and snipe gates.

## Input

Optional `--min-minutes <N>` (default 30). An auction ending within N minutes goes in the "likely too late" list. Gixen has no add cutoff, but identify, grade, and FMV take minutes.

Optional `--all` shows items an earlier `/comic:buy` run already decided (BUI-1253). Optional `--forget <item_id>` clears one item from the seen-store: run `ebay-watchlist --forget <item_id>`, report its output, and stop.

## Step 1: Read the watchlist

```bash
WATCH_ERR="$(mktemp)"
WATCH_JSON="$(ebay-watchlist --type auction --json 2>"$WATCH_ERR")"; rc=$?
```

Add `--all` to the command when the user passed `--all`.

`ebay-watchlist` is a console script (run `./scripts/install.sh` if it is not on PATH). It returns live auctions only, minus items recorded in the seen-store (`buy.md` Step 7 records them). Read the exit code before anything else:

- **0:** parse the JSON array. Each item has `item_id`, `title`, `listing_type`, `end_time`, `current_price`, `bid_count`, `seller`, and `url`. An empty array `[]` means the watchlist has no live auctions, and nothing else.
- **3:** stop. Tell the user to run `ebay-auth login`, then rerun this skill.
- **4 or 5:** stop and show the stderr message. Never treat a failure as an empty watchlist.
- **6:** stop and show the stderr message. The seen-store (`~/.config/ebay/watchlist-seen.json`, override `EBAY_WATCHLIST_SEEN_PATH`) is unreadable or corrupt. Never fall back to showing everything or to an empty store. Tell the user to fix or delete the file, then rerun this skill. `--all` does not bypass this stop.

On exit 0, stderr carries a `seen_hidden=N` line: the count of watched items hidden because an earlier run decided them. Read `$WATCH_ERR` for N. With `--all`, each item instead carries a `seen` field (`{outcome, date}` or `null`).

## Step 2: Drop auctions that already have a snipe

```bash
SNIPES_JSON="$(gixen list --json)" || { echo "gixen list failed; NOT showing un-deduped items." >&2; exit 1; }
```

If `gixen list` fails or returns unparseable JSON, stop and report the error. Showing un-deduped items risks a duplicate snipe. A genuine "no snipes" result is `[]` with exit 0.

Drop every watched item whose `item_id` equals the `item_id` of any row in `SNIPES_JSON`. Compare as strings. The snipes list excludes tombstoned (`REMOVED`/`PURGED`) rows, so a cancelled snipe correctly reappears here. Report how many you dropped.

## Step 3: Split by time left

Compute minutes to `end_time` from the current UTC time. Drop any item whose end time has already passed.

- **Candidates:** more than `--min-minutes` left.
- **Likely too late:** `--min-minutes` or fewer left.

## Step 4: Show the lists

Lead with the counts: watched, seen-hidden (from `seen_hidden=N`, shown as its own count and never folded into the others), already sniped, candidates, likely too late. Then show each list as a table sorted by end time, soonest first, with columns `#`, Title, Ends, Current Price, Bids, Seller, and Link (`url`). Number rows continuously across both lists so the user can pick by number.

With `--all`, mark each row whose `seen` is non-null with its outcome and date.

If there are no candidates and no flagged auctions, say so and stop.

## Step 5: Hand off to /comic:buy

Ask which rows to buy. Candidates are offered by default. A likely-too-late row goes forward only if the user names it.

Read `buy.md` and follow it, passing each chosen `url` as the Step 1 input (see `buy.md` Step 1). The watchlist data is an `item_id` source only. `/comic:buy` fetches each listing fresh, so never carry forward the title, price, bid count, or end time shown here (the BUI-572 staleness trap).

Pass `buy.md` each chosen row's `item_id` too: `buy.md` Step 7 records the outcome per item_id after the user decides at its gate (BUI-1253). Record only there, never at listing time and never for rows the user did not pick.

Identify flags non-comics. The watchlist holds novels and other items. Drop any row identify flags as a non-comic before pricing, and tell the user which rows you dropped. Those drops are recorded as `non_comic` in `buy.md` Step 7.

## Watchlist Sniper (BUI-1340, BUI-1558)

Watchlist Sniper (`comic-autosnipe`, `apps/ebay/src/autosnipe.py`) runs this flow unattended from the ~/.claude nightly routine, with every `/comic:buy` gate replaced by a fixed skip rule. Its report, in the 7:30 AM Comics report, lists each new snipe (book, max bid, end time) and, under "Needs You", each skip with a plain reason and the next step. A skip is reported once, and again only when its reason or current bid changes (`~/.local/state/comic-autosnipe/skips.json`, forgotten when the auction ends; a dry run never writes it). A night with nothing new says so in one line, or writes an empty message with `--quiet-ok`. It records only `sniped`, owned and defect `skipped`, `over_cap`, and trading-card `non_comic` outcomes, so a book it skipped for an uncertain reason still shows here. `AUTOSNIPE_DRY_RUN=1` in `~/.config/comic-autosnipe/env` keeps it from adding snipes. It keeps each photo-grade verdict by item ID until the auction ends, so a book is graded once (again only when the graders check for a new defect), and it grades at most `AUTOSNIPE_GRADE_MAX` (default 5) new books a run (BUI-1350).

**To drop one watched item for good,** run this on the Mac Mini, where the nightly run reads the list:

```bash
ebay-watchlist --record ITEM_ID --outcome skipped   # never priced, sniped, or reported again
ebay-watchlist --forget ITEM_ID                     # undo
```

It works during a run too, up to the moment the snipes are added. It does not cancel a snipe already on Gixen: use `gixen remove ITEM_ID` for that.

## Rules

- **Never bid, snipe, or buy.** `/comic:buy` owns every gate and the user approves each snipe there.
- **A failed read is never an empty list.** Exit 3, 4, 5, or 6 from `ebay-watchlist`, or any `gixen list` failure, stops the skill.
- **Do not skip `/comic:buy` gates** because an item came from the watchlist.
