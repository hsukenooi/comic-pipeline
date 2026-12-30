---
name: comic:seller-scan
description: Scan an eBay seller's active listings and surface any that match your wish-list. Use when you want to check if a specific seller has comics you're looking for.
---

# Comic Seller Scan

Fetch all active listings from an eBay seller and fuzzy-match them against the wish-list on the comics server. Outputs a match table you can feed directly into `/comic:buy`.

## Input

A store name, a username URL, or a raw login username. **An eBay store name is
not the same as the seller's login username** — the Browse API only filters by
login username, so store names are resolved through an alias map committed in
the repo at `apps/ebay/src/seller_aliases.json` (BUI-68). It ships with the
code, so there's nothing to set up per machine; `--add-alias` edits this
tracked file, so commit it after adding a new seller.

- `beatlebluecat` — bare name; resolved via the alias map (seeded names map to themselves)
- `https://www.ebay.com/usr/<username>` — trusted login username
- `https://www.ebay.com/sch/i.html?_ssn=<username>` — the `_ssn` value is the login username
- `tunerscomics --username tuners_comics_2011` — pass a known username directly (one-off)
- `tunerscomics --add-alias tuners_comics_2011` — register the username, then scan

**Finding a seller's username:** open one of their listings, click **"See other
items"**, and copy the `_ssn=` value from the resulting URL — that's the login
username the filter needs. (The public `/str/<slug>` store URL is *not*
guaranteed to be the username.)

If you scan an unknown store name, the run aborts with these instructions rather
than silently returning every seller's listings (in a multi-seller batch, only
that seller's slot is affected — see "Scanning multiple / known sellers" below).

**Multiple sellers:** pass 2+ of the above as separate positional args to scan
them all in one invocation (BUI-298) — see "Scanning multiple / known sellers".

## Run the scan

```bash
seller-scan <seller-username-or-url>
```

`seller-scan` is the installed console script (run `./scripts/install.sh` if it
is not on PATH). For JSON output (useful for piping to `/comic:buy`):
```bash
seller-scan <seller> --json
```

**Scan multiple sellers in ONE invocation** (BUI-298) — pass them all as
positional args to a single call. This fetches the wish list + OAuth token
ONCE and loops internally, instead of redoing both per seller:

```bash
seller-scan <seller1> <seller2> <seller3> --json
```

`--username`/`--add-alias` only make sense for exactly one seller (they'd be
ambiguous across a batch) — the script refuses (exit 2) if you pass either
alongside 2+ sellers.

## Scanning multiple / known sellers (BUI-298)

When the user asks to scan several sellers, or to scan "all known sellers", pass **every** seller as a positional arg to **one** `seller-scan` invocation in a **single Bash tool call** — do **not** spawn an `Agent` subagent per seller. (Rationale for why a subagent-per-seller fan-out is both wasteful and unreliable: `docs/solutions/workflow-issues/seller-scan-verification-batching-seen-tracking-rationale.md`.)

- Pull the store names straight from `apps/ebay/src/seller_aliases.json`'s
  keys when the user says "scan all known sellers."

```bash
seller-scan beatlebluecat blissard comichunterlv comics4less davesvintagecomics \
  hodagent ka-761233 punkscrapscomics tunerscomics --json
```

## Only-new-matches by default (BUI-113)

By default the scan **hides wish-list matches it has already surfaced in a prior
run**, so a repeat scan shows only listings you haven't seen before. The seen
set is owned by the comics server (`/api/comics/seller-scan/seen`), so the
MacBook and Mac Mini share one memory — scanning the same seller from either
machine won't re-surface the same matches.

- Only the genuine **matches** are recorded as seen (a handful of item_ids per
  run, not every listing).
- `--show-seen` shows every match again, including already-seen ones (it
  still records newly-surfaced matches — `--show-seen` means "show me
  everything," not "forget"). It does **not** touch the rejected-candidate
  cache.
- `--no-reject-cache` (BUI-317) bypasses the 14-day rejected-candidate cache,
  force-re-verifying every candidate — use it to recheck a seller when you
  think a past rejection was wrong. It does **not** show already-seen
  matches.
- `--all` (BUI-542: kept as a combined alias) does **both** at once —
  equivalent to `--show-seen --no-reject-cache`.
- `--forget` (BUI-542, single-seller only): before scanning, **permanently**
  removes this seller's seen entries server-side, so previously-surfaced
  matches resurface — in this run too, not just the next one. Use it to
  recover a run whose output you lost (truncated `tail`, a dropped pipe, a
  crashed client) without paying the full re-verify cost of `--no-reject-cache`.
  Unlike `--show-seen`, which only *displays* seen matches without touching
  the seen-set, `--forget` actually clears it — a one-time reset, not a
  per-run display option. It does not touch the rejected-candidate cache.

```bash
seller-scan <seller>                    # only new matches
seller-scan <seller> --show-seen        # every match, cache still active
seller-scan <seller> --no-reject-cache  # only new matches, force re-verify
seller-scan <seller> --all              # every match, force re-verify
seller-scan <seller> --forget           # clear this seller's seen-set, then scan
```

Seen-tracking is **best-effort**: if the comics server is unreachable, the scan warns and shows all matches rather than aborting. This is deliberately the opposite of the **wish-list fetch below, which hard-fails** — see `docs/solutions/workflow-issues/seller-scan-verification-batching-seen-tracking-rationale.md` for why each side made the opposite choice. `--forget` follows the same best-effort posture (a failed removal just means already-seen matches stay hidden as before), but — since it's an explicit action rather than an automatic side effect — reports success or failure to stderr either way.

## Surfacing graded (slab) listings (BUI-932)

By default every CGC/CBCS-certified listing is skipped — the scan is raw
(ungraded) only unless you opt in:

```bash
seller-scan <seller> --include-graded
```

With the flag, a matched slab's row carries `certifier` (`cgc`/`cbcs`),
`grade` (a float), `label_hint` (`universal`/`signature_series`/...), and
`grade_source: "title"` — all parsed from the listing title alone (no
item-specifics fetch). A raw match still carries these keys, all `null`.
The Haiku verifier is told when a candidate is a slab so it isn't thrown
by grading terminology in the title.

**The first run with `--include-graded` on will surface your entire slab
backlog** for every seller you've already scanned — slabs were never
recorded as seen before this flag existed, so nothing about them is in the
seen-set yet. Expect a large batch of matches on that first run; subsequent
runs behave normally (only new slab matches surface).

## Output

**If this skill is running as a dispatched sub-agent** (rather than inline in
the caller's own context), return this output, the human-readable table or the
`--json` object, as your final message. If you have a `SendMessage` tool, also
send it to the dispatching agent: a named teammate's plain text may not reach
the caller (BUI-569).

**Human-readable (default):**
```
Listing Title                             Wish List Item               Price      Ends          URL
--------------------------------------------------------------------------------------------------------
AMAZING SPIDER-MAN #300 NM Marvel 1988…  Amazing Spider-Man #300      $299.99    2026-05-28…   https://www.ebay.com/itm/…
FANTASTIC FOUR #48 VF+ Silver Surfer …   Fantastic Four #48           $450.00    2026-05-29…   https://www.ebay.com/itm/…
```

With 2+ sellers, each gets an `=== <seller> (<username>) ===` header before
its table. A single-seller run prints the same bare table as always (no
forced header).

Progress info (listing count, match count) prints to stderr. Redirect to suppress:
```bash
seller-scan <seller> 2>/dev/null
```

**`--json` (BUI-298 — always a top-level object, never a bare array):**
```json
{
  "incomplete": false,
  "sellers": [
    {
      "seller": "comics4less",
      "username": "comics4less",
      "matches": [ { "title": "...", "wish_name": "...", "item_id": "...", "...": "..." } ],
      "dropped_candidates": [],
      "filtered": [ { "item_id": "...", "title": "...", "wish_name": "...", "reason": "..." } ],
      "defect_dropped": [ { "item_id": "...", "title": "...", "wish_name": "...", "seller": "comics4less", "condition_defects": [ { "code": "...", "phrase": "...", "source": "..." } ], "reason": "..." } ],
      "skipped_cached_candidates": 0,
      "incomplete": false,
      "error": null,
      "crashed": false
    }
  ]
}
```

`sellers[*].skipped_cached_candidates` (BUI-317) counts candidates skipped entirely — no Claude CLI call — because that exact (listing, wish) pair was already rejected within the last 14 days. Always `0` when `--no-reject-cache` or `--all` is passed (either bypasses the cache; `--show-seen` alone does NOT zero this out). See `docs/solutions/workflow-issues/seller-scan-verification-batching-seen-tracking-rationale.md` for why a nonzero count here is expected/healthy rather than a problem.

`sellers[*].defect_dropped` carries the condition-defect rule's drops inline (BUI-968) — see § Condition-defect gate below for the shape and why it never affects `incomplete`/exit code.

**Parse exit-code-first, then drill in:**

| Exit code | Meaning | What to do |
|---|---|---|
| `0` | Every seller scanned cleanly | Read `sellers[*].matches` as usual |
| `1` | **Global verifier failure** — the `claude` CLI is missing/unauthenticated, or every chunk failed transport. The run is truncated: the failing seller's slot has `error: "claude verifier globally unavailable ..."`, sellers after it were not attempted | Fix the `claude` CLI/auth and re-run the whole batch |
| `2` | At least one seller couldn't be resolved/fetched (unknown seller name, listing-fetch transport error), but none was incomplete or crashed | Check each `sellers[*].error` — sellers with `error: null` still have usable `matches`. This is a normal, expected failure (stale alias, transient eBay hiccup), not a bug |
| `3` | At least one seller was **incomplete** (`sellers[*].incomplete: true`, top-level `incomplete: true`) — some candidates for that seller were NEVER verified | Surface the `INCOMPLETE` stderr banner; re-run to pick up the never-verified candidates (they were NOT marked seen, so they'll resurface) |
| `4` | At least one seller's **worker crashed mid-scan** (BUI-324; `sellers[*].crashed: true`, `error` starts with `"seller scan crashed: ..."` and carries the exception repr) — the batch still completed for every other seller | This is an unexpected bug isolated to that seller, not a resolvable input problem — worth filing/investigating. The rest of the batch's results are intact and still worth acting on |
| `2` (usage) | An **argparse usage error** (e.g. `--username`/`--add-alias` with 2+ sellers) — the message goes to **stderr** and **no JSON is emitted** | Fix the invocation and re-run |

Priority when a batch hits several conditions: **1 > 3 > 4 > 2 > 0** (verifier-down
is most severe; incomplete beats a crash, which beats a bare resolvable seller
error).

**Exit `2` is overloaded** — a per-seller resolve/fetch error emits the full
`--json` object (with that seller's `error` populated), whereas an argparse
usage error exits `2` with **nothing on stdout**. So parse exit-code-first,
but on a `2` also check whether stdout is a parseable object: object → seller
error(s); empty → usage error (read stderr).

`sellers[*].filtered` carries the "Filtered N false positive(s)" reasons
inline (BUI-298) — no need to scrape stderr for them under `--json`.

## Verification is already done inside the script (BUI-149)

**`seller-scan` already guards the seller-scan → `/comic:buy` seam itself — do not run a second verifier from the skill.** Before emitting anything, it runs an internal Claude (haiku) pass over **every** candidate and keeps only the genuine matches, so the rows in the table/JSON are already post-verified. A `general-purpose` subagent here would just re-verify an already-verified set.

**No silent drops:** rejected candidates are printed to stderr as `Filtered N likely false positive(s)` (one-line reason each) and returned inline per-seller in `--json` as `sellers[*].filtered` (`{item_id, title, wish_name, reason}`) — surface this to the user alongside the match table so they can override a wrong rejection. Run without `2>/dev/null` so you see the stderr version too.

A candidate that was **never verified** (timeout/transport failure) is not the same as a model rejection — see exit code `3` in the Output section above. Every surfaced match clears the `match_score ≥ 0.65` floor (see *Matching algorithm* below); the 0.65–0.69 band is borderline and worth a user's eyeball even though Claude already passed it.

Full rationale for why a second verifier is redundant, and why false positives leak at this specific seam: `docs/solutions/workflow-issues/seller-scan-verification-batching-seen-tracking-rationale.md`.

## Volume check (BUI-1621)

A listing is dropped when it clearly belongs to another volume: the title states a publication year ("Marvel 2018", "Comic 1984") or masthead ("Marvel Super-Heroes Secret Wars") that does not fit the wish-list row, or names a modern cover artist's variant for a pre-1990 wish. When the title does not settle the year, the scan reads eBay's Publication Year (one cached call) and drops a clear conflict. Those drops appear in `sellers[*].filtered` with the reason.

**Some issue numbers settle it.** Only one volume of Amazing Spider-Man, Avengers, Daredevil, Fantastic Four and Strange Tales reached certain numbers, so those get no note (BUI-1625). Relaunches from #500 up are not covered.

**Unclear is kept, with a note.** Each match carries `volume_note`, also the table's Note column: `null` when the year is confirmed, else a line such as `year not confirmed: listing gives none, wish is 1963`. Show the note next to the match so the user can look at the cover before bidding.

## Condition-defect gate (BUI-919/BUI-968/BUI-1496)

Hsu Ken's standing buy rule (2026-09-16): never carry a comic to purchase whose seller-disclosed condition text names **moisture damage**, **rust**, or a **loose/detached staple** — at any price and any stated grade. BUI-1496 (2026-12-10) adds **tape** and a **missing piece** (edge chipping is not one), and a **grade floor**: a slab grade, or a grade in the title, of 3.5 or lower is dropped as `grade_floor`. A title with no grade is kept. A **serious spine roll** is dropped too (2026-12-30); a slight or moderate one is not. `/comic:buy` Step 1.5 already enforces this on the identify table; BUI-968 extends the same rule here so a defective listing never reaches `/comic:buy` in the first place.

The gate runs on the **final verified matches only** (after the Claude pass above) — one extra eBay call per match to fetch the seller's condition text (disk-cached 7 days, so a repeat scan of the same listing costs nothing), scanned along with the title by the same classifier Step 1.5 uses (`apps/ebay/src/condition_defects.py`). A match naming a defect never reaches `matches`.

**No silent drops here either:** every drop prints to stderr as `Dropped N listing(s) on the condition-defect rule (BUI-919):`, one line per drop naming the listing, the wish item, and the seller's own phrase — and is returned inline per-seller in `--json` as `sellers[*].defect_dropped`. Present it to the user alongside the match table, the same way `filtered` is presented above. **The rule itself is not negotiable, but a misread of the text is** — a title-sourced `rust` hit on a character or story name reads very differently from a `condition_description` note reading "rusty staple" (each entry's `condition_defects[*].source` says which).

A dropped listing is **never marked seen** — like a never-verified candidate, it resurfaces on every re-scan so it stays visible if the seller edits the listing or the drop turns out to be a misread. It does **not** count toward `incomplete` or the exit code: it's a completed verdict, not a failed verification.

A store's general grading policy ("grades take into account defects such as chips, tears, water damage") is not a finding (BUI-1621). A defect stated about the copy itself still drops it, even beside a boilerplate line saying the staples are attached.

Plain "staining", "foxing", and "tanning" are **not** triggers, and neither is a spine split — those are `/comic:grade` calls. Most listings carry no seller-written condition note at all, so a blank/absent `defect_dropped` entry is not proof a listing is clean; the classifier also scans the title and the full item description (BUI-1471), but structural damage visible only in photos is still a job for `/comic:grade`.

## Feed matches into /comic:buy

Copy the eBay URLs from the URL column (MATCH rows) and pass them to `/comic:buy`. The buy workflow will identify, check your collection, calculate FMV, and add snipes.

**Or skip the copy step (BUI-576):** `/comic:buy` Step 1 also accepts the raw `--json` blob directly — pass `sellers[*].matches` and it pulls the `item_id`s itself, still fetching each listing fresh (no reuse of this scan's title/price/end-time — see buy.md Step 4 for the data-age rule that governs freshness downstream).

## Matching algorithm

- Fetches up to 1000 seller listings (override with `--max-results N`)
- Parses each wish list item `name` (e.g., "Amazing Spider-Man #300") into series + issue number
- Matches when: issue number appears in the listing title AND ≥50% of series name tokens match
- Emits a match only when the score is **≥ 0.65** (the floor in `seller_scan.py`); anything below 0.65 is discarded and never surfaced. Scores close to 1.0 are exact series matches; the 0.65–0.69 band is borderline. (A "0.5" score is never emitted — it's below the floor.)

## Troubleshooting

Exit-code-specific failure modes (usage errors, INCOMPLETE/exit 3, worker crashes/exit 4) are the Output section's exit-code table above — that table is the single source for those. Remaining issues not tied to a specific exit code:

| Issue | Fix |
|---|---|
| `unknown seller '<name>'` (exit 2) | The store name isn't in your alias map. Find the username (`_ssn=` in the seller's "See other items" URL) and re-run with `--add-alias <username>` |
| eBay rejected the seller filter | The resolved username isn't a valid eBay login username — re-check the `_ssn=` value and update the alias |
| `Dropped N listing(s) from other sellers` | Safety net fired: eBay returned foreign sellers and they were filtered out. Usually means the alias points at the wrong/stale username |
| 0 listings fetched | Seller may have no active auction listings; check their eBay page |
| Expected a match but got nothing new | It was already surfaced in a prior scan and hidden by default. Re-run with `--show-seen` (or `--all`) to see every match without changing the seen-set, or `--forget` if the earlier run's output was lost and you want those matches to permanently resurface (BUI-542) |
| `could not fetch/record/forget seen item IDs` warning | Best-effort seen-tracking couldn't reach the server, so the scan showed all matches (safe fallback) or `--forget` didn't remove anything. Check `$COMICS_SERVER_URL` is reachable if you want only-new filtering (or `--forget`) back |
| Wish list empty | seller-scan fetches the wish-list from the comics server (`GET /api/comics/wish-list`), not a local `locg` call. Check `curl -sf "$COMICS_SERVER_URL/api/comics/wish-list"` returns items; if empty, run the LOCG import flow |
| `COMICS_SERVER_URL is not set` | The wish-list fetch **hard-fails** without it (apps/ebay can't import locg, so it must reach the server over HTTP). Set `COMICS_SERVER_URL` (MacBook → `http://mac-mini.tail9b7fa5.ts.net:8080`) and re-run |
| Rate limit error | Re-run after a few seconds; the Browse API allows retries |

For false-positive filtering, see "Verification is already done inside the script" above.
