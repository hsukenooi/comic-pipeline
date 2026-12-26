# launchd jobs (Mac Mini)

Checked-in LaunchAgent plists for scheduled jobs that must run on the Mac
Mini, where `COMICS_SERVER_URL` already points at the local comics server.
`scripts/deploy.sh` does **not** install or reload these automatically —
install once by hand (below), same as `docs/reference/sentinel-probe-scheduling.md`
already documents for `com.comics.sentinel-probe.plist` (that one predates
this directory and isn't duplicated here).

Install or reinstall any plist here with one command (BUI-1304):

```bash
scripts/launchd/install.sh com.comics.<name>   # add --dry-run to preview
```

It lints the plist, copies it to `~/Library/LaunchAgents`, unloads, loads
with `-w`, and confirms `launchctl list` shows the label. Run it bare, with
no `cd` or pipe, so its allow rule matches and auto mode never prompts. The
per-job `cp` / `launchctl` blocks below are the same steps spelled out.

## com.comics.slab-watch-collect.plist (BUI-951)

Runs `comic-fmv --slab-watch-collect` monthly — the closest launchd
calendar slot to "every four weeks" (`StartCalendarInterval` has no
four-weekly unit; see the plist's own comment). Heartbeat contract:
`slab-watch-collect` in `docs/reference/job-heartbeat-contract.md`.

Install:

```bash
cp scripts/launchd/com.comics.slab-watch-collect.plist \
  "$HOME/Library/LaunchAgents/com.comics.slab-watch-collect.plist"

launchctl unload "$HOME/Library/LaunchAgents/com.comics.slab-watch-collect.plist" 2>/dev/null || true
launchctl load -w "$HOME/Library/LaunchAgents/com.comics.slab-watch-collect.plist"
```

Verify the wiring end to end without waiting a month — this runs the job
once, now, and the heartbeat it records is the proof:

```bash
launchctl kickstart -k "gui/$(id -u)/com.comics.slab-watch-collect"
comics-api GET /api/comics/health/heartbeats
```

`slab-watch-collect` should read `status: ok` with `success_count >= 1`. If
it still reads `never`, check `~/.comics-server/slab-watch-collect.error.log`
— a heartbeat is only written on exit 0 (every fetch AND every ledger write
this run attempted succeeded; see the contract doc for the exact rule).

`RunAtLoad` is deliberately `false`: loading the agent during a deploy must
not spend provider budget as a side effect (same reasoning as
`sentinel-probe`'s plist).

Re-run the install snippet above (`cp` + `unload`/`load -w`) after any change
to the checked-in plist, including a `SLAB_WATCH_MAX_REQUESTS` override.

## com.comics.unpriced-rerun.plist (BUI-1080)

Runs `comic-fmv --unpriced-rerun` on the 1st of the month at 10:00, after
slab-watch-collect's 09:30. It re-runs the default pricing path (never
`--force`, so hand-priced rows are skipped) over every unpriced row, oldest
`updated_at` first, capped at `UNPRICED_RERUN_MAX_REQUESTS` books per run
(default 150). The ceiling cap is on by default in `comic-fmv`, so the plist
sets nothing for it. Provider keys resolve through `ebay-sold-comps`
exactly as for slab-watch-collect. The log prints BEFORE and AFTER counts
(flagged by reason, capped). Heartbeat contract: `unpriced-rerun` in
`docs/reference/job-heartbeat-contract.md`.

Install:

```bash
cp scripts/launchd/com.comics.unpriced-rerun.plist \
  "$HOME/Library/LaunchAgents/com.comics.unpriced-rerun.plist"

launchctl unload "$HOME/Library/LaunchAgents/com.comics.unpriced-rerun.plist" 2>/dev/null || true
launchctl load -w "$HOME/Library/LaunchAgents/com.comics.unpriced-rerun.plist"
```

For a small first run, uncomment `UNPRICED_RERUN_MAX_REQUESTS` with a small
value (for example `5`) in the installed copy, reload, then:

```bash
launchctl kickstart -k "gui/$(id -u)/com.comics.unpriced-rerun"
comics-api GET /api/comics/health/heartbeats
```

`unpriced-rerun` should read `status: ok`. A heartbeat is only written on exit
0; a failed run POSTs the failure ping instead. Check
`~/.comics-server/unpriced-rerun.log` for the counts and
`unpriced-rerun.error.log` for failures.

## com.comics.ebay-shipped-submit.plist (BUI-1238)

Runs `ebay-shipped --auto-submit` every 3 days. It reads the buyer's eBay
orders (Trading `GetOrders`, 30 days), groups them by tracking number, and
runs `ezship new` once per tracking number the EZShip ledger has not seen.
Non-US ship-from orders and carriers outside EZShip's seven are held and
logged, never submitted. The Comics morning report lists held orders
(BUI-1667). An expired EZShip cookie (exit 3) stops the batch and reports a
heartbeat failure, which the Automations project picks up (BUI-1666). Heartbeat contract: `ebay-shipped-submit` in
`docs/reference/job-heartbeat-contract.md`.

Preconditions: `ebay-auth login` done (user token), `ezship` cookie set,
`apps/ezship` dependencies installed (`npm install`), and `ebay-shipped`
deployed by `scripts/deploy.sh` / `scripts/install.sh`.

Rehearse first, then install. The dry run never calls ezship:

```bash
ebay-shipped --auto-submit --dry-run

cp scripts/launchd/com.comics.ebay-shipped-submit.plist \
  "$HOME/Library/LaunchAgents/com.comics.ebay-shipped-submit.plist"
launchctl unload "$HOME/Library/LaunchAgents/com.comics.ebay-shipped-submit.plist" 2>/dev/null || true
launchctl load -w "$HOME/Library/LaunchAgents/com.comics.ebay-shipped-submit.plist"
```

Logs: `~/.comics-server/ebay-shipped-submit.log` and `.error.log`.

Since BUI-1267 the job runs `scripts/ebay-shipped-and-wins.sh`, which runs
`ebay-shipped --auto-submit` and then `gixen record-wins`. That second step
records new Gixen wins in the collection on the comics server (the
unattended half of `/comic:collection-add`). Wins that need review stay
unseen and appear in the Comics morning report (BUI-1667); run
`/comic:collection-add` to resolve them. It writes no CSV: `/comic:collection-sync` exports pending rows
itself. Each step pings its own heartbeat (`ebay-shipped-submit`,
`record-wins`) and runs whether or not the other failed. Rehearse the
second step without writing anything with `gixen record-win-prep`.

Since BUI-1425 a third step runs `ezship-bound --submit`. It submits non-eBay
orders shipped to the EZShip warehouse (found in Gmail) and holds any order
it can't place in one EZShip category with confidence. Held orders appear in
the Comics morning report (BUI-1667), and an expired cookie (exit 3) is
reported the same way as for `ebay-shipped`. It pings the `ezship-bound-submit` heartbeat and shares
`ebay-shipped`'s run lock and in-flight quarantine. Rehearse it without
submitting by running plain `ezship-bound`, which reports only.

## com.comics.ebay-purchases-pull.plist (BUI-1415)

Runs `ebay-purchases-pull --apply --days 30` weekly. It reads the buyer's
eBay orders (Trading `GetOrders`, read-only) and upserts one purchase record
per order line item into `/api/comics/purchases`, keyed by
`OrderLineItemID`, so the overlapping windows never double-count. Monthly
spend: `GET /api/comics/purchases/spend`. It never buys, never places an
offer, and never writes the collection. No heartbeat contract yet.

Preconditions: `ebay-auth login` done (user token) and `ebay-purchases-pull`
deployed by `scripts/deploy.sh` / `scripts/install.sh`. Rehearse first (the
dry run posts nothing), then install:

```bash
ebay-purchases-pull
scripts/launchd/install.sh com.comics.ebay-purchases-pull
```

Logs: `~/.comics-server/ebay-purchases-pull.log` and `.error.log`.

## com.comics.slab-buttons.plist (BUI-1562)

Runs `ebay-slab-buttons` every five minutes. It reads the Snipe and Skip
presses on the slab alerts, and **a Snipe press adds a real Gixen snipe** at
the max bid the button showed (`slab_alerts.alerted_max_bid`). It replies under
the alert with the result. It is the only `getUpdates` reader:
`ebay-slab-alerts` stopped reading in the same change. Its first run copies the
Telegram offset from the scan's state file while holding the scan's lock.

Deploy the comics server first. An older server ignores `alerted_max_bid`, so
every Snipe press would reply "Run /comic:buy" and add nothing (the scan logs a
warning when it sees that). Then rehearse and install:

```bash
ebay-slab-buttons --dry-run
scripts/launchd/install.sh com.comics.slab-buttons
```

The dry run adds nothing, sends nothing, and leaves the presses unread. Between
the CLI install and this step, presses wait in Telegram (it keeps them 24 h).
To stop sniping from Telegram, set `SLAB_ALERT_READ_BUTTONS` to `0` in both slab
plists and reinstall them.

State: `~/.comics-server/slab-buttons-state.json` (offset, queued presses, and
one record per item it ever tried to add). Do not delete it: the record is what
stops a second add. Logs: `~/.comics-server/slab-buttons.log` and `.error.log`.
Heartbeat: `slab-buttons`.

## com.comics.late-bids.plist (BUI-1656)

Runs `ebay-late-bids` every ten minutes. For raw auctions `comic-fmv` priced
with a range topping $50 or more, it saves the current bid about six hours, one
hour, and 15 minutes before the end, and once, the other copies for sale. It
uses free eBay lookups only (at most four per auction), and never bids.

```bash
ebay-late-bids
scripts/launchd/install.sh com.comics.late-bids
```

Data: `~/.comics-server/late-bids.jsonl`. Logs: `~/.comics-server/late-bids.log`
and `.error.log`. It has no heartbeat: a missed run loses research data only.

## com.comics.em-batch-nightly.plist (BUI-972, Retired)

**Retired in BUI-1584. Do not install it.** The nightly ticket run in
`~/.claude/scripts/ticket-nightly/` works `comics` tickets now, and two jobs would
pick up the same ones. The rest of this section is history.

Ran `scripts/em-batch-nightly.sh` at 01:00 every night: picks up to
`EM_BATCH_NIGHTLY_CAP` (default 8) unassigned `comics` tickets in Today,
Soon, or Someday, and runs `/em-batch mode:autonomous` over them in a fresh
detached worktree, headless, through implement, review, CI, merge, deploy,
and close. Nothing is pushed to the user: each ticket's closing comment in
Linear is the record, and the run's summary is saved under the state dir.
With fewer than three tickets the prompt forces one Sonnet sub-agent per
ticket (`EM_BATCH_NIGHTLY_SMALL_DELEGATE=0` disables, BUI-1297).
The wrapper's header documents the knobs and the `--dry-run` / `--tickets` /
`--resume-run` switches.

Preconditions, all user-authored (the run never widens its own permissions):

- The allow rules in `.claude/settings.local.json` of the shared checkout
  (listed in `.claude/em-batch.md` under **Unattended**). The run loads
  that file with `--settings` and runs with `--permission-prompts none`, so
  a missing rule is a denied step and a held ticket, never a hung job.
- `gh auth status` green and `~/.config/linear/credentials.toml` readable
  for the launchd user.

Install:

```bash
cp scripts/launchd/com.comics.em-batch-nightly.plist \
  "$HOME/Library/LaunchAgents/com.comics.em-batch-nightly.plist"
launchctl unload "$HOME/Library/LaunchAgents/com.comics.em-batch-nightly.plist" 2>/dev/null || true
launchctl load -w "$HOME/Library/LaunchAgents/com.comics.em-batch-nightly.plist"
```

Check the wiring without a model run, then run it for real once:

```bash
scripts/em-batch-nightly.sh --dry-run
launchctl kickstart -k "gui/$(id -u)/com.comics.em-batch-nightly"
tail -f ~/Library/Logs/em-batch-nightly.log
```

Per-run state (prompt, raw result JSON, summary, handoff) lands in
`~/.local/state/em-batch-nightly/runs/<date>/`. Turn the job off with
`launchctl unload -w` on the installed plist; a lock directory under
`~/.local/state/em-batch-nightly/` keeps two runs from overlapping.

## External drive gate (BUI-1501)

`require-volume.sh` runs a job only when an external volume is mounted:

```bash
/bin/bash ~/Projects/comic-pipeline/scripts/launchd/require-volume.sh \
  "/Volumes/Samsung SSD 990 Pro 2TB Media" <command> [args...]
```

It waits up to `REQUIRE_VOLUME_WAIT` seconds (default 60) for the mount. If the
drive is still missing, it writes an `ERROR BUI-1501` line to the job's error
log, sends a Telegram alert (the same `notify_failure` that `slab-alerts`
uses), and exits 75 without running the command. Keep
the wrapper on the internal disk: a script stored on the drive cannot detect the
drive's absence (bash exits 127 and nothing alerts).

Only jobs that read the drive use the gate. None does now: the last one,
`com.comics.grader-collect-fast`, was uninstalled on 2026-12-26 when its
collection dates had passed (BUI-1663). `ebay-purchases-pull`,
`sentinel-probe`, `slab-alerts`, `slab-buttons`, `slab-watch-collect`, and `unpriced-rerun` run
`uv` tools installed from this repo on the internal disk, so they do not need
the drive. Gating them would make them fail whenever the drive is out. If the
repo or the `uv` tool envs ever move to the drive, wrap those jobs too.
