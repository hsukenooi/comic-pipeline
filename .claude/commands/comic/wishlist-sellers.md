---
name: comic:wishlist-sellers
description: Discover eBay sellers holding two or more books from your wish list — combine-shipping candidates. Fans out a keyword search across the entire wish list, groups results by seller, and surfaces only sellers with ≥2 genuine un-owned unseen matches. Designed to run unattended on a recurring schedule.
---

# Comic Wishlist Sellers

Fan out a keyword search across every wish-list item, group the results by eBay seller, and surface only sellers holding **two or more** genuine, un-owned, unseen matches — so you can buy several books from one seller and save on combined shipping.

This is the **inverse of `/comic:seller-scan`**: instead of checking one known seller against your wish list, this skill *discovers* sellers (including unknown ones) by searching eBay at scale. It is designed to run **unattended on a recurring schedule**; wall-clock time is not the goal (a cold run is ~20+ min at eBay's pacing recommendation), but re-runs are cheap because search results are cached for 7 days and verified listings are cached indefinitely.

The skill is **read-only against your collection and wish list** — it writes only to the seen-tracking store and local caches.

## Prerequisites

**Resolve the comics server first.** The script fetches your wish list over HTTP from `COMICS_SERVER_URL` and hard-fails if it is unset or unreachable. It is a child process, so the variable must be exported into this shell — use the shared resolver (BUI-172), which honours a preset value or infers it from the Mac Mini / MacBook hostname:

```bash
source "$(git rev-parse --show-toplevel)/scripts/comics-server.sh"
comics_resolve_server || exit 1   # exports COMICS_SERVER_URL for wishlist-sellers below
```

**The `wishlist-sellers` console script must be on PATH.** After pulling this feature, re-run `./scripts/install.sh` to install it:

```bash
cd ~/Projects/comic-pipeline && ./scripts/install.sh
which wishlist-sellers   # should resolve
```

## Run the scan

**Installed console script** (after `./scripts/install.sh`):

```bash
wishlist-sellers                          # auction-only (default), human table
wishlist-sellers --json                   # compact JSON for programmatic use
wishlist-sellers --buying-options all     # include Buy It Now listings too
wishlist-sellers --buying-options bin     # Buy It Now only
```

**Dev form** (no install required):

```bash
cd ~/Projects/comic-pipeline/apps/ebay && uv run wishlist-sellers
# or
cd ~/Projects/comic-pipeline/apps/ebay && .venv/bin/python src/wishlist_sellers.py
```

Progress (item count, cache hit/miss, match counts, verify counts) prints to **stderr**. Suppress it if you want only the table:

```bash
wishlist-sellers 2>/dev/null
```

### `--buying-options` (default: `auction`)

Controls which eBay listing types are searched. The default is **auction-only** — this is intentional: auctions are time-pressured, so a seller holding two of your wish books in auctions is the highest-urgency combine-shipping opportunity.

| Flag value | eBay filter | When to use |
|---|---|---|
| `auction` (default) | `AUCTION` | Auction listings only — time-sensitive, highest priority |
| `bin` | `FIXED_PRICE` | Buy It Now only — low-urgency, can be purchased any time |
| `all` | `AUCTION\|FIXED_PRICE` | Both types — broadest scan, slowest to narrow to action items |

The cache is **namespaced by mode** — an auction-only run never reads or overwrites a mixed (`all`) cache, and vice versa. Running with `--buying-options all` after a default auction run will make fresh eBay calls for all items (the caches are separate).

**Environment flag** (rare — overrides the config file default):

```bash
wishlist-sellers --env production    # force the production eBay endpoint
wishlist-sellers --env sandbox       # force sandbox
```

### `--no-item-specifics` (default: item-specifics era filter ON)

For bare-title matches — listings with no parenthesized year and no "vol N" in the title — the script fetches the eBay item-specifics (Publication Year / Era) aspect via the Browse API and drops listings whose publication year falls outside the wish series' era (BUI-229). This catches modern-series false positives that the title-based gates cannot see.

Pass `--no-item-specifics` to skip this step (useful for bounded runs where you want to avoid the extra Browse API calls and prefer to let Haiku verify handle residual ambiguity).

### `--include-graded` (BUI-932, default off: raw listings only)

By default every CGC/CBCS-certified (slab) listing is dropped before matching. Pass `--include-graded` to surface them too:

```bash
wishlist-sellers --include-graded
```

A slab match row carries `certifier` (`cgc`/`cbcs`), `grade` (a float), `label_hint` (`universal`/`signature_series`/...), and `grade_source: "title"`, all parsed from the listing title alone — a raw match still carries these keys, all `null`. The Haiku verifier is told when a candidate is a slab so grading terminology in the title doesn't confuse its series/issue judgment.

**The first run with `--include-graded` on will surface your entire slab backlog across the whole wish list** — slabs were never recorded as seen before this flag existed, so the incremental seen-set (see "Only new finds by default" below) has nothing to suppress on that first pass. Expect a large batch of matches; subsequent runs behave normally (only new slab matches surface).

## Series and era filtering

The pipeline runs several deterministic gates to avoid surfacing the wrong volume of a long-running series (e.g. the 2022 Amazing Spider-Man relaunch when you want the 1963 original), before any Haiku call:

- **Parenthesized-year / vol N gate** — if a listing title contains a parenthesized year (e.g. "(2022)") or an explicit volume marker ("vol 2") that contradicts the wish series' era, the listing is dropped.
- **Reprint and digital-code reject** — facsimile editions, reprints, and digital-code-only listings are dropped unconditionally.
- **Item-specifics era filter** — for bare titles with no era signal, the Publication Year aspect is fetched and checked against the wish series' year range (see `--no-item-specifics` above).
- **Era hint to Haiku** — the verify prompt includes the wish series' decorated name (e.g. "The Amazing Spider-Man (1963 - 1998)") as a "Correct series:" line, so Haiku can reject vol/relaunch mismatches that the deterministic gates missed.

## Condition-defect gate (BUI-919/BUI-968/BUI-1496)

The pipeline's last gate — run on the final post-verify survivors, after the ≥2-per-seller gate above has already shrunk the set — is Hsu Ken's standing buy rule (2026-09-16): never carry a comic to purchase whose seller-disclosed condition text names **moisture damage**, **rust**, a **loose/detached staple**, **tape**, or a **missing piece** (the last two added by BUI-1496; edge chipping is not a missing piece), at any price or stated grade. A slab or title grade of 3.5 or lower is dropped too (`grade_floor`). `/comic:buy` Step 1.5 already enforces this on the identify table; BUI-968 extends the same rule here via the same shared helper `/comic:seller-scan` uses — see `seller-scan.md § Condition-defect gate` for the full rationale (one extra eBay call per survivor, disk-cached 7 days; drops are printed and never marked seen; a drop is a completed verdict so it never affects `incomplete`/exit code).

A seller can fall back below the ≥2 threshold here if one of its two matches is dropped — the ≥2 gate is re-applied one more time after this step, same as it is after the item-specifics era gate above.

## Only new finds by default

The script shares the **global seen set** (`/api/comics/seller-scan/seen`, keyed by `item_id`) with `/comic:seller-scan`. A listing that was surfaced by either tool — regardless of which seller it was grouped under — is recorded as seen and will not re-appear in future runs.

- A re-run on the same day shows only listings that appeared *after* the previous run.
- The seen set is stored on the comics server, so running from either the MacBook or the Mac Mini respects the same memory.
- There is no `--all` override (unlike `/comic:seller-scan`). The seen set is the primary incremental mechanism; clearing it is a server-side operation if you ever need a full reset.

Because new listings flow in continuously, a weekly scheduled run is typically enough to catch everything before auctions end.

## Output

The script emits a table grouped by seller. Each seller block lists its opaque seller ID, the total match count, and one row per matched listing:

```
Seller: a4k92xbp7... (3 matches)
  Wish Item                  Listing Title                            Price      Ends             URL
  ─────────────────────────────────────────────────────────────────────────────────────────────────────
  Amazing Spider-Man #129    AMAZING SPIDER-MAN 129 1ST PUNISHER …   $299.99    2026-07-03 …     https://www.ebay.com/itm/…
  Fantastic Four #48         FANTASTIC FOUR 48 VF SILVER SURFER …    $450.00    2026-07-04 …     https://www.ebay.com/itm/…
  X-Men #94                  X-MEN 94 BRONZE AGE KEY NM- …           $185.00    2026-07-05 …     https://www.ebay.com/itm/…

Seller: m9zr3pq1y... (2 matches)
  …
```

**eBay seller IDs are opaque** (US sellers since late 2025 — see R13 in the plan). The script groups by the stable immutable ID; to see a readable seller name or store, open any listing link and look at the seller profile. v1 does not resolve human-readable handles.

Progress counts (wish-list size, cache hits/misses, match counts before/after each filter stage, Haiku verify count, final seller count) all go to stderr so the stdout table stays clean for piping.

### `--json` output and exit codes (BUI-309)

For programmatic use, `--json` emits a single top-level **object** (never a bare array), mirroring `/comic:seller-scan`'s contract:

```json
{
  "incomplete": false,
  "sellers": [{"seller": "a4k92xbp7...", "matches": [{"wish_name": "...", "title": "...", "price": "...", "listing_url": "..."}]}],
  "dropped_candidates": [],
  "defect_dropped": []
}
```

- `incomplete` is `true` exactly when the run was **partial** — one or more candidates were never verified (claude CLI timeout / transport failure). Those listings appear in `dropped_candidates` (each carries its own `seller` key). They are deliberately **not** recorded as seen and **not** cached, so they resurface on the next run.
- `defect_dropped` (BUI-968, see § Condition-defect gate above) is a separate, FLAT list of `{item_id, title, wish_name, seller, condition_defects, reason}` — a completed rule verdict, not a failed verification, so it never sets `incomplete` or changes the exit code.
- The process **exit code** signals the same thing without parsing stdout:

| Exit | Meaning |
|---|---|
| `0` | Clean run |
| `3` | Partial run — some candidates never verified (`incomplete: true`) |
| `1` | Verifier globally down (missing/broken `claude` CLI) |

When run as a skill on a schedule, check the exit code: on **3**, tell the user the run was partial and the unverified books will be retried next run (no action needed — they self-heal); on **1**, the `claude` CLI needs attention before a re-run helps. See `docs/reference/wishlist-sellers-scheduling.md` for the cron/cloud-agent wiring.

When run as a skill, present the per-seller blocks clearly so the user can decide which seller to pursue for a combined purchase. Note the ending times so they can prioritize sellers whose auctions close soonest.

## Final step: record the heartbeat (BUI-624) — only on exit 0

**Run this only if `wishlist-sellers` exited `0`.** On exit **3** (partial) or exit **1** (verifier down), skip it entirely and say so in your report.

```bash
comics-api POST /api/heartbeat/wishlist-sellers
```

Why the guard is the whole point: this scan is unattended and its clean result is *silence*, so a run that stops happening looks exactly like a run that found nothing. The heartbeat is what tells those apart — but only if it means what it says. On exit 3 the un-verified books are precisely the ones that would silently stop surfacing, so pinging there would certify the failure mode as health. A zero-seller run that exited 0 **does** ping: "ran and found nothing" is a success, and distinguishing it from "did not run" is this heartbeat's entire job.

If `comics-api` itself fails here, the scan still succeeded — report the ping failure plainly (the watchdog at `comics-api GET /api/comics/health/heartbeats` will show `wishlist-sellers` going stale) and do not re-run the scan on account of it. Contract: `docs/reference/job-heartbeat-contract.md`.

## Scheduling and recurring runs

`/comic:wishlist-sellers` is designed to run on a **recurring schedule** — daily or weekly — and notify you when new multi-match sellers are found, or when a run is partial (exit 3 — some candidates never verified; see the exit-code table above). A clean empty result (exit 0, no sellers) is silent (three cache layers make steady-state runs near-free — search cache, verdict cache, seen-item filter). For setup instructions (`/schedule` cloud agent vs local cron) and the cache-cost breakdown, see `docs/reference/wishlist-sellers-scheduling.md`.

## After you find a seller

`/comic:wishlist-sellers` is **discovery only** — it does not place bids or snipes. When you find a seller worth pursuing:

1. Open one of their listing links to see the seller's storefront and confirm combined shipping is offered.
2. Pick the listings you want and pass their eBay URLs to `/comic:buy`. The buy workflow will identify each comic, check your collection, calculate FMV, and add snipes.

Run the listings from one seller sequentially through `/comic:buy` — Gixen sessions are stateful and parallel snipe-adds fail.

## Common mistakes

| Mistake | Fix |
|---|---|
| Wish-list books without an issue number never appear | Items like "Secret Wars HC" or "Watchmen TPB" have no `#N` in the name and are silently skipped by the matcher. This is by design — they are not searchable as individual issues. They will never surface here regardless of how many sellers carry them. |
| 409 from the collection-check endpoint | The collection was never imported on this server. Run the LOCG import flow (`/comic:collection-add`) before re-running — the script hard-fails on a 409 rather than treating ownership as "unknown" (that would surface books you already own). |
| First run seems to hang | A cold first run searches eBay for every matchable wish-list item (~685 items at ~2 s each = ~20 min). This is expected. Progress prints to stderr — run without `2>/dev/null` to watch the cache-fill. Subsequent runs are far faster. |
| Re-run shows no new sellers even though auctions changed | Check that the 7-day search cache has not expired and the seen-item filter is not hiding results from a prior run. To debug, confirm `COMICS_SERVER_URL` is set and check `~/.cache/wishlist-sellers/`. |

---

Plan: `docs/plans/2026-06-26-001-feat-multi-seller-wishlist-scan-plan.md` — BUI-221.
