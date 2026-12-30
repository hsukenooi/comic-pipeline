---
name: comic:buy
description: "End-to-end comic bidding workflow. Takes eBay URLs, identifies comics, checks your collection, calculates FMV, and adds snipes to Gixen. Orchestrates /comic:identify, /comic:collection-check, /comic:fmv, and /comic:snipe-add sequentially."
---

# Comic Buy

End-to-end workflow for sniping eBay comic book auctions. This is the orchestrator — it runs the four leaf skills in sequence, passing output between them and stopping at each step for user confirmation.

Each leaf skill is also usable standalone. Use this when the user provides eBay URLs and wants the full flow.

---

## Execution Pattern

Each step either reads a leaf skill inline and follows it (`identify.md` at
Step 1, `grade.md` at Step 2.5), calls a CLI directly and interprets its
output (Steps 2, 3, 5, 6), or reads a column the previous step already put in
context (Step 1.5, the condition-defect gate — no call of its own).
No step dispatches a leaf skill's executor contract
to a sub-agent: the collection check is one CLI call (BUI-504), and
verification rides along in Step 5's output and is read as JSON at Step 6
(BUI-507). Leaf skills stay usable standalone — some (e.g. `verify.md`) carry
a self-contained executor contract for that case; the buy flow doesn't route
through it. Use full skill paths (e.g.
`~/Projects/comic-pipeline/.claude/commands/comic/grade.md`), not bare filenames.

At each step, present results to the user and wait for approval before proceeding.

### Sub-agent reuse — SendMessage, not respawn (BUI-366)

The one long-lived sub-agent in this flow is the **identifier agent (Step 1)** —
named at spawn, it stays addressable and answers a follow-up like "is item N a
first print?" from one `ebay-fetch --json <id>` call on that listing (item
specifics, description text, printing/variant evidence that never enter this
context). Route those via `SendMessage({to: <name>, message: ...})` rather than
respawning; see identify.md § Follow-ups. There is no snipe-add sub-agent to
reuse (Step 5 is inline). Reuse never skips a gate — routed work still goes
through the same approvals as first-pass work. Full BUI-361/BUI-366 rationale:
`docs/solutions/workflow-issues/buy-orchestrator-dispatch-pattern-and-comic-id-chain.md`.

---

## Step 0: Resolve the server

Resolve `COMICS_SERVER_URL` **once, up front** via the shared comics-server
convention (BUI-172), so every server-touching step — including Step 1's seller
advisory — uses the same resolved URL (BUI-154):

```bash
source "$(git rev-parse --show-toplevel)/scripts/comics-server.sh"
comics_resolve_server || exit 1   # sets + exports COMICS_SERVER_URL
```

Without this, Step 1's seller-reliability advisory silently no-ops for the whole run (BUI-154). The leaf skills still health-gate the server at their own steps.

---

## Step 1: Identify

Read `~/Projects/comic-pipeline/.claude/commands/comic/identify.md` and follow it — name the identifier subagent (e.g. `comic-identifier`) at spawn time (BUI-366) so it stays addressable for follow-ups (§ Sub-agent reuse above; identify.md § Follow-ups).

**Input:** eBay URLs from the user, or a `seller-scan --json` blob (BUI-576) — pull each match's `item_id` and fetch it fresh exactly as for a bare URL; the blob is an item_id source only, never a data source (carrying forward its title/price/end-time is the BUI-572 staleness trap). `wish_name` and `match_score` may ride along as display context — never as anything a later step reads or decides on.
**Output:** Identification table (comic, issue, grade, variant, auction vs BIN, **current price**, **bid count**, **seller**, **seller-disclosed condition defects**).

Gate: user confirms identifications are correct. Flag Buy It Now listings — they're skipped at the Gixen step. The table's **Current Price**, **Bids**, and **Ends** (raw `end_date_iso`) columns carry forward for Steps 4–5, together with the wall-clock time this table was captured (`identified_at`) — Step 4 owns the no-re-fetch rule and the data-age threshold that conditions it (BUI-359/BUI-567).

**Certified (slab) rows (BUI-923):** the identify table's `Cert`/`PQ` columns (identify.md) mean the working list also carries `certifier` (`cgc`/`cbcs`/`other`), the certified numeric `grade`, `cert_number`, `label`, `page_quality`, and `listing_type` for any row with `grade_source: certified` — carry these straight through, don't re-derive them. A certified grade is sealed by the grading company, so it carries no grade risk: Step 2.5 skips these rows outright.

### Seller reliability advisory (BUI-78)

For each distinct seller in the table, query their grading track record (cheap local GET; best-effort — on error treat as no history and proceed). `COMICS_SERVER_URL` is resolved in Step 0, so this call reaches the server:

```bash
curl -s "$COMICS_SERVER_URL/api/seller-reliability?seller=<seller_username>"
```

When `sample_size >= 1`, surface a line before the grade (Step 2.5) / bid-aggressiveness decision:

> ⚠️ Seller `beatlebluecat` has over-stated condition by ~**+1.5** grade points (n=4 prior assessments). Consider photo-grading this listing to verify condition before bidding.

- `avg_deviation` is `seller_grade − photo_grade` (**positive = over-grades**; render with an explicit sign). For `sample_size` 1–2, prefix **"early signal —"** and soften the wording.
- `sample_size == 0` (or any error / no server): show nothing.
- Advisory only — it never changes the grade, FMV, or max bid automatically.

---

## Step 1.5: Condition Defect Gate (standing rule, BUI-919, BUI-1496)

**Standing buy rule, 2026-09-16: never carry a book to purchase whose seller-disclosed condition text names moisture damage, rust, or a loose/detached staple — at any price and any stated grade.** All three get worse in storage rather than merely looking bad: moisture keeps spreading and reaches neighbouring books, staple rust stains the paper around it and transfers, and a book whose staple no longer holds will not hold its grade. A cheap copy with any of them is a book you replace later, not a placeholder you upgrade — $0.99 books have been cut under this rule.

**Extended 2026-12-10 (BUI-1496): tape, missing pieces, and a grade floor.** Hsu Ken does not want books with tape on the book or a missing piece (a named missing piece or chunk, a cut coupon or value stamp, a missing page, centerfold, or cover). Edge chipping ("minor spine chipping", "chipped edges") is **not** a missing piece, and tape on a bag or board does not count. **Any book graded 3.5 or lower is cut**, raw or slabbed: the floor uses the stated seller grade here (item specifics, title, or slab label; never the store-boilerplate description) and the photo grade after Step 2.5. A listing with no grade is not cut by the floor; it goes to the grader.

**Extended 2026-12-30: a serious spine roll.** Text that calls the roll serious ("heavy spine roll", "wrecked by a serious roll at the spine side") cuts the book. A slight, minor, or moderate roll, or one with no severity word, does not: it is graded by eye.

The gate is already computed. Step 1's table carries a **`Defects`** column (between `Notes` and `Cert`), and `ebay-fetch --json` carries the same finding as `condition_defects` — a list of `{code, phrase, source}` where `code` is `moisture` / `rust` / `loose_staple` / `tape` / `missing_piece` / `spine_roll` / `grade_floor`, `phrase` is the seller's own words that fired, and `source` is `condition_description` (the seller's free-text note, eBay's `conditionDescription`), `title`, or `description` (the full item description, HTML stripped; eBay's `description`, not `shortDescription`). An **empty list means "scanned, nothing found"**, never "not checked": the field is always present. The raw note is echoed as `condition_description` for the same rows. A `grade_floor` finding has `source: "grade"` and quotes the seller grade as its `phrase` (cell text: `graded 3.5 or lower: "VG-"`).

**Drop every row whose `Defects` cell is non-blank, and print each drop with its reason.** Mirror `/comic:seller-scan`'s no-silent-drops format (the **No silent drops** paragraph in seller-scan.md § Verification is already done inside the script) — one line per drop, naming the listing, the defect, and the phrase:

```
Dropped 4 listing(s) on the condition-defect rule (BUI-919):
  - [3] The X-Men #26  —  rust: "rusty staple"  (seller note: "VG condition, rusty staple, manufactured with one staple, staining")
  - [5] The X-Men #71  —  loose/detached staple: "cover detached both staples"
  - [6] Detective Comics #400  —  loose/detached staple: "1st wrap detached top staple"
  - [7] Detective Comics #477  —  loose/detached staple: "1st 5 wraps detached bottom staple"
```

Quote the full `condition_description` alongside the phrase whenever the phrase alone is ambiguous, so the user can judge the drop without reopening the listing.

Then **remove those rows from the working list** before Step 2. Running the gate here rather than just before Step 3 is deliberate: nothing downstream — no ownership check, no photo-grading sub-agent, no FMV provider request — is spent on a book that is already out, and the book still never reaches the FMV step, which is what the rule requires.

- **The rule is not negotiable; a misread of the text is.** Never argue a book back in because it is cheap, high-graded or a grail — that is exactly the argument the rule exists to overrule. Do offer the user an override when the classifier plainly misread the words: a `title`-sourced `rust` hit on "Rusty" the New Mutants character reads very differently from a `condition_description` note reading "rusty staple", which is why the phrase and its source are printed. Re-add a row the user clears and carry on.
- **Never infer the verdict yourself from the note text** — read the `Defects` column / `condition_defects` field. The classifier (`apps/ebay/src/condition_defects.py`) is the single tested definition of the rule, including what is deliberately *out* of scope: plain "staining", "foxing" and "tanning" are **not** triggers (a seller who writes "moisture damage" when they mean water writes plain "staining" otherwise, so the separate vocabulary is the signal), and neither are a spine split or edge chipping. Tape and missing pieces **are** triggers since BUI-1496 (`tape`, `missing_piece`). The one cover case filed as `loose_staple` is the pair of covers coming off the interior ("Covers detached from interior", "Covers only attached on left side of bottom staple", "Covers re-attached to interior with extra staples", "tape inside spine to re-attach detached covers"); a lone "front cover detached" is still a hand call for Step 2.5. A hedge is not a negation either — "minimal rust" is rust.
- **A blank `Defects` cell is not a clean bill of health.** Most listings carry no `conditionDescription` at all — the seller wrote nothing, so there was nothing to read. Structural damage still shows up in the photos at Step 2.5.

---

## Step 2: Collection Check

The check is **one CLI call** (BUI-504) — no executor sub-agent. Build
`items.json` from the working list (one entry per comic: `series`, `issue`, the
Step 1 **Year column verbatim** — blank stays blank, never backfill it
(collection-check.md § Input shape owns the BUI-316/BUI-129 forwarding rule) —
and `variant` when present), then:

```bash
locg collection check-batch items.json --table
```

**Wish-list tier (BUI-1497):** the `Tier` column (JSON: `wish_tier`) says how much the user wants the book: Must-Have, Want, or Fill-In. A dash means it isn't wished. Carry `wish_tier` into the working list for Step 3, and list Must-Have rows first, then Want, in every table from here on. Never infer or change a tier yourself.

`items.json` is `{"items":[{"series","issue","year"?,"variant"?}]}`. The CLI
resolves the comics server, health-gates it, runs the batch check, applies the
stale-cache downgrade, and computes the advisory false-match flags (Patterns
A / C / D / D2 / D3 / E) in the `Notes` column. Present the `--table` output —
collection membership from the server-side cache (may lag LOCG by up to N days,
shown as "Cache Age").

**Hard STOP (R11) is the exit code:** a **non-zero exit** means the check
failed (unreachable server, non-200, timeout, never-imported 409) and rendered
NO verdicts. Halt the run at this step and tell the user — never treat a
non-zero exit as "not in collection", and never proceed to bidding without real
verdicts (a `0` exit).

Gate: user decides whether to skip duplicates or continue (condition upgrades
are legitimate). Route stale-cache rows and flagged rows (Patterns A / C / D /
D2 / D3 / E in the `Notes` column) through collection-check.md's § Decision
gate — the user resolves each; the flags FLAG, never DECIDE, so never
act on the raw verdict of a flagged row.

Remove skipped comics from the working list before Step 2.5.

### Aim for about 10 bids per seller (BUI-1686)

More bids with one seller is what lowers shipping: about $7.40 a book at one or two bids, and $1.57 at 11 to 20. At this gate, before anything is spent on grading and pricing, count the auctions left per seller. Count copies of one book once. For each seller with fewer than 10, show the count and suggest one of these:

- **Look for More** – Run `/comic:seller-scan` on the seller, and add the matches the user picks to this run.
- **Wait** – Leave the seller's books out until they list more. Say when the first auction ends, because waiting loses those books.

It's a target, not a minimum. The user can overrule it, and a Must-Have never waits. Never drop a book only because its seller is below 10.

### Duplicate listings of the same comic → Gixen bid group (BUI-363)

When the working list has **2+ listings of the same comic** and the user wants
**at most one copy**, keep every copy (don't drop later-ending ones), let each
still flow through grade/FMV individually (per-copy max bids may differ by
grade), and mark them a bid-group candidate to apply as a shared `"group": N` at
Step 5 (omit it if the user genuinely wants multiple copies). The rules for safe
grouping are owned by `snipe-add.md` § Bid groups — this step only surfaces the
candidates.

### Standard over newsstand (standing rule, BUI-1622)

Hsu Ken prefers standard editions: "The latter costs more and to me the distinction isn't important" (2026-12-24). A listing that doesn't say "Newsstand" counts as standard. Apply this at Step 4, once grades and prices are known:

- **Both Editions Listed** – When the grades are within 0.5 of each other, recommend the standard copy and mark the newsstand copy `backup` in Notes. Close End Times is the exception.
- **Newsstand Cheaper** – At a similar grade, recommend the newsstand copy when its price plus shipping is lower. For an auction, use the current bid and say it can still change.
- **Shipping Rule Still Applies** – Step 5's shipping rule checks whichever copy you bid on.
- **Shipping Unknown** – Step 1's table has no shipping column. When shipping could decide a standard/newsstand pair, ask the identifier agent (identify.md § Follow-ups) for those item IDs' `shipping` from one `ebay-fetch --json <id> <id>` call. It's in USD, and `0` means free. A `null` or missing value is unknown unless the user gives the cost. Unknown is never free. If either copy's shipping is unknown, don't apply Newsstand Cheaper: recommend the standard copy. If the newsstand price alone is lower, put the price gap and "shipping unknown" in Notes so the user can check at the gate.
- **Newsstand Only** – Keep the listing and treat it like any other. Never drop a book for being a newsstand copy.
- **No Premium** – Never raise a max bid because a copy is newsstand. When both editions are listed at a similar grade, the newsstand copy's max bid is never above the standard copy's. This cap wins over Step 3's tier minimum: compare against the standard copy's final max bid, after its own minimum. If the newsstand number is higher, lower it and record that as a `change`. Show only the lowered number, never the raised one. For example, a $25 newsstand minimum against a $15 standard bid becomes $15. A newsstand-only listing still gets the minimum.
- **Close End Times** – If the two auctions end within about 2 minutes of each other, they can't share a bid group. That rule is in `snipe-add.md` § Bid groups. Recommend only the standard copy, even if the newsstand copy is cheaper. Don't mark the newsstand copy `backup`, and say why in Notes. Have the user pick one copy at the Step 4 gate. Never add both ungrouped, because both could win.

This only sets the recommendation. The user still picks at the Step 4 gate, and the bid-group rule above still applies, except under Close End Times. A Gixen group bids in end-time order, not by preference, so if the newsstand copy ends first, tell the user it could win before the standard copy is tried.

---

## Step 2.5: Grade Ungraded Comics (conditional)

**Run after the collection check** — only grade comics that survived it (no point assessing condition on a comic the user is skipping). **Skip every certified row outright** (`certifier` set to `cgc`/`cbcs`/`other`, BUI-923) — a CGC/CBCS grade is sealed by the grading company, carries no grade risk, and photo-grading it has nothing to add. Inspect the *remaining* working list for comics where `grade_source` is `"missing"` AND no grade signal appeared in the title or description.

**If any such comics remain:** read `~/Projects/comic-pipeline/.claude/commands/comic/grade.md` and follow it for those listings only.

- Pass only the ungraded item IDs — already-graded comics skip this step
- The skill downloads photos via the eBay Browse API and dispatches the **`comic-grader` subagent** by type per comic (value-gated: 1 grader for cheap/unambiguous lots, a 3-grader panel for high-value or boundary-ambiguous ones). The grader persona + OUTPUT FORMAT contract lives in `.claude/agents/comic-grader.md` (scoped `Read, Bash`); grade.md passes it only the dynamic per-comic inputs
- **Decision-sensitivity gate (default here, BUI-1085):** tell grade.md to run with `SENSITIVITY_GATE=on`, and give it each book's Step 2 `wish_tier` for the probe (BUI-1497). A book that tripped only the value trigger escalates to the 3-grader panel only if the first grader's grade range, priced at both ends with `comic-fmv --probe` (the no-write mode: nothing is stored, so no price lands for a grade nobody confirmed), crosses the bid cap against grade.md Step 1's printed `est_close` (BUI-992, never `current_price`) within `CAP_DECISION_TOLERANCE`. grade.md Step 2 owns the exact probe commands, the decide rule, and the cases that escalate by default. A probe row has no `comic_id`/`fmv_id` and is never carried into Step 3 or Step 5; Step 3 still prices the confirmed grade with a normal `comic-fmv` run.
- Use the consensus grade output as the grade for Step 3 — and carry the **Confidence** column forward as `grade_confidence` (FMV uses it to haircut the bid cap when grade confidence is low)

Present the photo-assessed grades to the user before proceeding:

```
| # | Comic | Seller Grade | Photo Grade | Confidence | Source |
|---|---|---|---|---|---|
| 1 | Amazing Spider-Man #300 | NM- | — | — | seller stated |
| 2 | Fantastic Four #48 | ⚠️ not stated | 5.0 VG/FN | MEDIUM-LOW | photo assessed |
```

Gate: user confirms the assessed grades (or overrides any) before FMV. Map the grade skill's confidence to `grade_confidence` for Step 3, preserving all four levels: HIGH → `high`, MEDIUM → `medium`, MEDIUM-LOW → `medium-low`, LOW → `low` — don't collapse MEDIUM-LOW into `low`; fmv.md owns the haircut each level applies.

**Preserve the raw photo consensus.** Keep the grader's consensus point estimate as its own working-list field (`photo_grade`), distinct from the grade the user confirms/overrides for FMV (`grade`). Step 5 stores `photo_grade` for seller-deviation analytics — it must be the *raw* assessment, never the override.

### After Step 2.5: photo-grade floor and photo defects (BUI-1496)

Before Step 3, **drop every graded book whose photo grade is 3.5 or lower, or whose grader output reports tape, a missing piece, or a serious spine roll** on its `RULE DEFECTS:` line (`grade-seats` prints it as `Rule defects (BUI-1496, cut the book): ...`; its `--json` carries `rule_defects` per seat). Any one seat reporting it is enough. Edge chipping is not a missing piece, so a `RULE DEFECTS: none` with chipping noted elsewhere stays in. Print each drop the same way as Step 1.5:

```
Dropped 2 listing(s) on the condition-defect rule (BUI-1496):
  - [2] Fantastic Four #48  —  photo grade 3.0 is 3.5 or lower
  - [4] Avengers #4  —  grader reports tape: "tape – inside spine, 3 inches"
```

The photo grade outranks the seller grade for the floor. The user's grade override (above) does not lift a photo-grade drop: the rule is not negotiable, but a plain misread is, the same as Step 1.5.

**If all comics already have a stated grade:** skip grading by default. **Optionally offer to "grade anyway"** for a stated-grade listing — recommended when the Step 1 advisory flagged the seller as an over-grader, or for a high-value book — since photo-grading a stated-grade listing is the only way the seller-deviation signal (BUI-78) accumulates for over-graders (who almost always state a grade). Keep it user-gated, not automatic. **Never offer "grade anyway" for a certified row** — there is no seller-deviation signal to measure against a sealed CGC/CBCS grade, and no grade risk to reduce.

---

## Step 3: FMV

Every row that reaches this step has already cleared Step 1.5's condition-defect gate. Don't re-add a dropped row here — a book the standing rule refused is out regardless of what it prices at, and pricing it spends a provider request on a book you will not bid on.

Run `comic-fmv` directly — do not read `fmv.md` mid-flow. The CLI handles fetch (via `ebay-sold-comps`), cache, dedup, IQR, quartiles, confidence rubric, self-exclusion, and DB upsert.

```bash
comic-fmv --batch <working_list.json> --out <results.json> --brief
```

**Input:** Working list JSON: `[{item_id, title, issue, year, publisher?, variant?, grade, grade_confidence?, wish_tier?, locg_id?, locg_variant_id?, notes?, seller?, listing_type?}, ...]` for the comics that survived collection check (with photo-assessed grades from Step 2.5 if applicable). Pass `seller` and `listing_type` straight from Step 1: on a raw row they change no price, and they let the accuracy report score every priced auction (BUI-1638). **Pass `publisher` whenever you know it — including Marvel and DC (BUI-566)** — and `variant` for non-base editions; both feed FMV accuracy (BUI-161). `ebay-sold-comps` applies per-publisher policy centrally (Marvel → `marvel`; DC and its imprints → nothing, a safe no-op; indie → the name verbatim), so withholding the field only ever loses signal. `fmv.md` owns the per-publisher detail and the limits of what the qualifier can disambiguate. Include `grade_confidence` (`high`|`medium`|`medium-low`|`low` — all four levels; fmv.md owns the haircut each applies) for comics graded from photos in Step 2.5; omit it for seller-stated grades — an absent `grade_confidence` means no photo haircut (Step 3's `max_bid` rules apply unchanged).

**Certified (slab) rows (BUI-930)** carry the same `item_id`/`title`/`issue`/`year`/`grade` plus `certifier`, `label`, `page_quality`, `cert_number`, and `listing_type` — pass Step 1's values straight through. **Drop `grade_confidence` for these rows**; `comic-fmv` ignores it (a certified grade is not a photo judgement), so sending one is a no-op, not a haircut. A certified row never touches the raw market: no raw pool, no CGC-proxy rescue, no cross check, no ungraded anchor, no first-party comps, and none of §7a's discount factors — it prices from that certifier's own slab sales at that label only.

**Output:** Human FMV table to stdout, followed by one compact JSON line per row (`--brief`, BUI-362; `fmv_low`/`fmv_high`/`fmv_notes` added BUI-505; `source` added BUI-549; `certifier`/`label`/`pricing_basis` added BUI-930; `provenance` added BUI-949; `active_ask_low`/`active_ask_n` added BUI-954; `proposal` added BUI-1569): `{item_id, comic_id, fmv_id, max_bid, fmv_low, fmv_high, fmv_notes, flag_reason, confidence, source, certifier, label, pricing_basis, provenance, active_ask_low, active_ask_n, proposal}`. `proposal` is `{path, max_bid, evidence, curated, old_cap}` on a refused row and `null` on every other row (see Refused rows below). `active_ask_low`/`active_ask_n` are the lowest current Buy It Now ask on a refused row, when one was found. It is an ask, not a sold price: never propose it. The row's `proposal.evidence` already quotes it. `certifier`/`label`/`pricing_basis` are `null` on a raw row (unchanged shape for every existing consumer) and carry the price identity (`certifier`, `label`) plus how the band was produced (`pricing_basis`: `direct`|`lone_sale`|`interpolated`|`ladder`|`proxy`) on a priced row — thread `certifier`/`label`/`cert_number` into `gixen build-batch` at Step 5 the same way `comic_id`/`fmv_id` already are. `provenance` (BUI-949) is never `null` — a short "what the price rests on" string built straight from the structured fields (never parsed out of `fmv_notes`): `exact n2`/`ladder 4 rungs` (+ `pq widened`/`ledger-drop N`) on a priced certified row, `direct n7`/`interpolated n5`/`proxy n3` (+ `haircut grade`/`haircut fmv`/`haircut both` below the standard 0.80 factor) on a priced raw row, `refused <reason>` or the bare `<reason>` on a refused row, `n/a` or a skip token otherwise — carry it into Step 4's table and present it at both decision points: the BIN stop, and the max-bid approval gate. (Any skip-count summary lines print to stderr, not stdout — BUI-549 — so stdout under `--brief` is pure JSON Lines.) The full structured JSON still lands at `--out`, but **do not read the `--out` file into context** — it's dominated by `queries_used`/`trimmed_pool` (~6k tokens for 7 rows). The brief lines carry everything Steps 4–5 need; keep `--out` on disk for deep dives only (e.g. inspecting the comp pool when CV >100%).

Each brief line includes the internal `comic_id` (and `fmv_id`) returned by `POST /api/comics`. These IDs are how `bids.comic_id` / `bids.fmv_id` get populated downstream — capture them now so Step 5 can thread them into `gixen add-batch` (via `gixen build-batch`, BUI-435). A row with `comic_id: null` means the DB upsert was skipped (no FMV computed, e.g. `n=0`) — that row will not be linkable; flag it before the user approves a max bid. Full rationale for why this capture matters (PER-140): `docs/solutions/workflow-issues/buy-orchestrator-dispatch-pattern-and-comic-id-chain.md`.

**Refused rows (BUI-86/BUI-1569):** a row whose `flag_reason` is set has no honest price: `fmv_low`/`fmv_high` are `null`. It still has a real `comic_id`, so gate on `flag_reason`, not on `comic_id: null`. Every refused row carries a `proposal`, and Step 4 puts them all in one table:

- **Ceiling Cap** (`path: "ceiling_cap"`) – `proposal.max_bid` is a bid cap built from the sales above the target grade (0.70 x the median of the lowest grade at or above it, rounded down), not a fair value. A cap this low usually loses the auction. Never raise it, apply a bid rung to it, or show it as an FMV.
- **Skip** (`path: "skip"`) – there is no number to propose, and `proposal.evidence` says why. Never derive one from the evidence, a Buy It Now ask, or the comp pool.

"Curated" means a price the user set or approved outside the pricing math. `proposal.curated: true` means the cap was saved on an earlier run (`source: "skipped_hand_priced"`): the CLI reuses it and does not recompute it. It still needs approval for this auction. A saved cap is offered only when it was saved for the same year as this auction. Otherwise the path is `skip`, and the evidence shows the cap with "NOT OFFERED, its volume was never confirmed". `proposal.old_cap: true` means it was saved more than 30 days ago. A normal run never replaces a curated cap, however old. To price such a book again:

1. Run `comic-fmv --force` on a batch file that holds only that book. `--force` replaces every curated cap in its batch, so never use it on the full list.
2. Re-run the full Step 3 command without `--force`, and use its new results and brief files from here on.

A row with a `comic_id` but no `flag_reason`, no `max_bid`, and no `fmv_high` is not a refusal: this run found no usable sales, and the comics server kept the price from an earlier run. Say so, and take the user's own number or a skip in the same decisions file.

**Ledger-advisory rows (BUI-663):** a row with `source: "ledger-advisory"` is the one degraded shape that *looks* priced — it has a real `fmv_low`/`fmv_high` and a `null` `flag_reason` — but its `max_bid` is `null` and its `comic_id`/`fmv_id` are `null` too. The sold-comps fetch FAILED for that book, so `comic-fmv` priced it from the **comps ledger** (stored comps from past runs) and deliberately withheld the bid cap; nothing was written to the comics server, so there is nothing for Step 5 to link a snipe to. **Gate on `source` — before both checks below, since neither catches it**: the `comic_id: null` check would read it as "no FMV computed" (it was computed, just not persisted) and the `flag_reason` check would miss it entirely. It has no `proposal`. Surface it as **advisory (ledger)**, show the band with an explicit "not a live price, no proposed cap" note, and offer the user two routes: fix the provider outage and re-run `comic-fmv` for a real price, or type their own max bid (a `change` in the Step 4 decisions file, which bids it without saving a price). **Never propose a max bid derived from an advisory band** — not `0.8 × fmv_high`, not anything. The whole reason this row is allowed to exist is that it carries no cap.

**Lookup-error rows (BUI-544/BUI-549):** a row with `source: "skipped_lookup_error"` has every pricing field null too — same shape as an ordinary unpriced/no-comps row — but for a different reason: the comics-server lookup that answers "is this price curated?" FAILED, so the CLI left the row completely untouched rather than risk overwriting a curated price. It is a system failure, not a refusal, and has no `proposal`. Do **not** present it as a genuine zero-comps book. Gate on `source` to catch it before the `flag_reason`/`comic_id` checks: surface it as a system failure (comics-server lookup failed for this book) and tell the user to check the server and re-run `comic-fmv` — `--force` does not bypass this skip.

**Schema-mismatch rows (BUI-930):** a row with `source: "skipped_schema_mismatch"` is the same class of system failure, for certified rows only. Before pricing any certified book, `comic-fmv` probes the comics server for a `certifier` key on its `GET /api/comics` rows; when the server predates BUI-924/925 and lacks it, every certified row in the batch is refused with `comic_id`/`fmv_id`/`db_row` all `null` — nothing was fetched or written, because on an old server a slab price would silently land on the raw row at the same grade. Present it the same way as a lookup-error row: a system failure (comics server needs the BUI-924/925 migration), not a pricing verdict — tell the user to deploy the server and re-run.

**BIN certified rows (R34, BUI-930):** a certified row with `listing_type: "BIN"` still gets fetched, priced, and written — the band and comps are real — but `max_bid` is withheld on purpose (same shape as a ledger-advisory row: real band, null cap). Present the band and confidence; there is no offer, no watch, and no snipe for it — the user buys it by hand at or under the band. This is unrelated to the ordinary "flag Buy It Now listings, skip at the Gixen step" rule above; a BIN certified row still gets priced, it just never reaches Step 5.

Flags worth knowing:
- `--max-age-days N` (default 7) — reuses FMVs already in the comics server's DB if `fmv_updated_at` is recent; rarely engages inside `/comic:buy` since this flow never resolves a `locg_id` (BUI-153 — see the doc link above for why).
- `--force` — bypasses both the sold-comps response cache and the DB cache; use only when you suspect a stale comp pool, or to price an old curated cap again (above)

**Provider request budget (BUI-570).** The sold-comps.com API is a shared, finite budget, and this step is where a run spends it. Before a batch above ~50 books:

- **A book is not one request.** `ebay-sold-comps` runs a base query plus up to five conditional query tiers per book. A 66-book batch is a low-hundreds-of-requests batch.
- **Run the whole surviving list in ONE `comic-fmv --batch` call.** The BUI-535 circuit breaker is scoped to a single invocation, so splitting the batch re-arms its 5-consecutive-error trip cost once per chunk instead of paying it once. There is **no `--max-workers` on `comic-fmv`** (it's an `ebay-sold-comps` flag this path can't set) — don't offer throttling that doesn't exist.
- **Re-runs compound; the breaker resets but the quota does not.** A fresh run starting with an untripped breaker is not a fresh budget. Re-running identical books inside 7 days hits the query cache and is free — but **`--force`, or any changed query input (adding `publisher`, filling in `year`, fixing a `title`), misses the cache and re-spends the batch at full price.**
- **Design one diagnostic pass.** If a price looks wrong, work out what would answer the question and ask it once over the full set. A small probe followed by a large re-run is what exhausted the budget on 2026-07-31: ~107 book-queries across four runs tripped both providers' breakers, and the final fetch returned `comps=0` for 27 of 30 books.
- **A breaker-tripped zero is shape-identical to a genuine no-comps book.** Watch stderr for `<provider> appears down — N consecutive errors, circuit breaker tripped (BUI-535)`. Before reporting any book as illiquid after a large or repeated run, project the `breaker_tripped` count off `--out` (don't read the file into context, per the Output note above):

```bash
python3 -c "import json; r=json.load(open('<results.json>')); print(sum(1 for x in r if x.get('breaker_tripped')), 'of', len(r), 'rows breaker-affected')"
```

**Confidence rubric:** `docs/conventions/fmv-math-spec.md` §8 owns the n/CV thresholds and the wide-window MEDIUM cap. The CLI returns these labels directly (in the human table and on each brief line; the `window` used lives in the `--out` JSON) — surface them as-is in your presentation.

**Flagging rules** (apply when presenting the table to the user):
- `source: "ledger-advisory"` (BUI-663) → present as **advisory (ledger)**, show the band, propose **no** max bid. Check this BEFORE `flag_reason` — the row's `flag_reason` is null, so the rule below will not catch it (see the ledger-advisory note in Step 3)
- `flag_reason` set → the row goes in Step 4's refused-books table, not the priced table
- LOW or MEDIUM-LOW with `n ≤ 3` → call out explicitly; user may want to skip or set a conservative max
- Auction ends within 24h → mark with **⚠️ ends <date>** in the Notes column. Always surface urgency before max-bid approval
- CV >100% → suspect a wild outlier survived; check the comp pool in the JSON output
- "CGC proxy" in Notes → confidence is capped at MEDIUM-LOW regardless of comp count

If the CLI fails, fall back to the manual procedure in `~/Projects/comic-pipeline/.claude/commands/comic/fmv.md`. Otherwise present the table directly.

---

## Step 4: Compute Max Bids

The CLI returns `max_bid` per row. On a raw row in the VERY HIGH, HIGH, or MEDIUM tier with no photo haircut, `max_bid = round_clean(1.00 × median)`, never above `fmv_high` (BUI-1219: the brief line carries `bid_tier` and `bid_basis: "median"`, and the table shows `$X med`). **Tier minimum (BUI-1497):** a raw `must_have` or `want` row bids at least `round_clean(0.80 × fmv_high)`, unless its photo `grade_confidence` is `medium-low` or `low`. When that raised the bid, the brief line carries the lower number as `default_max_bid`: show the Max Bid cell as `Must-Have: $80 (default $60)` so the user can pick either. The server's `recomputed_cap` advisory may fire on such a row at Step 5, which is expected. Never apply the minimum by hand to a refused, advisory, certified, or CGC-proxy row. A newsstand copy listed beside a standard copy can be capped below the minimum (Step 2's § Standard over newsstand). Every other row is `max_bid = round_clean(bid_factor × fmv_high)` (`bid_basis: "high"`). On a certified (slab) row the high is `bid_high` from the brief line, not `fmv_high`: BUI-1242 widened the published slab band ±15%, and the bid never rides the widened top (never compute a slab cap from `fmv_high`). `bid_factor` is `0.80` by default; `docs/conventions/fmv-math-spec.md` §6 owns the haircut logic that lowers it when grade or comp confidence is low (see Step 2.5 for where `grade_confidence` comes from). When a haircut applied, the row carries `bid_haircut=…` in its `fmv_notes` — read it straight off the brief line (BUI-505 emits `fmv_notes` there); no `--out` read needed. **Also present each row's `provenance` (BUI-949)** — the short cell naming what the price rests on (`direct n7`, `ladder 4 rungs`, `haircut grade`, …, see Step 3's Output note for the full token list). This is the field to show at the two moments a user actually acts on this table — deciding a BIN listing by hand, and approving or overriding a proposed max bid — not a substitute for `fmv_notes`, which stays the full audit trail:

```
| # | Comic | Grade | FMV Range | Max Bid | Provenance | Notes |
|---|---|---|---|---|---|---|
| 1 | Amazing Spider-Man #300 | NM | $800–1000 | $800 | direct n12 | |
| 2 | Invincible #1 | NM 9.4 (photo, LOW conf) | $270–320 | $192 | direct n5 haircut grade | grade_confidence=low, bid_haircut=0.60 |
| 3 | Batman #609 | NM | $40–50 | $40 | direct n8 | ⚠️ ends 2026-05-11 |
```

Clean-number rounding: $5 step below $50, $10 step from $50–$200, $25 step above $200.

**Two editions of one book:** apply Step 2's § Standard over newsstand before showing the table.

**Refused books: one table, one approval (BUI-1569).** Put every row with a `proposal` in a second table, straight off the brief lines, and ask about all of them at once. Never ask about refused books one at a time.

```
| # | Comic | Grade | Refused Because | Path | Proposed Max Bid | Evidence |
|---|---|---|---|---|---|---|
| 4 | Fantastic Four #63 (1967) | 6.0 | one_sided | Ceiling Cap | $70 | 0.70 x $110, the median of 2 sales at 7, … |
| 5 | Batman #227 (1970) | CGC 4.5 | ladder_non_monotone | Skip | — | the slab sales around this grade are out of order; exact=$700@2026-09-17; … |
| 6 | Hulk #181 (1974) | 5.0 | too_wide | Ceiling Cap (curated) | $400 | curated cap of $400 saved 3 days ago (2026-12-19) |
| 7 | X-Men #94 (1975) | 5.0 | one_sided | Ceiling Cap (curated, **old**) | $300 | curated cap of $300 saved 45 days ago (2026-11-07); OLD, over 30 days: … |
| 8 | Fantastic Four #1 (1998) | 6.0 | one_sided | Skip (curated) | — | curated cap of $9000 saved 3 days ago (2026-12-19); NOT OFFERED, its volume was never confirmed for this auction (saved with no year): … |
```

Put the year in every book name, because two volumes can share a title and issue number. When the evidence says a saved cap is NOT OFFERED, show the row as `Skip (curated)` with `—` for the bid, and point it out. Approving the table skips it. Bidding it takes a typed number, recorded as a `change`, which also confirms the cap for this volume. When `proposal.old_cap` is true, write **old** in the Path cell and tell the user they can price the book again with `--force` (Step 3 has the steps) or approve the cap as is.

The user approves the whole table or changes rows. Approving the table approves each cap shown and each Skip shown. A changed row takes the user's number or becomes a skip. Any refused book may take a typed number, including a slab or a `variant_dropped` book.

An **advisory (ledger)** row (`source: "ledger-advisory"`, BUI-663) stays in the priced table, with no proposed number. Its band came from stored comps after the live fetch failed, and `max_bid` is `null` on purpose. Present the range in the FMV column and `—` in Max Bid, noting `LEDGER-ADVISORY — not a live price`. Its `provenance` reads the bare `ledger-advisory` token (BUI-949) — deliberately not a tier/count cell, since there is no live-priced tier behind it. **Do not compute `0.8 × fmv_high` yourself** — the withheld cap is the entire safety property of this row, and a proposed number reinstates exactly the risk it was withheld to avoid. It also has no `comic_id`, so even if the user types a max bid for it, Step 5's FMV link will not attach; prefer re-running `comic-fmv` once sold-comps.com recovers.

A **BIN certified** row (`listing_type: "BIN"` on a certified book, R34/BUI-930) has a real `comic_id` and a real band — unlike the ledger-advisory row above — but `max_bid` is still `null`, deliberately: BIN listings have no auction to snipe. Present the FMV range and confidence, `—` in Max Bid, noting `BIN — buy by hand`. **This is the exact moment the `provenance` cell earns its keep (BUI-949)** — there is no bid cap to lean on, so `exact n2`/`ladder 4 rungs` (plus `pq widened`/`ledger-drop N` when present) is what tells the user whether to trust the band enough to buy by hand. Never propose a max bid for it and never carry it into Step 5.

**Current-price context, conditional on data age (BUI-359/BUI-567):** the
Step 1 table carries each auction's **Current Price**, **Bids**, and **Ends**
(`end_date_iso`), stamped with when Step 1 captured them (`identified_at`).
Compute the elapsed time between `identified_at` and now:

- **Fresh run (elapsed < ~2h):** use those columns as-is here — do **not**
  re-fetch listings or re-ask the identifier subagent for prices (the common
  case: the whole run completes in minutes). The exceptions are the shipping
  lookup (§ Standard over newsstand above), where you take only `shipping`, and
  Step 5's shipping check, which does its own lookup.
- **Stale run (elapsed ≥ ~2h):** before presenting max bids, either:
  1. **Re-fetch** `current_price` / `bid_count` / `end_date_iso` for every
     surviving row (re-run identify.md's fetch for just those item_ids, or a
     direct `ebay_fetch.py` call) and present the refreshed numbers below, or
  2. If re-fetching isn't practical right now, present the table anyway but
     **say so plainly** — e.g. "⚠️ using data captured 18h ago, NOT
     re-fetched" — never silently present hours-old prices as if they were
     current.

  Do this **before** the gate below, and before Step 5's bid-sanity check —
  an 18-hour-old price is exactly what let several already-outbid rows reach
  a batch add undetected in the incident BUI-567 documents.

Flag any row whose current price (fresh or explicitly labeled stale) is
already at or above the proposed max (the user should raise or skip — see
Step 5's pre-flight), and pair Bids with the Ends column for urgency context
(e.g. `12 bids, ends 18h` = contested; `0 bids` = the seller can still end
the auction early). **An `end_date_iso` already in the past means the
auction is over: decide that row as a `skip`.** Tell the user, and don't ask
for a price on it.

**Skip rows, never delete them.** From Step 3 on, every row stays in the
working list, priced or refused. A row you won't bid on, for any reason, gets a
`skip` in `decisions.json`. `gixen build-batch` leaves out a skipped row, but
fails on an override whose row is gone from the working list.

**Gate: the user approves or changes both tables.** Then record the answers. Write `decisions.json` with one object for every refused book, plus one for each priced or advisory row that is changed, skipped, or regrouped:

```json
[{"item_id": "111", "decision": "approve", "max_bid": 70},
 {"item_id": "222", "decision": "approve"},
 {"item_id": "333", "decision": "change", "max_bid": 75, "group": 2},
 {"item_id": "444", "decision": "skip"}]
```

`approve` repeats the number the table showed (omit `max_bid` for a proposed Skip). Write an `approve` or `change` only for an answer the user gave: a table the user has not approved has no approvals in it.

```bash
comic-fmv --record-decisions decisions.json --results <results.json> --overrides-out overrides.json
```

This one command saves each approved or typed price for a refused book as a curated price, logs every proposal for later scoring, and writes the `overrides.json` that Step 5 reads. Never save a price with a hand-written API call, and never write `overrides.json` yourself. It fails without writing `overrides.json` if a refused book has no decision, an approved number differs from the proposal, or the comics server cannot save or log. Fix the cause and re-run it: repeating is safe. If it says a stored price changed, re-run Step 3 and ask again.

If the user changes their mind, edit `decisions.json` and re-run the command on the same results file. The saved price follows the last answer, and a skip puts back what was stored before. A skip never removes a curated price saved on an earlier run. When two auctions of one book are approved at different numbers, each bids its own number, and the lowest is saved. Tell the user when the output says so.

Skip the command only when there is nothing to record: no refused book, and no priced or advisory row changed, skipped, or regrouped.

---

## Step 5: Snipe Add (Batch)

This step calls `gixen add-batch` inline (BUI-360) — the BUI-168 mid-batch failure semantics (failed-row marking, health re-check, halt-on-dead-server) are enforced by the CLI itself; see `packages/gixen-cli/add_batch.py`. `snipe-add.md` documents the same `add` flags this batch input maps to, for a standalone/ad-hoc add outside this flow.

If `gixen` isn't found, install the monorepo CLIs first: `./scripts/install.sh`.

**1. Bid sanity check:** same rule as `snipe-add.md`'s pre-flight — compare each approved auction's current bid (the Current Price column Step 4 used — freshly re-fetched if Step 4's data-age check found the run stale, BUI-567; otherwise the original Step 1 value) against its proposed max bid. If current bid ≥ max bid, surface it and ask whether to raise the max or skip before proceeding. Any number that changes here goes into `decisions.json` as a `change` or `skip`, and you re-run Step 4's `--record-decisions` command. Also re-check each row's `end_date_iso` against now, and record any auction that has ended as a `skip` the same way. `gixen add-batch` rejects an ended row that slips past this check (BUI-567).

**2. Build the rows JSON with `gixen build-batch`** (BUI-435) — a tested,
deterministic transform, not a hand-merge:

```bash
gixen build-batch fmv_brief.json working_list.json --overrides overrides.json --out rows.json
```

- `fmv_brief.json` — Step 3's `--brief` output, saved as-is (the raw captured
  stdout works too — the builder extracts the JSON lines itself).
- `working_list.json` — the working list carried forward: one object per
  comic with `item_id`, `grade` (numeric, or a CGC letter grade like `NM-` —
  the builder converts it), `listing_type` (`Auction`/`BIN` from Step 1 —
  BIN rows are skipped automatically), `seller`/`seller_grade`/`photo_grade`
  (Steps 1/2.5), `grade_confidence` (Step 2.5's, the same value Step 3
  priced with — BUI-1266: the server's `recomputed_cap` check reads it to
  apply the same photo haircut; omit it when Step 3 had none), `group` (the Step 2 bid-group candidate, if any), and
  `end_date_iso` (Step 1's raw end time, refreshed by Step 4 if the run was
  stale — BUI-567; the builder threads it straight into `rows.json` so
  `add-batch`'s stale-listing guard has an end time to check). **Certified
  rows (BUI-926/930)** also carry `certifier`, `cert_number`, and `label`
  (from Step 1, threaded straight through) — pass them instead of
  `seller_grade`/`photo_grade`, never alongside: `build_bid_payload`
  hard-refuses to send `seller_grade`/`photo_grade` for a row that carries a
  certifier, since those are raw photo-assessed observations and a certified
  grade has no photo grade to compare against.
- `--overrides overrides.json` — the file Step 4's `--record-decisions`
  wrote. Omit the flag only when Step 4 had nothing to record.

The builder never drops `comic_id` (PER-140) and never fabricates a max bid
for a refused row — it hard-fails (`AddBatchError`, nonzero exit) instead
if a working-list item has no matching brief row, or a refused row
(capped or not) has neither an override `max_bid` nor `skip`. That means Step 4
was not recorded: go back and record it rather than patching `overrides.json`
or `rows.json` by hand.

**3. Check shipping (standing rule, 2026-12-27, extended 2026-12-29).** Hsu Ken won a $5 book alone with its seller and paid more to ship it than to buy it. Run this on every batch, even one book:

```bash
ebay-shipping-check rows.json --working-list working_list.json --fmv fmv_brief.json --plan-out shipping_plan.json
```

It looks up each listing's shipping, adds the live snipes with the same sellers, and prints a verdict per book. `apps/ebay/src/shipping_check.py` owns the rule:

- **In a Group** – Three or more bids with one seller, totaling at least 5x the seller's highest shipping. A book passes when the seller combines shipping, or when its own max bid is at least 4x its shipping. Copies in one bid group count once. A bid below the auction's current price can't win, so it doesn't count.
- **One-Off** – Any other book. It passes only when shipping is under 20% of the price it should sell for. That price comes from past wins (77.7% of the middle of the FMV range, before shipping), never above the max bid.
- **Unknown Shipping** – Drop the book, unless it's a Must-Have.
- **Must-Have** – Always kept. Show its total with shipping.
- **Already Outbid** – A planned bid below the current price is DROP, or CHECK on a Must-Have: raise it or leave it out.

Below the table it lists each seller under the target of about 10 bids, counting live snipes. Repeat Step 2's suggestion for them. The target never changes a verdict.

Show the whole table at the gate below, and never work out a verdict yourself:

- **DROP** – Leave the book out by default. Say which books were dropped and why. The user can overrule any drop.
- **CHECK** – The listing doesn't say whether the seller combines shipping, another bid's shipping is unknown, a one-off has no FMV, or a Must-Have is already outbid. The table says which. Keep the book in the batch, and ask the user to confirm or drop it. Never present it as confirmed.
- **Shipping the User Gives** – If the user reads a cost off a listing, re-run with `--shipping <item_id>=<cost>`. Calculated shipping always reads as unknown, so this is the way to clear it.

A non-zero exit means the check didn't run. Fix the cause and re-run it. Never add the batch unchecked.

**Gate: user approves the full batch** (the item_id + max_bid list, with the shipping table) before any add is attempted — same approval point `snipe-add.md` gates on, just moved ahead of one CLI call instead of N. Record each book left out as a `skip` in `decisions.json`, then re-run Step 4's `--record-decisions` command and `gixen build-batch`. If the user also skipped a book the check had kept, or changed a bid, run the shipping check again: the rest of that seller's group may no longer pass.

**4. Call the batch add, with verification folded in:**

```bash
gixen add-batch <rows.json> --verify --json-out <results.json>
```

Adds run strictly sequentially inside the CLI — enforced in code, not by agent discipline (snipe-add.md owns the sequential-adds rule and its rationale). `--verify` POSTs every landed row **that carries a grade** to `/api/comics/verify` and appends a verdict per row (see Step 6) in the same call, so Step 6 needs no second call.

A non-zero exit code means at least one row did not land — or, for `indeterminate`, is not *known* to have landed (failed, blocked by a policy check per BUI-623, left not-attempted after a mid-batch halt, or still indeterminate after BUI-697's reconcile) — **read the JSON, don't treat non-zero as total failure.** Present the human table the CLI printed (it now includes comic titles, BUI-506) and call out any `failed`/`blocked`/`not_attempted`/`indeterminate` rows explicitly.

**Output:** the add-batch JSON (also at `--json-out`): `{"summary": {..., "advisories": N}, "halted": bool, "verify_error": ..., "rows": [{"item_id", "status", "max_bid", "grade", "created", "link_attempted", "link_ok", "error", "link_error", "verify", "advisories", "reconcile"}, ...]}`. `error` is set only when the row itself failed to add (`status: "failed"`); `link_error` is a separate field set when the add landed but the FMV link call failed (`status` stays `"added"`/`"updated"`) — don't conflate the two when scanning for failures.

**Indeterminate rows (BUI-697):** `status: "indeterminate"` means the add call **timed out** and the end-of-batch reconcile against `/api/comics/snipes` still could not confirm it — the write may well have committed. Never report it as failed, and never take a dependent action on it (re-add, `gixen edit`, `gixen remove`, or editing the rows file) before re-reading live state; doing exactly that is what put ASM #61 live at $1.09 instead of $20 on 2026-08-07. `rows[].reconcile` records what the automatic reconcile saw. Follow `snipe-add.md` § Handling an indeterminate row.

**Policy advisories and blocks (BUI-621/BUI-623):** `summary.advisories` is a total count and each row's `advisories` array carries the full KTD4 detail (`{code, severity, message, data}`) for that row — non-fatal server-side checks run before the write. By default a failing check only surfaces as an advisory and the row still lands, but any check whose `POLICY_BLOCK_<CODE>` env var is on (`packages/gixen-cli/CLAUDE.md` § "Policy checks") 409s the write instead: that row reports `status: "blocked"` (🚫 in the human table) rather than `added`/`updated`, `summary.blocked` counts it, and it drives the non-zero exit code called out above — but it does **not** halt the rest of the batch, unlike a mid-batch server failure. A batch whose rows all landed can still carry `summary.advisories > 0`; the human table the CLI printed already marks the affected rows and prints an end-of-run count. Handle every advisory and every block the same way `snipe-add.md` § Handling Policy Advisories describes before telling the user the batch is done: an advisory's write already landed (`gixen edit`/`gixen remove`/acknowledge), but a blocked row never landed at all, so its remediation is instead to lower the bid and re-add, or clear the blocking condition — never `gixen edit`/`gixen remove`, which assume a live snipe a blocked row doesn't have.

**5. Register the batch for automatic cancels (BUI-1686).** Run this right after the add, whenever a row landed:

```bash
ebay-leftovers --register shipping_plan.json --results <results.json>
```

It never bids. It saves to this machine, so it only works on the Mac Mini, where the job runs. After a loss, the job cancels what no longer passes the shipping check with that seller, until a book is won there. It never cancels a Must-Have, a book the user kept against a DROP, or a snipe that was live before this batch or changed after it. If this command fails, tell the user that the batch won't be canceled automatically. The bids themselves are fine.

When at least one row landed (`added`/`updated`), remind the user:
> Run `/comic:collection-add` after auctions close to record wins. Check `locg collection status` for pending push count before uploading.

If any rows shared a `group` (BUI-363), also remind the user:
> After one copy in the group wins, `gixen purge` will clean up the group's cancelled sibling snipes on Gixen and in the DB. Handy for a tidy list, but not required for correctness — the server classifies an unpurged sibling `REMOVED` on its own once its auction ends (see snipe-add.md § Bid groups).

---

## Step 6: Verify

Step 5's `--verify` already appended a `verify` verdict and a server-provided `guidance` string (BUI-507) to every landed row in its JSON output. This step is **interpreting that data**: no second call, and no need to read `verify.md`.

- **`rows[].verify` is null** — either the row didn't land (`failed`/`not_attempted`, nothing to verify) or it landed without a `grade` (add-batch's `--verify` only submits landed rows that carry a grade). Treat a gradeless landed row as **unverified**, not as an implicit `fully_linked` — say so rather than staying silent.
- **`rows[].verify.verdict != "fully_linked"`** — surface the row in a table plus its `rows[].verify.guidance` string, verbatim. `no_fmv_at_certifier` (BUI-925) is one such verdict: a linked `fmv` row exists at the bid's grade, but only for a *different* certifier/label than the bid carries (e.g. a raw row exists at 9.6 but the bid is a CGC 9.6 slab). Don't read it as `fully_linked` by proximity to the grade — the guidance string names both the requested and the found certifier/label.
- **`needs_manual` on a refused book the user approved a number for** is expected: the book stays refused, and the approved cap is what was bid. Say so, and ignore the guidance to price it.
- **top-level `verify_error` is non-null** — the `/api/comics/verify` call itself failed (server hiccup after the adds already landed). Do **not** report an all-clear for verification in this case — say verification could not be confirmed for the landed rows and point at `/comic:verify` as a manual follow-up. A failed call is "verification failed", never "nothing to flag" (BUI-169).

Warn-only — don't block. The pipeline is done; the goal is to tell the user *now* about gaps so they don't discover them when the auction ends and `/comic:collection-add` chokes (PER-70 cascade). Origin (PER-99) and full context: `docs/solutions/workflow-issues/buy-orchestrator-dispatch-pattern-and-comic-id-chain.md`.

---

## Step 7: Record watchlist outcomes (BUI-1253)

Applies only when the working list came from `watchlist.md`; a bare URL or `seller-scan` input skips this step. Record each watchlist item as soon as the user has decided it at its gate (do not batch the calls to the end of the run), never at listing time and never for an item nobody decided on (a run that dies partway must not hide undecided items):

```bash
ebay-watchlist --record "$ITEM_ID" --outcome "$OUTCOME"  # OUTCOME: sniped, skipped, over_cap, or non_comic
```

- `sniped`: the row landed (`added`/`updated`) in Step 5. A `failed`, `blocked`, `not_attempted`, or `indeterminate` row is not recorded.
- `over_cap`: the user declined at the Step 4 or Step 5 gate because the bid or current price exceeded the max bid.
- `non_comic`: identify or the Step 1 gate dropped it as a non-comic.
- `skipped`: any other user decision to pass (owned at Step 2, condition gate, refused book, BIN, shipping rule).

A non-zero exit from `--record` (exit 6 means a corrupt seen-store) is reported to the user, never ignored. This step does not depend on Step 6's verdicts.

---

## Subagent Strategy (50+ books)

`comic-fmv` fans out internally and caches hits, so one CLI call handles 50+ books — reach for subagents only if eBay identification itself is rate-limited/large, or you want the orchestrator's context tight above 50+ books. FMV always stays a single CLI call regardless — parallelize identification, not FMV. That single call is also the budget-cheapest shape: per Step 3's provider request budget (BUI-570), splitting the batch re-arms the BUI-535 breaker per chunk, and a large batch on the live provider takes minutes, not seconds.
