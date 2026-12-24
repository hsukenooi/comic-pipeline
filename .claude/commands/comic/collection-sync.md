---
name: comic:collection-sync
description: Run the full LOCG collection round-trip safely — backup, export pending rows, sync the add-only wins by default (wish-list push is a separate opt-in gated on conflict-cleaning), probe + preview every upload and abort on any "Deleted from Collection.", re-import the fresh LOCG export to reconcile and clear pending. Includes a pre-sync data-quality audit and a post-import safety check. No data is pushed without a backup first.
---

# Comic Collection Sync

Push pending collection wins up to League of Comic Geeks and reconcile them back,
on the server-backed store (BUI-87/93: the **comics server** on the Mac Mini is
the source of truth across machines, not `data/locg/`). This is the only flow that closes the
loop — `/comic:collection-add` records wins and exports a CSV, but nothing
re-imports the LOCG export to clear "pending" until you run this.

**Why the round-trip:** `export` deliberately does **not** mark rows pushed.
Only re-importing the fresh LOCG export sets `pushed_to_locg_at` and drops a row
out of "pending" (BUI-122). Skipping the re-import and just re-exporting later
**re-emits the same rows as duplicate uploads**.

**The LOCG steps run in a user-present browser (BUI-1087).** Uploading the CSV
to LOCG Bulk Import and downloading the fresh XLSX both need the LOCG web UI, and
LOCG blocks unattended automation (BUI-257). So the agent drives LOCG through
`aside repl` in Aside, Hsu Ken's signed-in daily browser (BUI-1485), and the user
does at most one thing: log in to LOCG in Aside if the session lapsed (Step 2c).
Never hand the upload or export back as manual steps, and never enter credentials. Every safety gate below
(backup, probe, abort on "Deleted from Collection.") applies unchanged.

**DATA-LOSS WARNING (BUI-122/BUI-200, read before running):** LOCG Bulk Import is
**stateful per column**. A wish row carries `In Collection=0`, and LOCG reads
`In Collection=0` as *"un-collect this book"* — not as a no-op. The first BUI-122
sync deleted 18 owned books this way; a later run deleted **26 owned X-Men**
because the owned copy was filed under a different masthead than the wish
(`The X-Men #107` owned vs `Uncanny X-Men #107` wished — LOCG files X-Men #1-141
under `The X-Men` and #142+ under `Uncanny X-Men`). The export is now owned-safe
across name variants (BUI-200), but the procedure below adds defense in depth:
**wins-only by default, wish push is a separate opted-in step, and every upload is
previewed and aborted on any unexpected "Deleted from Collection."**

Full incident post-mortem and the current sync architecture:
`docs/solutions/integration-issues/locg-export-deletes-owned-wished-books.md`
and `docs/solutions/integration-issues/locg-sync-unified-model-2026-06-22.md`.

## Step 0: Resolve the server + bootstrap guard

Resolve and health-gate the server through `comics-api` (BUI-510,
`docs/conventions/comics-server-call.md`) — never hand-roll URL resolution or
`curl` error handling here:

```bash
comics-api GET /api/comics/collection/status \
  || { echo "status check failed"; exit 1; }   # BUI-157: /health alone doesn't prove the store is healthy
```

`comics-api` health-gates `/health` internally before making this call, so
one line covers both checks. **If it fails:** STOP — never sync against an
unreachable or erroring server. (Why the status read needs its own hard-fail,
not just `/health`: BUI-157 in `docs/audit/2026-06-15-seam-audit.md`.)

**If `last_full_import` is absent or null:** STOP with:
> Collection empty on the server — run a full LOCG import before syncing.

(Assert the field is *present* and non-null — a 500 body has no `last_full_import`
key at all, which `comics-api`'s hard-fail already catches above.)

Record `row_count` and `pending_push_count` from the status response as
`ROWS_BEFORE` and `PENDING_BEFORE` — the post-import safety check (Step 6) needs
them.

## Step 1: Back up the server store

Back up the canonical store **before** any write, so any surprise is fully
reversible (BUI-433). The comics server already has filesystem access to its
own store, so this is one API call — no hostname detection, no `ssh`; it
works identically whether you're running from the Mac Mini or the MacBook:

```bash
BACKUP_JSON="$(mktemp -t collection-backup.XXXXXX)"
comics-api POST /api/comics/collection/backup -o "$BACKUP_JSON" \
  || { echo "backup failed — do not proceed without a backup"; exit 1; }
BACKUP_PATH="$(python3 -c "import json; print(json.load(open('$BACKUP_JSON'))['backup_path'])")"
python3 -c "import json; d=json.load(open('$BACKUP_JSON')); \
  print('backup:', d['backup_path'], '| comics:', d['comics_count'], '| wish_list:', d['wish_list_count'])"
```

**If the backup fails: STOP.** The endpoint itself hard-fails (non-2xx)
rather than reporting success on an empty or unverifiable copy — a backup
that captured zero rows across `collection.json`/`wish-list.json` is
indistinguishable from a broken one, so `comics-api` never treats it as
success. Do not proceed to Step 2 without a completed backup.

**`$BACKUP_PATH` does NOT persist past this step.** Each `## Step` heading below
is a separate shell, so a shell variable set here is gone by the time Steps
3/3b/6 run — do not assume it's still set (this is the same BUI-352-class
state-loss trap as `$ts`/`$CSV`, just for the abort path). Remember the
`backup_path` value **printed above** (not the shell variable) and substitute
it literally into Steps 3/3b/6's restore commands wherever they show
`<BACKUP_PATH>` — the same hand-off pattern Step 5 already uses for `<XLSX>`
from Step 4's output. Do **not** re-run the backup call to get a fresh path in
a later step: by then it would be backing up the very state you're trying to
recover from, not the original.

**If you've genuinely lost the printed value** (e.g. a session restart
between Step 1 and the restore) — there is no API to list or look up past
backups, only to create one. Do not guess a path or fall back to a fresh
backup call. STOP and tell the operator that a manual restore is needed: the
backups live in a UTC-timestamp-named subdirectory under the collection
store's `-backups` sibling directory on the Mac Mini, sorted lexicographically
= chronologically, so the correct one is discoverable by hand even without
the printed value.

## Step 2: Export pending rows to a CSV

The export reads the **server** collection (read-only — it does not mark rows
pushed) and returns the file contents; save them locally for the upload:

```bash
# BUI-138: fresh temp file per run + hard-fail before the parse (never reuse stale data)
EXPORT_JSON="$(mktemp -t sync-export.XXXXXX)"
comics-api GET /api/comics/collection/export -o "$EXPORT_JSON" \
  || { echo "export failed — not generating a CSV from stale data"; exit 1; }
ts=$(date +%Y-%m-%dT%H%M%S)
CSV="$HOME/Downloads/locg-bulk-import-$ts.csv"   # BUI-158: bind for Step 3's split
python3 -c "import json,os; d=json.load(open('$EXPORT_JSON')); \
  base=os.path.expanduser(f'~/Downloads/locg-bulk-import-$ts'); \
  open(base+'.csv','w').write(d['csv']); open(base+'.notes.md','w').write(d['notes_md']); \
  print('csv:', base+'.csv'); print('ready:', d['ready_count'], '| manual_series:', d['manual_series_count'], '| wish:', d['wish_list_count'])"
```

(Fresh `mktemp` + hard-fail before parsing prevents building a CSV from a
prior run's stale data — BUI-138, `docs/audit/2026-06-15-seam-audit.md`.)

Surface `ready_count` (collection rows that will upload), `manual_series_count`
(rows withheld from the CSV — they stay pending until you resolve them in
`.notes.md`), and `wish_list_count`.

**Owned-safe export coverage (BUI-122/BUI-200) — partial, not complete.** The
export excludes a local-only wish add when it can match an owned copy on
normalized *(series, issue)* — this catches common variants (leading articles,
`Vol. N`/year decoration, the classic `The X-Men` #1–141 ↔ `Uncanny X-Men`
#142+ split) but **not** other masthead aliases, subtitle relaunches, Annuals,
or spelling differences (tracked under BUI-197). Full variant list and the
underlying incident:
`docs/solutions/integration-issues/locg-export-deletes-owned-wished-books.md`.

**Because coverage is partial, the LOCG import preview + abort-on-"Deleted from
Collection." (Steps 3/3b) is the load-bearing defense, not optional** — keep
the wish push opt-in and off by default (Step 3b); wins alone can't delete, so
the bulk of a normal sync is safe regardless.

## Step 2a: The export is wins-only by default (machine gate)

The export ships **only wins** (`In Collection=1`, BUI-208) — the server's
`generate_csv` *refuses* to emit any `In Collection=0` row unless
`?push_wishes=true` is explicitly requested. So the Step 2 file **is** your
wins file, and the default sync is structurally incapable of deleting a
collection book. Wishes (the only rows that can
delete) go up solely via the separate, opt-in Step 3b, after the wish-list has
been conflict-cleaned (Step 2b). `wish_list_count` will be `0` on a default
export — expected.

## Step 2b: Pre-sync data-quality audit (BUI-199, BUI-432)

Before uploading anything, audit the rows that will go up. record-win can write
garbage that LOCG silently rejects ("Not Found") or, worse, mis-files —
decorated full_titles, placeholder/blank dates, volume mislabels (BUI-199). A
single bad row can also hang a whole batch. Audit the already-exported wins
file with the tested `locg collection audit-pending` subcommand (BUI-432 moved
this off hand-authored inline Python — never re-export before auditing, since
the export re-blanks placeholder dates):

```bash
# Replace <CSV> below with the csv path printed in Step 2's output — this is
# a fresh shell (a separate `## Step` heading), so Step 2's shell variable is
# not set here.
locg collection audit-pending "<CSV>" --pretty
```

Read `row_count`, `flagged_count`, and `flagged_rows` (each entry has
`full_title` and a human-readable `issues` list — missing
publisher/series/full_title, decorated full_title, or a **confirmed**
BUI-105 placeholder date) from the JSON response.

**If `flagged_count` is non-zero, STOP and fix each flagged row at the source**
(re-run `record-win` with a canonical series + exact full_title + accurate
release date) before uploading. Partial or wrong rows import as "Not Found";
an all-dateless batch hangs. **Rows must be complete and exact: publisher +
canonical series + exact full_title (no decoration) + accurate release date.**

**A Jan-1 date is a hard-stop only when confirmed as a placeholder (BUI-466).**
The audit reads the collection store to tell a genuine BUI-105 placeholder
(`source == agent_win`, no `metron_id`) apart from a real January cover date
(same string, but `metron_id` set or store-unconfirmable) — only a *confirmed*
placeholder counts toward `flagged_count`. A confirmed-genuine or
unconfirmable Jan-1 date instead appears in `advisory_count`/`advisory_rows` —
review it, but **never "correct" it by overwriting the date**; a real January
cover date must be kept exactly as-is.

**If `dateless_count` is non-zero, backfill those rows' Release Date before
uploading** — do **not** upload a dateless batch (`all_dateless: true` is the
importer-hang scenario at 0%; surface the response's `dateless_warning` and
`dateless_titles`). record-win dates wins from Metron (BUI-210), so dateless
rows are the residual Metron could not supply; follow the tiered procedure in
**`references/date-backfill.md`** (cadence/Metron first, web-research sub-agent
only for the residual). Fill the dates into the already-generated CSV (don't
re-export — the export re-blanks placeholders), then continue.

Then also clean the
wish-list itself so no owned-but-wished entry survives to be pushed in Step 3b:

```bash
# BUI-130: dry-run audit — conflicts carry matched-owned-row provenance (BUI-249/266)
comics-api GET /api/comics/wish-list/conflicts
```

**Review each conflict's provenance before removing anything (BUI-266) — the
audit is year/variant-blind by necessity (a wish-list name has no per-issue
year), so it can land on the WRONG volume/era of a same-numbered issue.**
Compare the wished book's real era/edition against the matched owned row's
`series_name`/`release_date`:

- **Genuine conflict** — the owned row is the *same* book you wished (same
  volume/era, same print edition). Safe to drop the wish.
- **Decoy — do NOT remove** — a *different* comic that only shares a masthead +
  issue number (cross-era, or the opposite print edition of the same issue).
  Removing decoys caused a 114-item over-removal incident (BUI-259); worked
  examples: `docs/solutions/integration-issues/wishlist-conflict-scoped-removal-2026-07-02.md`.
  Leave decoys wishlisted.

**A third bucket — `printing_conflicts` — needs your decision too (BUI-372/380).**
An entry here means the wish matched an owned row that is a **different
printing** of the same series+issue (e.g. you own the "2nd Printing" but wished
the base issue) — neither a genuine conflict nor a decoy. Render it as an
advisory using the entry's `name`/`series`/`issue`/`printing_candidates` and let
the user decide (mirrors `/comic:wishlist-add` Step 3/4's BUI-372 handling):

```
Printing conflict — needs your decision (1):
  Amazing Spider-Man #300 — wish-list entry matches an owned "Amazing Spider-Man
  #300 2nd Printing"; per printing_candidates the base printing is
  <owned/wish-listed/untracked>. Keep the wish or drop it?
```

**These are never auto-removed** — `remove-conflicts` derives its removal set
ONLY from `conflicts`; naming a `printing_conflicts` entry in `names` below
returns an explicit error, not a silent no-op. To drop one, use `DELETE
/api/comics/wish-list?title=<name>` (BUI-128) directly, not `remove-conflicts`.

Then remove **only the reviewed genuine conflicts**, scoped by their exact
`name` values from the audit:

```bash
# BUI-266: scoped removal, each name re-checked against a FRESH audit
comics-api POST /api/comics/wish-list/remove-conflicts \
  -H 'Content-Type: application/json' \
  -d '{"names": ["<exact name from the audit>", "..."]}'
```

**An unscoped POST (no body) is a non-mutating dry-run preview (BUI-266
foot-gun guard).** `{"confirm": true}` performs a remove-every-conflict sweep,
but that reintroduces the decoy risk above — prefer scoped `names`.

Both endpoints 409 if the collection was never imported. **Do not proceed to a
wish push (Step 3b) until every *genuine* conflict has been dropped** — decoys
and `printing_conflicts` entries are advisory, not blocking, and must NOT be
removed via `remove-conflicts`. This is the sync's fulfillment-drop (BUI-208
U2); full model:
`docs/solutions/integration-issues/locg-sync-unified-model-2026-06-22.md`.

**A clean conflicts audit is a strong signal, not proof of owned-safety** — the
audit and export parse issue tokens slightly differently (BUI-197 is unifying
this), so the LOCG import preview remains the final gate.

## Step 2c: Check the LOCG login in Aside (user: login only)

Every LOCG step below is one complete `aside repl` script. Each call is a fresh
context: `page` starts unset, and a tab opened in one call is gone in the next.
So each script opens the import page, waits out Cloudflare, acts, prints what it
saw, and closes its tab. The 120-second cap applies per call. Read
`~/.claude/skills/browser-automation/SKILL.md` for the repl rules.

```bash
~/.local/bin/aside repl --agent claude-code --title "LOCG login check" --file - <<'JS'
const lc = await openTab("https://leagueofcomicgeeks.com/profile/ooihk/import-comics");
try {
  for (let i = 0; i < 30 && /just a moment/i.test(await lc.title()); i++) await sleep(1000);
  console.log("URL " + lc.url() + " | file input: " + (await lc.locator("#list").count()));
} finally { await closeTab(lc); }
JS
```

Cloudflare clears on its own in Aside. If the URL is
`/profile/ooihk/import-comics` with a file input, you're logged in; go on. If it
lands on `/login` or stays on "Just a moment", ask the user to log in to LOCG
in Aside (on the Mini or the Air; sync carries the session), then wait for their
go-ahead and re-run the check. Never type credentials.

## Step 3: Probe, then upload the wins CSV to LOCG

The import page is `https://leagueofcomicgeeks.com/profile/ooihk/import-comics`.
One upload is one script. The CSV goes in as base64, because the repl can't
read paths outside its own session folder. The heredoc is unquoted so the shell
fills in the three variables, so the JS below holds no other `$` or backtick:

```bash
CSV="<CSV>"   # absolute path printed in Step 2 (fresh shell; set it literally)
CSV_B64=$(base64 < "$CSV" | tr -d '\n')
CSV_NAME=$(basename "$CSV")
~/.local/bin/aside repl --agent claude-code --title "LOCG upload $CSV_NAME" --file - <<JS
const up = await openTab("https://leagueofcomicgeeks.com/profile/ooihk/import-comics");
try {
  for (let i = 0; i < 30 && /just a moment/i.test(await up.title()); i++) await sleep(1000);
  if (!/import-comics/.test(up.url())) throw new Error("not on the import page (login?): " + up.url());
  await up.locator("#list").setInputFiles([{ name: "$CSV_NAME", mimeType: "text/csv", buffer: Buffer.from("$CSV_B64", "base64") }]);
  const ready = up.locator("button", { hasText: /ready/i }).first();   // auto-advances to a "Pending" list
  await ready.waitFor({ timeout: 30000 });
  const queued = up.waitForRequest((r) => r.url().includes("queue_import_comic"), { timeout: 30000 });
  await ready.evaluate((b) => b.form.requestSubmit(b));
  console.log("SUBMITTED " + (await queued).url());
  let txt = "";
  for (let i = 0; i < 95; i++) { txt = await up.locator("#importer").innerText(); if (!/Pending|\d+%/.test(txt)) break; await sleep(1000); }
  console.log((/Pending|\d+%/.test(txt) ? "UNFINISHED\n" : "IMPORTER\n") + txt);
} finally { await closeTab(up); }
JS
```

**Never `click` the import button (BUI-1343).** "YES. I'M READY. »" is a plain
`<button type="submit">` inside a POST form, and a click on it is a silent
no-op. Submit with `requestSubmit(button)`, as above. The `/ready/i` text match
also avoids the curly apostrophe in "I'M". Do not treat the upload as started
until the script prints a `SUBMITTED` line: a timeout on `queue_import_comic`
means the submit did not fire. Re-run the script once (wins re-apply as no-ops),
then stop and report. The per-row result is the `IMPORTER` block (each row
names its title and the fields it set). After submit the importer shows a "0%"
progress line, and the import is done only when neither "Pending" nor a
percentage remains. An `UNFINISHED` block means the tab closed mid-import: wins
re-apply as no-ops, so re-upload that file in smaller pieces. Each call stops
at 120 seconds; a 7-row upload finished in about 5 seconds in Aside (BUI-1485,
2026-12-07), so split only a file large enough to come back `UNFINISHED`.

**LOCG rejects a 1-row file** ("Something is wrong with that file"). To upload a
single row, pad the CSV with one already-owned row (a no-op re-apply).

**Probe first.** Before the full upload, split off a small mixed batch (≤5 rows)
and upload it alone. Read the `#importer` result row by row:

- Expect every row to be **"Added to Collection"** (or already present).
- **ABORT immediately on ANY "Deleted from Collection." line** — a win row should
  never delete. If you see one, STOP, do not upload the rest, report it, and
  restore the Step 1 backup (BUI-433 — the owned-safe export regressed):

```bash
# Replace <BACKUP_PATH> below with the backup_path value printed in Step 1 —
# this is a fresh shell; Step 1's shell variable is not set here.
comics-api POST /api/comics/collection/restore \
  -H 'Content-Type: application/json' \
  -d '{"backup_path": "<BACKUP_PATH>"}'
```

Only after a clean probe, upload the rest. **Data completeness is the
constraint, not row count** — there is no row limit (a hang blamed on batch
size is really incomplete/dateless rows; see
`docs/solutions/integration-issues/locg-sync-unified-model-2026-06-22.md`).
Every row must be complete and exact — Step 2b already audited this. An
**incomplete or all-dateless batch hangs** the importer regardless of size.

Re-uploading is **safe** — wins are idempotent (`In Collection=1` re-applies as a
no-op, never a delete), so retry freely. **Watch the preview/result and abort on
any "Deleted from Collection."**

**If a complete upload still times out at 0%:** that's a LOCG-side outage, not your
file. A `queue_import_comic` request that never completes (the script prints
`SUBMITTED` but every row stays "Pending") and a slow page load — both mean LOCG's import backend is degraded. Wait and retry
later; nothing to fix on our end.

**"Not Found" for an edition LOCG has no entry for** (a newsstand copy, say): if
the operator wants it logged as another edition, link the row to that entry. The
upload file then uses the entry's title, and the import matches it back.
Copy the entry's series, title and date exactly from a LOCG export. Send
`"listed_as": null` to remove a link.

```bash
comics-api POST /api/comics/collection/site-listing \
  -H 'Content-Type: application/json' \
  -d '{"publisher_name": "...", "series_name": "...", "full_title": "... Newsstand Edition",
       "release_date": "YYYY-MM-DD", "reason": "...", "by": "...",
       "listed_as": {"series_name": "...", "full_title": "...", "release_date": "YYYY-MM-DD"}}'
```

**"Not Found" rows** usually mean the series name or release date doesn't match
LOCG's. Look the book up (`/search?keyword=...`, then the comic page's
"RELEASED" line and publisher), fix the row to LOCG's series and date, and
re-upload just those rows (padded if only one). Known shapes:

- **Annuals file under the parent series:** `Superman Annual #9` uploads as
  series `Superman (Vol. 1) (1939 - 1986)`, not a separate Annual series.
- **A wrong release date alone gives "Not Found"**, even with the right series.
- **Variants need LOCG's exact variant title** (e.g. `300 #1 Gabriele Dell'Otto
  25th Anniversary Variant`) and the date LOCG files it under.

**Un-collecting one wrong edition** (e.g. a foreign Panini edition that a past
push mis-resolved): open that edition's `/comic/<id>/` page, confirm publisher
and date, then click
`div.comic-controller[data-comic=<id>][data-list="2"]`. Never un-collect
through Bulk Import (`In Collection=0` is the BUI-122 data-loss path). Then
remove the matching local row with
`POST /api/comics/collection/remediate/delete` (`dry_run: true` first) so the
Step 5 re-import doesn't flag it.

## Step 3b: (Optional, opt-in, deferred) Push the wish-list file

**Skip this unless the user explicitly asks to push new wishes.** Wish rows carry
`In Collection=0` and are the ONLY rows that can delete a book; the wish→LOCG
mirror is **deferred by default** (BUI-208 OQ-3). Push wishes only after **all** of:

1. Step 2b reported **zero** wish-list conflicts (no owned-but-wished entries).
2. The user has explicitly opted in.

Generate the owned-safe wishes CSV with the **opt-in** export — the only path that
emits `In Collection=0` (the machine gate otherwise refuses it):

This is a separate `## Step` block — a fresh shell with none of Step 2's
variables (BUI-352-class state loss), so re-derive `EXPORT_JSON`/`ts` here
rather than assuming they're still set:

```bash
EXPORT_JSON="$(mktemp -t sync-wishes-export.XXXXXX)"
ts=$(date +%Y-%m-%dT%H%M%S)
comics-api GET "/api/comics/collection/export?push_wishes=true" -o "$EXPORT_JSON" \
  || { echo "wish export failed"; exit 1; }
python3 -c "import json,os; d=json.load(open('$EXPORT_JSON')); \
  p=os.path.expanduser(f'~/Downloads/locg-wishes-$ts.csv'); \
  open(p,'w').write(d['csv']); print('wishes csv:', p, '| wish rows:', d['wish_list_count'])"
```

Probe it the same way (≤5 rows, same browser commands as Step 3, including the
`requestSubmit` eval and the `queue_import_comic` network check), reading the
`#importer` result:

- Expect every row to be **"Added to Wish List."**
- **ABORT on ANY "Deleted from Collection."** — that means a wished book is owned
  under a variant the export missed. STOP, do not upload the rest, report it, and
  if a deletion already landed, restore the Step 1 backup (BUI-433):

```bash
# Replace <BACKUP_PATH> below with the backup_path value printed in Step 1 —
# this is a fresh shell; Step 1's shell variable is not set here.
comics-api POST /api/comics/collection/restore \
  -H 'Content-Type: application/json' \
  -d '{"backup_path": "<BACKUP_PATH>"}'
```

Only after a clean probe, upload the rest (complete-and-exact, no row-count limit).
The wishes CSV is owned-safe by construction (BUI-200), but the preview is the last
line of defense — never skip it.

## Step 4: Re-export from LOCG

On the same import page, submit the **EXPORT MY COMICS** form with
`requestSubmit`. `click` on it is a silent no-op (BUI-1343). Record a marker
first so you can prove the file is new:

```bash
touch /tmp/locg-export-marker
~/.local/bin/aside repl --agent claude-code --title "LOCG export" --file - <<'JS'
const ex = await openTab("https://leagueofcomicgeeks.com/profile/ooihk/import-comics");
try {
  for (let i = 0; i < 30 && /just a moment/i.test(await ex.title()); i++) await sleep(1000);
  if (!/import-comics/.test(ex.url())) throw new Error("not on the import page (login?): " + ex.url());
  const got = ex.waitForEvent("download", { timeout: 90000 });
  await ex.locator("button", { hasText: /export my comics/i }).first().evaluate((b) => b.form.requestSubmit(b));
  const dl = await got;
  console.log("XLSX " + (await dl.path()));
} finally { await closeTab(ex); }
JS
```

Aside saves the file to `~/Downloads/ComicGeeks-<timestamp>.xlsx` and the
script prints its path on the `XLSX` line. Confirm it is newer than the marker.
If the script times out or no file is newer, the submit did not fire: re-run the
script once, then stop and report.

```bash
python3 -c "import glob,os,time; m=os.path.getmtime(os.path.expanduser('/tmp/locg-export-marker')); f=max(glob.glob(os.path.expanduser('~/Downloads/ComicGeeks-*.xlsx')), key=os.path.getmtime); \
  assert os.path.getmtime(f)>m, 'no new export since submit'; print(f, '| saved', time.ctime(os.path.getmtime(f)))"
```

It carries LOCG's canonical Series Name / Release Date for the rows you just
pushed. Check its timestamp is from this run before Step 5.

## Step 5: Re-import to reconcile and clear pending

POST the fresh XLSX back to the server. This runs the full merge: it reconciles
your just-pushed wins (tolerant of LOCG re-dating them within the same year —
BUI-122), sets `pushed_to_locg_at`, and re-appends local-only wish adds:

```bash
# Replace <XLSX> with the path from Step 4.
comics-api POST /api/comics/collection/import \
  -F "file=@<XLSX>"
```

Surface `added` / `updated` / `reconciled` / `auto_healed_duplicates` /
`second_copies_credited` / `release_date_drift_merged` /
`volume_label_merged` / `volume_label_held` / `wish_twins_merged` /
`purchase_values_kept` / `wins_left_pending` /
`site_listings_matched` / `same_purchase_editions` from the response — all
thirteen are top-level summary counters already returned by the endpoint, not something to
derive:

- **`auto_healed_duplicates`** — pending win rows the reconciler **deleted**
  because they were confirmed duplicates of an already-owned LOCG row
  (BUI-211/BUI-462/BUI-470). Never let this pass by silently: report the count
  to the operator. Each dropped row's full contents (not just its identity)
  are recorded in the server's `import-history.jsonl` as
  `type=auto_healed_duplicate_win` — that entry is the reversal path if a heal
  turns out wrong.
- **`second_copies_credited`** — of those healed duplicates, how many were
  folded in as a genuine extra physical copy instead of being dropped
  outright: `in_collection` was incremented by 1 on the surviving row
  (BUI-470). This does **not** change `row_count` — it mutates a count field
  on a row that already existed, not the row set — but it's still a store
  mutation the operator didn't directly request, so surface it too. Logged as
  `type=second_copy_credited` in the same `import-history.jsonl`.
- **`release_date_drift_merged`** — export rows folded into an existing row
  whose `release_date` LOCG had rewritten (cover date vs on-sale date) rather
  than inserted as a twin (BUI-554). Each one is a row **not** added, so the
  Step 6 arithmetic still balances exactly — `added` is simply lower than it
  would have been. Report it so a drop in `added` reads as the fix working
  rather than as an export that came up short. Logged as
  `type=release_date_drift_merged`.
- **`volume_label_merged`** — stored rows renamed because LOCG added or dropped
  the series' `(Vol. N)` label (BUI-1617). Each is counted in `updated`, not
  `added`. Logged as `type=volume_label_merged`.
- **`volume_label_held`** — export rows that differ from a stored row only by
  that label but were kept apart, because the labels disagree or more than one
  row fits. The warning names them. Ask the operator whether each is a second
  book or a duplicate.
- **`wish_twins_merged`** — wish rows **deleted** because exactly one owned row
  has the same identity (BUI-1618). The owned row keeps its purchase details
  and copy count. The full dropped row is logged as `type=wish_twin_merged`.
- **`purchase_values_kept`** — prices, purchase dates and stores kept because
  the export was blank there (BUI-1619). A real value from LOCG still replaces
  ours. Logged as `type=purchase_values_kept`.
- **`wins_left_pending`** — wins the export does not list as owned, so LOCG has
  not received them (BUI-1619). Nothing on them changed. After an upload this
  should be 0; if not, name them from the warning and check the upload.
- **`site_listings_matched`** — export rows applied to a row linked to them
  because LOCG has no entry for that edition (BUI-1620). Our title stays.
  Logged as `type=site_listing_matched`.
- **`same_purchase_editions`** — owned rows this import added that have the same
  price and purchase date as another edition already owned (BUI-1620).
  Advisory. Ask the operator whether each is a second book. If it is one book,
  link it as below.

Also read `wish_cleanup` (BUI-1624), which covers wishes for books this import
first marked as owned. `removed` were taken off the wish list, `would_remove`
would have been but the setting is off, and `review` are looser matches that
need Hsu Ken's decision. An `error` means the wish list was not checked. It is
absent on a store's first import.

**If `warnings` is non-empty, surface every entry too** — each is a plain
human-readable string (not a structured object with separate fields),
covering both the BUI-412 `null_release_date_owned` data-quality notice and
any pre-existing `ambiguous_reconciliation` / reconciliation-collision
notices. List them for the operator; don't drop them just because they fall
outside the added/updated/reconciled counts. **If the POST fails, STOP** — do
not report success; the backup from Step 1 is intact.

## Step 6: Post-import safety check

Re-read status and compare against the Step 0 snapshot:

```bash
comics-api GET /api/comics/collection/status
```

Assert all of:
- **Pending dropped:** `pending_push_count` < `PENDING_BEFORE` (the sync's whole
  point). Expect it to fall by roughly `ready_count`; the `manual_series_count`
  rows stay pending by design.
- **Row count is fully explained, in EITHER direction (BUI-468):** exactly three
  summary counters change `row_count` during Step 5's import —
  `added` (genuine new rows, whether pushed from here or added directly in
  the LOCG UI), `auto_healed_duplicates` (pending win rows the reconciler
  *deletes* as confirmed duplicates, BUI-211/BUI-462/BUI-470) and
  `wish_twins_merged` (wish rows deleted because the same book is owned,
  BUI-1618). Nothing else
  does — `updated`/`reconciled` rewrite rows in place, and
  `second_copies_credited` increments a field on a row that already existed,
  not the row set. So compute:

  ```
  EXPECTED_ROWS = ROWS_BEFORE + added - auto_healed_duplicates - wish_twins_merged
  ```

  and require `ROWS_AFTER == EXPECTED_ROWS` **exactly**. This is a two-sided
  check, not a growth-only one: a store that *shrinks* by more (or less) than
  those two deletion counters account for is just as much a hard-stop as one
  that grows unexpectedly — deleting rows from the collection must never be a
  silent success. **STOP and investigate on any mismatch** — do not claim
  success. An over-large `added` relative to `ready_count` means the
  re-import failed to reconcile and inserted duplicates; a shrink beyond
  the two deletion counters means rows were dropped for a reason this skill
  can't account for.
- **No book is owned twice (BUI-548):** the Step 5 import response must carry
  `owned_duplicate_identities == 0`. **This is a separate hard-stop, and the
  arithmetic above cannot substitute for it:** every unreconciled duplicate is
  one `added` row, so the row count balances exactly while books quietly
  become owned twice (28 books on the 2026-07-27 sync).
  `owned_duplicate_identities` counts titles carried by **two owned rows of
  any kind** — no `agent_win`-vs-`locg_export` partition (BUI-554), matched
  punctuation-, whitespace- and article-insensitively, and only when their
  release dates are compatible so two genuine volumes of one masthead aren't
  falsely paired. Non-zero means the reconciler missed — those rows stay
  pending and the next sync re-uploads them, so it compounds. The warning
  names the affected titles.
- **`owned_duplicate_identities_cross_edition` is ADVISORY — report it, never
  block on it (BUI-563):** the same "owned twice" fact for pairs whose release
  dates are months apart (a foreign licensed edition trails its US original by
  147–211 days), which the hard-stop's date predicate structurally cannot see.
  It is reported separately and is **not** a sync blocker, because the operator
  has no local remedy: LOCG holds both ownerships, so deleting the local row
  does not stick, and clearing the ownership deliberately runs the BUI-122
  `In Collection=0` data-loss path. Blocking on it would stop every sync
  indefinitely. The generator is fixed upstream in record-win (BUI-564); a
  non-zero count here is a standing known-issue tally, not a regression signal,
  and it should **fall over time, never rise**. A *rise* is the thing worth
  investigating — it means a new mis-resolved push landed.
- **`identity_collisions` is ADVISORY — report it, never block on it
  (BUI-650):** a *different* question from the two above. Those ask "is a book
  owned twice?"; this one asks whether the store's identity key
  `(publisher, series, full_title, release_date)` is still a key at all.
  Counted over **all** rows, not owned rows — owned-only scoping hides
  wish-side collisions. Non-zero means the import can only ever reach the
  **last** row per identity, so the others can be duplicated but never updated.
  The remedy — `collection_io.rekey_sweep` — is a separate user-gated
  operation, so blocking on it would stop every sync (the BUI-563 lesson).
  Never fold it into
  `owned_duplicate_identities`. Report the number and the warning that names
  the titles; do not attempt to fix collisions by hand-editing the store.

Restore the Step 1 backup if needed (BUI-433):

```bash
# Replace <BACKUP_PATH> below with the backup_path value printed in Step 1 —
# this is a fresh shell; Step 1's shell variable is not set here.
comics-api POST /api/comics/collection/restore \
  -H 'Content-Type: application/json' \
  -d '{"backup_path": "<BACKUP_PATH>"}'
```

**If any assertion fails**, report the discrepancy and the backup path; do not
proceed.

### Step 6b: Record the heartbeat (BUI-624)

**Only once every hard-stop assertion above has passed.** If you aborted
anywhere earlier — the Step 3 `Deleted from Collection.` probe tripping (the
BUI-122 guard), a Step 5 import failure, or any Step 6 assertion — skip this
and say so in the Step 7 report.

```bash
comics-api POST /api/heartbeat/collection-sync
```

An abort is the sync *working correctly and not having synced*, which is
exactly the state this heartbeat has to keep visible: the signal being watched
for is "I have not synced in a month and wins are piling up unpushed", and a
ping from an aborted run would hide precisely that. The advisory counters
(`owned_duplicate_identities_cross_edition`, `identity_collisions`) never block
a sync, so they never block the ping either.

A failed ping does **not** undo the sync — report it and move on; the watchdog
(`comics-api GET /api/comics/health/heartbeats`) will show `collection-sync`
going stale. Contract: `docs/reference/job-heartbeat-contract.md`.

## Step 7: Report

```
**LOCG collection sync complete**

Backup:           $BACKUP_PATH  (comics=N, wish_list=M — see Step 1)
Exported (ready): N rows  (+ M withheld needs-manual-series — see .notes.md)
Re-import:        added=A  updated=U  reconciled=R  auto_healed_duplicates=H  second_copies_credited=C
                  manual_series_flags_cleared=F  owned_duplicate_identities=D
                  release_date_drift_merged=X  volume_label_merged=L  volume_label_held=K
                  wish_twins_merged=T  purchase_values_kept=V  wins_left_pending=N
                  site_listings_matched=S  same_purchase_editions=P
Pending:          PENDING_BEFORE → PENDING_AFTER  (cleared ~N)
Row count:        ROWS_BEFORE → ROWS_AFTER  (Δ = added - auto_healed_duplicates - wish_twins_merged, verified two-sided in Step 6)
Owned twice:      D  (must be 0 — Step 6 hard-stops otherwise)
Owned twice (cross-edition): E  (advisory only — never blocks; must not RISE)
Identity collisions: I  (advisory only — never blocks; identity tuples held by
                  >1 row, all rows not just owned; remedy is the re-key sweep)
Wish-list:        removed=R2  would_remove=R3  review=R4  (from wish_cleanup; name each book. Local-only adds are kept)
Warnings:         W warning(s) from the re-import (see below) — or "none"
```

**If `auto_healed_duplicates` (H above) is non-zero, say so plainly, not just
as a warning string:** H pending win row(s) were deleted from the store as
confirmed duplicates of an already-owned LOCG row. The reversal path is the
server's `import-history.jsonl`, filtered to `type=auto_healed_duplicate_win`
— each entry carries the WHOLE dropped row (not just its identity), so a
wrong heal is fully reconstructable from that entry alone.

**If `wish_twins_merged` (T above) is non-zero, say so the same way:** T wish
row(s) were deleted because the same book is owned. Filter
`import-history.jsonl` to `type=wish_twin_merged` for the whole dropped rows.

**If `manual_series_flags_cleared` (F above) is non-zero, say so:** F pending
rows had a stale `needs_manual_series_canonical` flag re-checked and cleared
because their series resolves now (BUI-547) — they carry the resolved canonical
`series_name` and will appear in the next CSV export instead of sitting in the
manual bucket forever. The pass only ever clears; it never re-flags a row.

**If `second_copies_credited` (C above) is non-zero, say so too:** C of those
healed duplicates were folded in as a genuine extra copy rather than dropped
outright — `in_collection` was incremented on the surviving row. Logged as
`type=second_copy_credited` in the same `import-history.jsonl`.

**If the Step 5 response's `warnings` array is non-empty, list every entry
below the summary block** — each is already a complete, human-readable
string (not a structured object to reformat), so just enumerate them:

```
Warnings (2):
  - 3 owned collection row(s) have no release_date — this silently defeats
    the year-scoped wish-list conflicts audit (BUI-412). Consider
    backfilling release_date on these rows.
  - Ambiguous reconciliation for 'Amazing Spider-Man #300'
```

These are advisories, not failures — they don't change Step 6's pass/fail
assertions, but they flag real data-quality gaps (e.g. BUI-412's
`null_release_date_owned`) or rows that need manual follow-up, so they must
reach the operator rather than stay buried in the raw JSON. The one exception
is the "owned TWICE" warning (BUI-548): it mirrors the
`owned_duplicate_identities` counter, which Step 6 asserts on, so it IS a
failure.

Some pending rows may legitimately remain: wins for a book the collection
**already owns** (under a different identity) are left pending and logged
`ambiguous_reconciliation` (one of the `warnings` entries above, not just an
`import-history.jsonl` detail). Check `.notes.md` and the server's
`import-history.jsonl` for the audit trail; resolve via the duplicate
win-records cleanup in
`packages/locg-cli/docs/processes/locg-collection-wishlist-sync.md`.

## Common Mistakes

| Mistake | Fix |
|---|---|
| Trying to push wishes in the default sync | The export is wins-only (BUI-208 machine gate — it refuses to emit `In Collection=0`); wishes are a separate opt-in export (`?push_wishes=true`, Step 3b), gated on a clean conflicts audit. Wins can only add; wishes can delete |
| Pushing wishes without cleaning conflicts first | Step 3b is gated on Step 2b reporting **zero** wish-list conflicts. An owned-but-wished entry pushed as In Collection=0 deletes the owned copy |
| Syncing without a backup | Step 1 is mandatory and hard-stops on failure (`POST /api/comics/collection/backup`, BUI-433) |
| Seeing "Deleted from Collection" on upload | A win/wish row should never delete (BUI-122/BUI-200) — STOP, do not upload the rest, report it, restore the Step 1 backup if a deletion landed (`POST /api/comics/collection/restore` with `backup_path=<the value printed in Step 1>`, BUI-433) |
| "Error: timeout" at 0% on small batches | LOCG's import backend is degraded (a `queue_import_comic` XHR shows `(canceled)`); wait and retry later — not a file problem |
| Trusting the row-count arithmetic alone to prove the import reconciled | It structurally cannot (BUI-548). Each unreconciled duplicate is one `added` row, so the arithmetic balances exactly while books quietly become owned twice — that is precisely what happened on 2026-07-27 (`2902 + 46 - 3 = 2945`, exact, 28 books doubled). Step 6 also asserts `owned_duplicate_identities == 0` |
| Claiming success without checking `row_count` against `added - auto_healed_duplicates - wish_twins_merged` | Step 6's check is two-sided (BUI-468): `ROWS_AFTER` must equal `ROWS_BEFORE + added - auto_healed_duplicates - wish_twins_merged` exactly. A large `added` means duplicates were inserted instead of reconciled; a shrink beyond the two deletion counters means rows vanished for an unaccounted reason. Either way — STOP, investigate, restore the backup if needed (`POST /api/comics/collection/restore`) |
| Treating `auto_healed_duplicates`/`second_copies_credited` as buried-in-warnings trivia | Both are top-level Step 5 summary counters — report them by name in Step 7, not just via the `warnings` string (BUI-468). `auto_healed_duplicates` deletes rows; `second_copies_credited` silently increments `in_collection` on a survivor. Both are reversible via `import-history.jsonl` (`type=auto_healed_duplicate_win` / `type=second_copy_credited`) |
| Handing the upload or export back to the user as a manual step | The agent drives both through `aside repl` (BUI-1087, BUI-1485); the user only logs in to LOCG in Aside if needed (Step 2c) |
| A `click` on LOCG's "Yes. I'm Ready." or "Export My Comics" button | Both are plain `<button type="submit">` in a POST form; `click` is a silent no-op (BUI-1343). Use `btn.form.requestSubmit(btn)` and verify the `SUBMITTED` line or the `XLSX` file |
| Splitting one LOCG step across several `aside repl` calls | Each call is a fresh context and its tabs close with it. Write each step as one complete script that opens, acts, prints, and closes |
| Uploading a 1-row CSV | LOCG rejects it ("Something is wrong with that file"); pad with an already-owned row |
| Uploading the `.notes.md` rows | Only the `.csv` files go to LOCG; `.notes.md` lists rows withheld for manual resolution |
