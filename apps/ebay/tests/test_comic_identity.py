"""Tests for comic_identity's BUI-253 Step 2 additions: identify_comic() and
score_against_wish(). Step 1 (the moved helpers) is exercised indirectly by
the full test_seller_scan.py / test_wishlist_sellers.py suites, which import
those symbols through seller_scan's re-exports — this file covers only the
genuinely new title→identity extraction logic.
"""

import pytest

import comic_identity as ci
import comic_identity_year as ciy  # BUI-942: _title_cover_date_years is not re-exported
import seller_scan


# ─── Clean single-issue extraction ────────────────────────────────────────


class TestIdentifyComicCleanSingleIssue:
    def test_basic_hash_issue(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 NM Marvel 1988")
        assert ident.series == "Amazing Spider-Man"
        assert ident.issue == "300"
        assert ident.year == 1988
        assert ident.volume is None
        assert ident.edition == "single-issue"
        assert ident.is_lot is False
        assert ident.constituent_issues == []
        assert ident.reject_reasons == []
        assert ident.confidence == 1.0

    def test_issue_with_trailing_letter_suffix(self):
        ident = ci.identify_comic("Batman #1A Variant Cover")
        assert ident.issue == "1A"

    def test_decimal_point_issue_captured_in_full(self):
        """PR-review nit (N1): a real Marvel point-issue numbering convention
        ("#700.1") must not be silently truncated to "700"."""
        ident = ci.identify_comic("Amazing Spider-Man #700.1 Marvel 2011")
        assert ident.issue == "700.1"
        assert ident.series == "Amazing Spider-Man"

    def test_half_issue_slash_still_reports_whole_number(self):
        """N1 was deliberately NOT extended to half-issue slashes — "Batman
        #1/2" must keep reporting issue="1" (the locked-in BUI-261 behavior:
        a half-issue scores against the whole-number wish item), not "1/2"."""
        ident = ci.identify_comic("Batman #1/2")
        assert ident.issue == "1"

    def test_case_preserved_in_series(self):
        ident = ci.identify_comic("fantastic four #48 vf")
        assert ident.series == "fantastic four"

    def test_title_field_is_unmodified_original(self):
        raw = "  Weird Spacing  #7  "
        ident = ci.identify_comic(raw)
        assert ident.title == raw


# ─── Bare/embedded-year handling ──────────────────────────────────────────


class TestIdentifyComicBareEmbeddedYear:
    def test_parenthesized_year_preferred_and_stripped_from_series(self):
        ident = ci.identify_comic("Amazing Spider-Man (2022) #7")
        assert ident.series == "Amazing Spider-Man"
        assert ident.year == 2022
        assert ident.confidence == 1.0

    def test_bare_trailing_year_extracted(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 NM Marvel 1988")
        assert ident.year == 1988

    def test_no_year_present_is_none(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 NM Marvel")
        assert ident.year is None

    def test_run_year_span_treated_as_ambiguous_but_still_confident(self):
        """"1962-1963" is a bare, non-parenthesized run-year span (BUI-243's
        own carve-out example) — two distinct year mentions lowers confidence
        to the 0.8 tier but does NOT prevent series/issue extraction."""
        ident = ci.identify_comic("Amazing Spider-Man #4 1962-1963 Silver Age Marvel")
        assert ident.series == "Amazing Spider-Man"
        assert ident.issue == "4"
        assert ident.year == 1962
        assert ident.confidence == 0.8

    def test_single_repeated_year_not_ambiguous(self):
        """The SAME year mentioned twice (e.g. paren + bare) is not ambiguous —
        only genuinely DIFFERENT year mentions lower confidence."""
        ident = ci.identify_comic("Amazing Spider-Man (1988) #300 NM Marvel 1988")
        assert ident.confidence == 1.0

    def test_year_never_misreads_a_grade_digit(self):
        """A raw grade like '7.0' must never leak into year (it isn't even a
        4-digit token, but this locks in that _strip_grades runs first)."""
        ident = ci.identify_comic("Moon Knight #15 Marvel 1982 VF/NM 9.0 White Pages")
        assert ident.year == 1982
        assert ident.issue == "15"

    def test_sku_digit_not_misread_as_year_or_issue(self):
        """BUI-261's SKU-token guard ("X6") applies here too: a letter-glued
        digit is never a plausible issue number, and it's not 4 digits so it
        can't be a year either."""
        ident = ci.identify_comic("Moon Knight X6 Marvel 1982")
        assert ident.issue is None
        assert ident.year == 1982
        assert "no issue number found" in ident.reject_reasons
        assert ident.confidence == 0.3


# ─── Volume extraction ─────────────────────────────────────────────────────


class TestIdentifyComicVolume:
    def test_explicit_volume_extracted(self):
        ident = ci.identify_comic("X-Men Volume 1 #94")
        assert ident.volume == 1
        assert ident.issue == "94"

    def test_no_volume_is_none(self):
        ident = ci.identify_comic("X-Men #94")
        assert ident.volume is None

    def test_bare_issue_fallback_does_not_confuse_volume_for_issue(self):
        """No '#' present — the bare-issue fallback must find '175', not the
        '3' from 'Vol 3', and the series text must not retain 'Vol 3' either."""
        ident = ci.identify_comic("Amazing Spider-Man Vol 3 175 NM")
        assert ident.series == "Amazing Spider-Man"
        assert ident.volume == 3
        assert ident.issue == "175"
        assert ident.confidence == 0.5


# ─── Annual-nests-in-parent vs Giant-Size/King-Size-own-series ────────────


class TestIdentifyComicAnnualVsGiantSize:
    """BUI-253's explicitly-called-out sharp edge: LOCG catalogs an Annual
    under its PARENT series' full_title (so "Annual" must NOT appear in the
    extracted series), but Giant-Size/King-Size are their OWN series_name
    (so that word MUST stay in the extracted series)."""

    def test_annual_stripped_from_series_nests_in_parent(self):
        ident = ci.identify_comic("The Amazing Spider-Man Annual #5 Marvel 1968")
        assert ident.series == "The Amazing Spider-Man"
        assert ident.issue == "5"
        assert ident.edition == "annual"
        assert ident.confidence == 1.0

    def test_giant_size_kept_in_series_own_series(self):
        ident = ci.identify_comic("Giant-Size X-Men #1 Marvel 1975")
        assert ident.series == "Giant-Size X-Men"
        assert ident.issue == "1"
        assert ident.edition == "giant-size"

    def test_giant_size_spaced_form_kept_in_series(self):
        ident = ci.identify_comic("Giant Size X-Men #1")
        assert "Giant Size" in ident.series

    def test_king_size_kept_in_series_own_series(self):
        ident = ci.identify_comic("King-Size Spider-Man Special #1")
        assert ident.series == "King-Size Spider-Man Special"
        assert ident.edition == "king-size"

    def test_treasury_stripped_from_series_nests_in_parent(self):
        ident = ci.identify_comic("Superman Treasury Edition #1")
        assert ident.series == "Superman"
        assert ident.edition == "treasury"

    def test_annual_edition_alone_is_not_a_reject_reason(self):
        """Being an annual is classification, not inherently a reject signal
        (hard_reject only rejects an annual against a WISH item that doesn't
        want one — identify_comic has no wish item to compare to)."""
        ident = ci.identify_comic("The Amazing Spider-Man Annual #5")
        assert ident.reject_reasons == []


# ─── X-Men vs Uncanny X-Men series-name boundary ──────────────────────────


class TestIdentifyComicXMenUncanny:
    """BUI-253's other explicitly-called-out sharp edge: these are two
    different LOCG series (different histories/volumes) — identify_comic
    must never collapse or normalize away the "Uncanny" prefix."""

    def test_xmen_and_uncanny_xmen_produce_different_series(self):
        xmen = ci.identify_comic("X-Men #94 Marvel 1975")
        uncanny = ci.identify_comic("Uncanny X-Men #142 Marvel 1981")
        assert xmen.series == "X-Men"
        assert uncanny.series == "Uncanny X-Men"
        assert xmen.series != uncanny.series

    def test_uncanny_prefix_not_stripped_as_noise(self):
        ident = ci.identify_comic("Uncanny X-Men #142")
        assert ident.series.lower().startswith("uncanny")


# ─── Collected edition (HC/TPB/Omnibus) single-SKU handling ───────────────


class TestIdentifyComicCollectedEdition:
    def test_omnibus_classified_as_collected(self):
        ident = ci.identify_comic("X-Men Omnibus Vol 1 HC")
        assert ident.edition == "collected"
        assert ident.is_lot is False
        assert ident.issue is None
        assert ident.volume == 1
        assert "collected edition" in ident.reject_reasons[0]

    def test_tpb_classified_as_collected(self):
        ident = ci.identify_comic("Amazing Spider-Man Vol 1 TPB")
        assert ident.edition == "collected"

    def test_trade_paperback_classified_as_collected(self):
        ident = ci.identify_comic("Saga Trade Paperback Vol 1")
        assert ident.edition == "collected"

    def test_epic_collection_classified_as_collected(self):
        ident = ci.identify_comic("X-Men Epic Collection: Second Genesis")
        assert ident.edition == "collected"
        # PR-review fix (S2): "Collection" also matches _LOT_RE's bare
        # \bcollection\b branch — must not also come back is_lot=True.
        assert ident.is_lot is False

    def test_epic_collection_not_misdetected_as_lot(self):
        """PR-review fix (S2, should-fix): "X-Men Epic Collection Vol 3" was
        getting is_lot=True (via _LOT_RE's bare \\bcollection\\b branch
        matching "Collection" inside "Epic Collection") AND edition=
        "collected" simultaneously — a contradictory identity (empty
        constituent_issues plus the wrong confidence tier). A collected
        edition is a single SKU, never a multi-issue lot."""
        ident = ci.identify_comic("X-Men Epic Collection Vol 3")
        assert ident.is_lot is False
        assert ident.edition == "collected"
        assert ident.confidence == 0.6
        assert ident.constituent_issues == []
        assert ident.volume == 3

    def test_collected_edition_missing_issue_is_not_a_parse_failure(self):
        """A collected edition legitimately has no single issue number — this
        must NOT get the same low-confidence 'no issue number found' penalty
        as an unparseable single-issue title."""
        ident = ci.identify_comic("X-Men Omnibus Vol 1 HC")
        assert ident.confidence == 0.6
        assert "no issue number found" not in ident.reject_reasons

    def test_collected_edition_is_not_treated_as_a_lot(self):
        """A single HC/TPB SKU is not a multi-comic bundle in the _LOT_RE
        sense — it must not trigger lot expansion."""
        ident = ci.identify_comic("X-Men Omnibus Vol 1 HC")
        assert ident.is_lot is False
        assert ident.constituent_issues == []


# ─── Facsimile / later-printing reprint classification ────────────────────


class TestIdentifyComicFacsimileAndReprint:
    def test_facsimile_classified_and_flagged(self):
        ident = ci.identify_comic("Amazing Spider-Man #1 Facsimile Edition")
        assert ident.edition == "facsimile"
        assert ident.series == "Amazing Spider-Man"
        assert ident.issue == "1"
        assert "facsimile" in ident.reject_reasons[0].lower()
        # Still confidently extracted — facsimile is a genuineness signal,
        # not an extraction-confidence signal.
        assert ident.confidence == 1.0

    def test_facsimilie_misspelling_classified_as_facsimile(self):
        """BUI-1009: "facsimilie" (extra "i") is a real corpus misspelling
        (seen on an X-Men #101 listing) that _FACSIMILE_MARKERS must
        recognize the same as the correct spelling, in sync with
        comic_identity._REPRINT_MARKERS."""
        ident = ci.identify_comic("Amazing Spider-Man #1 Facsimilie Edition")
        assert ident.edition == "facsimile"
        assert "facsimile" in ident.reject_reasons[0].lower()

    def test_fascimile_misspelling_classified_as_facsimile(self):
        """BUI-1009: "fascimile" (transposed letters) is a real corpus
        misspelling (seen on a Detective Comics #400 and an ASM #300
        listing)."""
        ident = ci.identify_comic("Amazing Spider-Man #1 Fascimile Edition")
        assert ident.edition == "facsimile"
        assert "facsimile" in ident.reject_reasons[0].lower()

    def test_facsimilie_misspelling_rejected_by_should_reject(self):
        assert ci.should_reject(
            "Amazing Spider-Man #1 Facsimilie Edition", "Amazing Spider-Man", "1"
        ) is True

    def test_second_printing_classified_as_reprint(self):
        ident = ci.identify_comic("Batman: Vengeance of Bane #1 2nd Printing")
        assert ident.edition == "reprint"
        assert "later printing" in ident.reject_reasons[0]

    def test_true_believers_classified_as_reprint(self):
        ident = ci.identify_comic("Amazing Spider-Man #1 True Believers Reprint")
        assert ident.edition == "reprint"

    def test_marvel_tales_classified_as_reprint(self):
        ident = ci.identify_comic("Spider-Man #1 Marvel Tales Reprint Edition")
        assert ident.edition == "reprint"

    def test_newsstand_is_not_a_reprint(self):
        """Conservative keep-list carried over from _second_print_reject:
        Newsstand/Direct are original print-run variants, not reprints."""
        ident = ci.identify_comic("Amazing Spider-Man #300 Newsstand Edition")
        assert ident.edition == "single-issue"
        assert ident.reject_reasons == []

    def test_retold_classified_as_reprint(self):
        """PR-review fix (S1): "retold" was in sold_comps.py's manual-fallback
        lexicon but missing entirely from comic_identity — a real coverage
        gap. Now in both _REPRINT_MARKERS (should_reject's deterministic
        path) and _PROMO_REPRINT_MARKERS (identify_comic's edition
        classification)."""
        ident = ci.identify_comic("Amazing Spider-Man #300 Retold Edition")
        assert ident.edition == "reprint"
        assert any("later printing" in r for r in ident.reject_reasons)

    def test_retold_rejected_by_should_reject(self):
        assert ci.should_reject(
            "Amazing Spider-Man #300 Retold Edition", "Amazing Spider-Man", "300"
        ) is True

    def test_anniversary_edition_classified_as_reprint(self):
        """BUI-959: an "Nth Anniversary Edition" reprint (e.g. the corpus's
        "Giant Size X-Men 40th Anniversary Edition" hardcover) was falling
        through to whatever other edition-word regex matched — giant-size in
        that example — instead of being recognized as a reprint."""
        ident = ci.identify_comic(
            "Giant Size X-Men 40th Anniversary Edition 2015 HARD COVER"
        )
        assert ident.edition == "reprint"
        assert any("later printing" in r for r in ident.reject_reasons)

    def test_anniversary_edition_rejected_by_should_reject(self):
        assert ci.should_reject(
            "X-Men #1 40th Anniversary Edition", "X-Men", "1"
        ) is True

    def test_anniversary_issue_is_not_a_reprint(self):
        """BUI-959: the false-positive boundary the widened lexicon must not
        cross — a genuine ORIGINAL issue is routinely sold as an "Nth
        Anniversary Issue" (e.g. "Fantastic Four #100 100th Anniversary
        Issue", a real corpus title). "anniversary edition" must not match
        "anniversary issue"."""
        ident = ci.identify_comic("Fantastic Four #100 100th Anniversary Issue")
        assert ident.edition == "single-issue"
        assert ident.reject_reasons == []

    def test_anniversary_variant_is_not_a_reprint(self):
        """BUI-959: same false-positive boundary for "Anniversary Variant"
        (e.g. corpus title "All-New X-Men #20 50th Anniversary Variant")."""
        ident = ci.identify_comic(
            "All-New X-Men #20 50th Anniversary Variant"
        )
        assert ident.edition == "single-issue"
        assert ident.reject_reasons == []


# ─── Lot detection + expansion (every BUI-261 format) ─────────────────────


class TestIdentifyComicLotExpansion:
    def test_slash_list_expanded_as_literal_members(self):
        """Slash lists must NOT be range-computed — "164/165/166/168"
        deliberately skips 167."""
        ident = ci.identify_comic("STRANGE TALES 164/165/166/168")
        assert ident.is_lot is True
        assert ident.series == "STRANGE TALES"
        assert ident.issue is None
        assert ident.constituent_issues == ["164", "165", "166", "168"]
        assert "167" not in ident.constituent_issues

    def test_ampersand_pair_expanded(self):
        ident = ci.identify_comic("Dark Knight Returns # 1 & 3")
        assert ident.is_lot is True
        assert ident.series == "Dark Knight Returns"
        assert ident.constituent_issues == ["1", "3"]

    def test_comma_ampersand_mixed_list_expanded(self):
        ident = ci.identify_comic("ASM #64, #65 & #66")
        assert ident.is_lot is True
        assert ident.series == "ASM"
        assert ident.constituent_issues == ["64", "65", "66"]

    def test_bare_comma_list_expanded(self):
        ident = ci.identify_comic(
            "Avengers 33,45,50,53,63,81,86 Marvel Silver/Bronze Age Lot"
        )
        assert ident.is_lot is True
        assert ident.series == "Avengers"
        assert ident.constituent_issues == ["33", "45", "50", "53", "63", "81", "86"]

    def test_dash_separated_list_expanded(self):
        ident = ci.identify_comic("AVENGERS 92-93-94-95-96 Marvel Bronze Age Lot")
        assert ident.is_lot is True
        assert ident.series == "AVENGERS"
        assert ident.constituent_issues == ["92", "93", "94", "95", "96"]

    def test_bare_two_member_dash_range_expanded_inclusive(self):
        """PR-review fix (B1, blocking): a bare "A-B" dash range with no
        '#'/quantity-word/'through' anchor at all was previously falling
        through to the LIST parser and returning only ["48","50"] — silently
        DROPPING #49. This is a real data-loss bug (collection-add records
        one entry per constituent, so #49 would never get recorded as
        owned). Must now expand inclusively like any other range."""
        ident = ci.identify_comic("Amazing Spider-Man 48-50 comic lot")
        assert ident.is_lot is True
        assert ident.series == "Amazing Spider-Man"
        assert ident.constituent_issues == ["48", "49", "50"]

    def test_bare_two_member_dash_range_minimal_title(self):
        ident = ci.identify_comic("ASM 48-50 lot")
        assert ident.constituent_issues == ["48", "49", "50"]

    def test_nonconsecutive_three_member_dash_chain_stays_literal_list(self):
        """The B1 fix must NOT regress the 3+-member dash CHAIN case into a
        computed range: "92-94-96" must stay the literal list ["92","94","96"]
        (proving 96 does NOT get treated as a range endpoint with 92, which
        would wrongly imply 93 exists) — this is what distinguishes a bare
        2-member range (expand) from a 3+-member chain (literal list)."""
        ident = ci.identify_comic("Avengers 92-94-96 lot")
        assert ident.is_lot is True
        assert ident.series == "Avengers"
        assert ident.constituent_issues == ["92", "94", "96"]
        assert "93" not in ident.constituent_issues
        assert "95" not in ident.constituent_issues

    def test_consecutive_five_member_dash_chain_still_literal_list(self):
        """Re-assertion: the B1 fix must not change the existing consecutive
        5-member dash-chain case (test_dash_separated_list_expanded above) —
        it must still resolve via the literal-list path, not get short-
        circuited into a range by matching an arbitrary internal pair."""
        ident = ci.identify_comic("AVENGERS 92-93-94-95-96 Marvel Bronze Age Lot")
        assert ident.constituent_issues == ["92", "93", "94", "95", "96"]

    def test_bare_dash_year_span_in_non_lot_title_untouched(self):
        """A bare 2-member dash pair that's actually a 4-digit year span in a
        genuine single-issue (non-lot) title must remain completely
        unaffected by the B1 fix — is_lot stays False (no lot signal at all
        in this title) so lot expansion never even runs, and the pattern
        itself can't match 4-digit numbers regardless (same \\d{1,3} bound
        used everywhere else in this module)."""
        ident = ci.identify_comic("Amazing Spider-Man #4 1962-1963 Silver Age Marvel")
        assert ident.is_lot is False
        assert ident.issue == "4"
        assert ident.constituent_issues == []

    def test_hash_range_expanded_inclusive(self):
        ident = ci.identify_comic("Amazing Spider-Man #1-#10 Bronze Age Lot")
        assert ident.is_lot is True
        assert ident.constituent_issues == [str(n) for n in range(1, 11)]

    def test_quantity_word_range_expanded_inclusive(self):
        ident = ci.identify_comic(
            "Batman: The Dark Knight Returns Books 1-4"
        )
        assert ident.is_lot is True
        assert ident.series == "Batman: The Dark Knight Returns"
        assert ident.constituent_issues == ["1", "2", "3", "4"]

    def test_bare_hash_through_expanded_inclusive(self):
        """No 'issues'/'books' word required — real titles often drop it."""
        ident = ci.identify_comic("The Eternals #1 through 10")
        assert ident.is_lot is True
        assert ident.series == "The Eternals"
        assert ident.issue is None
        assert ident.constituent_issues == [str(n) for n in range(1, 11)]

    def test_bare_no_hash_through_expanded_inclusive(self):
        ident = ci.identify_comic("Eternals 1 through 10 Marvel")
        assert ident.is_lot is True
        assert ident.constituent_issues == [str(n) for n in range(1, 11)]

    def test_unparseable_lot_has_empty_constituents_low_confidence(self):
        """A lot with no extractable numbers at all: known bundle, unknown
        contents — [] means that, NOT "not a lot"."""
        ident = ci.identify_comic("Huge Spider-Man Comic Lot!!")
        assert ident.is_lot is True
        assert ident.constituent_issues == []
        assert "could not be parsed" in ident.reject_reasons[0]
        assert ident.confidence == 0.3

    def test_lot_never_has_a_single_issue_value(self):
        """A lot has no single canonical issue — always None regardless of
        whether a stray '#N' appears somewhere in the title."""
        ident = ci.identify_comic("Amazing Spider-Man #1-#10 Bronze Age Lot")
        assert ident.issue is None


class TestIdentifyComicLotCountMismatch:
    def test_count_mismatch_flagged_and_lowers_confidence(self):
        ident = ci.identify_comic("Lot of 11 Comics Amazing Spider-Man #1-10")
        assert ident.is_lot is True
        assert ident.series == "Amazing Spider-Man"
        assert ident.constituent_issues == [str(n) for n in range(1, 11)]
        assert any("count/range mismatch" in r for r in ident.reject_reasons)
        assert ident.confidence == 0.35

    def test_matching_count_not_flagged(self):
        ident = ci.identify_comic("Lot of 10 Comics Amazing Spider-Man #1-10")
        assert ident.is_lot is True
        assert not any("count/range mismatch" in r for r in ident.reject_reasons)
        assert ident.confidence == 0.5

    def test_lot_boilerplate_stripped_from_series(self):
        """"Lot of N Comics" is boilerplate, not part of the series name."""
        ident = ci.identify_comic("Lot of 11 Comics Amazing Spider-Man #1-10")
        assert "Lot" not in ident.series
        assert ident.series == "Amazing Spider-Man"

    def test_mid_string_lot_boilerplate_stripped_from_series(self):
        """PR-review polish: the boilerplate must be stripped wherever it
        falls, not just when it's anchored at the very start of the title —
        "Avengers Lot of 11 Comics #1-10" must yield series="Avengers", not
        "Avengers Lot of 11 Comics"."""
        ident = ci.identify_comic("Avengers Lot of 11 Comics #1-10")
        assert ident.series == "Avengers"
        assert "Lot" not in ident.series
        assert ident.constituent_issues == [str(n) for n in range(1, 11)]


# ─── Deterministic reject-reason population (mirrors should_reject's lexicons) ─


class TestIdentifyComicRejectReasons:
    def test_cgc_slab_flagged(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 CGC 9.8")
        assert "CGC slab" in ident.reject_reasons

    # ── BUI-934: every certifier token grade_tokens knows, not just "cgc" ────

    def test_cbcs_slab_flagged(self):
        ident = ci.identify_comic("Batman #1 CBCS 9.8")
        assert "CGC slab" in ident.reject_reasons

    def test_pgx_slab_flagged(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 PGX 9.6")
        assert "CGC slab" in ident.reject_reasons

    def test_certifier_token_glued_to_other_letters_not_flagged(self):
        """Word-boundary matched: a certifier token that isn't its own word
        must not false-hit. Under the old naive `"cgc" in title.lower()`
        substring check this title WOULD have been (wrongly) flagged."""
        ident = ci.identify_comic("Amazing Spider-Man #300 SUPERCGCFAN Edition NM")
        assert "CGC slab" not in ident.reject_reasons

    def test_digital_only_flagged(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 Digital Only")
        assert "digital-only listing" in ident.reject_reasons

    def test_trading_card_flagged(self):
        ident = ci.identify_comic("1990 Fleer Marvel Trading Card #1")
        assert "trading card / TCG product" in ident.reject_reasons

    def test_donruss_trading_card_flagged(self):
        """PR-review fix (S1): Donruss/Impel/Keepsake/Signagraph were in
        sold_comps.py's manual-fallback lexicon but missing from
        _TRADING_CARD_MARKERS — a real coverage gap on the primary path."""
        ident = ci.identify_comic("1991 Donruss Marvel Universe Card #5")
        assert "trading card / TCG product" in ident.reject_reasons

    def test_impel_trading_card_flagged(self):
        ident = ci.identify_comic("Impel Marvel Universe Series 2 Card #10")
        assert "trading card / TCG product" in ident.reject_reasons

    def test_keepsake_trading_card_flagged(self):
        ident = ci.identify_comic("Keepsake Comics Marvel Card")
        assert "trading card / TCG product" in ident.reject_reasons

    def test_signagraph_trading_card_flagged(self):
        ident = ci.identify_comic("Signagraph Marvel Card")
        assert "trading card / TCG product" in ident.reject_reasons

    def test_foreign_edition_flagged(self):
        ident = ci.identify_comic("Amazing Spider-Man #10 EDICION mexican la prensa")
        assert "foreign-language/-market edition" in ident.reject_reasons

    def test_clean_single_issue_has_no_reject_reasons(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 NM Marvel 1988")
        assert ident.reject_reasons == []

    def test_reasons_are_additive_not_exclusive(self):
        """A facsimile that's ALSO a CGC slab gets both reasons — reject
        reasons accumulate, they don't short-circuit each other."""
        ident = ci.identify_comic("Amazing Spider-Man #1 Facsimile Edition CGC 9.8")
        assert "CGC slab" in ident.reject_reasons
        assert any("facsimile" in r for r in ident.reject_reasons)

    # ── BUI-932: include_graded ─────────────────────────────────────────────

    def test_include_graded_suppresses_cgc_slab_reason(self):
        ident = ci.identify_comic(
            "Amazing Spider-Man #300 CGC 9.8", include_graded=True
        )
        assert "CGC slab" not in ident.reject_reasons

    def test_include_graded_default_false_keeps_old_behavior(self):
        ident = ci.identify_comic("Amazing Spider-Man #300 CGC 9.8")
        assert "CGC slab" in ident.reject_reasons


# ─── Confidence tiers (explicit, one test per documented tier) ────────────


class TestIdentifyComicConfidenceTiers:
    def test_tier_1_0_clean_single_issue(self):
        assert ci.identify_comic("Amazing Spider-Man #300 NM Marvel 1988").confidence == 1.0

    def test_tier_0_8_ambiguous_year(self):
        assert ci.identify_comic(
            "Amazing Spider-Man #4 1962-1963 Silver Age Marvel"
        ).confidence == 0.8

    def test_tier_0_6_collected_edition(self):
        assert ci.identify_comic("X-Men Omnibus Vol 1 HC").confidence == 0.6

    def test_tier_0_5_bare_digit_issue_fallback(self):
        assert ci.identify_comic("Amazing Spider-Man Vol 3 175 NM").confidence == 0.5

    def test_tier_0_5_lot_with_parsed_constituents(self):
        assert ci.identify_comic("STRANGE TALES 164/165/166/168").confidence == 0.5

    def test_tier_0_35_lot_with_count_mismatch(self):
        assert ci.identify_comic(
            "Lot of 11 Comics Amazing Spider-Man #1-10"
        ).confidence == 0.35

    def test_tier_0_3_lot_unparseable_constituents(self):
        assert ci.identify_comic("Huge Spider-Man Comic Lot!!").confidence == 0.3

    def test_tier_0_3_no_issue_number_found(self):
        assert ci.identify_comic("Moon Knight X6 Marvel 1982").confidence == 0.3

    def test_tier_0_0_empty_title(self):
        assert ci.identify_comic("").confidence == 0.0

    def test_tier_0_0_whitespace_only_title(self):
        assert ci.identify_comic("   ").confidence == 0.0


# ─── EDITION_LABELS / _EDITION_PATTERNS drift guard ────────────────────────


class TestEditionLabelsInSyncWithEditionPatterns:
    """PR-review nit (N3): EDITION_LABELS is a hand-maintained parallel to
    _EDITION_PATTERNS (Step 1, byte-identical — can't move or change), used
    only to render the Haiku verify-prompt's edition-mismatch bullet (BUI-253
    Step 5). Nothing enforces the two stay in sync if a future edit adds/
    removes an edition word from one without the other — these tests catch
    that drift."""

    def test_same_count(self):
        assert len(ci.EDITION_LABELS) == len(ci._EDITION_PATTERNS)

    def test_every_label_matches_exactly_one_edition_pattern(self):
        for label in ci.EDITION_LABELS:
            sample = f"Test {label} #1"
            matches = [p for p in ci._EDITION_PATTERNS if p.search(sample)]
            assert len(matches) == 1, (
                f"{label!r} should match exactly one _EDITION_PATTERNS entry, "
                f"matched {len(matches)}"
            )

    def test_every_edition_pattern_has_a_matching_label(self):
        """The reverse direction — every _EDITION_PATTERNS entry must be
        represented by at least one EDITION_LABELS sample, so a newly-added
        pattern with no corresponding label is caught too."""
        for pat in ci._EDITION_PATTERNS:
            assert any(
                pat.search(f"Test {label} #1") for label in ci.EDITION_LABELS
            ), f"pattern {pat.pattern!r} has no matching EDITION_LABELS entry"


# ─── Edge cases ─────────────────────────────────────────────────────────────


class TestIdentifyComicEdgeCases:
    def test_none_title_does_not_raise(self):
        ident = ci.identify_comic(None)
        assert ident.confidence == 0.0
        assert ident.series is None

    def test_empty_title_reject_reason(self):
        ident = ci.identify_comic("")
        assert ident.reject_reasons == ["empty title"]

    def test_hash_only_no_series_text(self):
        ident = ci.identify_comic("#5 NM")
        assert ident.issue == "5"
        assert ident.series is None
        assert "no series text before issue number" in ident.reject_reasons
        assert ident.confidence == 0.5

    def test_ratio_variant_not_misread_as_lot(self):
        """BUI-261 PR-review fix carried through: a ratio variant must not be
        mistaken for a 2-member lot."""
        ident = ci.identify_comic("Amazing Spider-Man #300 1/100 variant")
        assert ident.is_lot is False
        assert ident.issue == "300"

    def test_half_issue_slash_not_misread_as_lot(self):
        ident = ci.identify_comic("Batman #1/2")
        assert ident.is_lot is False
        assert ident.issue == "1"


# ─── score_against_wish() ──────────────────────────────────────────────────


class TestScoreAgainstWish:
    """score_against_wish is the extracted-out scorer match_listing now
    delegates to. These mirror TestMatchListing's cases directly against the
    new function, confirming the math itself (not just match_listing's outer
    loop) is intact."""

    def _wish(self, name):
        return seller_scan.prepare_wish_items([{"id": 1, "name": name}])[0]

    def test_exact_match_scores_1_0(self):
        identity = ci.identify_comic("AMAZING SPIDER-MAN #300 NM Marvel 1988 VENOM")
        wish = self._wish("Amazing Spider-Man #300")
        assert ci.score_against_wish(identity, wish) == 1.0

    def test_wrong_issue_scores_0(self):
        identity = ci.identify_comic("AMAZING SPIDER-MAN #299 NM Marvel 1988")
        wish = self._wish("Amazing Spider-Man #300")
        assert ci.score_against_wish(identity, wish) == 0.0

    def test_wrong_series_scores_0(self):
        identity = ci.identify_comic("Batman #300 NM DC")
        wish = self._wish("Amazing Spider-Man #300")
        assert ci.score_against_wish(identity, wish) == 0.0

    def test_partial_token_overlap_scores_fraction(self):
        identity = ci.identify_comic("Spider-Man #300 NM")  # missing "amazing"
        wish = self._wish("Amazing Spider-Man #300")
        score = ci.score_against_wish(identity, wish)
        assert 0.0 < score < 1.0

    def test_empty_tokens_defensively_returns_zero(self):
        """Defensive guard — prepare_wish_items never produces empty tokens
        in practice (it filters those out), but score_against_wish must not
        raise a ZeroDivisionError if ever handed one."""
        identity = ci.identify_comic("Something #1")
        wish = {"issue": "1", "_tokens": []}
        assert ci.score_against_wish(identity, wish) == 0.0


# ─── match_listing byte-identical-behavior smoke check ─────────────────────
# The full BUI-233..244/BUI-245/BUI-261 suites in test_seller_scan.py and
# test_wishlist_sellers.py already exercise match_listing end-to-end with
# zero test edits (the Step 2 acceptance bar) — this class just adds a
# couple of belt-and-suspenders checks at the identify_comic/score_against_wish
# seam specifically, since that's the new code path match_listing now runs
# through.


class TestMatchListingDelegatesCorrectly:
    def test_match_listing_still_picks_best_of_multiple_wishes(self):
        items = seller_scan.prepare_wish_items([
            {"id": 1, "name": "Amazing Spider-Man #300"},
            {"id": 2, "name": "Spectacular Spider-Man #300"},
        ])
        wish, score = seller_scan.match_listing(
            "AMAZING SPIDER-MAN #300 NM Marvel 1988", items
        )
        assert wish is not None
        assert "Amazing" in wish["name"]
        assert score == 1.0

    def test_match_listing_empty_title_no_exception(self):
        items = seller_scan.prepare_wish_items(
            [{"id": 1, "name": "Amazing Spider-Man #300"}]
        )
        wish, score = seller_scan.match_listing("", items)
        assert wish is None
        assert score == 0.0


# ─── confident_cover_year() — the BUI-316 strict gate ──────────────────────
# The proper fix for BUI-308's single-owned-wrong-volume false positive: only
# forward a per-issue cover year to /comic:collection-check when the title's
# parenthesized year AND item-specifics Publication Year corroborate it within
# ±1, and never for a facsimile/reprint. A correct year is Pareto-better (it
# lets the matcher's year gate reject the wrong volume); a wrong/uncertain one
# is never emitted, so it cannot reintroduce BUI-129.


class TestConfidentCoverYear:
    def test_agreeing_signals_emit_the_pub_year(self):
        # Title paren year and Publication Year agree exactly → emit.
        assert (
            ci.confident_cover_year(
                "Fantastic Four #18 (1963) Kirby", {"Publication Year": "1963"}
            )
            == 1963
        )

    def test_agreement_within_plus_or_minus_one_still_emits(self):
        # ±1 cover-vs-onsale skew tolerance (BUI-214/251): paren 2015 vs
        # Publication Year 2016 still corroborate; the Publication Year is
        # returned as the authoritative cover year.
        assert (
            ci.confident_cover_year("Thor #5 (2015)", {"Publication Year": "2016"})
            == 2016
        )
        assert (
            ci.confident_cover_year("Thor #5 (2015)", {"Publication Year": "2014"})
            == 2014
        )

    def test_disagreeing_signals_suppress_volume_start_year_trap(self):
        # The BUI-129 trap: the title paren carries the VOLUME start year (1963)
        # while the issue actually shipped 1983 (Publication Year 1983). The two
        # disagree by 20 years → emit NOTHING, so the check stays year-agnostic
        # (never forwards the wrong 1963 that would hide every owned mid-run issue).
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man (1963) #238", {"Publication Year": "1983"}
            )
            is None
        )

    def test_two_year_gap_suppresses(self):
        # A 2-year gap is outside the ±1 window → suppress.
        assert (
            ci.confident_cover_year("Thor #5 (2015)", {"Publication Year": "2017"})
            is None
        )

    def test_facsimile_never_emits_even_when_signals_agree(self):
        # A facsimile's Publication Year is the ORIGINAL issue's year; forwarding
        # it would falsely match the owned original volume. Refuse outright even
        # though both signals say 1963.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #1 (1963) Facsimile Edition",
                {"Publication Year": "1963"},
            )
            is None
        )

    def test_reprint_never_emits_even_when_signals_agree(self):
        # Same hazard for a later printing (2nd/3rd print, true believers, etc.).
        assert (
            ci.confident_cover_year(
                "Batman #1 (1940) 2nd Printing", {"Publication Year": "1940"}
            )
            is None
        )

    def test_no_paren_year_in_title_suppresses(self):
        # Only one signal (Publication Year) → no corroboration → suppress.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #300 Marvel", {"Publication Year": "1988"}
            )
            is None
        )

    def test_no_publication_year_suppresses(self):
        # Only one signal (title paren) → no corroboration → suppress.
        assert ci.confident_cover_year("Amazing Spider-Man #300 (1988)", {}) is None
        assert (
            ci.confident_cover_year("Amazing Spider-Man #300 (1988)", None) is None
        )

    def test_unparseable_or_implausible_publication_year_suppresses(self):
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #300 (1988)", {"Publication Year": "n/a"}
            )
            is None
        )
        # Out of the 1930–2035 plausibility window.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #300 (1899)", {"Publication Year": "1899"}
            )
            is None
        )

    def test_integer_publication_year_value_accepted(self):
        # item_specifics values are normally strings, but tolerate an int too.
        assert (
            ci.confident_cover_year(
                "Fantastic Four #1 (1961)", {"Publication Year": 1961}
            )
            == 1961
        )

    def test_empty_or_none_title_suppresses(self):
        assert ci.confident_cover_year(None, {"Publication Year": "1988"}) is None
        assert ci.confident_cover_year("", {"Publication Year": "1988"}) is None

    def test_multiple_paren_years_one_corroborates_emits(self):
        # A title can carry two parenthetical groups (a volume year + a
        # grading/cert year, e.g. "(2018) (CGC 2024)"). Corroboration is
        # satisfied if ANY of them is within ±1 of the Publication Year — here
        # 2018 does, so the true cover year is emitted.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #798 (2018) (CGC 2024)",
                {"Publication Year": "2018"},
            )
            == 2018
        )

    def test_correlated_wrong_year_is_the_accepted_residual(self):
        # ACCEPTED RESIDUAL (BUI-316 design): the two signals are both
        # seller-entered, so a seller who stamps the SAME volume-start year in
        # BOTH the title paren and the Publication Year aspect for a mid-run
        # issue defeats the corroboration — the gate cannot tell this apart from
        # a genuine agreement and forwards the (wrong) year. This is a conscious
        # tradeoff (matcher softening was rejected); the test PINS the behavior
        # so any future hardening that changes it is a visible, deliberate
        # change, not an accidental one. Contrast with
        # test_disagreeing_signals_suppress_volume_start_year_trap, the common
        # case the gate DOES catch (Publication Year carries the true 1983).
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man (1963) #238", {"Publication Year": "1963"}
            )
            == 1963
        )


# ─── confident_cover_year(certified=True) — the BUI-942 slab relaxation ─────
# The premise in BUI-942 ("the slab path skips the year reader") was wrong:
# there is no slab-specific bypass. confident_cover_year is ONE shared strict
# gate, and it fails more often on slabs because a slab title spends its paren
# budget on the cert ("CGC 8.0 (OW/W)") and writes the year bare, or writes a
# "3/66" cover date, or — spike listing 298687063023 — carries no Publication
# Year aspect at all. Six of the eight 2026-09-19 spike slabs state a year in
# the title; only two of those six yielded one before this change.
#
# The relaxation is certified-only and keeps the invariant that made BUI-316
# safe: a WRONG year is worse than a blank one (it false-negatives the ownership
# check → duplicate buy), so the year RETURNED is still the item-specifics
# Publication Year wherever one exists, with the title year only corroborating.
# The single exception — a stand-alone "3/66" cover date — is per-issue by
# construction and so cannot be the BUI-129 volume-start-year category error.

# The eight spike titles, verbatim (apps/ebay has no cached fetch fixture for
# them; these strings and their Publication Year aspects are the offline record.
# Item ids are in the BUI-942 ticket / the cgc-slab-spike memory note).
_SPIKE_SLABS = [
    # (item_id, title, Publication Year aspect or None, expected cover_year)
    (
        "137753816595",
        "Batman #227 (1970) CGC 4.5 VG+ DC Comics Bronze Age Neal Adams",
        "1970",
        1970,  # paren year — already worked under BUI-316
    ),
    (
        "377507539790",
        "THE SILVER SURFER #4 CGC 5.5 MARVEL THOR LOKI APPEARANCE RARE HIGH DEMAND ISSUE",
        "1969",
        None,  # title states NO year — one signal only, stays year-agnostic
    ),
    (
        "298687063023",
        "Fantastic Four #48   3/66   1st Appearance of SILVER SURFER & GALACTUS! CGC 7.0",
        None,  # no Publication Year aspect at all
        1966,  # stand-alone cover date (FF #48 is March 1966)
    ),
    (
        "198651466110",
        "Giant-Size X-Men #1 CGC 8.0 OW/W 1st New X-Men 1975 Marvel",
        "1975",
        1975,  # bare title year corroborates
    ),
    (
        "407227274461",
        "DC Batman #227 (1970) CGC 5.5  DC #31 Homage Cover ",
        "1970",
        1970,  # paren year — already worked under BUI-316
    ),
    (
        "237073612766",
        "Amazing Spider-Man #50 CGC AA SS 4.5 OWW 1967 - Signed by Stan Lee - 1st Kingpin",
        "1967",
        1967,  # bare title year corroborates (the grade "4.5" is not a year)
    ),
    (
        "336749516844",
        "Invincible #1 High Grade 1st App. WHITE Pages Kirkman Image Comics 2003 CGC 9.4",
        "2003",
        2003,  # bare title year corroborates
    ),
    (
        "407184193219",
        "Ultimate Fallout #4 CGC 9.8 1st Miles Morales - 1st print - custom label",
        "2011",
        None,  # title states NO year — stays year-agnostic
    ),
]


class TestCertifiedCoverYearRelaxation:
    def test_every_spike_slab_whose_title_states_a_year_now_yields_one(self):
        """BUI-942 done-when, pinned offline against the eight spike titles."""
        got = {}
        for item_id, title, pub_year, _expected in _SPIKE_SLABS:
            specifics = {} if pub_year is None else {"Publication Year": pub_year}
            got[item_id] = ci.confident_cover_year(title, specifics, certified=True)
        assert got == {item_id: exp for item_id, _t, _p, exp in _SPIKE_SLABS}
        # Six of eight, and the two blanks are exactly the two titles that state
        # no year anywhere — not a gate failure.
        assert sum(1 for v in got.values() if v is not None) == 6

    def test_bare_title_year_corroborates_only_for_a_slab(self):
        # Same listing with the certified flag off → unchanged BUI-316
        # behavior. The raw path is deliberately untouched by this ticket.
        title = "Giant-Size X-Men #1 CGC 8.0 OW/W 1st New X-Men 1975 Marvel"
        assert ci.confident_cover_year(title, {"Publication Year": "1975"}) is None
        assert (
            ci.confident_cover_year(title, {"Publication Year": "1975"}, certified=True)
            == 1975
        )

    def test_bare_volume_start_year_still_suppresses_the_bui129_trap(self):
        # THE trap: the title's bare year is the VOLUME start year while the
        # issue shipped 20 years later. Publication Year carries the truth, the
        # two disagree → emit nothing rather than the wrong 1963 that would hide
        # every owned mid-run issue.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man 1963 series #238 CGC 9.0",
                {"Publication Year": "1983"},
                certified=True,
            )
            is None
        )

    def test_a_bare_year_never_stands_alone(self):
        # With no Publication Year to corroborate, a bare 4-digit year is
        # exactly the volume-start-year shape BUI-129 was — never emitted.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man 1963 series #238 CGC 9.0", {}, certified=True
            )
            is None
        )

    def test_grading_year_in_title_cannot_become_the_answer(self):
        # A bare year that is the CERT year, not the cover year: it fails to
        # corroborate the correct Publication Year, so the result is blank —
        # never the 2024 that would false-negative the ownership check.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #798 CGC 9.8 graded 2024",
                {"Publication Year": "2018"},
                certified=True,
            )
            is None
        )
        # And when the title states BOTH, the Publication Year is what is
        # returned — the stray grading year only ever confirms.
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #798 2018 CGC 9.8 graded 2024",
                {"Publication Year": "2018"},
                certified=True,
            )
            == 2018
        )

    def test_reprint_and_facsimile_still_refuse_when_certified(self):
        # A slabbed reprint is the same hazard as a raw one: its Publication
        # Year is the ORIGINAL issue's, so forwarding it would confirm ownership
        # of a volume the buyer does not hold.
        assert (
            ci.confident_cover_year(
                "Ultimate Fallout #4 CGC 9.8 2nd Printing 2011",
                {"Publication Year": "2011"},
                certified=True,
            )
            is None
        )
        assert (
            ci.confident_cover_year(
                "Amazing Spider-Man #1 Facsimile Edition CGC 9.8 1963",
                {"Publication Year": "1963"},
                certified=True,
            )
            is None
        )
        # Same for the stand-alone cover-date path.
        assert (
            ci.confident_cover_year(
                "Fantastic Four #48 3/66 CGC 7.0 Marvel Tales reprint",
                {},
                certified=True,
            )
            is None
        )

    def test_cover_date_stands_alone_only_when_certified(self):
        title = "Fantastic Four #48   3/66   1st Silver Surfer! CGC 7.0"
        assert ci.confident_cover_year(title, {}) is None
        assert ci.confident_cover_year(title, {}, certified=True) == 1966

    def test_cover_date_contradicted_by_publication_year_suppresses(self):
        # Publication Year is authoritative and disagrees by 4 years → blank.
        assert (
            ci.confident_cover_year(
                "Fantastic Four #48 3/66 CGC 7.0",
                {"Publication Year": "1970"},
                certified=True,
            )
            is None
        )
        # Agreeing within ±1 → the Publication Year is what is returned.
        assert (
            ci.confident_cover_year(
                "Fantastic Four #48 3/66 CGC 7.0",
                {"Publication Year": "1966"},
                certified=True,
            )
            == 1966
        )

    def test_two_disagreeing_cover_dates_are_ambiguous(self):
        assert (
            ci.confident_cover_year(
                "Big lot: X-Men #1 9/63 and Avengers #4 3/64 CGC", {}, certified=True
            )
            is None
        )
        # Two mentions of the SAME cover date are not ambiguous.
        assert (
            ci.confident_cover_year(
                "X-Men #1 9/63 cover date 9/63 CGC 9.0", {}, certified=True
            )
            == 1963
        )

    def test_ratio_variant_is_not_read_as_a_cover_date(self):
        # "1/50" would read as January 1950 and wreck a modern book's ownership
        # check. Month 1 is excluded precisely because a ratio/incentive variant
        # always writes numerator 1.
        for title in (
            "Spawn #1 CGC 9.8 1/50 retailer incentive",
            "Something Is Killing The Children #1 CGC 9.8 1/25 variant",
            "Sketch cover #5/50 CGC 9.6",
        ):
            assert ci.confident_cover_year(title, {}, certified=True) is None, title

    def test_score_and_full_date_shapes_are_not_cover_dates(self):
        # "9/10" (a self-reported score) would read as September 2010; the 30-99
        # two-digit window drops it. "3/15/66" is a full M/D/YY date — reading
        # its head as "3/15" would emit 2015.
        assert (
            ci.confident_cover_year(
                "Batman #227 CGC 4.5 condition 9/10 nice", {}, certified=True
            )
            is None
        )
        assert (
            ci.confident_cover_year(
                "Batman #227 CGC 4.5 bought 3/15/66 lot", {}, certified=True
            )
            is None
        )

    def test_grade_digits_are_never_years(self):
        # The grade-digit false-positive class (a CGC grade read as a number)
        # cannot reach the year reader: "9.8"/"4.5" are neither 4-digit years
        # nor month/2-digit-year cover dates.
        assert ciy._title_cover_date_years("ASM #50 CGC 9.8 SS 4.5 OWW") == []
        assert (
            ci.confident_cover_year("ASM #50 CGC 9.8 SS 4.5 OWW", {}, certified=True)
            is None
        )

    def test_cover_date_extractor_shapes(self):
        assert ciy._title_cover_date_years("Fantastic Four #48 3/66") == [1966]
        assert ciy._title_cover_date_years("Tales of Suspense #39 03/63") == [1963]
        assert ciy._title_cover_date_years("Amazing Fantasy #15 8/62 CGC") == [1962]
        assert ciy._title_cover_date_years("Hulk #181 11/74 CGC 9.0") == [1974]
        assert ciy._title_cover_date_years("Batman #1 12/40 Golden Age") == [1940]
        # Rejected shapes: month 1, a 20xx-mapped two-digit year, a longer
        # numeric run on either side, and a "#"-prefixed numbered copy.
        for title in ("1/66", "3/10", "3/665", "13/66", "9.8/66", "#5/50", "3/66/7"):
            assert ciy._title_cover_date_years(title) == [], title


# ─── confident_cover_year(era_range=...) — the BUI-958 Era corroboration ────
# BUI-942 left two of the eight spike slabs blank: Silver Surfer #4 and
# Ultimate Fallout #4 both carry a Publication Year item-specific but state NO
# year anywhere in the title (not even bare), so the BUI-942 relaxation's
# title-year corroborators list is empty and the gate refuses — a lone
# source, the same shape BUI-129 was. era_range — the caller-parsed (start,
# end) bounds of eBay's "Era" item specific (e.g. "Silver Age (1956-69)" ->
# (1956, 1969); "Modern Age (1992-Now)" -> (1992, None)) — is the second
# source that resolves exactly that case. See ebay_fetch._parse_era_range for
# the string->tuple parsing (covered in test_ebay_fetch.py) and parse_item's
# wiring (also there); this class exercises confident_cover_year directly
# with pre-parsed tuples.
class TestEraCorroboration:
    # Real item specifics fetched live 2026-09-22 for both BUI-958 spike
    # listings via `ebay-fetch --json --fields item_id,title,item_specifics`.
    _SILVER_SURFER_TITLE = (
        "THE SILVER SURFER #4 CGC 5.5 MARVEL THOR LOKI APPEARANCE RARE HIGH "
        "DEMAND ISSUE"
    )
    _SILVER_SURFER_SPECIFICS = {
        "Publication Year": "1969", "Era": "Silver Age (1956-69)",
    }

    _ULTIMATE_FALLOUT_TITLE = (
        "Ultimate Fallout #4 CGC 9.8 1st Miles Morales - 1st print - custom label"
    )
    _ULTIMATE_FALLOUT_SPECIFICS = {
        "Publication Year": "2011", "Era": "Modern Age (1992-Now)",
    }

    def test_silver_surfer_4_resolves_via_era_corroboration(self):
        """Spike listing 377507539790: no title year anywhere, but the Era
        (1956-69) agrees with Publication Year 1969 — a second source."""
        assert (
            ci.confident_cover_year(
                self._SILVER_SURFER_TITLE,
                self._SILVER_SURFER_SPECIFICS,
                certified=True,
                era_range=(1956, 1969),
            )
            == 1969
        )

    def test_ultimate_fallout_4_resolves_via_era_corroboration(self):
        """Spike listing 407184193219: the open-ended Era (1992-Now) agrees
        with Publication Year 2011."""
        assert (
            ci.confident_cover_year(
                self._ULTIMATE_FALLOUT_TITLE,
                self._ULTIMATE_FALLOUT_SPECIFICS,
                certified=True,
                era_range=(1992, None),
            )
            == 2011
        )

    def test_without_era_range_both_spike_slabs_still_stay_blank(self):
        """The BUI-942 pinned expectation (both None) holds when era_range
        isn't supplied — Era corroboration is additive, not a lowered bar."""
        assert (
            ci.confident_cover_year(
                self._SILVER_SURFER_TITLE, self._SILVER_SURFER_SPECIFICS,
                certified=True,
            )
            is None
        )
        assert (
            ci.confident_cover_year(
                self._ULTIMATE_FALLOUT_TITLE, self._ULTIMATE_FALLOUT_SPECIFICS,
                certified=True,
            )
            is None
        )

    def test_era_disagreeing_with_title_year_still_suppresses(self):
        """A title year that fails to corroborate the Publication Year is a
        genuine disagreement — Era (a decade-scale range) must not overrule a
        specific, disagreeing title year. Title states 2024 (the grading
        year, not the cover year); Publication Year says 2011; Era backs
        2011 — but the disagreeing title year still wins the refusal."""
        assert (
            ci.confident_cover_year(
                "Ultimate Fallout #4 CGC 9.8 graded 2024",
                self._ULTIMATE_FALLOUT_SPECIFICS,
                certified=True,
                era_range=(1992, None),
            )
            is None
        )

    def test_era_alone_with_no_publication_year_does_not_resolve(self):
        """Era is a corroborating signal only. With no Publication Year to
        corroborate, it is never consulted — still a lone source, same as an
        unaccompanied bare title year would be."""
        assert (
            ci.confident_cover_year(
                self._SILVER_SURFER_TITLE,
                {"Era": "Silver Age (1956-69)"},  # no Publication Year
                certified=True,
                era_range=(1956, 1969),
            )
            is None
        )

    def test_era_range_ignored_on_a_raw_listing(self):
        """The relaxation (including Era corroboration) is certified-only —
        passing era_range with certified defaulting to False has no effect."""
        assert (
            ci.confident_cover_year(
                self._SILVER_SURFER_TITLE,
                self._SILVER_SURFER_SPECIFICS,
                era_range=(1956, 1969),
            )
            is None
        )

    def test_publication_year_outside_era_bounds_suppresses(self):
        """A Publication Year outside the Era's own bounds is a genuinely
        inconsistent listing (or a bad Era parse) — must not resolve."""
        assert (
            ci.confident_cover_year(
                self._ULTIMATE_FALLOUT_TITLE,
                {"Publication Year": "1969", "Era": "Modern Age (1992-Now)"},
                certified=True,
                era_range=(1992, None),
            )
            is None
        )


# ─── should_reject gaps from the slab-deals probe (BUI-1201) ──────────────

ASM = "Amazing Spider-Man"
ASM_V1 = "The Amazing Spider-Man (Vol. 1) (1963 - 1998)"


class TestShouldRejectForeignEditions:
    @pytest.mark.parametrize("title", [
        "Williams-Verlag 1976 German Amazing Spider-Man #50 CGC 9.0",
        "Amazing Spider-Man #50 Williams Verlag Marvel 1976",
        "Amazing Spider-Man 50, CGC 6.0, RARE 1968 SWEDISH Foreign Ed",
        "Amazing Spider-Man #50 Italian Edition Editoriale Corno 1972",
        "Amazing Spider-Man #50 Semic Press 1977",
        "Amazing Spider-Man #50 Panini Comics",
        "Amazing Spider-Man #50 German Edition",
        "Amazing Spider-Man #50 EBAL Brazil 1970",
    ])
    def test_rejected(self, title):
        assert ci.should_reject(title, ASM, "50", ASM_V1, "1967")

    @pytest.mark.parametrize("title", [
        # Price variants of the US printing are wanted books (BUI-239).
        "Amazing Spider-Man #50 Canadian Price Variant 1967",
        "Amazing Spider-Man #50 UK Pence Variant 1967",
        "Amazing Spider-Man #50 Canadian Edition 1967",
        # Bare nationality words stay out of the purchase path (BUI-239).
        "Amazing Spider-Man #50 1967 German collector estate",
        "Amazing Spider-Man #50 1967 Italian seller ships worldwide",
        "Amazing Spider-Man #50 1967 Foreign shipping OK",
        # A nationality inside a US story or character name.
        "Daredevil #50 1969 The Swedish Chef cameo",
        "Fantastic Four #50 1966 Silver Surfer Galactus",
    ])
    def test_kept(self, title):
        series = title.split(" #")[0]
        assert not ci.should_reject(title, series, "50", None, title.split()[-1]
                                    if title.split()[-1].isdigit() else None)


class TestShouldRejectModernVariants:
    @pytest.mark.parametrize("title,series_name,release_year", [
        ("Amazing Spider-Man #50 Capullo Variant Marvel Comics 2024 CGC 9.8",
         None, "1967"),
        ("Amazing Spider-Man #50 Virgin Variant 2024", ASM_V1, None),
        ("Amazing Spider-Man #50 1:25 Incentive Variant NM", None, "1967"),
        ("Amazing Spider-Man #50 LGY #851 Variant", ASM_V1, "1967"),
    ])
    def test_rejected_for_a_vintage_wish(self, title, series_name, release_year):
        assert ci.should_reject(title, ASM, "50", series_name, release_year,
                                include_graded=True)

    @pytest.mark.parametrize("title,series_name,release_year", [
        # Vintage variants: an in-era year keeps the listing.
        ("AMAZING SPIDER-MAN #4 VARIANT 1963 Sandman First appearance", ASM_V1, "1963"),
        ("Amazing Spider-Man #155 35 Cent Price Variant 1976", ASM_V1, "1976"),
        ("Amazing Spider-Man #4 Pence Variant", ASM_V1, "1963"),
        ("Amazing Spider-Man #50 Variant 1963-1998 run", ASM_V1, None),
        # A later year without a variant token is the real book (movie hype).
        ("Amazing Spider-Man #50 1st Kingpin No Way Home 2021", ASM_V1, "1967"),
        # The wish IS a modern book: its own variant is wanted.
        ("Amazing Spider-Man #50 Capullo Variant 2024", None, "2024"),
        ("Amazing Spider-Man #50 1:25 Incentive Variant", None, "2019"),
        # A price is not a cover year.
        ("Amazing Spider-Man #50 Pence Variant $1999 OBO", ASM_V1, "1967"),
        # Service and media dates are not cover years.
        ("Amazing Spider-Man #129 Variant 1st Punisher Pressed 2023", ASM_V1, "1974"),
        ("Amazing Spider-Man #129 newsstand variant CGC 2023 holder", ASM_V1, "1974"),
        ("Amazing Spider-Man #300 Venom 2018 movie variant cover", ASM_V1, "1988"),
        # A slab date (BUI-1206).
        ("Amazing Spider-Man #129 Pence variant 2023 slab", ASM_V1, "1974"),
        # No wish era: fail open.
        ("Amazing Spider-Man #50 Capullo Variant 2024", None, None),
        ("Amazing Spider-Man #50 Capullo Variant 2024",
         "The Amazing Spider-Man (2022 - Present)", None),
    ])
    def test_kept(self, title, series_name, release_year):
        issue = title.split("#")[1].split()[0]
        assert not ci.should_reject(title, ASM, issue, series_name, release_year,
                                    include_graded=True)

    def test_hulk_pence_variant_with_slab_date_is_kept(self):
        # BUI-1206: the slab date is not a cover year.
        assert not ci.should_reject(
            "Hulk #181 Pence variant CGC 9.0 2023 slab", "Incredible Hulk",
            "181", "The Incredible Hulk (1968 - 1999)", "1974",
            include_graded=True)

    def test_year_after_a_grade_without_slab_still_reads_as_cover_year(self):
        # A year after the grade can be the modern cover year, so only a
        # trailing "slab" marks it as the slab date.
        assert ci.should_reject(
            "Amazing Spider-Man #50 Capullo Variant CGC 9.8 2024", ASM, "50",
            ASM_V1, "1967", include_graded=True)


class TestShouldRejectSpacedRunLot:
    def test_spaced_run_ending_in_range_is_a_lot(self):
        title = "Amazing Spider-man 1 2 3 4 5 6 7 8 9 10 11 12-50 All CGC 4.0"
        assert ci._LOT_RE.search(title)
        assert ci.should_reject(title, ASM, "50", include_graded=True)

    @pytest.mark.parametrize("title,issue", [
        # Bare spaced run stays comp-only (BUI-637).
        ("Batman 655 656 657 658 1st Damian Wayne NM", "655"),
        # Two-member dash pairs stay ambiguous (BUI-221/243).
        ("King Size Hulk #1 Reprints #180 181-182", "1"),
        ("Amazing Spider-Man #50 1963-1998 run key", "50"),
        ("X-Men #94 129-150 era key", "94"),
        # Grades never join a run.
        ("Amazing Spider-Man #50 CGC 9.4 9.6 6-7 1967", "50"),
    ])
    def test_kept(self, title, issue):
        assert not ci._LOT_RE.search(title)


class TestBui1236RetoldKeyDescription:
    """BUI-1236: comp pools keep "origin retold" key descriptions."""

    @pytest.mark.parametrize("title", [
        "Amazing Spider-Man #94 Origin Retold Marvel 1971 VG",
        "AMAZING SPIDER-MAN #94 (1971) RETOLD ORIGIN OF SPIDER-MAN FN",
        "Amazing Spider-Man 94 origin retold, Stan Lee",
    ])
    def test_key_description_kept(self, title):
        assert ci.is_comp_excluded(title) is False

    @pytest.mark.parametrize("title", [
        "Amazing Spider-Man #94 Origin Retold Reprint",
        "Amazing Spider-Man #94 Origin Retold Facsimile Edition",
        "Marvel Tales #94 Spider-Man Origin Retold",
        "Amazing Spider-Man #300 Retold Edition",
    ])
    def test_reprint_context_still_excluded(self, title):
        assert ci.is_comp_excluded(title) is True

    def test_purchase_path_unchanged(self):
        assert ci.should_reject(
            "Amazing Spider-Man #94 Origin Retold", "Amazing Spider-Man", "94"
        ) is True


# ─── BUI-1389: bare "N-M" range titles are lots on the identify path ───────


@pytest.mark.parametrize("title,count,first,last", [
    ("Power Fantasy 1-16", 16, "1", "16"),
    ("Godzilla Half-Century War 1-5", 5, "1", "5"),
    ("Saga 1-54 Image Comics Complete", 54, "1", "54"),
    ("Wolverine Limited Series 1-4", 4, "1", "4"),
    ("Wolverine Limited Series 1-4 Complete", 4, "1", "4"),
    # BUI-1398: a 4-digit token (title number / year) before the range
    ("Spider-Man 2099 1-10", 10, "1", "10"),
    ("Batman 1989 1-5 Movie Adaptation", 5, "1", "5"),
])
def test_bare_range_title_is_lot_with_every_issue(title, count, first, last):
    ident = ci.identify_comic(title)
    assert ident.is_lot is True
    assert len(ident.constituent_issues) == count
    assert ident.constituent_issues[0] == first
    assert ident.constituent_issues[-1] == last
    assert ident.series and ident.series[0].isalpha()


@pytest.mark.parametrize("title", [
    "Spider-Man 1-shot",
    "Absolute Martian Manhunter 2025-2026",
    "Fantastic Four 1975-1983 Kirby",
    "Amazing Spider-Man #300 NM 9-10",
    "Amazing Spider-Man 129 VF 8-10 1974",
    "Batman Vol 1-3",
    "X-Men 1-2",
    "Batman 400 CGC 9.4-9.6",
    "Batman 400 ships in 2-5 weeks",
    "Batman 10-12-2024",
    "Batman Adventures 12 1st Harley 7-9",
    "Batman Adventures 12 1st Harley 7-9 grade",
    "Iron Man 55 1st Thanos 4-6",
    "Amazing Spider-Man 129 Punisher 3-5 Raw",
    "Hulk 181 Wolverine 6-8 VF",
    # BUI-1398: a 4-digit token must not unblock a later issue number
    "Spider-Man 2099 12 9-10",
    "Spider-Man 2099 12 1st Miguel 7-9",
    "Batman 1989 400 CGC 9.4-9.6",
    "Spider-Man 2099 9.4 7-9",
    "Spider-Man 2099 1-2",
    "Spider-Man 2099 VF 8-10",
])
def test_bare_range_must_not_make_single_issue_a_lot(title):
    assert ci.identify_comic(title).is_lot is False


def test_bare_range_not_added_to_purchase_path_lot_re():
    """BUI-239: _LOT_RE feeds should_reject/hard_reject; the bare range must
    stay out of it so a purchase-path title is not hard-rejected."""
    assert not ci._LOT_RE.search("Power Fantasy 1-16")


# ─── BUI-1695: a year at the start of the title is the year, not the series ──


@pytest.mark.parametrize("title,series,issue,year", [
    ("1970 Batman #227 Comic Book", "Batman", "227", 1970),
    ("1970 Batman 227", "Batman", "227", 1970),
    ("1970 - Batman #227", "Batman", "227", 1970),
    ("1970: Batman #227", "Batman", "227", 1970),
    ("1968 The Amazing Spider-Man Annual #5", "The Amazing Spider-Man", "5", 1968),
    ("1963 Sgt. Fury #1", "Sgt. Fury", "1", 1963),
    ("1984 Iron Man #181", "Iron Man", "181", 1984),
    ("2020 Wolverine #1", "Wolverine", "1", 2020),
    ("1999 100 Bullets #1", "100 Bullets", "1", 1999),
    ("1993 2099 Unlimited #1", "2099 Unlimited", "1", 1993),
    ("1985 DC Comics Presents #87", "DC Comics Presents", "87", 1985),
])
def test_leading_year_is_dropped_from_series(title, series, issue, year):
    ident = ci.identify_comic(title)
    assert (ident.series, ident.issue, ident.year) == (series, issue, year)
    assert ident.is_lot is False


@pytest.mark.parametrize("title,series", [
    ("2000 AD #1", "2000 AD"),
    ("2000 A.D. #1", "2000 A.D."),
    ("2000 ad Presents #1", "2000 ad Presents"),
    ("2099 Unlimited #1", "2099 Unlimited"),
    ("2001 A Space Odyssey #1", "2001 A Space Odyssey"),
    ("2001: A Space Odyssey #1", "2001: A Space Odyssey"),
    ("2001 SPACE ODYSSEY #1", "2001 SPACE ODYSSEY"),
    ("2001 Nights #1", "2001 Nights"),
    ("2020 Visions #1", "2020 Visions"),
    ("2020 Force Works #1", "2020 Force Works"),
    ("2020 Iron Man #1", "2020 Iron Man"),
    ("2020 Iron Age #1", "2020 Iron Age"),
    ("2020 Ironheart #1", "2020 Ironheart"),
    ("2020 iWolverine #1", "2020 iWolverine"),
    ("2020 Machine Man #1", "2020 Machine Man"),
    ("2020 Rescue #1", "2020 Rescue"),
    ("1941: The Illustrated Story #1", "1941: The Illustrated Story"),
    ("1963 Book One #1", "1963 Book One"),
    ("1963 Mystery Incorporated #1", "1963 Mystery Incorporated"),
    ("1963 No One Escapes The Fury #2", "1963 No One Escapes The Fury"),
    ("1963 The Fury #2", "1963 The Fury"),
    ("1963 Tales of the Uncanny #3", "1963 Tales of the Uncanny"),
    ("1963 Tales From Beyond #4", "1963 Tales From Beyond"),
    ("1963 Horus #5", "1963 Horus"),
    ("1963 The Tomorrow Syndicate #6", "1963 The Tomorrow Syndicate"),
    ("1984 Warren Magazine #1", "1984 Warren Magazine"),
    ("1994 Warren Adult Fantasy #11", "1994 Warren Adult Fantasy"),
])
def test_real_series_name_keeps_its_leading_year(title, series):
    assert ci.identify_comic(title).series == series


@pytest.mark.parametrize("title,series", [
    # Only a year, or a year and words that name no series.
    ("1963 #1", "1963"),
    ("1985 #1", "1985"),
    ("1984 - #1", "1984 -"),
    ("1985 Marvel Comics #1", "1985 Marvel Comics"),
    ("1994 Magazine #11", "1994 Magazine"),
    # Spans and decades do not give one book's year.
    ("1963-1964 Batman #155", "1963-1964 Batman"),
    ("1963 - 1964 Batman #155", "1963 - 1964 Batman"),
    ("1963 - 64 Batman #155", "1963 - 64 Batman"),
    ("1963 to 1964 Batman #155", "1963 to 1964 Batman"),
    ("1963 to 64 Batman #155", "1963 to 64 Batman"),
    ("1963 1964 Batman #155", "1963 1964 Batman"),
    ("1970s Batman #227", "1970s Batman"),
    # Not at the start.
    ("Blade Runner 2049 #1", "Blade Runner 2049"),
])
def test_ambiguous_leading_year_is_left_alone(title, series):
    assert ci.identify_comic(title).series == series


def test_lot_keeps_its_leading_year_so_the_sniper_still_refuses_it():
    """The digit is what makes LOT_SERIES_NOISE drop these lots today."""
    from autosnipe import LOT_SERIES_NOISE
    ident = ci.identify_comic("1970 Batman #227-230 Lot")
    assert ident.is_lot is True
    assert ident.series == "1970 Batman"
    assert LOT_SERIES_NOISE.search(ident.series)
