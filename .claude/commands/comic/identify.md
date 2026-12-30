---
name: comic:identify
description: Identify comics from eBay listing URLs. Extracts series, issue, grade, variant, and listing type (auction vs Buy It Now). Use when the user provides eBay listing URLs and needs them identified before pricing or bidding.
---

# Comic Identify

Take eBay listing URLs and turn them into a structured table of comic identifications.

## Step 1: Dispatch the identifier subagent

Extract item IDs from URLs (the number after `/itm/`) or accept raw IDs directly. Then
dispatch the **`comic-identifier` subagent** with:

- **ITEM IDS** — the IDs (or full URLs) you extracted, space-separated
- **CURRENT UTC TIME** — current UTC time in ISO-8601 format (compute it now via
  `date -u +"%Y-%m-%dT%H:%M:%SZ"`)
- **NAME** — give the subagent a name at spawn (e.g. `comic-identifier`, BUI-366)
  so it stays addressable for follow-ups later in the run (see § Follow-ups below)

The subagent runs `ebay-fetch --identify` (one call, BUI-900) and returns **only** the
formatted identification table. Raw JSON and intermediate parse steps never appear in
this context.

## Output

The subagent returns a fully-formatted identification table — columns `# | Comic
| Issue | Year | Grade | Variant | Type | Current Price | Bids | Seller | Ends |
Notes | Defects | Cert | PQ`, with the `#` cell linking to the eBay listing. The per-column derivation
contract (confidence-gating, Ends computation, grade signals, no extra API call
for price/bids) is owned by `ebay-fetch --identify` in
`apps/ebay/src/ebay_fetch.py` (BUI-900); the agent passes its output through. Present the
table as-is; five column groups carry weight downstream:

- **Year** — forward it verbatim into `/comic:collection-check` (blank stays
  blank, never backfill a guess). It's a confidence-gated per-issue cover year
  (BUI-316); collection-check.md § Input shape owns the BUI-316/BUI-129
  forwarding rule.
- **Current Price / Bids** — carried forward for `/comic:buy` Steps 4–5; Step 4
  owns the no-re-fetch rule (BUI-359).
- **Defects (BUI-919, BUI-1496)** — the seller's own condition text, classified against
  the standing buy rule: moisture damage, rust, a loose/detached staple, tape, a
  missing piece (edge chipping is not one), or a serious spine roll, plus a seller grade of 3.5 or lower. A non-blank
  cell names the defect and quotes the phrase that fired
  (`⚠️ rust: "rusty staple"`); a blank cell means the text was scanned and nothing
  matched — most often because the seller wrote no condition note at all, so it is
  not a clean bill of health. `--json` carries the same finding as
  `condition_defects` (a list of `{code, phrase, source}`, `code` ∈ `moisture` /
  `rust` / `loose_staple` / `tape` / `missing_piece` / `spine_roll` / `grade_floor`, `source` ∈ `condition_description` / `title` / `description` (full item description) / `grade` (the floor); an empty
  list means "scanned, nothing found") plus the raw note as
  `condition_description`. `/comic:buy` Step 1.5 drops these rows before FMV;
  standalone, surface the column and let the user decide. Plain "staining",
  "foxing", "tanning", spine splits, and a slight or moderate spine roll are deliberately **not**
  triggers — `apps/ebay/src/condition_defects.py` is the one tested definition.
- **Cert / PQ (BUI-923)** — `Cert` renders the certifier plus a non-Universal label
  (e.g. `CGC`, `CGC SS`); `PQ` renders the page quality (e.g. `OW/W`); both are
  blank for a raw (uncertified) listing. They summarize `--json`'s underlying
  keys, which are what actually carry forward: `certifier` (`cgc`|`cbcs`|`other`),
  `cert_number`, `label` (`universal`|`signature_series`|`qualified`|`restored`|
  `conserved`|`other`), `page_quality` (`white`|`ow_w`|`ow`|`c_ow`|`cream`|
  `unknown`), and `grade_source: "certified"` (item specifics win over the
  title; `Uncertified`/`Not Graded`/`Raw`/blank all count as absent, and a
  title-only "CGC ready" with no certification aspect stays raw at
  `grade_source: "missing"`). A specifics-vs-title grade disagreement keeps the
  specifics value and surfaces as a `grade_mismatch_note` in the Notes column.

- **Edition warning (BUI-1438)** — a Notes entry `⚠️ Edition: <reason>` (e.g.
  `⚠️ Edition: marker:variant`) means the shared slab edition checker
  (`slab_edition_reason`) thinks the listing may not be the original edition:
  a reprint, facsimile, variant or signature marker, a lot-style title, an MM/YY
  cover date that disagrees with the year, or a later Publication Year. `--json`
  carries it as `edition_warning` (`null` when clean). It is advisory: keep the
  row and the Notes entry in the table, never drop or block the listing, and let
  the user decide. Lots keep their own lot note instead.

Flag Buy It Now listings — they're skipped at the Gixen step.

**Ask user to confirm identifications are correct.**

This table is the input for `/comic:collection-check` and `/comic:fmv`.

## Follow-ups: message the same agent (BUI-366)

The identifier agent stays addressable after it returns the table. For a
follow-up question about a listing it already identified (e.g. "does item N's
item specifics say first printing?", "what does the description say about the
variant?"), SendMessage the **same named** agent (§ Step 1 — naming it at spawn
is the precondition that makes this addressable) rather than dispatching a
fresh one: it answers from one `ebay-fetch --json <id>` call for that listing,
whose item specifics and description snippet never enter the caller's context,
where a fresh spawn re-runs the whole identify step.

## Common Mistakes

| Mistake | Fix |
|---|---|
| Running `ebay-fetch` inline instead of dispatching the subagent | Dispatch `comic-identifier` — keeps the fetch, its stderr, and any follow-up JSON out of this context, and keeps the agent addressable for follow-ups |
| Using firecrawl browser on eBay | `ebay-fetch` calls the Browse API directly, no bot detection |
| Assuming grade when `grade_source` is `"missing"` | The subagent flags it — don't override without evidence |
| Missing variants | The subagent checks both `variant` field and `item_specifics` |
| Treating `condition` field as grade | `condition` is eBay's generic label (e.g. "Like New"); the subagent uses the parsed `grade` field |
| Reading the seller's note yourself to decide the standing rule | Read the `Defects` column / `condition_defects` field — `condition_defects.py` is the tested definition, and "staining" alone is out of scope by design (BUI-919) |
