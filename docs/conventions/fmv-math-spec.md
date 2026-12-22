# FMV math spec + manual fallback (BUI-438)

This is the spec for the math `comic-fmv` (`apps/fmv`) implements, plus the
steps to price a comic **by hand** if the CLI is unavailable. It was split out
of `.claude/commands/comic/fmv.md` (BUI-438) because the default `/comic:fmv`
path never needs it — the CLI already implements everything below. Read this
file only when debugging the CLI, building a new consumer of the comps
pipeline, or doing a manual fallback computation.

For the default path (how to invoke `comic-fmv`, its flags, and the
load-bearing warnings), see `.claude/commands/comic/fmv.md`.

## Stale install check (`comic-fmv --version`, BUI-305)

`apps/fmv` is `uv tool install`-managed, not a workspace member kept current by
`uv sync` — same category of risk as the eBay tools' stale-wrapper issue
(BUI-27, documented in `scripts/install.sh` and `CLAUDE.md`). A `comic-fmv`
binary that's behind the repo silently runs old pricing logic (missing safety
guards, bugfixes, etc.) with no error to signal it. If pricing looks off, or
after pulling changes to `apps/fmv/src/`, run `comic-fmv --version` and compare
the git SHA/date to `git log -1 --format='%h %cd' --date=short` (the build hook
stamps whole-repo HEAD, not just `apps/fmv/`, so compare against unfiltered HEAD
— a path-scoped `-- apps/fmv/src` comparison will false-positive on every
unrelated commit elsewhere in the monorepo); if they don't match, re-run
`./scripts/install.sh`.

## Manual fallback (only if the CLI is broken)

If `comic-fmv` is unavailable, you can run the steps below by hand. Sold comps
come from sold-comps.com, the only provider since BUI-1239. Access requires
`SOLD_COMPS_KEY`; canonical location is `apps/ebay/.env`.

Before doing any research, resolve and health-gate the comics server through
the shared comics-server call convention (BUI-172,
`docs/conventions/comics-server-call.md`) exactly as `/comic:fmv`'s "How to
run" section does — don't hand-roll URL resolution or the health check here,
and don't skip it just because you're falling back to manual math.

### Input

One or more comics, each with:
- Title + issue + year (e.g., "X-Men #31 1967")
- Target condition (e.g., "VF+ 8.5", "NM 9.2", "FN- 5.5")

### Query eBay Sold Listings

**Default query pattern (use this first):**

```bash
curl -s -H "Authorization: Bearer $SOLD_COMPS_KEY" \
  "https://api.sold-comps.com/v1/scrape?count=240&daysToScrape=90&includeCompleteListing=true&keyword=%22{title}+{issue}%22+{year}+-cgc+-cbcs+-graded+-slab&sold=true"
```

**Quote the series title + issue number** (`"Spawn 98"`, `"Amazing Spider-Man 300"`). This is the primary noise-reduction technique — eBay's index otherwise matches "Spawn" and "98" independently, pulling in Curse of Spawn, Spawn trading cards, and unrelated issues. URL-encode the quotes as `%22`.

> ⚠️ **Verify every result is a sold sale.**
> Pin `sold=true` explicitly. Then check that every item has `listingType: "sold"`, a `soldPrice`, and an `endedAt`. One active listing in the pool means you are pricing asks, not sales, and the FMV will be wrong (typically far too low). The CLI fails the whole response when any item is not sold-shaped (`_verify_sold_comps_shape`). Also drop any item whose `soldCurrency` is present and not `USD`.

**Sanity check:** if the median price for a non-junk book in the target grade comes back implausibly low (e.g. <$5 for a Bronze-Age VF), suspect that the sold filter didn't apply. Re-verify the eBay URL before trusting the number.

- Always exclude graded copies with `-cgc -cbcs -graded -slab` — they sell at very different prices
- **Do not include "raw" as a keyword** — most sellers don't use it and it drops comps to near zero
- **Add a publisher qualifier — the rule is per-publisher, not "indie only" (BUI-566).** The CLI applies this automatically via `_publisher_qualifier`; replicate it by hand as follows.
  - **Indie (Image, Dark Horse, Valiant, …)** — add the publisher name. Titles like "Invincible", "Spawn", "Saga" match sports cards, trucks, and trading card sets; `image+comics` or `dark+horse` scopes results to actual comics and prevents FMV contamination.
  - **Marvel** — add `marvel+comics` (BUI-315). It keeps a year-less query like `"X-Men 97"` off modern media merchandise that reuses the issue number. It does **not** separate two Marvel volumes sharing an issue number — only `year` does that.
  - **DC (and DC/Marvel imprints: Vertigo, Wildstorm, Epic, …)** — add **nothing**. A two-token `dc+comics` measurably narrows recall (Batman #232: 34 comps → 12; Detective #400: 38 → 21), so DC deliberately gets no qualifier.

**Tiered query strategy** (the CLI does this automatically; replicate it manually if falling back):

1. **Base** — always run: `"{title} {issue}" {year} {publisher_qualifier} -cgc -cbcs -graded -slab` with `sold=true`. Dedupe by `itemId`. (`{publisher_qualifier}` per the per-publisher rule above: the name for indie, `marvel+comics` for Marvel, empty for DC.)
2. **Auto-broaden** — only if base returns <5 total results: re-run without the year (`"{title} {issue}"` only). Common for thin-trade modern keys and oddball one-shots.
3. **Grade-targeted** — only if base returns <10 grade-tagged comps after parsing: add a grade-label query (`"{title} {issue}" VG` or `FN` etc.). For Silver/Bronze keys this surfaces extra comps; for Copper-and-newer it almost always overlaps the base query and is wasted spend.

Skip tiers 2 and 3 by default — they're conditional, not always-on.

**Self-exclusion (best-effort — BUI-160):** if an active auction is being priced, drop any comp whose `item_id` matches the listing being valued. **Caveat:** a re-listed self-auction gets a new eBay item number, so it can survive into the comp pool under a different `product_id` and mildly self-bias the FMV upward. (Historic SerpApi comps were worse: their `product_id` was often not the eBay item number at all.) IQR trimming and the bid cap bound the residual bias. Don't rely on self-exclusion as a hard guarantee.

**Parse results:**

```bash
curl -s "..." | python3 -c "
import json,sys
data=json.load(sys.stdin)
for r in data.get('items',[]):
    print(f\"  {r.get('soldPrice','?'):>10}  {r.get('endedAt',''):>12}  {r.get('title','')[:75]}\")
"
```

### Filter Results

Not every result is a valid comp. Three tiers:

#### Hard exclude (drop entirely)

**Deterministic identity excludes — via `comic-identify` (BUI-253):** when filtering
manually (not running the `comic-fmv` CLI, which applies its own hard-exclude regex —
see note below), pipe each candidate title through the canonical title-parser instead of
eyeballing it for lot/reprint/foreign-edition/trading-card keywords:

```bash
comic-identify "Amazing Spider-Man #48-50 Lot"
# {"is_lot": true, "constituent_issues": ["48","49","50"], ...}
```

Drop the comp if:
- `"is_lot"` is `true` — lots / multi-issue bundles (`"lot"`, `#48-50`, `#15 & #16`,
  comma/slash/dash chains, "N through M" — every BUI-261 format is already handled).
- `"edition"` is `"facsimile"` or `"reprint"` — facsimile editions, Marvel Tales/True
  Believers reprints, 2nd printings, "retold" editions.
- `reject_reasons` contains `"foreign-language/-market edition"` — La Prensa / Spanish-
  language reprints. **Narrower than the classic FMV markers below** — see the Foreign
  editions (supplement) bullet.
- `reject_reasons` contains `"trading card / TCG product"` — trading cards, Upper Deck,
  Fleer, etc.

**Manual/condition excludes — not identity concerns, no CLI for these:**

- **Coverless / damaged structurally** — "coverless", "no cover", "cover torn", "cvr off", "detached"
- **Missing content** — "missing pin-up", "missing wrap", "missing pages", "non story page missing"
- **Foreign editions (supplement)** — "rare uk", "rare brazil", "rare mexico", "norway", "australia", "italian", "spain", "ebal", "pence", "9d variant" — `comic-identify`'s foreign-edition lexicon (La Prensa/Spanish-focused) doesn't cover these yet; keep checking for them manually until BUI-253 widens it
- **Wrong volume** — "vol 2/3/4/5/6/7", later-run issues with same number (e.g., for ASM #5 1963 exclude `#75 vol 5`, `#288`). `comic-identify` reports a `volume` field per title, but there's no wish item here to compare it against — use judgment against the target book's known volume/year
- **Other graders** — "psa", "pgx" (alongside the existing `-cgc -cbcs -graded -slab`)
- **McFarlane Toys / figures** — "1:6 scale", "collectible figure", "action figure"
- **Premium-distorting** — "signed by", "stan lee" (autograph), "Signature Series"
- **WW Live Sale results** — titles starting with "WW LIVE SALE" swing erratically
- **Junk listings** — "space filler", "single panel", "production acetate"
- **Restored copies / waterstain** unless target is also in that state

**Note:** the default `comic-fmv` CLI path applies its own hard-exclude regex
(`apps/ebay/src/sold_comps.py`, `HARD_EXCLUDE_RE`) automatically — you only need the
`comic-identify` calls above when filtering comps by hand (debugging the CLI, or a
manual fallback run with no `comic-fmv` available). That regex independently duplicates
some of the same lot/reprint/foreign/trading-card detection `comic-identify` now
canonicalizes; consolidating it is tracked as a BUI-253 follow-up, not done here.

#### Suspect (flag, manual review — do NOT auto-include in FMV)

Comps that pass IQR filter but are clearly inconsistent with the grade curve. Examples:
- A `VG 4.0` selling for $2500 in a market where 4.0 typically sells for $800
- A `GD 2.0` selling for $1300 in a market where 2.0 typically sells for $400
- A `FN+ 6.5` raw selling for $242 when graded 6.5 copies sell for $3000

These are usually heated bidding, mis-listed grades, or graded copies whose slab keywords are missing from the title. Flag them in output but exclude from the FMV computation. If the user disagrees, they can override.

#### Keep

Single-issue, unrestored, US first-print, raw comps in the target condition neighborhood.

## Compute FMV Range

### 1. Parse grades from titles

Order matters — match most-specific first:

```
Numeric: \b([0-9]\.[02-9])\b   (e.g., "4.5", "(5.0)", "VG 4.0", "9.2", "9.4", "9.6", "9.8", "9.9")
Letter (specific → general):
  vg/fn+ → 5.5    fn/vf → 7.0    vf/nm → 9.0
  vg/fn  → 5.0    fn-   → 5.5    vf-   → 7.5
  vg+    → 4.5    fn+   → 6.5    vf+   → 8.5
  vg-    → 3.5    fn    → 6.0    vf    → 8.0
  vg     → 4.0    nm-   → 9.2    nm/m  → 9.6
  gd/vg  → 3.0    nm    → 9.4    nm+   → 9.6
  gd+    → 2.5
  gd     → 2.0
  fr/gd  → 1.5
  fr     → 1.0
  poor   → 0.5
```

Treat seller-grade `F` (loose "Fine") as suspect — sellers often misuse it for both Fair and Fine.

### 2. Bucket comps by parsed grade

Build a grade → [prices] map. Compute median per bucket.

### 3. Build the comp pool (progressive widening + honesty guards)

Start at ±0.5 grades from target and widen in 0.5 steps (±0.5 → ±1.0 → ±1.5 → ±2.0) until you have ≥5 grade-bearing comps or hit the ±2.0 ceiling. The `comic-fmv` CLI does this automatically; `--grade-window <n>` raises or lowers the ceiling without bypassing the guards below.

After widening, a pool is **not** auto-priced — it is flagged `needs_manual` — when any of these hold (precedence: sparse → one-sided → too-wide):

- **`too_sparse`** — fewer than 2 comps survive IQR trim. A lone comp is not a price.
- **`one_sided`** — every comp sits strictly above OR strictly below the target grade (no bracket). Widening only reaches one direction, so the estimate would be biased (e.g. a NM+ 9.6 target whose comps top out at 9.0 — widening only drags it *down*). This is the case for a curated price or a skip, not an automated fair value.
- **`too_wide`** — the pool brackets the target but spans more than 2.0 grade points (e.g. comps at 5.0 and 9.0 for a 7.0 target). The median of a grade-smeared pool is meaningless because price is monotonic in grade.
- **`variant_dropped`** — **(BUI-588)** not a pool *shape* problem: `ebay-sold-comps` found no comps at all until it dropped the book's variant term, so this pool prices the **base cover**, not the variant that was asked for. (A collector/catalog descriptor like `White Logo 1st Print` appears in no listing title and zeroes every query tier; `Newsstand` is real eBay vocabulary and narrows correctly.) The base-cover price is a defensible floor for most variants and a wrong anchor for a scarce few, so the call is left to a human. The dropped term is named in the notes as `variant_dropped=<text>`. Lowest precedence — a real shape reason above wins the `flag_reason`, and the notes token is written either way. `--force` will not clear this one; removing or correcting the `variant` on the input will.

A flagged book emits no bid-able number; `comic-fmv` still writes the linked comic stub (so it's traceable) with `manual_review=<reason>` in the notes. **A `needs_manual` book gets a proposal, its ceiling cap or Skip (BUI-1569). A number the user approves or types is a curated price, saved as a bid cap and not as fair value. Do not invent a number from the smeared/one-sided pool.** The CLI has already tried interpolation (§7) and the CGC proxy (§7a) by the time it refuses. Only a bracketed, bounded, ≥2-comp pool auto-prices.

### 4. IQR outlier removal

On the chosen pool, drop values outside `Q1 − 1.5×IQR` to `Q3 + 1.5×IQR`. Don't eyeball — use the math.

**Quartile method:** use `statistics.quantiles(data, n=4, method='inclusive')` for both IQR trim and the FMV range step below. The default Python method (`'exclusive'`) places quartiles between data points and over-dilates IQR on small samples (n=5 IQR can be ~10× the data spread), which lets clear outliers survive trimming. Inclusive method matches Excel's `QUARTILE.INC` and behaves predictably for the small comp pools (5–15 points) we typically see.

### 5. Sanity-check the grade curve

Bucket medians should rise monotonically with grade. If 4.0 median > 4.5 median, something's wrong — re-examine the data (likely a damaged 4.0 or graded 4.5 leaked through).

This check is **within one comp pool**. Its cross-row counterpart is §5a.

### 5a. Cross-grade FMV inversion sweep (BUI-583)

The same monotonicity rule applied **across the persisted `fmv` rows of one comic**: a 7.0 copy cannot be worth less than a 4.0 copy of the same book, so if two grades of one `comic_id` price backwards, one of the two pools is wrong.

```sh
comic-fmv --inversion-sweep      # reads existing rows; zero provider requests
```

This is the first check that compares two priced **rows** against each other. Every other mark (`one_sided`, `too_wide`, `too_sparse`, `variant_dropped`) judges a single pool in isolation, which is why they structurally cannot catch it — measured over the whole live table, all 40 midpoint-inverted pairs carried `flag_reason = NULL`.

- **Reported when** the higher grade's band midpoint falls below the lower grade's by **both** ≥25% and ≥$10. Both floors are load-bearing: the relative one drops trivial differences, the absolute one drops `clean_round` artifacts (midpoints move on a $2.50 grid below $50, so a $2.50 gap is rounding, not signal). Unthresholded the sweep returns 40 pairs / 35 comics; at these floors, 9 pairs / 8 comics.
- **Midpoints, not bounds** — the motivating case (X-Men #83: 4.0 = $35–70 vs 7.0 = $5–45) has *overlapping* bands, so a disjoint-ranges test would miss it.
- **All grade pairs, not just adjacent ones** — a chain whose every adjacent step is sub-threshold can still invert end to end.
- **Grouped by `comic_id`**, never by title/issue/year: a base cover and its Newsstand variant are distinct comics rows sharing all three fields and legitimately price differently.

**Known false-positive source: the two grades need not have been priced together.** The sweep compares whatever rows are currently persisted, and in the live table inverted pairs sit up to 84 days apart — so some part of a gap can be genuine market movement rather than a bad pool. The magnitude floors absorb ordinary drift (a 25%/$10 inversion is not a normal back-issue move), but check each row's `fmv_updated_at` before concluding a pool is wrong.

**Advisory only, and deliberately NOT a `flag_reason`.** `compute_fmv` nulls `fmv_low`/`fmv_high`/`max_bid` for any book carrying a `flag_reason`, so routing an inversion there would *suppress* a price rather than annotate it. The sweep reports; it never writes, re-prices, or decides which of the pair is wrong. That last judgement is left to a human — both grades are named so the two can be compared.

### 6. Compute FMV range

- **Median** = median of trimmed pool
- **FMV range** = Q25 to Q75 of trimmed pool (same `method='inclusive'` as the IQR step), rounded to clean numbers (`$25` step above $200, `$10` step from $50–$200, `$5` step below)
- **Bid tier (BUI-1219)** – five display tiers from the confidence label: **VERY HIGH** = HIGH with window ±0.5 and CV under 25%, **HIGH** = any other HIGH, **MEDIUM** = MEDIUM-HIGH or MEDIUM, **LOW** = MEDIUM-LOW, **VERY LOW** = LOW.
- **Max bid** – on a raw direct pool in the VERY HIGH, HIGH, or MEDIUM tier, max bid = `clean_round(1.00 × median)`, clamped to at most FMV high. Every other case keeps `bid_factor` × FMV high (round to clean number): the LOW and VERY LOW tiers, interpolated, ceiling, CGC proxy, and graded (slab) rows. `bid_factor` is `0.80` by default. When `grade_confidence` is supplied (photo grade), the haircut takes the **more conservative** of the grade confidence and the comp confidence and lowers the factor: MEDIUM-LOW combined → `0.70`, LOW combined → `0.60`. Whenever that haircut engages, the median rule steps aside and the bid is `bid_factor` × FMV high, so a thinly-photographed comic still bids below its median. The median and tier persist as `fmv.median`/`fmv.bid_tier` (raw direct rows only), so a cache hit and the `recomputed_cap` policy check re-derive the same cap. A row priced before BUI-1219 has neither and keeps `0.80` × FMV high until re-priced. Backtest: `docs/audit/2026-10-10-median-bid-factor-backtest.md`.

### 7. Grade-curve interpolation when direct comps are sparse

If target grade has <3 direct comps, interpolate linearly between bracketing grade-bucket medians:

```
target_price = median_below + (target_grade − grade_below) / (grade_above − grade_below) × (median_above − median_below)
```

State explicitly that interpolation was used and confidence is reduced.

### 7a. CGC Proxy Fallback (high-value keys with sparse raw comps)

**Trigger — both conditions must be true:**
1. Raw eBay comps in the target grade window: n < 3 after filtering
2. Estimated book value: > $200

Below $200 the two markets diverge too much (certification cost is proportionally too large, raw buyers discount heavily). Above $200 the cost of CGC submission (~$50–150) is small relative to value, so rational buyers pay near-CGC prices for clean raw copies — making CGC realized prices a reliable anchor.

**Note on automation:** The >$200 value gate is meaningful only in the human/LLM skill path, which has context-based judgment to estimate value without FMV comps. In an automated code path where this §7a trigger fires (raw comps too thin to price), there is no pre-computed value estimate to gate on — that value is precisely what you're trying to solve for, creating a circular dependency. Any code-based automation of §7a would need to either (a) receive an explicit external value estimate as input, or (b) skip the value gate and apply the raw-discount formula unconditionally.

**Automated tier (BUI-348) — the eBay-CGC-sold variant `comic-fmv` runs:** the CLI now automates a CGC-proxy tier, but off a **different slab-price source** than the manual Heritage/GoCollect flow below. When a fresh book produces **no bid-able number** (raw pool too sparse to price and no §7 interpolation), `comic-fmv` runs a second, graded-only `ebay-sold-comps` pass (`include_graded=true` → drops `-cgc -cbcs -graded -slab`), builds a grade→median-price ladder from the returned **eBay CGC/CBCS sold** listings, and prices `raw = [0.50, 0.55] × slab[target_grade]` (band, not a point). This resolves the circular dependency the way option (a)/(b) above suggests: it fetches the ladder unconditionally when the raw pool is sparse (b), then gates on a **value floor derived from the fetched ladder** — the slab price at the target grade must clear ~$400 (⇒ raw ≥ ~$200, the documented floor) or the book stays `needs_manual` (a). No extrapolation: if the target grade sits outside the observed ladder, or the ladder holds fewer than 3 graded comps, it stays `needs_manual`. Confidence is capped **MEDIUM-LOW** and the bid factor is capped at 0.70; the notes carry a `CGC proxy: slab <g>=$<price> × 0.5-0.55 raw` token. **Envelope-sanity clamp (BUI-349/355/369):** when the exact target-grade bucket is too thin to have within-bucket outlier protection (fewer than 3 comps), its price is bounded above by the linear envelope its bracketing neighbors imply — this can only lower the cap, never raise it — and when the clamp actually fires, the notes additionally carry an `envelope_clamped=slab price bounded by envelope-sanity guard … raw exact $<x> → clamped $<y>` token, so a `slab_price` that disagrees with the ladder's own exact-grade entry reads as an intentional guard rather than a bug to "correct" upward. **Why the 0.50–0.55 factor here vs. the 10–25% discount below:** the two are different multipliers for two different reference prices. eBay CGC *sold* asks (what this tier reads) sit materially above Heritage *realized* hammer (what the manual flow below reads), so the raw discount off eBay-CGC is correspondingly larger. Anchored on ASM #50 (1967): eBay CGC 6.5 ≈ $1,200 vs. genuine raw 6.5 $635–$700 → ~0.53. The two tiers are complementary, not contradictory — the manual Heritage flow below stays the higher-fidelity path when you have Heritage/GoCollect realized data in hand.

**Why this beats grade-curve interpolation for keys:**
Raw eBay comps for keys are sparse and noisy (sellers misgrade, titles lack condition info). CGC Heritage/GoCollect sales are grade-certain and drawn from the same buyer pool. For high-value keys, CGC data is more representative of true demand than a handful of raw eBay listings.

**Step 1 — Find CGC realized prices**

Run Google SerpApi queries targeting Heritage Auctions and Key Collector:

```bash
# Heritage Auctions realized prices
curl -s "https://serpapi.com/search.json?engine=google&q={title}+{issue}+{year}+CGC+{grade}+realized+heritage+auctions&api_key=$SERPAPI_KEY"

# Key Collector Comics Hot 10 or averages
curl -s "https://serpapi.com/search.json?engine=google&q={title}+{issue}+{year}+CGC+average+price+key+collector+comics&api_key=$SERPAPI_KEY"

# GoCollect
curl -s "https://serpapi.com/search.json?engine=google&q={title}+{issue}+{year}+CGC+{grade}+raw+value+gocollect&api_key=$SERPAPI_KEY"
```

Extract realized prices from snippets. Target the grade nearest your raw target (within ±0.5) and bracket grades above and below for interpolation if needed.

**Automation note:** Automating this step requires `engine=google` SerpApi queries. The current `ebay-sold-comps` subprocess queries only sold-comps.com (eBay sold listings). Adding §7a automation would require a new Google-search client in `apps/ebay` — this cannot reuse existing `apps/fmv` plumbing, which only makes `requests` against the comics server.

**Step 2 — Apply raw discount**

| Estimated value | Raw discount |
|---|---|
| > $500 | 10–15% below CGC equivalent |
| $200–$500 | 15–25% below CGC equivalent |
| < $200 | Do not use this method |

Use the midpoint of the range by default. Adjust toward the tighter end (10% / 15%) if the book is a major key with active raw demand; toward the wider end (15% / 25%) if seller grading is unreliable for this title or condition is uncertain.

**Step 3 — State the result clearly**

- Label the FMV as "CGC proxy" in the Notes column
- State the CGC source price, the grade, and the discount applied
- Cap confidence at MEDIUM-LOW regardless of how many CGC comps you found — the discount estimate itself introduces irreducible uncertainty

### 7b. Graded (slab) pricing mode (BUI-930)

A **certified** target — `certifier` set to `cgc` or `cbcs` — is priced from that certifier's own slab sales, never from the raw market. This section is a separate branch from §1–§7a, not an extension of them: a certified target never runs `build_pool`'s grade-window widening, the §7 interpolation, the §7a CGC-proxy rescue, the cross check, or the ungraded anchor — each of those reads the raw market, and running one on a slab target would price it off the wrong pool (the §7a rescue in particular would price a slab at ~0.5× itself). **§7a's raw-discount factors (10–25% below CGC-equivalent) never apply to a slab target** — a slab target *is* the CGC-equivalent price, not a raw price to be discounted from it. A refused certified row can still surface the §7c active-ask ceiling below.

**Deploy-order gate.** Before any certified target is looked up, one run-level `GET /api/comics` probe checks that returned rows carry a `certifier` key. A comics server that predates the certifier-aware schema (BUI-924/925) silently drops the key and would upsert a slab price onto the same `(comic_id, grade)` row a raw copy uses — so on such a server every certified row is refused before any read or write (`skipped_schema_mismatch`), and raw books in the same batch are unaffected.

**Only Universal (blue label) CGC/CBCS is priced.** A non-Universal label (Signature Series, Qualified, Restored, Conserved) or a certifier other than CGC/CBCS punts to `needs_manual` before any fetch — each trades in its own market at the same numeric grade, so pooling it with Universal comps would be an identity error, not a condition difference.

**Any signature makes a slab non-Universal, and the label follows CGC's own colours (BUI-941).** `grade_tokens.resolve_label` reads the label off free text — a title, or a title plus an item-specifics grade value — for both the target (`/comic:identify`) and every comp (`sold_comps.parse_slab_fields`). A signature of any provenance resolves to a **non-Universal** label, which is what keeps an autographed comp out of a Universal pool: the pool filters on `(comic_id, certifier, label)`, and a slab whose title carries no label token defaults to `universal`. Precedence, in order:

1. An explicit non-signature label word — `Qualified` / `(Q)` / `Green Label`, `Restored` / `(R)`, `Conserved` — wins outright.
2. **After-market authentication evidence beats any witnessed token**: `AA` (Authentic Autograph), or `JSA` / `PSA` alongside a signature word, reads `qualified`. A listing that shouts both `AA` and `SS` is describing a signature authenticated after the fact, not one a CGC witness saw applied, and the conservative reading is the one that declines to claim the yellow label.
3. An explicit witnessed token — `Signature Series`, `SS`, `Yellow Label` — reads `signature_series`.
4. A bare signature word (`signed`, `autograph`/`autographs`/`autographed`, `signature`) with no witnessed token reads `qualified`.

Rule 4 is deliberately coarse: a title cannot distinguish a witnessed signature from an unwitnessed one, so the choice is which unevidenced claim to make, and "CGC witnessed this signing" is the stronger one. Both values are non-Universal, so for every consumer that exists today they are interchangeable — every non-Universal target punts before any fetch, and the pool filter only ever asks whether a comp is Universal. What rule 4 buys is a truthful `label_qualified` punt reason and a truthful ledger row; what it costs is that a genuine yellow-label slab whose title says only "Signed by <name>" is archived as `qualified`. Rule 3 carries `Yellow Label` because that is the one title-side evidence that settles the case, and the corpus contains it. The residual coarseness matters only if this section is ever extended to price a non-Universal target, since the two signature labels would then be separate pools split by a title-token guess.

`JSA` and `PSA` count only next to a signature word — bare `JSA` is the Justice Society of America, a DC series, and reading `JSA #1 CGC 9.8` as autographed would throw that slab out of its own Universal pool. `AA` and `SS` are matched with `(?<![-\w])…(?![-\w])` rather than `\b…\b`, because `\b` fires inside a hyphen-glued run (`#AA-AK` on a trading card, the stock numbers `SS-254` / `SS-12`). Measured over the offline corpus (1,116 cached responses, 23,488 comps, 16,033 unique titles, 426 naming CGC/CBCS): exactly one comp changes pool membership — the autographed Ultimate Fallout #4 CGC 7.5 the ticket was filed on — 10 further slab comps move between the two signature labels without changing any pool, and no slab comp moves into the Universal pool.

**Comp pool identity and weighting.** The pool is live slab comps from the fetch plus stored `pool='slab'` ledger comps, both filtered to the *same* `(comic_id, certifier, label)`, deduped on `product_id`. Age is `sold_date`, else `first_seen_at`; a comp with neither is excluded. Every age is measured against an **as-of date the runner supplies** — `date.today()` in production (`fmv_runner._graded_as_of`, the one clock site on this path), a fixed date in every test, and a required parameter of `fmv_math.graded_pool`/`graded_fmv` so no caller can inherit a reference nobody chose. Weight **1.0** up to 90 days before the as-of date, **0.5** from 91–365 days, excluded beyond 365. Weights apply everywhere the pool is counted — the exact-tier gate reads **effective n** (the weight sum, not the raw comp count), and rung medians/counts are weighted too. This is the opposite of the raw path, which keeps the ledger archive-only and never reads it for a price (CONCEPTS.md "Comps Ledger").

**Why the as-of date replaced the pool's own newest sale (BUI-948).** Until this ticket the reference was the newest comp *in the pool*, which meant a pool could not be stale: whatever its newest sale was, that sale aged to zero days and weighed 1.0, so a pool whose last observed sale was eight months old was read as fresh. Measured on the 2026-09-21 ledger corpus (344 slab comps, 56 pools, 204 rungs), **36% of comps were weighted above what their calendar age deserves**, and rungs clearing the exact tier's effective-n-2 gate fell from **71 to 44** once re-aged against the calendar. The depth the slab path reported was partly an artifact of its own reference. The raw path deliberately keeps its BUI-287 newest-comp half-life until the same drift is measured on the raw corpus; the two paths are not required to agree, because a raw pool is all live ~90-day data where relative recency is the only question available, while a slab pool merges a ledger that reaches back years.

**The 365-day cut stays hard.** The alternative considered was demoting 366–730-day comps to weight 0.25 rather than dropping them, on the theory that a lone 13-month-old exact sale would flip from priced (under the newest-comp rule, where it *was* the reference) to refused. On the same corpus that case does not exist: the oldest stored slab comp is **152 days** old and **zero** comps are past 365 days on the calendar, so a 366–730 band would rescue **0 rungs and 0 rows** while adding a weight nothing in the corpus exercises. The 27 rungs that drop below effective n 2 all do so by crossing the 90-day *fresh* boundary (1.0 → 0.5), not the 365-day one. Revisit only when a rung whose only sale has genuinely aged past a year exists to measure.

**As-of applies at compute time, not at read time.** A cached FMV row keeps the weights its compute date gave it and re-ages only when it is recomputed; re-pricing every cache hit to re-age its comps would defeat the cache. That is the same tolerance the 30-day staleness advisory already grants every cached row — a price that has drifted since it was computed is exactly what that advisory exists to flag.

**Page-quality preference — it scopes the exact bucket and nothing else (BUI-937).** When at least two comps share the target's `page_quality`, the pool narrows to just those; otherwise every quality is pooled and the row notes the fallback (`page_quality_fallback_reason: "too_few_matches"`). Page quality moves vintage slab prices enough to prefer a same-quality match, but not enough to refuse pricing when one doesn't exist. Exactly one thing reads the scoped pool: the **exact bucket** — its effective n decides the tier, and its sales are the band when it prices (unless it holds fewer than two sales, when it widens to every quality; see BUI-1186/BUI-1204 below). Every **rung** reads the whole same-label pool, whatever its page quality: the ladder tier's neighbours, and the exact tier's own envelope clamp.

Two things follow. The ladder can no longer be starved by scoping, so a same-quality pool one rung wide can never turn a priceable book into `ladder_too_thin` — BUI-939's conditional rung count is now structural, and there is no count left to get wrong. And a thin exact bucket is bounded whenever the market has rungs either side of the target, closing the gap where scoping used to leave a two-sale band with no envelope at all. That envelope is an all-quality bound on a same-quality band, so it can clamp a genuine page-quality premium away; the direction is intended, because the clamp is a `min()` that only ever lowers a cap and the alternative was a four-figure cap resting on two listings. The same all-quality read cuts the other way too, and saying so is part of the rule: where another quality sold *above* the target's at a neighbour rung, that rung's weighted median rises, and the envelope (or, on a ladder row, the bracket) is looser than a same-quality read of the same market would have given. Nearer and more rungs are still the better evidence — a rung two grades away in the right page quality is not worth more than the adjacent rung — and the band itself never exceeds the scoped bucket's own weighted Q75, so nothing is unbounded either way. The clamp's thin-bucket trigger reads the **scoped** bucket's effective n, so a fat all-quality rung at the target grade cannot wave a two-sale same-quality band through unbounded.

A ladder-tier row whose exact bucket was scoped narrower reports it in the fields BUI-939 introduced (`page_quality_fallback: true`, `page_quality_fallback_reason: "ladder_reads_all_qualities"`) — now on every such row, not only the ones a rung count would have rescued. It means "this row's rungs are the whole pool's, because the same-quality exact bucket did not price". BUI-957 renamed the value from `"ladder_starved"`: that was BUI-939's name for a *conditional* widen, and once BUI-937 made the ladder read every quality unconditionally, the value fired on every scoped ladder row and named a starvation that can no longer occur.

**The looser-envelope residual was measured and left alone (BUI-957).** The all-quality read cutting the other way — a neighbour rung where another quality sold higher, leaving the band bounded looser than a same-quality read would have — is real at the rung level and negligible at the price level. Oracled at precision 1.00 over the live comps ledger (958 slab comps, 95 identity groups, 39 book × page-quality cells holding 2+ same-quality comps, each swept across the full CGC ladder for 902 pricing points), the strongest available clamp — bound the published band by the fully-scoped read — can bind on 86 points, **moves 7 (0.8%)**, and buys **$210 of `fmv_high` in total, max $50**; on `max_bid` it lowers five caps by at most **$25** and *raises* one by $25 (it flips a `lone_sale` row to the ladder, and 0.70 > 0.60). On the **direct** tier, where the envelope clamp actually lives, it moves **0 of 18**. The mechanism: a looser rung only costs money if it *binds*, and the clamp is a `min()` that binds only when the envelope falls below the bucket's own weighted Q75 — so 24 of 63 comparable rungs sitting above their same-quality twin (by up to $3,000) mostly just stop being the binding constraint. Against that, the whole-pool read is already **tighter** on 47 of the same 86 points ($10,925 in total) and turns **313 refusals into prices**. Measured on the ledger alone, with no live fetch merged in. No clamp; re-measure before re-opening.

**`pool_n` counts the whole same-label pool, scoped or not (BUI-957).** It is the population the `slab_pool=` note prints beside its own `live=`/`ledger=` counts, so it has to count what they count. Before BUI-957 a page-quality-scoped `direct` row reported the scoped subset there and printed e.g. `slab_pool=2 (live=5 ledger=0)` — a pool smaller than its own live count. The band's depth is `n`/`effective_n`/`exact_sales`, which already say it.

**An empty pool is a refusal, not a fallback (BUI-957).** When nothing survives the identity + age filters there was no same-quality preference to decline and nothing to widen back to, so a `no_certifier_pool` row carries `page_quality_fallback: false` even when the target's page quality was read. It used to report `true`/`too_few_matches` alongside the refusal, pointing a reader at the page quality (fixable by finding same-quality comps) rather than at the empty pool (fixable only by finding any comp at all).

**The exact bucket widens to every page quality when the scoped one holds fewer than two sales (BUI-1186, BUI-1204).** Page quality barely moves price within a grade (0.98x–1.12x of the grade median over 427 CGC comps), so same quality is a preference, not a wall. When the scoped exact bucket is **empty** (BUI-1186), or holds at most **one** sale stating the target quality, misses effective n 2, and the any-quality bucket at the target grade holds more sales and clears it (BUI-1204, BUI-1221), the any-quality sales at the target grade become the exact bucket and the row reports `page_quality_fallback: true`, `page_quality_fallback_reason: "exact_any_page_quality"`. "One sale" is a count of sales, not effective n: a single sale weighs at most 1.0, so it can never clear the gate on its own. The one-sale widen is taken only when it prices `direct`; below the gate the row falls through exactly as before, the scoped lone sale to the lone-sale tier and then the ladder, so no row gets a worse outcome. The case that prompted it: ASM #50 CGC 6.0 OW/W priced as a `lone_sale` at $1,225 (bid factor 0.70) off its one ow_w 6.0 sale while the other 6.0 sales sat unread. Since BUI-1217 the scoped bucket also keeps `unknown` page-quality sales, so BUI-1221 counts only the sales that state the target quality: one ow_w sale beside a stale unknown one is still the one-sale widen, and a bucket of unknowns alone is the empty one.

**What BUI-943 still governs.** A scoped bucket of **two or more** sales stating the target quality wins, even below the gate. Sales at the target grade whose page quality is not the target's are then dropped with the rest of the target rung, exactly as the ladder tier drops a lone same-quality sale, and the ladder never reads the target rung, widened or not. Dropped sales are reported, not used: `exact_effective_n` and `exact_sales` are re-read on the wider pool so the notes can print them as "recorded, NOT used as the price", which is why that field can read ≥ 2 on a `pricing_basis: "ladder"` row. It is evidence about the pool that priced the row, never an input to the tier. BUI-943 measured the trade the widen makes: on a white 9.4 target over white 9.2/9.6/9.8 rungs plus two cream 9.4 sales, both rules produce the **same** $2,400 band — the same envelope bounds it either way — and differ only in the haircut, 0.60 as a ladder point against 0.80 as a rubric-graded exact bucket, a $1,450 cap against a $1,925 one. BUI-1186 and BUI-1204 accept that trade where the same-quality evidence is one sale or none. The residual BUI-930 accepts for a lone sale still holds on the ladder: an interpolation can land above every sale in the dropped rung, and nothing bounds a ladder point from below.

**Pre-tier refusal.** If nothing survives the identity + age filters, the row refuses `no_certifier_pool` before the exact/ladder split is even evaluated — there is no pool to bucket into either tier.

**Exact tier.** At effective n ≥ 2 sales exactly at the target grade, the target prices directly: weighted Q25/median/Q75 of that bucket, the §8 confidence rubric applied to that bucket's **effective n** and CV (§8's thresholds are unchanged — only the n being tested is now a weighted sum), and — below `OUTLIER_ROBUST_BUCKET_N` (3) — the same envelope clamp §7a's proxy tier uses, bounding the whole band from above by what the bracketing rungs imply (read from the whole same-label pool, per the page-quality preference above). The bucket is **strictly** exact (unlike the raw path's ±window): a 9.6 slab and a 9.8 slab are two different products at two different prices, and pooling them the way the raw path pools nearby grades would be exactly the error the raw window exists to usefully make for raw copies.

**Lone-sale tier — one fresh sale the rungs bracket (BUI-952).** Between the two tiers above and below it. When the exact bucket holds **exactly one** sale, that sale is **fresh** (weight 1.0 — a 91–365-day half-weight sale does not qualify), and the nearest **anchor-eligible** rungs strictly below and strictly above the target both exist, **bracket** the sale (`median_below ≤ sale ≤ median_above`) and sit within `SMALL_POOL_MAX_RATIO` (3.0) of each other, the row is priced **at that sale**: `fmv_low = fmv_high = median = clean_round(sale)`, `pricing_basis: "lone_sale"`, confidence **LOW**, bid factor **0.70**. Anchor eligibility is the ladder's own (`effective n ≥ 1`, rungs read from the whole same-label pool), computed by the same helper, so this tier can never anchor on a rung the ladder would have refused. `lo` is the below-grade rung and `hi` the above-grade one — not `min`/`max` of the pair — so an inverted bracket cannot satisfy `lo ≤ sale ≤ hi` and falls through to `ladder_non_monotone` rather than being priced.

The warrant is that the ladder has already vouched for the neighbourhood. Below this tier the row would interpolate a straight line **across** the observed sale at 0.60; pricing it **at** the sale, inside a bracket two eligible rungs agree on, is a shorter step from the evidence, so it carries a haircut between the exact tier's 0.80 and the ladder's 0.60. Every condition it fails is a fall-through to the ladder, never a refusal: the tier can only move rows off `ladder`, and can neither rescue a refusal nor create one.

Measured on the 2026-09-21 ledger corpus re-aged to the 2026-09-22 calendar (344 slab comps, 56 pools, 204 rungs): **15 rungs** price `lone_sale`, all 15 taken from `ladder` (46 → 31); `direct` is unchanged at 43 and refusals are unchanged at 115. Caps move both ways — 11 up, 4 down, median +$50, range −$125 to +$325 — which is the point: the sale is an observation, and an interpolation across it was as free to sit below it as above. A looser proxy for the same rule (any target rung at effective n between 1.0 and 2.0, counting two half-weight sales or a fresh-plus-stale pair as one) reaches 22 rungs; those 7 extra rungs are not lone sales, so they stay on the ladder and are the natural scope of a separate thin-bucket tier if one is ever measured.

**Ladder tier — single-sale rungs allowed to anchor.** Below effective n 2 at the exact grade, the target rung is **dropped** from the ladder and the neighbouring rungs interpolate across the gap — calling the interpolation helper with the rung still in place would return the lone sale merely bounded from above, not an interpolation, so dropping it first is the whole mechanism. A rung with only one sale (routine on a vintage slab, which may see one eBay sale at a given grade in the observed window) is still eligible to anchor the interpolation; the raw path's two-sale rung minimum does not apply here. A ladder price is always confidence **LOW** and bid factor **0.60**, still subject to the same envelope clamp. Ladder refusals, evaluated on the two rungs the interpolation would actually use (not the whole ladder — a whole-ladder monotonicity rule was measured to refuse ladders a neighbour-scoped rule prices correctly, per the plan's KTD):

- `ladder_too_thin` — fewer than three anchor-eligible rungs remain after dropping the target, counted over the whole same-label pool (page-quality scoping never narrows the ladder — see above — so this refuses only a market that is genuinely that thin).
- `outside_ladder` — no eligible rung on one side of the target (never extrapolated past the observed ladder).
- `ladder_non_monotone` — the target's two bracketing rungs invert.

**`outside_ladder` is accepted as unpriceable; no extrapolation (BUI-974).** Measured 2026-09-23 over the live slab ledger alone (982 CGC + 4 CBCS comps, 95 book × certifier × label pools, excluded rows dropped), each pool swept across all 25 CGC grades with `graded_fmv` at `as_of` = today and no page quality: 2,375 points, 871 `outside_ladder` (37%; BUI-957's 477 of 902 swept only its 39 same-quality cells). The population:

- **Side.** 589 (68%) sit below the ladder's bottom rung, 282 above its top. Moderns are almost all below (291 of 324): they are slabbed at 9.4 to 9.8, so every lower grade is past the end.
- **Distance.** Only 135 (16%) are one CGC step past the end rung (64 below, 71 above); 363 (42%) are more than 2.0 grade points past it.
- **Ladder depth.** 56 of 95 pools refuse somewhere; 378 of the 871 points (43%) come from 3-rung pools, the thinnest the ladder tier accepts.
- **Real targets.** Every certified target ever priced (`fmv_history`, 9 distinct CGC universal book × grade pairs) prices today; none is `outside_ladder`, and no bid carries a certifier. On the 52-book slab watch set, the grades we actually hold raw prices or bids at (90 book × grade points) refuse `outside_ladder` 21 times: 19 below the bottom, 2 above, 11 exactly one step past.

**Why not a one-step extrapolation.** Backtested by holding out each ladder's end rung (pools with 4+ eligible rungs, end rung one step from its neighbour) and predicting it one step out from the rest. Downward, the only side with real-target headroom (9 points): a flat carry of the lowest rung misses the held-out rung by a median 18%, by more than 15% on 9 of 16, and overprices on 8 of 16 (up to +100%). A linear carry is worse (median 32%, 11 of 16). Upward (29 held out), both methods miss by a median 44 to 49%, by more than 15% on at least 25 of 29, and still overprice on up to 8 (up to +405%). The bottom rung is not even a safe ceiling: on the other 8 of 16 the lower grade sold above it. This confirms the depth project's no-go (a one-step extrapolation has no bracket), now with numbers. A refused row already shows the one-sided nearest rung (BUI-940) and the active-ask ceiling (§7c). Re-measure before re-opening. A certified bid at an `outside_ladder` grade would be the trigger.

**Printing guard (BUI-929).** A live slab comp priced below half its rung's leave-one-out median triggers one Browse API description fetch for that listing. The comp is dropped (`printing_dropped`) if the text carries an ordinal printing token (`2nd`, `second printing`, `3rd`, …) or `facsimile`; it is kept and counted separately (`printing_unverified`) when no text comes back. Bare `reprint` never triggers a drop on its own (BUI-645: reprint-titled first prints exist) — only a price outlier plus a confirmed later-printing token drops a comp.

**The BIN rule (R34).** A certified target with `listing_type: "BIN"` is still fetched, priced, and written — the band and comps are real — but `max_bid` is withheld (`null`) on both a fresh price and a cache hit, because a BIN listing has no auction to snipe. This is the same withheld-cap shape as a ledger-advisory row, applied for a different reason.

**Pricing basis.** A certified row's `fmv.pricing_basis` is `"direct"` (exact tier), `"lone_sale"` (lone-sale tier) or `"ladder"` (ladder tier) — distinct from the raw path's `"interpolated"` (§7) and `"proxy"` (§7a) values on the same column. The column carries a **CHECK constraint** that is frozen into each database's stored schema at create time, so adding a value to the vocabulary also requires the migration that widens it (`_migrate_fmv_pricing_basis_check`); without it a new basis 422s — or worse, dies on an IntegrityError and discards the whole upsert — on every database that already existed. A cache hit reads `pricing_basis` to reproduce the same confidence and bid factor the fresh row got, the same mechanism the raw path uses for an interpolated row's 0.60 haircut.

### 7c. Active-ask ceiling on a refused row (display only, BUI-954)

A row that ends the run refused — `flag_reason` set and no band, on **either** path (a raw `too_sparse`/`one_sided`/`too_wide`/`variant_dropped` refusal, or a certified punt/`no_certifier_pool`/`ladder_too_thin`/`outside_ladder`/`ladder_non_monotone` refusal) — triggers one eBay Browse API search (`ebay-fetch --active-asks`, `buyingOptions=FIXED_PRICE`, the same path `seller-scan` uses) for the same title/issue/grade identity, and on a certified row the same certifier and label too. The listing titles that come back are filtered to that exact identity — a raw target excludes any listing naming a certifier, a certified target requires the same certifier, label, and grade — so a raw refusal never counts a slab ask and a CGC 4.5 row never counts a CGC 6.0 ask. The lowest surviving ask and the count are attached to the row as `active_ask_low`/`active_ask_n` and rendered as an `ask_ceiling=$X (nN)` notes token and an `asks from $X (nN)` provenance-cell suffix.

**This is exactly the BUI-712 ungraded anchor's contract, applied to active listings instead of grade-less sold comps: informational only.** The ask enters no pool, moves no guard, and is never stored as a comp — `fmv_low`, `fmv_high`, and `max_bid` are computed (or left null) by the sections above with no knowledge this search ever ran, and nothing downstream reads `active_ask_low`/`active_ask_n` back as a price input. It is fetched only for a row that is *already* fully decided as refused, so a priced row never triggers the search and never pays its latency.

**Why "ceiling", not "price."** A Buy It Now ask is what a seller wants, not what a buyer paid — the 2026-09-21 spike review found seven of eight punted slabs carried an active ask sitting above the market's actual sold prices (unsold, no evidence a buyer would pay it). Both the notes token and the provenance cell are worded as a ceiling for that reason: a number to read as "the market currently asks up to this much," never as a floor or a target to bid up toward.

**Fails soft, and says so.** A missing `ebay-fetch` binary, a timeout, a non-zero exit, unparseable output, or a failure of the Browse search itself each print one warning and leave the refused row exactly as computed — no retry, no fallback price, no change to `flag_reason`. Like the ungraded anchor, this is lost on a cache hit: a reused row's persisted `fmv_notes` was written by whichever run last recomputed it, before or after this feature existed, and a cache hit never re-fetches to backfill it.

The last of those cases is the one the exit code cannot carry (BUI-971). `ebay-fetch --active-asks` exits 0 when the Browse search fails — an HTTP status, a rate limit that outlasts the retry budget, a transport error — because the subprocess still produced valid JSON. That JSON therefore carries the diagnosis instead: an errored search prints `{"low": null, "n": null, "error": "<message>"}`, with **`n` null rather than 0** so a consumer that ignores the `error` key still cannot read an outage as a book with no live asks. Before that, an outage and a genuine zero were byte-identical, so a refused row showed no ceiling and printed no warning either way — the BUI-565 shape (an errored fetch reading as a clean zero) on a display-only path, where it costs no money but hides an outage. A genuine zero is unchanged and stays **silent**: warning on every ask-less book would drown the one line that means the search is down.

### 7d. Ceiling cap on a raw shape refusal (BUI-1028, on by default, `FMV_CEILING_CAP=0` turns it off)

A raw `one_sided` or `too_wide` refusal whose pool (`build_pool`, untrimmed, the pool `_classify_pool` judged) holds at least two comps at or above the target grade gets a bid cap: `CEILING_BID_FACTOR` (0.70) x the **median sale price of the lowest grade rung** in that at-or-above pool, rounded **down** with `floor_clean` (never `clean_round`, which rounds to nearest and can land above the value it came from). `one_sided` needs the pool entirely above the target; a pool with one comp at or above, or a cap that floors to $0, gets no cap. Never for a `variant_dropped` book. Measured on 1,059 out-of-sample and 751 in-sample capped sales (`docs/audit/2026-12-22-floor-bid-and-70-ceiling.md`): out-of-sample mean overpay $5.49 against the accepted path's $10.22, at the cost of losing about three auctions in four. BUI-1571 raised the factor from BUI-1028's 0.60; the interpolated haircut stays 0.60. It is a cap, not a fair value.

It is applied **after** the CGC-proxy rescue and cross-check (a row either prices is no longer a refusal) and stored as `fmv.ceiling_cap` with `pricing_basis='ceiling'` on the still-**flagged** row (`flag_reason` kept, `fmv_low`/`fmv_high` null) so no reader that treats low/high as an FMV can mistake it for one. `max_bid` equals the cap with `bid_factor` 1.0; the policy checks measure a bid against it with no further rung.

### 8. Confidence rubric

| n (trimmed pool) | CV | Confidence |
|---|---|---|
| ≥8 | <25% | HIGH |
| ≥6 | <30% | HIGH |
| ≥5 | <35% | MEDIUM-HIGH |
| ≥4 | <45% | MEDIUM |
| ≥3 | any | MEDIUM-LOW |
| <3 | — | LOW |

Where `CV = stdev / median`. State which window the pool was built at.

**Wide-window cap:** a pool built at a window **wider than ±1.0** caps at MEDIUM confidence regardless of n and CV — a pool stitched together across ±1.5–±2.0 of grade can't claim HIGH/MEDIUM-HIGH no matter how many comps it has. (A genuinely thin or grade-mixed pool is flagged `needs_manual` per §3 and emits no number at all; the cap applies only to pools that still price.)

### 9. Within-grade adjustments

Note these in `fmv_notes` but don't bake into the number unless the target page-quality / variant is known:

- **Page quality**: "OW pages" (off-white) sells materially higher than "tan/cream" at same grade
- **Newsstand vs direct**: distinct sub-markets — match target variant, don't blend
- **Eye appeal**: a "nice" 4.0 with bright cover commonly outsells a dull 4.5

### 10. Real-time signal: current bid

For an active auction with 30+ bids that has already crossed your computed Q75, treat that as evidence the market disagrees with the comps (key is hot, comps stale, or target grade undershot). Surface it — don't quietly bid above your discipline.

## Caching layers

Two caches insulate this skill from the sold-comps.com request quota and from re-running compute we already did. The CLI handles both automatically; the manual fallback should respect them.

1. **sold-comps.com response cache (`ebay-sold-comps`)** — cache key `sha256(canonical_query_url)`, stored at `~/.cache/ebay-sold-comps/<sha>.json`, TTL 7 days. The API key rides the `Authorization` header, so it never enters the key. Historic SerpApi entries in the same directory are no longer read by the live path. eBay sold prices for older books move slowly; one fresh fetch per book per week is plenty. Bypass with `--force`.
2. **DB FMV cache (the comics server's `comics` table)** — before any provider call, look up the existing row by `(locg_id, grade)` and reuse if `fmv_updated_at` is within `--max-age-days N` (default 7). Bypass with `--force`. The `POST /api/comics` endpoint always touches `fmv_updated_at` on FMV-field updates, so the freshness check is reliable.

Manual fallback: skip these unless you're explicitly recomputing — re-running by hand spends API calls that the CLI would have served from cache.

## Output (full sample)

```
| # | Comic | Grade | FMV Range | Median | n | Window | CV | Confidence | Notes |
|---|---|---|---|---|---|---|---|---|---|
| 1 | X-Men #31 (1967) | VF+ 8.5 | $100-175 | $135 | 9 | ±0.5 | 22% | HIGH | — |
| 2 | ASM #5 (1963) | VG+ 4.5 | $1100-1300 | $1240 | 1 + curve | ±0.5 | n/a | LOW | Single direct 4.0 OW comp; interpolated |
| 3 | MS #5 (1972) | VG 4.0 | $575-650 | $610 | CGC proxy | n/a | n/a | MEDIUM-LOW | CGC proxy: Heritage 4.0 avg $658; 10% raw discount |
| 4 | FF #63 (1967) | NM+ 9.6 | needs_manual | — | 5 | ±1.0 | n/a | — | manual_review=one_sided — comps top out at 9.0; approve a curated price or skip |
```

Always include:
- The window the pool was built at
- N and CV
- Whether the book was flagged `needs_manual` (and the reason: `one_sided` / `too_wide` / `too_sparse` / `variant_dropped`) vs. auto-priced
- Whether grade-curve interpolation was applied
- Suspect comps flagged (with reason)
- Hot-market signal if current bid > Q75

## Save to DB (manual fallback)

`comic-fmv` upserts each comic into the comics server's `comics` table automatically after computing FMV — this section is only for a manual-fallback run with no CLI available.

```bash
curl -s -X POST $COMICS_SERVER_URL/api/comics \
  -H "Content-Type: application/json" \
  -d '{
    "title": "X-Men",
    "issue": "31",
    "year": 1967,
    "grade": 8.5,
    "fmv_low": 100,
    "fmv_high": 175,
    "fmv_comps": 9,
    "fmv_confidence": "high",
    "fmv_notes": "OW pages copies excluded",
    "locg_id": 1234567
  }'
```

- `title` — series name only, no issue number (e.g. `"Amazing Spider-Man"`, not `"ASM #15"`)
- `issue` — issue number as string; use a range for lots (e.g. `"337-339"`)
- `grade` — numeric only (e.g. `8.5`); omit or `null` if unknown
- `fmv_confidence` — must be `"high"`, `"medium"`, or `"low"`
- `fmv_comps` — **(BUI-286)** the comp-pool count `N`. This is no longer a pure eBay-sold count: it may include first-party comps folded in from your own resolved auctions (WON and LOST outcomes for this `(comic, grade)`, pulled from the comics server). If any of `N` came from your own auctions, `fmv_notes` carries a `first_party=<count>` token — check there to see the market-vs-first-party split rather than assuming `fmv_comps` is all market comps. **(BUI-350)** For a CGC-proxy row (§7a above), `fmv_comps`/`N` reflects the **graded slab-ladder** comp count, not raw-market liquidity — `fmv_notes` carries the `CGC proxy: … n=<count> is graded-ladder comps, not raw-market depth` token; a machine consumer must not read a proxy row's `N` as raw depth.
- `fmv_flag_reason` — **(BUI-132)** set to the `needs_manual` reason (`"one_sided"`, `"too_wide"`, `"too_sparse"`, or `"variant_dropped"`) when the book was flagged (§3); omit/`null` for an auto-priced book. This is now a **structured column**, not just a `manual_review=<reason>` token in `fmv_notes`. Posting it makes the row first-class `needs_manual`: `/comic:verify` reports it as `needs_manual` (not `fmv_stub`), and the upsert **clears any previously-cached price** for that comic+grade so a book that later flags can't keep a stale auto-priced number. (A plain n=0 no-comps stub posts with `fmv_flag_reason` omitted and so never wipes a real price.)
- `locg_id` — from the LOCG ID resolved in `/comic:collection-check`; omit entirely if unresolved (don't pass null)
- `locg_variant_id` — include only if a separate variant entry was found on LOCG

Confirm the `id` returned — that's the `comic_id` that will be linked to the bid.

## Common Mistakes

| Mistake | Fix |
|---|---|
| Trusting the provider's sold filter without checking | Pin `sold=true` and verify every item is sold-shaped (`listingType: "sold"`, `soldPrice`, `endedAt`) — one active listing corrupts the pool |
| Mixing quartile methods between IQR and FMV range | Use `statistics.quantiles(method='inclusive')` for both. The default `'exclusive'` over-dilates IQR on small samples and lets outliers survive |
| Numeric grade regex `\b([0-9]\.[058])\b` (old) | Use `\b([0-9]\.[02-9])\b` — the old form silently dropped 9.2/9.4/9.6/9.9 comps |
| Stating "Medium" confidence by feel | Use the rubric: n + CV decide it |
| Forcing a number out of a one-sided or grade-smeared pool | If the pool doesn't bracket the target or spans >2.0 grades, it's flagged `needs_manual` — approve a curated price or skip, don't report the smeared median |
| Treating a `needs_manual` row like a no-comps row | A flagged book still has a linked comic stub (`manual_review=<reason>` in notes) and a real `comic_id` — it shows as `manual:<reason>` in the table, not `n/a` |
| Issue number collides with a show/game/anniversary reuse (e.g. X-Men '97) | The year-less base query gets swamped by the modern-media merch and the hard-exclude regex empties the pool — add a manual disambiguator (`marvel`/`dc comics`, the year, or a distinguishing character name) to scope back to the comic (BUI-304) |
| Vintage key on a rebootable masthead (ASM, FF, X-Men, Batman, …) buried under its own modern relaunch (e.g. ASM #50 1967 vs. the 2018+ relaunch's #50/LGY #944) | `build_query` auto-hardens when `year` is pre-2000 AND the title matches a known rebootable masthead: it appends `-variant -foil -virgin -reprint -facsimile -homage -timeless` (BUI-347). Modern books (recent/absent year) are completely unaffected — no action needed there. If a genuine vintage listing is STILL swamped, the title likely isn't on the rebootable-masthead list (`apps/ebay/src/sold_comps.py::_REBOOTABLE_MASTHEADS`) — add a manual "1st `<character>`" or issue-specific tagline disambiguator by hand |
