---
name: comic:collection-add
description: Record won Gixen auctions into the collection on the comics server, then export a CSV ready to upload to LOCG. No Playwright, no LOCG network access required.
---

# Comic Collection Add

Record won Gixen auctions into the collection on the comics server (on the Mac
Mini; BUI-87) in one batch, then export a CSV for LOCG upload. The server is the single source of
truth across machines, so a win recorded here is visible on the other machine
immediately — no git round-trip (R8). No Playwright, no live LOCG session needed.

**Scheduled half (BUI-1267):** every 3 days `gixen record-wins` (launchd,
alongside `ebay-shipped --auto-submit`) runs Steps 1 and 3 with no resolved
reviews and no CSV. An attended run mostly resolves `needs_review` rows it
left unseen; Step 1 still finds any wins the job has not reached yet.

**Gixen CLI:** `gixen` (a uv-installed console script on PATH; run `./scripts/install.sh` if not found).

**Every bash block below that needs a scratch dir re-sources
`scripts/comics-server.sh` and calls `comics_scratch_dir` itself (BUI-430)** —
each `## Step` is a separate bash block with no shared shell state; don't
skip this because an earlier step already ran it (BUI-352). Server calls
themselves route through `comics-api` (BUI-510), which resolves + health-gates
+ calls in one shot per invocation, so they carry no such dependency. Full
history behind every inline warning in this skill:
`docs/solutions/best-practices/collection-add-record-win-tail-rationale-2026-07-19.md`.

## Step 0: Resolve the server + bootstrap guard

```bash
comics-api GET /health >/dev/null
```

**If that fails:** STOP — do not record wins against an unreachable
server.

Then read collection status:

```bash
comics-api GET /api/comics/collection/status
```

**If `last_full_import` is null:** Stop immediately with:
> Collection empty on the server — run a full LOCG import before recording wins.

## Step 1: Build the new-wins payload (`gixen record-win-prep`)

`gixen record-win-prep` (BUI-353) owns the ENDED+WON filter, BUI-121 seen-set
dedup, and `comic-identify --batch` join in one tested place — don't
re-derive this by hand (rationale doc has the incident this replaced):

```bash
source "$(git rev-parse --show-toplevel)/scripts/comics-server.sh"
comics_resolve_server || exit 1
SCRATCH="$(comics_scratch_dir)" || exit 1
gixen record-win-prep --output "$SCRATCH/prep.json" \
  || { echo "record-win-prep FAILED — see message above. STOP."; exit 1; }
python3 -c "import json; d=json.load(open('$SCRATCH/prep.json')); \
  print(json.dumps({k: d[k] for k in ['total_ended_won','new_win_count'] } | {'wins_ready': len(d['wins']), 'needs_review': len(d['needs_review'])}))"
```

Writes `$SCRATCH/prep.json` in this shape (`needs_review` rows carry
`title`/`current_bid`/`end_date_iso`/`reason`/`identity` instead of
`identify_data` — see Step 2):

```json
{
  "wins": [
    {"item_id": "318318338906", "current_bid": "222.50 USD",
     "end_date_iso": "2026-05-24T18:14:48+00:00",
     "identify_data": {"series": "Ghost Rider", "issue": "1", "year": 1973, "variant_text": "Newsstand"}}
  ],
  "needs_review": [],
  "total_ended_won": 9,
  "new_win_count": 2
}
```

**`total_ended_won` vs `new_win_count`** — the counter you check decides which
message to print:
- `total_ended_won == 0`: print "No won auctions to add." and stop (no ended+won snipes exist at all).
- `new_win_count == 0` (but `total_ended_won > 0`): print "All won auctions already processed. Nothing new to record." and stop (skip Steps 2–5) — everything ended+won was already recorded in a prior run.
- Otherwise: continue to Step 2.

**If `record-win-prep` exits non-zero, STOP** — do not process wins without a
real seen-set. It only falls back to an empty seen-set on a genuine 5xx
(BUI-34's already-owned dedup is the safety net there); any connectivity
failure or other unexpected status is a hard stop (BUI-352).

> **Called from another caller that already identified the comics** (e.g. a
> future `/comic:buy` integration): skip this step and hand-build
> `{"wins": [...]}` yourself in the shape above.

## Step 2: Resolve `needs_review` entries (BUI-354, BUI-422, BUI-475)

`needs_review` is the **only** gate. An entry lands here when
`comic-identify` returned a null `series`/`issue`, an `"error"`, a lot with
empty/unparseable `constituent_issues`, **or** a null `year` — unconditionally,
regardless of price (`REASON_MISSING_YEAR`, BUI-422/BUI-475: a win's era
can't be confirmed without a year, and vintage no-year titles are
disproportionately prone to a downstream volume mis-resolution). A null-year
lot is era-checked per issue (BUI-1384): it records when every issue
confirms, and otherwise the whole lot holds with `era_unconfirmed_issues`
naming the rest. A commit with two books on one item ID and issue returns
a 200 with `held_item_ids` and `self_collision_titles` (BUI-1387): it records
only the first book of the colliding item and leaves that item unseen. Every
other item in the commit is recorded and marked seen. Stop and report the held
item to the user: a plain re-run can overwrite the first book. There is
deliberately no price threshold and no confidence threshold —
`comic-identify`'s baseline confidence (0.5) would fire on nearly every real
title (BUI-354; the rationale doc has the full story of both).

Resolve the same scratch dir Step 1 used:

```bash
source "$(git rev-parse --show-toplevel)/scripts/comics-server.sh"
comics_scratch_dir
```

If that dir's `prep.json`'s `needs_review` array is non-empty, ask the user
for `series`/`issue` per item (its `title`/`current_bid`/`identity` are
included, so no need to re-fetch the snipe list). Build each resolved entry
in Step 1's `wins` shape (reuse `item_id`/`current_bid`/`end_date_iso` from
the `needs_review` row, add the user-supplied `identify_data`) and write the
full list to `<scratch-dir>/resolved_reviews.json` as `{"wins": [...]}`.
**For a lot or set, write one entry per issue, each with the full price
paid.** The server splits it across the entries that share an `item_id` and
price, to the cent (BUI-1616); do not divide it yourself. If you submit only
some of a lot's issues, add `"lot_issues": ["1", "2", ...]` naming all of them.
**Always write the file, even if empty** (`{"wins": []}`) — Step 3 expects
it to exist. **If the `needs_review` row also carries `grade`/`certifier`/
`cert_number` (BUI-927), reuse those on the resolved entry too** — a
certified win that needed manual series/issue resolution still records as
slabbed, not raw, once resolved.

## Step 2b: Purchases made outside Gixen (BUI-1415)

`ebay-purchases-pull` records every eBay order line item (Buy It Now, Best
Offer, and auctions bid by hand) in the purchase record. List the ones not
yet in the collection:

```bash
comics-api GET '/api/comics/purchases?collection_status=pending'
```

**A second cover of an issue already owned (BUI-1615):** recording skips it as
already owned unless its entry says otherwise. When the user confirms they own
both covers, add `"separate_cover": true` to the entry, plus the cover in
`identify_data.variant_text` (such as `"Cover A"`). This works only in
`resolved_reviews.json`; the server ignores it on Step 1's `wins`. Never set it
from listing text alone. If the owned row already has the title this cover
would get, the item comes back in `held_item_ids`: ask the user for the cover's
name and send it again.

Snipe wins read as `snipe_win` and come through Step 1, so they are not in
this list. Cancelled purchases (`cancelled: true`) are excluded from the
pending filter and are never recorded: the book never arrived. If you list
rows another way, show the `cancelled` flag and skip those. Show each pending purchase's `item_id`, `title`, `seller`, and
`total` to the user. **Never record one from its eBay title alone:** a wrong
identity, or an owned book that is still wish-listed, is the BUI-122
data-loss trigger. For each one the user confirms is a comic to keep, get
`series`/`issue`/`year` from the user (or `comic-identify` on the listing,
confirmed by the user) and append it to `resolved_reviews.json` in Step 1's
`wins` shape: `item_id`, `current_bid` as `"<price> USD"`, `end_date_iso` as
the purchase's `purchased_at`, plus `identify_data` and any slab
`grade`/`certifier`/`cert_number`. If separate order lines share one `item_id`
and price, each book was bought on its own: give each entry `lot_issues` with
only its own issue, so the price is not split. Step 3 records it and marks the item id
seen, which flips its `collection_status` to `recorded`.

For a purchase that is not a comic to record (supplies, a book you resold),
mark it so it stops appearing:

```bash
comics-api POST '/api/comics/purchases/{order_line_item_id}/collection-status' \
  -H 'Content-Type: application/json' -d '{"status": "skipped"}'
```

## Step 3: Record + mark-seen + status (one call, BUI-428)

One atomic endpoint (BUI-428) merges `wins`+`resolved_reviews`, records,
marks seen exactly what it committed, and refreshes status — replacing three
hand-glued calls that used to drift from each other (rationale doc has the
history). Pass the two arrays **separately** — do not merge them yourself:

**Expected duration — a multi-minute wait here is normal, not a hang
(BUI-472).** `cmd_collection_record_win` paces Metron traffic to 20 req/min
(BUI-465) and spends up to 3 requests per win (series resolve, issue-in-series,
issue detail), so the worst case is **~9s per win plus up to 3 × 60s
transient-trip cooldowns** — about 9 minutes for 40 wins. Same-series runs
reuse the series resolve (BUI-473) and finish faster, but size the timeout on
the worst case.

The server side cannot stall on this — the blocking call runs off the event
loop via `asyncio.to_thread` (BUI-428) — so the only real risk is the
**calling harness's own Bash-invocation timeout** (the `curl` below has no
`--max-time` of its own, and shouldn't grow one — the call is slow on
purpose). **Invoke this bash block with an explicit timeout of 600000ms
(10 minutes)**, the harness's maximum for a foreground Bash call, which covers
~46 wins. For a larger batch run the block with `run_in_background` instead —
a background command is not subject to that ceiling and re-invokes you when it
exits. If a foreground call did time out, see Step 3b.

```bash
source "$(git rev-parse --show-toplevel)/scripts/comics-server.sh"
comics_resolve_server || exit 1
SCRATCH="$(comics_scratch_dir)" || exit 1

python3 -c "import json; \
  a=json.load(open('$SCRATCH/prep.json'))['wins']; \
  b=json.load(open('$SCRATCH/resolved_reviews.json'))['wins']; \
  json.dump({'wins': a, 'resolved_reviews': b}, open('$SCRATCH/commit_request.json','w'))"

# rm -f BEFORE the POST — a stale response file must never be misread as
# this run's result (belt-and-suspenders on BUI-430's scratch dir).
rm -f "$SCRATCH/commit_response.json"
# BUI-472: this call is slow ON PURPOSE (BUI-465 pacing) — do not add
# --max-time here; the timeout to set is the tool call's own (see the prose
# above: 600000ms, or run_in_background for a large batch).
# Not `curl -f` (discards the error body) — a partial_failure needs
# rows_written out of the 500 body. %{http_code} is 000 if never connected
# — OR if the connection was cut mid-flight while the server kept working
# (asyncio.to_thread, BUI-428). That case is AMBIGUOUS, not a confirmed
# failure — see Step 3b.
code=$(curl -sS -o "$SCRATCH/commit_response.json" -w '%{http_code}' \
  -X POST "$COMICS_SERVER_URL/api/comics/collection/record-win/commit" \
  -H 'content-type: application/json' \
  -d @"$SCRATCH/commit_request.json")

if [ "${code:-000}" -ge 200 ] && [ "${code:-000}" -lt 300 ]; then
  # Pull only the summary scalars (full response can run to thousands of
  # tokens on a large batch; it stays on disk if you need it). An
  # unparseable/truncated 200 body is NOT success — exit non-zero.
  python3 -c "import json; d=json.load(open('$SCRATCH/commit_response.json')); \
    print(json.dumps({k: d.get(k) for k in ['rows_written','skipped_already_owned','manual_variant_count','manual_series_count','metron_lookups_succeeded','marked_seen','held_item_ids','self_collision_titles','pending_push_count','oldest_pending_days','wish_cleanup']}))" \
    || { echo "record-win/commit returned HTTP $code but the body could not be parsed — see $SCRATCH/commit_response.json; do NOT assume success."; exit 1; }
elif [ "${code:-000}" = "000" ]; then
  # No HTTP response at all — could be "never connected" OR "connection cut
  # after the server already started/finished the write." AMBIGUOUS: do NOT
  # report failure here. Go to Step 3b before saying anything to the operator.
  echo "record-win/commit got no HTTP response (code 000) — AMBIGUOUS, not a confirmed failure. Do not assume nothing was recorded — see Step 3b."
  exit 1
else
  # A real HTTP error code WITH a body from the server is a genuine,
  # unambiguous failure: non-2xx never reaches the server's mark-seen step
  # (BUI-428/137), so nothing was marked seen — nothing to undo, just report.
  echo "record-win/commit FAILED (HTTP $code) — STOP. Nothing was marked seen — some rows may have been written; read \`rows_written\` from the body below."
  python3 -c "import json; d=json.load(open('$SCRATCH/commit_response.json')); det=d.get('detail', d); \
    print('error:', det.get('error'), '| rows_written (committed before failure):', det.get('rows_written'))" 2>/dev/null \
    || echo "(HTTP $code but no parseable response body — treat as ambiguous, see Step 3b, rather than assuming failure)"
  exit 1
fi
```

Commits in batches of 25 (Metron resolution + BUI-34 already-owned dedup).
On 2xx, the scalar extraction above prints:

```json
{"rows_written": 3, "skipped_already_owned": 0, "manual_variant_count": 0,
 "manual_series_count": 1, "metron_lookups_succeeded": 2, "marked_seen": 3,
 "held_item_ids": [], "self_collision_titles": [],
 "pending_push_count": 7, "oldest_pending_days": 4}
```

Check `held_item_ids` before reporting success. A non-empty list is a 200, not
a clean run: those items hit a self-collision (two books on one item ID and
issue), were held unseen, and need review. Name them and their
`self_collision_titles` to the operator.

`marked_seen` is the BUI-121 seen-set count, keyed off exactly what was
merged and committed (never a client re-derivation). Carry
`pending_push_count`/`oldest_pending_days` straight into Step 5's report —
**do not** re-fetch status after Step 4's export (export never mutates
pending/pushed state).

The full response (including `skipped_already_owned_titles`/`_detail` and
`committed_item_ids`) is preserved at `$SCRATCH/commit_response.json`.
`manual_series_count > 0` means those rows have
`needs_manual_series_canonical=true` and will appear in the export's
`.notes.md`. **If the POST fails with a real HTTP error code (non-2xx, with
a parseable body), STOP** — do not report success; that failure is
unambiguous (BUI-428/137 guarantee nothing was marked seen on that path).

**Partial failures are non-200, never a misleading 200 (BUI-137):** a
mid-batch chunk failure returns HTTP 500 with `rows_written` (only-committed),
and marks nothing seen (BUI-428). The status check above already routes
this to the failure branch — never report success on a `partial_failure`.

**If both arrays are empty**, still POST — the endpoint returns zero-valued scalars plus current pending counts, so Step 5 still has fresh numbers.

**If the Bash tool call for Step 3 itself timed out** (the harness killed it
before `curl` returned — no `$code`, nothing printed, nothing to read), or
Step 3 printed the "code 000 — AMBIGUOUS" message: **do not** treat this as
a confirmed failure and do not silently move on either. Go to Step 3b before
reporting anything to the operator (BUI-472).

## Step 3b: Disambiguate a timed-out or ambiguous Step 3 call

Run this step only when Step 3's outcome was inconclusive — a harness-level
Bash timeout, or the printed "code 000" message. **Skip it** when Step 3
returned a clean 2xx, or a real non-2xx HTTP error with a parseable body
(that failure is unambiguous already).

**Why this matters:** BUI-428 made the commit atomic and marks the committed
item_ids seen **only on full success**. A client-side timeout does not mean
the server gave up — the write runs off the event loop (`asyncio.to_thread`)
and can complete moments after the harness stopped waiting on the
connection. Re-running Step 1 blind in that state finds `new_win_count == 0`
and reads exactly like "nothing to do" — silently hiding a batch that
actually landed. Disambiguate first.

```bash
source "$(git rev-parse --show-toplevel)/scripts/comics-server.sh"
comics_resolve_server || exit 1
SCRATCH="$(comics_scratch_dir)" || exit 1

gixen record-win-prep --output "$SCRATCH/prep_recheck.json" \
  || { echo "record-win-prep FAILED on recheck — see message above. STOP."; exit 1; }
python3 -c "import json; d=json.load(open('$SCRATCH/prep_recheck.json')); \
  print(json.dumps({k: d[k] for k in ['total_ended_won','new_win_count']}))"

comics-api GET /api/comics/collection/status
```

Compare the recheck's `new_win_count` to Step 1's **original** `new_win_count`:

- **Dropped to (approximately) 0, or dropped by roughly the size of the
  batch just attempted:** the commit landed server-side despite the
  timeout. Report to the operator: "The record-win commit timed out on this
  end, but the collection status confirms it completed — the wins were
  recorded. Do NOT re-run Step 3." Use the fresh
  `pending_push_count`/`oldest_pending_days` from the status call above for
  Step 5's report (Step 3's own response never arrived). Continue to Step 4
  to export a CSV covering the newly-recorded rows.
- **Unchanged from Step 1's original count:** the commit did not land.
  Report: "The record-win commit timed out and nothing was recorded — safe
  to re-run Step 3." Retry Step 3 (same explicit long timeout).

**Never report a bare "nothing to do" after a Step 3 timeout without running
this recheck.** "Genuinely nothing pending" and "just committed a moment
ago" both leave `new_win_count` at 0 if you only look at the recheck in
isolation — the comparison against the PRE-Step-3 count is what tells them
apart.

## Step 4: Export to CSV

The export reads the *server* collection and returns the file contents; save them
locally for the LOCG upload:

```bash
source "$(git rev-parse --show-toplevel)/scripts/comics-server.sh"
SCRATCH="$(comics_scratch_dir)" || exit 1

comics-api GET /api/comics/collection/export -o "$SCRATCH/export.json"
ts=$(date +%Y-%m-%dT%H%M%S)
python3 -c "import json,sys,os; d=json.load(open('$SCRATCH/export.json')); \
  base=os.path.expanduser(f'~/Downloads/locg-bulk-import-$ts'); \
  open(base+'.csv','w').write(d['csv']); open(base+'.notes.md','w').write(d['notes_md']); \
  print('csv:', base+'.csv', '| ready:', d['ready_count'])"
```

This writes a CSV at `~/Downloads/locg-bulk-import-<timestamp>.csv` plus a `.notes.md` sidecar listing any rows that need manual attention (unknown variant, unknown series canonical).

## Step 5: Report

No separate status call is needed: read `pending_push_count`/
`oldest_pending_days` straight out of Step 3's response (BUI-428).
**Do not use Step 0's status read** — it predates this run's wins and would
undercount by exactly the rows you just added (BUI-156). **Exception:** if
Step 3 timed out and Step 3b determined the commit landed anyway, Step 3's
own response never arrived — use the `pending_push_count`/`oldest_pending_days`
from Step 3b's status call instead (BUI-472).

`oldest_pending_days` is the age of the oldest uncleared item — **not** "days
since last sync." `needs_manual_series_canonical=true` rows never clear via
CSV export; they need a manual LOCG add + a `/comic:collection-sync` round-trip.

Print a summary (source `pending_push_count` from Step 3's response,
not from Step 0):

```
**Added to local cache (N rows):**

Rows written: 3
Ready to push to LOCG: 3
Needs manual variant: 0
Needs manual series canonical: 1 (see .notes.md)

CSV exported to: ~/Downloads/locg-bulk-import-2026-05-23T14:30:00.csv

**Next step:** Run `/comic:collection-sync` (it drives the LOCG upload in the browser; you only log in to LOCG in Aside if asked).
Pending push total: N rows; oldest pending = X days.
```

Escalate the pending-push message when `oldest_pending_days > 21` or `pending_push_count > 25`.

Then report `wish_cleanup` from Step 3's response (BUI-1624), skipping empty lists:

- `removed`: wishes taken off the wish list because the book was just recorded. Name each one.
- `would_remove`: automatic removal is switched off, so nothing was removed. Name each one as "Still on the wish list, now owned".
- `review`: list `wish`, `bought` and `reason`. Never remove these without Hsu Ken's decision.
- `error`: say the wish list was not checked. The wins are still recorded.

Then check for reversed wins (BUI-1348). eBay can reverse a Gixen WON after this skill recorded it (a tie goes to the earlier bidder, BUI-1346), so the book reads owned when it isn't:

```bash
comics-api GET /api/comics/collection/reversed-wins
```

When `count > 0`, list each entry's `item_id`, `ebay_title`, and every `collection_rows` entry under **Reversed wins to review**. Never remove a row here: Hsu Ken decides, then removes it with `POST /api/comics/collection/remediate/delete` by `full_title` + `release_date` + `source` (dry run first). An entry with no `collection_rows` may have been absorbed into a `locg_export` row, so check that one by title. Once Hsu Ken has handled an entry (removed the row, or confirmed it was absorbed and already fixed), dismiss it with `comics-api POST /api/comics/collection/reversed-wins/dismiss` and body `{"item_ids": [...]}`. Never dismiss without his decision. If the reversed book's wish was removed as bought, put it back with `comics-api POST /api/comics/wish-list/restore` and body `{"name": "..."}` (BUI-1624).

## Common Mistakes

| Mistake | Fix |
|---|---|
| Using Playwright to add comics directly to LOCG | POST to `/api/comics/collection/record-win/commit` then GET `/api/comics/collection/export` — no Playwright needed |
| POSTing the bare entries array | The endpoint expects `{"wins": [...], "resolved_reviews": [...]}`, not a top-level array |
| Recording wins against an unreachable server | Health-gate first; if the POST fails, STOP and report — don't claim success |
| Passing LOCG IDs as part of record-win input | `record-win` does not take LOCG IDs; it resolves series via Metron and the server collection |
| Leaving `series` or `issue` blank in `identify_data` | Ask the user for the specific snipe — do not guess |
| Hand-merging Step 1's `wins` with Step 2's `resolved_reviews` before POSTing | Pass them as two separate arrays; `record-win/commit` merges server-side (BUI-428) |
| Re-deriving the mark-seen item_id set from a client-side file (e.g. `wins.json`) | The commit endpoint marks seen exactly what it merged and committed itself (BUI-428) |
| Confusing `oldest_pending_days` with "days since last sync" | `oldest_pending_days` = age of oldest uncleared item; use `last_full_import` from status for sync recency |
| Re-fetching `/api/comics/collection/status` after the Step 4 export | Not needed — Step 3's response already has fresh `pending_push_count`/`oldest_pending_days` (BUI-428) |
| Assuming the scratch dir carries over between Steps | Re-source `scripts/comics-server.sh` and call `comics_scratch_dir` in every block that needs it (BUI-430); server calls themselves don't have this problem — `comics-api` (BUI-510) resolves fresh per invocation |
| Re-deriving the ENDED+WON filter / dedup / seen-subtract / positional-identify-mapping by hand | Use `gixen record-win-prep` (BUI-353) — it owns that join in one tested place |
| Asking the user "if confidence is low" | Not a real gate — baseline confidence is 0.5 for every clean parse; `needs_review` (Step 2) is the only gate (BUI-354) |
| Assuming `needs_review` only covers null series/issue/lot parsing | It also gates a null `year` unconditionally, regardless of price (`REASON_MISSING_YEAR`, BUI-422/BUI-475 — vintage-key mis-resolution risk; the original `$25` price threshold was removed in BUI-475) |
| Invoking Step 3's Bash block without an explicit long timeout | It can legitimately run several minutes (BUI-465 pacing); set the tool call's timeout to 600000ms, or use `run_in_background` for a batch above ~46 wins (BUI-472) |
| Reporting "nothing to do" right after a Step 3 timeout / code-000 response | That is ambiguous, not confirmed failure — BUI-428 marks seen only on full success, so the timed-out call may have already landed; run Step 3b before saying anything (BUI-472) |
