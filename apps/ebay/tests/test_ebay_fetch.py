"""Tests for ebay-fetch CLI."""

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
import requests

import ebay_fetch

_MODULE = str(Path(__file__).parent.parent / "src" / "ebay_fetch.py")


def _leftover_tmp_files(path):
    """BUI-335: atomic_write_json()'s tmp file is now `<name>.<uuid4>.tmp`
    (per-call-unique) rather than the old deterministic `path.with_suffix(
    ".tmp")`, so "no tmp left behind" assertions glob for the prefix/suffix
    shape instead of one literal filename."""
    return list(path.parent.glob(f"{path.name}.*.tmp"))


# ============================================================
# Unit Tests — pure functions, no network
# ============================================================


class TestExtractItemId:
    def test_url_standard(self):
        assert ebay_fetch.extract_item_id("https://www.ebay.com/itm/298217294954") == "298217294954"

    def test_url_with_query_params(self):
        assert ebay_fetch.extract_item_id("https://www.ebay.com/itm/298217294954?hash=item123") == "298217294954"

    def test_raw_numeric_id(self):
        assert ebay_fetch.extract_item_id("298217294954") == "298217294954"

    def test_raw_id_with_whitespace(self):
        assert ebay_fetch.extract_item_id("  298217294954  ") == "298217294954"

    def test_invalid_string(self):
        assert ebay_fetch.extract_item_id("not-an-id") is None

    def test_empty_string(self):
        assert ebay_fetch.extract_item_id("") is None

    def test_url_mobile(self):
        assert ebay_fetch.extract_item_id("https://www.ebay.com/itm/12345") == "12345"


class TestExtractGrade:
    def test_from_title_nm_minus(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "AMAZING SPIDER-MAN #300 (NM-) VENOM")
        assert grade == "NM-"
        assert source == "title"
        assert desc_grade is None

    def test_from_title_fn_vf(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "FANTASTIC FOUR #32 (FN/VF) THING")
        assert grade == "FN/VF"
        assert source == "title"
        assert desc_grade is None

    def test_from_title_vf(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "SPIDER-MAN #109 (VF) DR STRANGE")
        assert grade == "VF"
        assert source == "title"
        assert desc_grade is None

    def test_from_title_fn_plus(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "SPIDER-MAN #112 (FN+) COPS OUT")
        assert grade == "FN+"
        assert source == "title"
        assert desc_grade is None

    def test_from_item_specifics(self):
        specs = [{"name": "Grade", "value": "NM"}]
        grade, source, desc_grade = ebay_fetch.extract_grade(specs, "SPIDER-MAN #300")
        assert grade == "NM"
        assert source == "item_specifics"
        assert desc_grade is None

    def test_item_specifics_cgc_grade(self):
        specs = [{"name": "CGC Grade", "value": "9.4"}]
        grade, source, desc_grade = ebay_fetch.extract_grade(specs, "SPIDER-MAN #300")
        assert grade == "9.4"
        assert source == "item_specifics"
        assert desc_grade is None

    def test_item_specifics_takes_precedence(self):
        specs = [{"name": "Grade", "value": "VF+"}]
        grade, source, desc_grade = ebay_fetch.extract_grade(specs, "SPIDER-MAN (NM-)")
        assert grade == "VF+"
        assert source == "item_specifics"
        assert desc_grade is None

    def test_missing_grade(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "Amazing Spider-Man 300 First Venom")
        assert grade is None
        assert source == "missing"
        assert desc_grade is None

    def test_numeric_grade_in_title(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "SPIDER-MAN #300 (9.4) WHITE PAGES")
        assert grade == "9.4"
        assert source == "title"
        assert desc_grade is None

    def test_case_insensitive_specifics(self):
        specs = [{"name": "grade", "value": "FN"}]
        grade, source, desc_grade = ebay_fetch.extract_grade(specs, "SPIDER-MAN #300")
        assert grade == "FN"
        assert source == "item_specifics"
        assert desc_grade is None

    def test_bare_inline_nm(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "SPIDER-MAN #300 NM Gem Copy")
        assert grade == "NM"
        assert source == "title"

    def test_bare_inline_vf_plus(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "FANTASTIC FOUR #32 VF+ Cond")
        assert grade == "VF+"
        assert source == "title"

    def test_bare_inline_fvf(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "SPIDER-MAN #109 FVF beauty")
        assert grade == "FVF"
        assert source == "title"

    def test_bare_inline_fine_plus(self):
        grade, source, desc_grade = ebay_fetch.extract_grade([], "SPIDER-MAN #112 Fine+ great book")
        assert grade == "Fine+"
        assert source == "title"

    def test_grade_from_description(self):
        grade, source, desc_grade = ebay_fetch.extract_grade(
            [], "Amazing Spider-Man 300 First Venom", "9.6 beautiful edition"
        )
        assert grade is None
        assert source == "missing"
        assert desc_grade == "9.6"

    def test_parenthetical_preferred_over_bare(self):
        """Parenthetical grade should take priority even when bare grade also present."""
        grade, source, _ = ebay_fetch.extract_grade([], "SPIDER-MAN #300 VF (NM-) COPY")
        assert grade == "NM-"
        assert source == "title"

    def test_no_false_positive_venom(self):
        """'VENOM' should not match 'NM' inside the word."""
        grade, source, desc_grade = ebay_fetch.extract_grade([], "AMAZING SPIDER-MAN 300 FIRST VENOM APP")
        assert grade is None
        assert source == "missing"

    def test_no_false_positive_infinity(self):
        """'INFINITY' should not match 'FN' inside the word."""
        grade, source, desc_grade = ebay_fetch.extract_grade([], "INFINITY WAR #1 THANOS COVER")
        assert grade is None
        assert source == "missing"

    def test_no_false_positive_fine_art(self):
        """'FINE ART' should match 'Fine' as a bare grade — this is a known ambiguity."""
        # 'Fine' is a legitimate comic grade, so bare matching will pick it up.
        # This test documents the behavior.
        grade, source, _ = ebay_fetch.extract_grade([], "SPIDER-MAN FINE ART PRINT")
        assert grade.upper() == "FINE"
        assert source == "title"

    def test_description_not_checked_when_title_has_grade(self):
        """Description should not be parsed when title already has a grade."""
        grade, source, desc_grade = ebay_fetch.extract_grade(
            [], "SPIDER-MAN #300 NM COPY", "9.6 beautiful edition"
        )
        assert grade == "NM"
        assert source == "title"
        assert desc_grade is None

    def test_description_not_checked_when_specifics_has_grade(self):
        specs = [{"name": "Grade", "value": "VF+"}]
        grade, source, desc_grade = ebay_fetch.extract_grade(
            specs, "SPIDER-MAN #300", "9.6 beautiful edition"
        )
        assert grade == "VF+"
        assert source == "item_specifics"
        assert desc_grade is None

    def test_bare_cgc_no_longer_a_grade_token(self):
        """BUI-923 regression: before this fix, GRADE_BARE_PATTERN's
        alternation matched the bare 'CGC' alternative at an earlier string
        position than the actual grade and won, so 'CGC AA SS 4.5' and
        '2003 CGC 9.4' both wrongly returned the literal string 'CGC' as the
        grade and silently dropped the number. Certifier-aware extraction
        (ebay_fetch.extract_certification) now owns those titles; bare 'CGC'
        with nothing else recognizable is simply no grade."""
        grade, source, desc_grade = ebay_fetch.extract_grade([], "Invincible #1 CGC")
        assert grade is None
        assert source == "missing"
        assert desc_grade is None


class TestExtractVariant:
    def test_newsstand_in_title(self):
        assert ebay_fetch.extract_variant([], "Amazing Spider-Man #300 Newsstand Edition") == "Newsstand"

    def test_direct_in_title(self):
        assert ebay_fetch.extract_variant([], "X-Men #1 Direct Edition") == "Direct"

    def test_whitman_in_title(self):
        assert ebay_fetch.extract_variant([], "Star Wars #1 Whitman Variant") == "Whitman"

    def test_from_item_specifics(self):
        specs = [{"name": "Variant", "value": "Newsstand"}]
        assert ebay_fetch.extract_variant(specs, "Spider-Man #300") == "Newsstand"

    def test_edition_specifics(self):
        specs = [{"name": "Edition", "value": "First Edition"}]
        assert ebay_fetch.extract_variant(specs, "Spider-Man #300") == "First Edition"

    def test_no_variant(self):
        assert ebay_fetch.extract_variant([], "Amazing Spider-Man #300 NM") is None

    def test_case_insensitive_title(self):
        assert ebay_fetch.extract_variant([], "ASM #300 NEWSSTAND") == "Newsstand"


class TestFormatEndDate:
    def test_iso_utc(self):
        result = ebay_fetch.format_end_date("2026-04-20T21:00:00.000Z")
        assert result is not None
        # Verify it produces a valid datetime string (date may shift due to local tz)
        assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", result)

    def test_none(self):
        assert ebay_fetch.format_end_date(None) is None

    def test_empty_string(self):
        assert ebay_fetch.format_end_date("") is None

    def test_iso_with_offset(self):
        result = ebay_fetch.format_end_date("2026-04-20T14:00:00.000-07:00")
        assert result is not None
        assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", result)


class TestTruncate:
    def test_short_string(self):
        assert ebay_fetch.truncate("hello", 10) == "hello"

    def test_exact_width(self):
        assert ebay_fetch.truncate("hello", 5) == "hello"

    def test_truncated(self):
        result = ebay_fetch.truncate("hello world", 6)
        assert len(result) == 6
        assert result.endswith("\u2026")

    def test_none(self):
        assert ebay_fetch.truncate(None, 10) == ""

    def test_empty(self):
        assert ebay_fetch.truncate("", 10) == ""


class TestParseEraRange:
    """_parse_era_range (BUI-958): eBay's "Era" item specific -> (start, end)
    year tuple, the second source confident_cover_year uses to corroborate a
    Publication Year when the title states no year of its own."""

    def test_silver_age_two_digit_end_year(self):
        assert ebay_fetch._parse_era_range("Silver Age (1956-69)") == (1956, 1969)

    def test_golden_age_four_digit_end_year(self):
        assert ebay_fetch._parse_era_range("Golden Age (1938-1956)") == (1938, 1956)

    def test_bronze_age(self):
        assert ebay_fetch._parse_era_range("Bronze Age (1970-1985)") == (1970, 1985)

    def test_modern_age_is_open_ended(self):
        assert ebay_fetch._parse_era_range("Modern Age (1992-Now)") == (1992, None)

    def test_open_ended_is_case_insensitive_and_accepts_present(self):
        assert ebay_fetch._parse_era_range("Modern Age (1992-now)") == (1992, None)
        assert ebay_fetch._parse_era_range("Modern Age (1992-Present)") == (1992, None)

    def test_two_digit_end_stays_within_start_century(self):
        # 69 must expand to 1969, never the literal int 69.
        start, end = ebay_fetch._parse_era_range("Silver Age (1956-69)")
        assert end == 1969
        assert end != 69

    def test_two_digit_end_rollover_across_a_century(self):
        # Defensive case: a 2-digit end numerically less than the start
        # year's own remainder rolls into the next century rather than
        # running backwards (e.g. a hypothetical "1998-05" -> 2005).
        assert ebay_fetch._parse_era_range("Hypothetical Age (1998-05)") == (1998, 2005)

    def test_none_and_empty_string(self):
        assert ebay_fetch._parse_era_range(None) is None
        assert ebay_fetch._parse_era_range("") is None

    def test_missing_parens_is_unparseable(self):
        assert ebay_fetch._parse_era_range("Silver Age") is None
        assert ebay_fetch._parse_era_range("1956-69") is None

    def test_garbage_is_unparseable(self):
        assert ebay_fetch._parse_era_range("Copper Age") is None
        assert ebay_fetch._parse_era_range("(not a range)") is None


class TestParseItem:
    """Test parse_item with synthetic API response data."""

    @pytest.fixture
    def auction_response(self):
        return {
            "itemId": "v1|298217294954|0",
            "title": "AMAZING SPIDER-MAN # 300 - (NM-) -MCFARLANE-VENOM",
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": "296.00", "currency": "USD"},
            "price": {"value": "500.00", "currency": "USD"},
            "bidCount": 35,
            "itemEndDate": "2026-04-19T19:23:00.000Z",
            "condition": "Like New",
            "conditionId": "2750",
            "localizedAspects": [
                {"name": "Series Title", "value": "Amazing Spider-Man"},
                {"name": "Issue Number", "value": "300"},
            ],
            "shortDescription": "First appearance of Venom",
            "itemWebUrl": "https://www.ebay.com/itm/298217294954",
        }

    @pytest.fixture
    def bin_response(self):
        return {
            "itemId": "v1|999999999|0",
            "title": "X-MEN #1 JIM LEE COVER",
            "buyingOptions": ["FIXED_PRICE"],
            "price": {"value": "50.00", "currency": "USD"},
            "itemEndDate": "2026-05-01T00:00:00.000Z",
            "condition": "Very Good",
            "conditionId": "4000",
            "localizedAspects": [],
            "itemWebUrl": "https://www.ebay.com/itm/999999999",
        }

    def test_auction_item(self, auction_response):
        result = ebay_fetch.parse_item(auction_response)
        assert result["item_id"] == "298217294954"
        assert result["title"] == "AMAZING SPIDER-MAN # 300 - (NM-) -MCFARLANE-VENOM"
        assert result["listing_type"] == "Auction"
        assert result["current_price"] == "$296.00"
        assert result["bid_count"] == 35
        assert result["grade"] == "NM-"
        assert result["grade_source"] == "title"
        assert result["condition"] == "Like New"

    def test_bin_item(self, bin_response):
        result = ebay_fetch.parse_item(bin_response)
        assert result["item_id"] == "999999999"
        assert result["listing_type"] == "BIN"
        assert result["current_price"] == "$50.00"
        assert result["bid_count"] is None
        assert result["grade"] is None
        assert result["grade_source"] == "missing"

    @pytest.mark.parametrize(
        "options, expected",
        [
            ([{"shippingCostType": "FIXED",
               "shippingCost": {"value": "5.50", "currency": "USD"}}], 5.5),
            ([{"shippingCostType": "FIXED",
               "shippingCost": {"value": "0.00", "currency": "USD"}}], 0.0),
            ([{"shippingCostType": "CALCULATED"}], None),
            ([{"shippingCostType": "CALCULATED",
               "shippingCost": {"value": "0.00", "currency": "USD"}}], None),
            (None, None),
        ],
        ids=["flat", "free", "calculated", "calculated-zero", "missing"],
    )
    def test_shipping(self, auction_response, options, expected):
        """BUI-1659: unknown shipping is None, never 0.0, and the key is always there."""
        if options is not None:
            auction_response["shippingOptions"] = options
        result = ebay_fetch.parse_item(auction_response)
        assert "shipping" in result
        assert result["shipping"] == expected

    def test_description_html_is_scanned_for_defects(self, auction_response):
        """BUI-1471: getItem's `description` feeds the defect gate."""
        auction_response["description"] = "<p>Light wear.</p><p>Covers detached from interior.</p>"
        findings = ebay_fetch.parse_item(auction_response)["condition_defects"]
        assert [(f["code"], f["source"]) for f in findings] == [("loose_staple", "description")]

    def test_auction_uses_current_bid_price(self, auction_response):
        """Auction should use currentBidPrice, not price."""
        result = ebay_fetch.parse_item(auction_response)
        assert result["current_price"] == "$296.00"  # currentBidPrice, not 500.00

    def test_item_specifics_as_dict(self, auction_response):
        result = ebay_fetch.parse_item(auction_response)
        assert result["item_specifics"]["Series Title"] == "Amazing Spider-Man"
        assert result["item_specifics"]["Issue Number"] == "300"

    def test_cover_year_emitted_when_signals_agree(self):
        """BUI-316: cover_year is wired through parse_item — emitted when the
        title paren year and item-specifics Publication Year corroborate."""
        data = {
            "itemId": "v1|111|0",
            "title": "Fantastic Four #18 (1963) Kirby",
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": "10.00", "currency": "USD"},
            "price": {"value": "10.00", "currency": "USD"},
            "bidCount": 1,
            "itemEndDate": "2026-04-20T00:00:00.000Z",
            "condition": "Good",
            "localizedAspects": [{"name": "Publication Year", "value": "1963"}],
            "itemWebUrl": "https://www.ebay.com/itm/111",
        }
        assert ebay_fetch.parse_item(data)["cover_year"] == 1963

    def test_cover_year_none_when_signals_missing(self, auction_response):
        # auction_response has no Publication Year and no title paren year.
        assert ebay_fetch.parse_item(auction_response)["cover_year"] is None

    @staticmethod
    def _bin_item(title, aspects):
        return {
            "itemId": "v1|222|0",
            "title": title,
            "buyingOptions": ["FIXED_PRICE"],
            "price": {"value": "899.00", "currency": "USD"},
            "itemEndDate": "2026-10-01T00:00:00.000Z",
            "condition": "Used",
            "localizedAspects": [
                {"name": name, "value": value} for name, value in aspects.items()
            ],
            "itemWebUrl": "https://www.ebay.com/itm/222",
        }

    def test_certified_flag_is_wired_from_the_certification_result(self):
        """BUI-942: parse_item passes certified=True for a slab, so a BARE title
        year corroborates the Publication Year (spike listing 198651466110)."""
        item = self._bin_item(
            "Giant-Size X-Men #1 CGC 8.0 OW/W 1st New X-Men 1975 Marvel",
            {"Professional Grader": "CGC", "Grade": "8.0", "Publication Year": "1975"},
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["grade_source"] == "certified"
        assert parsed["cover_year"] == 1975

    def test_certified_cover_date_survives_a_missing_publication_year(self):
        """Spike listing 298687063023: item specifics carry no Publication Year
        at all, so the title's "3/66" cover date is the only year signal."""
        item = self._bin_item(
            "Fantastic Four #48   3/66   1st Appearance of SILVER SURFER! CGC 7.0",
            {"Certification Number": "1234567001", "Grade": "7.0"},
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["certifier"] == "cgc"
        assert parsed["cover_year"] == 1966

    def test_raw_listing_keeps_the_paren_only_gate(self):
        """The relaxation is certified-only: the same bare-year title with no
        certifier still yields no year (BUI-316 behavior, unchanged)."""
        item = self._bin_item(
            "Giant-Size X-Men #1 1st New X-Men 1975 Marvel VF",
            {"Publication Year": "1975"},
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["certifier"] is None
        assert parsed["cover_year"] is None

    # ─── BUI-958: Era corroboration wired end to end through parse_item ─────
    # Real item specifics fetched live 2026-09-22 for both spike listings via
    # `ebay-fetch --json --fields item_id,title,item_specifics`.

    def test_silver_surfer_4_resolves_via_era_item_specific(self):
        """Spike listing 377507539790: no year anywhere in the title, so the
        BUI-942 relaxation alone leaves cover_year blank; the Era item
        specific ("Silver Age (1956-69)") agrees with Publication Year 1969
        and is the second source that resolves it."""
        item = self._bin_item(
            "THE SILVER SURFER #4 CGC 5.5 MARVEL THOR LOKI APPEARANCE RARE "
            "HIGH DEMAND ISSUE",
            {
                "Professional Grader": "CGC", "Grade": "5.5",
                "Publication Year": "1969", "Era": "Silver Age (1956-69)",
            },
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["certifier"] == "cgc"
        assert parsed["cover_year"] == 1969

    def test_ultimate_fallout_4_resolves_via_era_item_specific(self):
        """Spike listing 407184193219: open-ended Era ("Modern Age
        (1992-Now)") agrees with Publication Year 2011."""
        item = self._bin_item(
            "Ultimate Fallout #4 CGC 9.8 1st Miles Morales - 1st print - "
            "custom label",
            {
                "Professional Grader": "CGC", "Grade": "9.8",
                "Publication Year": "2011", "Era": "Modern Age (1992-Now)",
            },
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["certifier"] == "cgc"
        assert parsed["cover_year"] == 2011

    def test_era_disagreeing_title_year_does_not_resolve_via_parse_item(self):
        """A title year that disagrees with Publication Year suppresses even
        when the Era backs the Publication Year — a specific disagreeing
        title year is not overruled by a decade-scale Era range."""
        item = self._bin_item(
            "Ultimate Fallout #4 CGC 9.8 graded 2024",
            {
                "Professional Grader": "CGC", "Grade": "9.8",
                "Publication Year": "2011", "Era": "Modern Age (1992-Now)",
            },
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["cover_year"] is None

    def test_era_without_publication_year_does_not_resolve_via_parse_item(self):
        """Era alone (no Publication Year aspect) is still a lone source."""
        item = self._bin_item(
            "THE SILVER SURFER #4 CGC 5.5 MARVEL THOR LOKI APPEARANCE",
            {"Professional Grader": "CGC", "Grade": "5.5", "Era": "Silver Age (1956-69)"},
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["cover_year"] is None

    def test_era_ignored_on_raw_listing_via_parse_item(self):
        """A raw (non-certified) listing with the same Publication Year +
        Era is unaffected — the relaxation stays certified-only."""
        item = self._bin_item(
            "THE SILVER SURFER #4 MARVEL THOR LOKI APPEARANCE",
            {"Publication Year": "1969", "Era": "Silver Age (1956-69)"},
        )
        parsed = ebay_fetch.parse_item(item)
        assert parsed["certifier"] is None
        assert parsed["cover_year"] is None

    def test_description_truncation(self, auction_response):
        auction_response["shortDescription"] = "A" * 600
        result = ebay_fetch.parse_item(auction_response)
        assert len(result["description_snippet"]) == 500

    def test_missing_short_description(self, auction_response):
        del auction_response["shortDescription"]
        result = ebay_fetch.parse_item(auction_response)
        assert result["description_snippet"] is None

    def test_listing_url(self, auction_response):
        result = ebay_fetch.parse_item(auction_response)
        assert result["listing_url"] == "https://www.ebay.com/itm/298217294954"

    def test_variant_detected_in_title(self):
        data = {
            "itemId": "v1|123456|0",
            "title": "Amazing Spider-Man #300 Newsstand Edition (NM-)",
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": "100.00", "currency": "USD"},
            "price": {"value": "100.00", "currency": "USD"},
            "bidCount": 5,
            "itemEndDate": "2026-04-20T00:00:00.000Z",
            "condition": "Good",
            "localizedAspects": [],
            "itemWebUrl": "https://www.ebay.com/itm/123456",
        }
        result = ebay_fetch.parse_item(data)
        assert result["variant"] == "Newsstand"
        assert result["grade"] == "NM-"

    def test_condition_note_on_generic_label(self, auction_response):
        """Generic eBay conditions like 'Like New' should get a disambiguation note."""
        result = ebay_fetch.parse_item(auction_response)
        assert result["condition"] == "Like New"
        assert result["condition_note"] == "eBay category label, not comic grade"

    def test_condition_note_on_brand_new(self, auction_response):
        auction_response["condition"] = "Brand New"
        result = ebay_fetch.parse_item(auction_response)
        assert result["condition_note"] == "eBay category label, not comic grade"

    def test_no_condition_note_for_non_generic(self, auction_response):
        """Non-generic condition values should not get a note."""
        auction_response["condition"] = "Used - Acceptable"
        result = ebay_fetch.parse_item(auction_response)
        assert result["condition_note"] is None

    def test_no_condition_note_when_missing(self, auction_response):
        del auction_response["condition"]
        result = ebay_fetch.parse_item(auction_response)
        assert result["condition_note"] is None

    def test_grade_from_description_in_parse_item(self, auction_response):
        """grade_from_description should surface grades found only in description."""
        auction_response["title"] = "AMAZING SPIDER-MAN #300 MCFARLANE VENOM"
        auction_response["shortDescription"] = "9.6 beautiful edition copy"
        auction_response["localizedAspects"] = []
        result = ebay_fetch.parse_item(auction_response)
        assert result["grade"] is None
        assert result["grade_source"] == "missing"
        assert result["grade_from_description"] == "9.6"

    def test_grade_from_description_none_when_title_has_grade(self, auction_response):
        """grade_from_description should be None when title already yields a grade."""
        result = ebay_fetch.parse_item(auction_response)
        assert result["grade"] == "NM-"
        assert result["grade_from_description"] is None

    def test_raw_listing_output_byte_identical_except_new_columns_blank(self, auction_response):
        """BUI-923: a raw (uncertified) listing's existing fields are
        untouched; the new certification fields are simply blank."""
        result = ebay_fetch.parse_item(auction_response)
        assert result["grade"] == "NM-"
        assert result["grade_source"] == "title"
        assert result["certifier"] is None
        assert result["cert_number"] is None
        assert result["label"] is None
        assert result["page_quality"] is None
        assert result["grade_mismatch_note"] is None


# ─── BUI-923: certifier/grade/label/page-quality extraction ────────────────

class TestExtractCertification:
    """extract_certification's item-specifics-vs-title precedence and the
    eight 2026-09-19 spike listings (docs/plans/2026-09-21-001-feat-cgc-
    slab-support-plan.md, U1 test scenarios)."""

    def test_ae1_title_only_cgc_aa_ss(self):
        cert = ebay_fetch.extract_certification([], "Amazing Spider-Man #50 CGC AA SS 4.5 OWW 1967")
        assert cert.certifier == "cgc"
        assert cert.grade == 4.5
        # BUI-941: "AA" (Authentic Autograph) beats the "SS" in the same
        # title — this listing's description says the signature was
        # authenticated after the fact, not witnessed at signing.
        assert cert.label == "qualified"
        assert cert.page_quality == "ow_w"
        assert cert.mismatch_note is None

    def test_ae2_title_only_cgc_direct(self):
        cert = ebay_fetch.extract_certification([], "Invincible #1 First Print 2003 CGC 9.4")
        assert cert.certifier == "cgc"
        assert cert.grade == 9.4
        assert cert.label == "universal"

    def test_specifics_grade_professional_grader_cert_number(self):
        specs = [
            {"name": "Grade", "value": "8.0 Very Fine"},
            {"name": "Professional Grader", "value": "Certified Guaranty Company (CGC)"},
            {"name": "Certification Number", "value": "4786366002"},
        ]
        cert = ebay_fetch.extract_certification(specs, "SPIDER-MAN #300")
        assert cert.certifier == "cgc"
        assert cert.grade == 8.0
        assert cert.cert_number == "4786366002"

    def test_specifics_vs_title_mismatch_keeps_specifics(self):
        specs = [
            {"name": "Grade", "value": "7.0"},
            {"name": "Professional Grader", "value": "CGC"},
        ]
        cert = ebay_fetch.extract_certification(specs, "ASM #300 CGC 7.5")
        assert cert.certifier == "cgc"
        assert cert.grade == 7.0  # specifics wins, not the title's 7.5
        assert cert.mismatch_note is not None
        assert "7.0" in cert.mismatch_note and "7.5" in cert.mismatch_note

    def test_cgc_ready_would_grade_is_a_bare_mention_not_a_grade(self):
        cert = ebay_fetch.extract_certification([], "CGC ready, would grade 9.6")
        assert cert.certifier is None
        assert cert.grade is None
        assert cert.title_bare_mention is True

    def test_specifics_uncertified_falls_back_to_todays_source(self):
        specs = [
            {"name": "Certification", "value": "Uncertified"},
            {"name": "Grade", "value": "9.4"},
        ]
        cert = ebay_fetch.extract_certification(specs, "SPIDER-MAN #300")
        assert cert.certifier is None
        assert cert.grade is None  # extract_certification itself finds nothing certified...
        result = ebay_fetch.parse_item({
            "itemId": "v1|1|0", "title": "SPIDER-MAN #300", "buyingOptions": ["FIXED_PRICE"],
            "price": {"value": "10.00", "currency": "USD"},
            "localizedAspects": [{"name": k, "value": v} for k, v in
                                  [("Certification", "Uncertified"), ("Grade", "9.4")]],
            "itemWebUrl": "https://x",
        })
        # ...so parse_item keeps today's (pre-BUI-923) item_specifics grade.
        assert result["grade"] == "9.4"
        assert result["grade_source"] == "item_specifics"
        assert result["certifier"] is None

    def test_specifics_not_graded_also_falls_back(self):
        specs = [
            {"name": "Professional Grader", "value": "Not Graded"},
            {"name": "Grade", "value": "8.5"},
        ]
        cert = ebay_fetch.extract_certification(specs, "SPIDER-MAN #300")
        assert cert.certifier is None

    def test_signed_sets_a_non_universal_label(self):
        # BUI-941: a bare "Signed <name>" makes no witnessed-signing claim,
        # so it reads as the green Qualified label. What matters to §7b is
        # that it is not Universal.
        cert = ebay_fetch.extract_certification([], "ASM #300 CGC 9.8 Signed Todd McFarlane")
        assert cert.label == "qualified"

    def test_signature_series_token_keeps_the_yellow_label(self):
        cert = ebay_fetch.extract_certification(
            [], "ASM #300 CGC 9.8 Signature Series Signed Todd McFarlane")
        assert cert.label == "signature_series"

    def test_not_signed_does_not_set_label(self):
        cert = ebay_fetch.extract_certification([], "ASM #300 CGC 9.8 not signed")
        assert cert.label == "universal"

    def test_cbcs_title_token(self):
        cert = ebay_fetch.extract_certification([], "CBCS 9.8")
        assert cert.certifier == "cbcs"
        assert cert.grade == 9.8

    def test_pgx_maps_to_other(self):
        cert = ebay_fetch.extract_certification([], "PGX 9.8")
        assert cert.certifier == "other"
        assert cert.grade == 9.8

    def test_price_adjacent_to_certifier_is_not_a_grade(self):
        cert = ebay_fetch.extract_certification([], "CGC $9.80 shipping included")
        assert cert.certifier is None
        assert cert.grade is None

    def test_no_certification_at_all(self):
        cert = ebay_fetch.extract_certification([], "AMAZING SPIDER-MAN #300 NM-")
        assert cert.certifier is None
        assert cert.grade is None
        assert cert.title_bare_mention is False


class TestParseItemCertification:
    """End-to-end parse_item() coverage for the certified-slab path."""

    def _item(self, title, specs=None):
        return ebay_fetch.parse_item({
            "itemId": "v1|1|0", "title": title, "buyingOptions": ["FIXED_PRICE"],
            "price": {"value": "10.00", "currency": "USD"},
            "localizedAspects": [{"name": k, "value": v} for k, v in (specs or [])],
            "itemWebUrl": "https://x",
        })

    def test_certified_grade_overrides_legacy_grade_and_source(self):
        result = self._item("Amazing Spider-Man #50 CGC AA SS 4.5 OWW 1967")
        assert result["grade"] == 4.5
        assert result["grade_source"] == "certified"
        assert result["certifier"] == "cgc"
        assert result["label"] == "qualified"  # BUI-941: AA outranks SS
        assert result["page_quality"] == "ow_w"

    def test_ambiguous_certifier_mention_yields_missing_grade(self):
        result = self._item("CGC ready, would grade 9.6")
        assert result["grade"] is None
        assert result["grade_source"] == "missing"
        assert result["certifier"] is None

    def test_grade_mismatch_note_surfaces_in_identify_row(self):
        result = self._item("ASM #300 CGC 7.5", [("Grade", "7.0"), ("Professional Grader", "CGC")])
        assert result["grade_mismatch_note"] is not None
        row = ebay_fetch.identify_row(1, result, datetime(2026, 9, 21, tzinfo=timezone.utc))
        assert result["grade_mismatch_note"] in row


class TestIdentifyRowCertification:
    NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)

    def _cells(self, row):
        return [c.strip() for c in row.strip().strip("|").split(" | ")]

    def test_cert_and_pq_columns_render_for_a_slab(self):
        row = ebay_fetch.identify_row(
            1,
            _identify_item(
                grade=4.5, grade_source="certified", certifier="cgc",
                label="signature_series", page_quality="ow_w",
            ),
            self.NOW,
        )
        cells = self._cells(row)
        assert cells[-2] == "CGC SS"
        assert cells[-1] == "OW/W"

    def test_cert_column_omits_universal_label(self):
        row = ebay_fetch.identify_row(
            1,
            _identify_item(
                grade=9.4, grade_source="certified", certifier="cgc",
                label="universal", page_quality="unknown",
            ),
            self.NOW,
        )
        cells = self._cells(row)
        assert cells[-2] == "CGC"
        assert cells[-1] == "—"  # "unknown" page quality renders blank

    def test_raw_item_has_blank_cert_and_pq(self):
        row = ebay_fetch.identify_row(1, _identify_item(), self.NOW)
        cells = self._cells(row)
        assert cells[-2] == "—"
        assert cells[-1] == "—"


class TestLoadConfig:
    def test_env_vars_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("EBAY_CLIENT_ID", "env-id")
        monkeypatch.setenv("EBAY_CLIENT_SECRET", "env-secret")
        client_id, client_secret, base_url = ebay_fetch.load_config()
        assert client_id == "env-id"
        assert client_secret == "env-secret"
        assert base_url == ebay_fetch.PRODUCTION_BASE

    def test_config_file_fallback(self, tmp_path, monkeypatch):
        monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
        monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({
            "client_id": "file-id",
            "client_secret": "file-secret",
            "environment": "sandbox",
        }))
        monkeypatch.setattr(ebay_fetch, "CONFIG_FILE", config_file)
        client_id, client_secret, base_url = ebay_fetch.load_config()
        assert client_id == "file-id"
        assert client_secret == "file-secret"
        assert base_url == ebay_fetch.SANDBOX_BASE

    def test_missing_credentials_exits(self, monkeypatch):
        monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
        monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
        monkeypatch.setattr(ebay_fetch, "CONFIG_FILE", ebay_fetch.Path("/nonexistent/config.json"))
        with pytest.raises(SystemExit):
            ebay_fetch.load_config()


class TestRetryRequestHelper:
    """BUI-323: retry_request() is the shared retry/backoff loop that
    get_token(), fetch_item_with_status(), search_seller_listings(),
    search_by_keyword(), and get_item_aspects() all now call. These tests
    cover the helper directly (success, retry-then-success, exhausted-
    retries) so the mechanics are proven once rather than five times over."""

    def test_success_on_first_attempt_returns_immediately(self):
        ok = MagicMock(status_code=200)
        make_request = MagicMock(return_value=ok)

        resp = ebay_fetch.retry_request(
            make_request,
            retries=3,
            is_retryable_status=lambda code: code == 429,
            retry_network_errors=False,
        )
        assert resp is ok
        assert make_request.call_count == 1

    def test_retryable_status_then_success(self):
        rate_limited = MagicMock(status_code=429)
        ok = MagicMock(status_code=200)
        make_request = MagicMock(side_effect=[rate_limited, ok])

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            resp = ebay_fetch.retry_request(
                make_request,
                retries=3,
                is_retryable_status=lambda code: code == 429,
                retry_network_errors=False,
            )
        assert resp is ok
        assert make_request.call_count == 2
        mock_sleep.assert_called_once_with(1)

    def test_retryable_status_exhausted_raises_with_response(self):
        rate_limited = MagicMock(status_code=429)
        make_request = MagicMock(return_value=rate_limited)

        with patch("ebay_fetch.time.sleep"):
            with pytest.raises(ebay_fetch.RetryExhausted) as excinfo:
                ebay_fetch.retry_request(
                    make_request,
                    retries=3,
                    is_retryable_status=lambda code: code == 429,
                    retry_network_errors=False,
                )
        assert excinfo.value.response is rate_limited
        assert excinfo.value.network_error is None
        assert make_request.call_count == 3

    def test_network_error_retried_when_enabled_then_succeeds(self):
        ok = MagicMock(status_code=200)
        make_request = MagicMock(
            side_effect=[requests.exceptions.ConnectionError("timeout"), ok]
        )

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            resp = ebay_fetch.retry_request(
                make_request,
                retries=3,
                is_retryable_status=lambda code: code == 429,
                retry_network_errors=True,
            )
        assert resp is ok
        assert make_request.call_count == 2
        mock_sleep.assert_called_once_with(1)

    def test_network_error_exhausted_raises_with_network_error(self):
        exc = requests.exceptions.ConnectionError("no route to host")
        make_request = MagicMock(side_effect=exc)

        with patch("ebay_fetch.time.sleep"):
            with pytest.raises(ebay_fetch.RetryExhausted) as excinfo:
                ebay_fetch.retry_request(
                    make_request,
                    retries=3,
                    is_retryable_status=lambda code: code == 429,
                    retry_network_errors=True,
                )
        assert excinfo.value.network_error is exc
        assert excinfo.value.response is None
        assert make_request.call_count == 3

    def test_network_error_not_retried_when_disabled_reraises_immediately(self):
        """The fail-fast shape used by search_seller_listings/search_by_keyword/
        get_item_aspects: a network error propagates on the very first
        occurrence, spending none of the retry budget."""
        exc = requests.exceptions.ConnectionError("down")
        make_request = MagicMock(side_effect=exc)

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            with pytest.raises(requests.exceptions.ConnectionError):
                ebay_fetch.retry_request(
                    make_request,
                    retries=3,
                    is_retryable_status=lambda code: code == 429,
                    retry_network_errors=False,
                )
        assert make_request.call_count == 1
        mock_sleep.assert_not_called()

    def test_non_retryable_status_returned_without_retry(self):
        """A status the caller didn't mark retryable (e.g. a 401) comes back
        immediately for the caller to inspect — no backoff spent on it."""
        unauthorized = MagicMock(status_code=401)
        make_request = MagicMock(return_value=unauthorized)

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            resp = ebay_fetch.retry_request(
                make_request,
                retries=3,
                is_retryable_status=lambda code: code == 429,
                retry_network_errors=False,
            )
        assert resp is unauthorized
        assert make_request.call_count == 1
        mock_sleep.assert_not_called()

    def test_status_retry_message_none_retries_silently(self):
        """get_item_aspects() passes no status_retry_message — a retryable
        429 must still back off and retry without printing anything."""
        rate_limited = MagicMock(status_code=429)
        ok = MagicMock(status_code=200)
        make_request = MagicMock(side_effect=[rate_limited, ok])

        with patch("ebay_fetch.time.sleep"):
            import io
            import contextlib
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                resp = ebay_fetch.retry_request(
                    make_request,
                    retries=3,
                    is_retryable_status=lambda code: code == 429,
                    retry_network_errors=False,
                )
        assert resp is ok
        assert buf.getvalue() == ""

    def test_retries_of_one_exhausts_on_first_retryable_status_without_backoff(self):
        """retries=1 means exactly one attempt and no room for backoff — the
        loop's last-attempt branch must fire on attempt 0, not sleep first."""
        rate_limited = MagicMock(status_code=429)
        make_request = MagicMock(return_value=rate_limited)

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            with pytest.raises(ebay_fetch.RetryExhausted) as excinfo:
                ebay_fetch.retry_request(
                    make_request,
                    retries=1,
                    is_retryable_status=lambda code: code == 429,
                    retry_network_errors=False,
                )
        assert excinfo.value.response is rate_limited
        assert make_request.call_count == 1
        mock_sleep.assert_not_called()

    def test_custom_backoff_seconds_used_for_retryable_status(self):
        """BUI-701: backoff_seconds(attempt, resp, exc) overrides the
        default 2**attempt schedule when given — sold_comps.fetch_sold_comps()
        uses this to give a 429 a much longer wait than a 5xx gets."""
        rate_limited = MagicMock(status_code=429)
        ok = MagicMock(status_code=200)
        make_request = MagicMock(side_effect=[rate_limited, ok])
        backoff_seconds = MagicMock(return_value=99.5)

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            resp = ebay_fetch.retry_request(
                make_request,
                retries=3,
                is_retryable_status=lambda code: code == 429,
                retry_network_errors=False,
                backoff_seconds=backoff_seconds,
            )
        assert resp is ok
        mock_sleep.assert_called_once_with(99.5)
        backoff_seconds.assert_called_once_with(0, rate_limited, None)

    def test_custom_backoff_seconds_used_for_network_error(self):
        exc = requests.exceptions.ConnectionError("timeout")
        ok = MagicMock(status_code=200)
        make_request = MagicMock(side_effect=[exc, ok])
        backoff_seconds = MagicMock(return_value=42.0)

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            resp = ebay_fetch.retry_request(
                make_request,
                retries=3,
                is_retryable_status=lambda code: code == 429,
                retry_network_errors=True,
                backoff_seconds=backoff_seconds,
            )
        assert resp is ok
        mock_sleep.assert_called_once_with(42.0)
        backoff_seconds.assert_called_once_with(0, None, exc)

    def test_backoff_seconds_none_keeps_default_schedule(self):
        """Explicit regression guard: every pre-existing caller passes no
        backoff_seconds at all, and this proves the default path is
        unchanged (2**attempt) rather than merely "not crashing"."""
        rate_limited = MagicMock(status_code=429)
        ok = MagicMock(status_code=200)
        make_request = MagicMock(side_effect=[rate_limited, rate_limited, ok])

        with patch("ebay_fetch.time.sleep") as mock_sleep:
            ebay_fetch.retry_request(
                make_request,
                retries=3,
                is_retryable_status=lambda code: code == 429,
                retry_network_errors=False,
            )
        mock_sleep.assert_any_call(1)  # 2**0
        mock_sleep.assert_any_call(2)  # 2**1

    def test_retries_less_than_one_raises_value_error(self):
        """retries=0 (or negative) is a caller bug, not a network outcome —
        must raise ValueError immediately rather than silently returning a
        misleading result (e.g. a status the loop never actually observed)
        or an AssertionError that `python -O` would strip."""
        with pytest.raises(ValueError):
            ebay_fetch.retry_request(
                MagicMock(),
                retries=0,
                is_retryable_status=lambda code: code == 429,
                retry_network_errors=False,
            )


class TestAtomicWriteJsonHelper:
    """BUI-323: atomic_write_json() is the shared tmp→Path.replace() write
    helper get_token()'s token cache and _aspects_cache_put() both call."""

    def test_writes_json_and_leaves_no_tmp_file(self, tmp_path):
        path = tmp_path / "cache.json"
        ebay_fetch.atomic_write_json(path, {"a": 1})
        assert json.loads(path.read_text()) == {"a": 1}
        assert _leftover_tmp_files(path) == []

    def test_creates_parent_directory(self, tmp_path):
        path = tmp_path / "nested" / "dir" / "cache.json"
        ebay_fetch.atomic_write_json(path, {"b": 2})
        assert json.loads(path.read_text()) == {"b": 2}

    def test_mode_restricts_permissions(self, tmp_path):
        path = tmp_path / "secret.json"
        ebay_fetch.atomic_write_json(path, {"token": "x"}, mode=0o600)
        assert json.loads(path.read_text()) == {"token": "x"}
        assert (path.stat().st_mode & 0o777) == 0o600

    def test_replace_failure_leaves_old_file_intact_and_raises(self, tmp_path):
        path = tmp_path / "cache.json"
        path.write_text(json.dumps({"old": True}))
        with patch.object(ebay_fetch.Path, "replace", side_effect=OSError("boom")):
            with pytest.raises(OSError):
                ebay_fetch.atomic_write_json(path, {"new": True})
        assert json.loads(path.read_text()) == {"old": True}

    def test_replace_failure_cleans_up_tmp_file(self, tmp_path):
        """BUI-333 (BUI-323 finding d): a failed os.replace() must not leave a
        stray .tmp file behind for the next writer to trip over."""
        path = tmp_path / "cache.json"
        with patch.object(ebay_fetch.Path, "replace", side_effect=OSError("boom")):
            with pytest.raises(OSError):
                ebay_fetch.atomic_write_json(path, {"new": True})
        assert _leftover_tmp_files(path) == []

    def test_write_failure_cleans_up_tmp_file(self, tmp_path):
        """Same cleanup guarantee when the write itself (not just the replace)
        fails partway — e.g. disk full mid-write."""
        path = tmp_path / "cache.json"
        with patch.object(ebay_fetch.Path, "write_text", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                ebay_fetch.atomic_write_json(path, {"new": True})
        assert _leftover_tmp_files(path) == []
        assert not path.exists()

    def test_write_failure_with_mode_cleans_up_tmp_file(self, tmp_path):
        """The mode!=None branch (os.open/os.fdopen) gets the same cleanup on
        a write failure as the plain tmp.write_text() branch."""
        path = tmp_path / "secret.json"
        with patch("ebay_fetch.json.dump", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                ebay_fetch.atomic_write_json(path, {"token": "x"}, mode=0o600)
        assert _leftover_tmp_files(path) == []
        assert not path.exists()

    def test_fdopen_failure_with_mode_closes_fd_and_cleans_up_tmp(self, tmp_path):
        """BUI-341: os.fdopen(fd) can itself raise (e.g. OOM) before the
        `with` takes ownership of fd in the mode!=None branch — the outer
        finally only unlinks the tmp path, so without an explicit close the
        raw fd from os.open() would leak. Verify os.close() is actually
        invoked on it and the tmp file is still cleaned up."""
        path = tmp_path / "secret.json"
        closed_fds = []
        real_close = ebay_fetch.os.close

        def spy_close(fd):
            closed_fds.append(fd)
            real_close(fd)

        with patch.object(ebay_fetch.os, "fdopen", side_effect=OSError("simulated OOM")), \
                patch.object(ebay_fetch.os, "close", side_effect=spy_close) as mock_close:
            with pytest.raises(OSError, match="simulated OOM"):
                ebay_fetch.atomic_write_json(path, {"token": "x"}, mode=0o600)

        assert mock_close.called
        assert len(closed_fds) == 1
        assert _leftover_tmp_files(path) == []
        assert not path.exists()

    def test_replace_failure_cleanup_error_does_not_mask_original_exception(self, tmp_path):
        """If the best-effort tmp.unlink() cleanup itself fails, the original
        write/replace OSError must still propagate — not be swallowed or
        replaced by the cleanup failure."""
        path = tmp_path / "cache.json"
        with patch.object(ebay_fetch.Path, "replace", side_effect=OSError("boom")), \
                patch.object(ebay_fetch.Path, "unlink", side_effect=OSError("cleanup also failed")):
            with pytest.raises(OSError, match="boom"):
                ebay_fetch.atomic_write_json(path, {"new": True})

    def test_failure_cleanup_never_touches_a_different_writers_tmp_file(self, tmp_path):
        """BUI-335 regression: before the unique-tmp-name fix, every caller
        computed the same deterministic `path.with_suffix(".tmp")`, so one
        writer's best-effort cleanup on failure (added in BUI-333) could
        unlink a *different* concurrent writer's still-in-flight tmp file —
        turning a silent lost write into an active FileNotFoundError for the
        other writer. Plant a stray tmp file shaped like another writer's
        in-flight file, then force this call to fail; its cleanup must leave
        the stray file untouched and only ever remove its own tmp."""
        path = tmp_path / "cache.json"
        other_writers_tmp = tmp_path / f"{path.name}.{uuid.uuid4().hex}.tmp"
        other_writers_tmp.write_text('{"in_flight": "from-another-writer"}')

        with patch.object(ebay_fetch.Path, "replace", side_effect=OSError("boom")):
            with pytest.raises(OSError):
                ebay_fetch.atomic_write_json(path, {"new": True})

        # The sibling writer's tmp file survives untouched...
        assert other_writers_tmp.exists()
        assert json.loads(other_writers_tmp.read_text()) == {"in_flight": "from-another-writer"}
        # ...and it's the only tmp file left (ours was cleaned up).
        assert _leftover_tmp_files(path) == [other_writers_tmp]

    def test_concurrent_writers_to_same_path_both_succeed(self, tmp_path):
        """BUI-335 regression: two threads writing to the same `path` at the
        same time must both complete without raising (no FileNotFoundError
        from a shared tmp name getting unlinked out from under the other
        writer), and the final file must hold one writer's valid JSON intact
        — not a corrupted interleave of both. Last-writer-wins is acceptable
        (unsynchronized writers to the same path); a crash or corruption is
        not.

        This is a timing-dependent stress test, not a deterministic proof —
        it maximizes interleaving but can't guarantee it every run.
        `test_failure_cleanup_never_touches_a_different_writers_tmp_file`
        above is the deterministic pin for the actual root cause (the
        cleanup unlink); this test is corroborating evidence at the
        real-world call shape."""
        path = tmp_path / "cache.json"
        payloads = [{"writer": "a", "n": i} for i in range(20)]
        payloads += [{"writer": "b", "n": i} for i in range(20)]
        errors = []
        barrier = threading.Barrier(len(payloads), timeout=10)

        def writer(payload):
            barrier.wait()  # start all threads together to maximize interleaving
            try:
                ebay_fetch.atomic_write_json(path, payload)
            except Exception as exc:  # noqa: BLE001 — captured for the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(p,)) for p in payloads]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert not any(t.is_alive() for t in threads)  # fail loudly, don't hang

        assert errors == []
        result = json.loads(path.read_text())
        assert result in payloads
        assert _leftover_tmp_files(path) == []


class TestSweepOrphanTmpFiles:
    """BUI-338: per-call-unique tmp names (BUI-335) are never reused, so a
    mid-write crash's orphan is never overwritten by a later write like the
    old deterministic name was — nothing swept it. _sweep_orphan_tmp_files()
    (invoked from atomic_write_json() itself) fixes that, gated on age so it
    can never mistake a live concurrent writer's in-flight tmp for an
    orphan."""

    def test_atomic_write_json_sweeps_an_old_orphan(self, tmp_path):
        path = tmp_path / "cache.json"
        orphan = tmp_path / f"{path.name}.{uuid.uuid4().hex}.tmp"
        orphan.write_text('{"stale": true}')
        old_time = time.time() - 7200  # 2 hours ago, well past the 1-hour TTL
        os.utime(orphan, (old_time, old_time))

        ebay_fetch.atomic_write_json(path, {"fresh": True})

        assert not orphan.exists()
        assert json.loads(path.read_text()) == {"fresh": True}

    def test_atomic_write_json_does_not_sweep_a_fresh_tmp_file(self, tmp_path):
        """A tmp file younger than the TTL must survive — it could be another
        process/thread's still-in-flight write (BUI-335's whole reason for
        per-call-unique names)."""
        path = tmp_path / "cache.json"
        in_flight = tmp_path / f"{path.name}.{uuid.uuid4().hex}.tmp"
        in_flight.write_text('{"in_flight": "from-another-writer"}')

        ebay_fetch.atomic_write_json(path, {"fresh": True})

        assert in_flight.exists()
        assert json.loads(in_flight.read_text()) == {"in_flight": "from-another-writer"}

    def test_sweep_direct_removes_orphan_older_than_ttl(self, tmp_path):
        path = tmp_path / "cache.json"
        orphan = tmp_path / f"{path.name}.{uuid.uuid4().hex}.tmp"
        orphan.write_text("{}")
        old_time = time.time() - 100
        os.utime(orphan, (old_time, old_time))

        ebay_fetch._sweep_orphan_tmp_files(path, ttl_seconds=10)

        assert not orphan.exists()

    def test_sweep_direct_leaves_tmp_younger_than_ttl(self, tmp_path):
        path = tmp_path / "cache.json"
        fresh = tmp_path / f"{path.name}.{uuid.uuid4().hex}.tmp"
        fresh.write_text("{}")

        ebay_fetch._sweep_orphan_tmp_files(path, ttl_seconds=3600)

        assert fresh.exists()

    def test_sweep_only_touches_tmp_files_matching_this_paths_name(self, tmp_path):
        """A sibling cache file's orphan tmp shares the directory but not the
        `<name>.` prefix — it must be left for its own path's sweep, never
        this one's."""
        path = tmp_path / "cache.json"
        other_path_orphan = tmp_path / f"other.json.{uuid.uuid4().hex}.tmp"
        other_path_orphan.write_text("{}")
        old_time = time.time() - 7200
        os.utime(other_path_orphan, (old_time, old_time))

        ebay_fetch._sweep_orphan_tmp_files(path)

        assert other_path_orphan.exists()

    def test_sweep_tolerates_missing_directory(self, tmp_path):
        """Sweeping must never raise, even when the directory doesn't exist
        yet (glob() on a nonexistent parent)."""
        path = tmp_path / "does-not-exist" / "cache.json"
        ebay_fetch._sweep_orphan_tmp_files(path)  # must not raise

    def test_sweep_tolerates_file_vanishing_mid_sweep(self, tmp_path):
        """The file can vanish between glob() listing it and unlink() acting
        on it (another process's writer finished, or a concurrent sweep
        already removed it) — must be swallowed, not raised. FileNotFoundError
        is an OSError subclass, so this also covers the literal vanish case,
        not just a generic unlink failure."""
        path = tmp_path / "cache.json"
        orphan = tmp_path / f"{path.name}.{uuid.uuid4().hex}.tmp"
        orphan.write_text("{}")
        old_time = time.time() - 7200
        os.utime(orphan, (old_time, old_time))

        with patch.object(ebay_fetch.Path, "unlink", side_effect=FileNotFoundError("gone")):
            ebay_fetch._sweep_orphan_tmp_files(path)  # must not raise

    def test_sweep_tolerates_stat_failure(self, tmp_path):
        path = tmp_path / "cache.json"
        orphan = tmp_path / f"{path.name}.{uuid.uuid4().hex}.tmp"
        orphan.write_text("{}")

        with patch.object(ebay_fetch.Path, "stat", side_effect=OSError("gone")):
            ebay_fetch._sweep_orphan_tmp_files(path)  # must not raise


class TestFetchItem:
    """Test fetch_item with mocked HTTP responses."""

    def test_success(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"itemId": "v1|123|0", "title": "Test"}

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            result = ebay_fetch.fetch_item("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert result["title"] == "Test"

    def test_404_returns_none(self, capsys):
        mock_resp = MagicMock()
        mock_resp.status_code = 404

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            result = ebay_fetch.fetch_item("999", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert result is None
        assert "not found" in capsys.readouterr().err

    def test_429_retries(self):
        rate_limited = MagicMock()
        rate_limited.status_code = 429

        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"itemId": "v1|123|0", "title": "Retry OK"}

        with patch("ebay_fetch.requests.get", side_effect=[rate_limited, ok]):
            with patch("ebay_fetch.time.sleep"):  # skip actual sleep
                result = ebay_fetch.fetch_item("123", "fake-token", ebay_fetch.PRODUCTION_BASE, retries=2)
        assert result["title"] == "Retry OK"

    def test_server_error_returns_none(self, capsys):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            result = ebay_fetch.fetch_item("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert result is None

    # ── BUI-299: network-exception guard ──────────────────────────────────

    def test_network_error_returns_none(self, capsys):
        """A transient ConnectionError must fail this single item, not crash
        the whole run — mirrors search_by_keyword's RequestException handling.

        BUI-323: the network-exception branch now retries with backoff (see
        TestFetchItemWithStatus for the dedicated retry-budget assertions),
        so every attempt here raises the same ConnectionError and time.sleep
        must be mocked or this test would really sleep ~3s."""
        with patch(
            "ebay_fetch.requests.get",
            side_effect=requests.exceptions.ConnectionError("no route to host"),
        ):
            with patch("ebay_fetch.time.sleep"):
                result = ebay_fetch.fetch_item("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert result is None
        assert "Network error" in capsys.readouterr().err

    def test_timeout_returns_none(self, capsys):
        """A Timeout is also a RequestException subclass and must be caught too."""
        with patch(
            "ebay_fetch.requests.get",
            side_effect=requests.exceptions.Timeout("read timed out"),
        ):
            with patch("ebay_fetch.time.sleep"):
                result = ebay_fetch.fetch_item("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert result is None
        assert "Network error" in capsys.readouterr().err

    def test_malformed_200_body_returns_none(self, capsys):
        """A 200 response with a non-JSON body (truncated proxy response, WAF
        interstitial served with 200) must fail this item, not crash the run —
        mirrors get_item_aspects()'s existing resp.json() guard."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.side_effect = ValueError("Expecting value: line 1 column 1")

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            result = ebay_fetch.fetch_item("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert result is None
        assert "Malformed response" in capsys.readouterr().err


class TestFetchItemWithStatus:
    """BUI-310: fetch_item_with_status() surfaces the HTTP status alongside
    the data, so callers can distinguish 401 (token expired) from other
    failures. fetch_item() must keep returning bare data-or-None on top of it."""

    def test_success_returns_data_and_200(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"itemId": "v1|123|0", "title": "Test"}

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            data, status = ebay_fetch.fetch_item_with_status("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert data["title"] == "Test"
        assert status == 200

    def test_401_returns_none_and_401(self, capsys):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized"

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            data, status = ebay_fetch.fetch_item_with_status("999", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert data is None
        assert status == 401

    def test_404_returns_none_and_404(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 404

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            data, status = ebay_fetch.fetch_item_with_status("999", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert data is None
        assert status == 404

    def test_other_4xx_returns_none_and_that_status(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "Forbidden"

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            data, status = ebay_fetch.fetch_item_with_status("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert data is None
        assert status == 403

    def test_server_error_returns_none_and_status(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            data, status = ebay_fetch.fetch_item_with_status("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert data is None
        assert status == 500

    def test_network_error_returns_none_and_none_status(self):
        """No HTTP response at all → status is None, distinguishing it from
        any real HTTP status code."""
        with patch(
            "ebay_fetch.requests.get",
            side_effect=requests.exceptions.ConnectionError("no route to host"),
        ):
            with patch("ebay_fetch.time.sleep"):
                data, status = ebay_fetch.fetch_item_with_status(
                    "123", "fake-token", ebay_fetch.PRODUCTION_BASE
                )
        assert data is None
        assert status is None

    # ── BUI-323: network errors now honor the retries budget with backoff ────

    def test_network_error_retries_with_backoff_before_succeeding(self):
        """BUI-310 fixed this branch to `return None, None` immediately on the
        very first RequestException — spending none of the retry budget a 429
        gets. BUI-323 fixes that drift: a network error must now be retried
        with the same exponential backoff as get_token(), not returned
        immediately. Proven here by recovering on the second attempt."""
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"itemId": "v1|123|0", "title": "Recovered"}

        with patch(
            "ebay_fetch.requests.get",
            side_effect=[requests.exceptions.ConnectionError("timeout"), ok],
        ) as mock_get:
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                data, status = ebay_fetch.fetch_item_with_status(
                    "123", "fake-token", ebay_fetch.PRODUCTION_BASE
                )
        assert data["title"] == "Recovered"
        assert status == 200
        assert mock_get.call_count == 2
        # Must have slept before retrying (exponential backoff: 2^0 = 1s) —
        # proof the retry budget was actually spent, not skipped.
        mock_sleep.assert_called_once_with(1)

    def test_network_error_exhausts_full_retry_budget(self):
        """Every attempt raising a network error must consume the full
        `retries` budget (with backoff between each) before giving up —
        not return on the first exception as the pre-BUI-323 code did."""
        with patch(
            "ebay_fetch.requests.get",
            side_effect=requests.exceptions.ConnectionError("no route to host"),
        ) as mock_get:
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                data, status = ebay_fetch.fetch_item_with_status(
                    "123", "fake-token", ebay_fetch.PRODUCTION_BASE, retries=3,
                )
        assert data is None
        assert status is None
        assert mock_get.call_count == 3
        # 2 backoff sleeps between 3 attempts (1s, 2s) — the same shape as
        # get_token's network-error retry.
        assert mock_sleep.call_args_list == [((1,),), ((2,),)]

    def test_malformed_200_body_returns_none_and_200(self):
        """A 200 with a non-JSON body reports status 200 (the response WAS a
        200) with data None — the status half must not be swallowed."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.side_effect = ValueError("Expecting value: line 1 column 1")

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            data, status = ebay_fetch.fetch_item_with_status("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert data is None
        assert status == 200

    def test_exhausted_429_retries_returns_none_and_429(self):
        """When every attempt is rate-limited, the retries-exhausted fallthrough
        must report status 429 (not None or 200) so a caller can tell a
        rate-limit exhaustion apart from a network error or a success."""
        rate_limited = MagicMock()
        rate_limited.status_code = 429

        with patch("ebay_fetch.requests.get", return_value=rate_limited):
            with patch("ebay_fetch.time.sleep"):  # skip real backoff
                data, status = ebay_fetch.fetch_item_with_status(
                    "123", "fake-token", ebay_fetch.PRODUCTION_BASE, retries=2,
                )
        assert data is None
        assert status == 429

    def test_fetch_item_wrapper_discards_status_on_401(self):
        """fetch_item() must keep its historical None-on-failure contract even
        for a 401 — existing callers that only check `if data is None` must
        keep working unchanged."""
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized"

        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            result = ebay_fetch.fetch_item("123", "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert result is None


class TestGetToken:
    def test_uses_cached_token(self, tmp_path, monkeypatch):
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text(json.dumps({
            "access_token": "cached-token",
            "expires_at": time.time() + 3600,
        }))
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)
        token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)
        assert token == "cached-token"

    def test_refreshes_expired_cache(self, tmp_path, monkeypatch):
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text(json.dumps({
            "access_token": "old-token",
            "expires_at": time.time() - 100,
        }))
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "new-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)
        assert token == "new-token"

    def test_force_refresh_bypasses_a_still_valid_cache(self, tmp_path, monkeypatch):
        """BUI-310: force_refresh=True must fetch a new token even when the
        cached one is nowhere near its TTL — used by grade_photos.py's
        401-retry, which can't assume a 401 is caused by natural cache
        expiry (server-side revocation, clock skew)."""
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text(json.dumps({
            "access_token": "still-cached-but-rejected-token",
            "expires_at": time.time() + 3600,  # far from expiry
        }))
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "genuinely-new-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE, force_refresh=True)
        assert token == "genuinely-new-token"

    def test_auth_failure_exits(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized"

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            with pytest.raises(SystemExit):
                ebay_fetch.get_token("bad-id", "bad-secret", ebay_fetch.PRODUCTION_BASE)

    # ── BUI-184 Item 1: get_token retry + 429 handling ───────────────────────

    def test_429_retries_then_succeeds(self, tmp_path, monkeypatch):
        """A transient 429 on the token POST must NOT kill the run.
        The retry loop should back off and return the token on the next attempt."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        rate_limited = MagicMock()
        rate_limited.status_code = 429

        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"access_token": "retried-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", side_effect=[rate_limited, ok]):
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "retried-token"
        # Must have slept before retrying (exponential backoff: 2^0 = 1s)
        mock_sleep.assert_called_once_with(1)

    def test_5xx_retries_then_succeeds(self, tmp_path, monkeypatch):
        """A transient 503 on the token POST must also be retried."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        server_error = MagicMock()
        server_error.status_code = 503

        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"access_token": "recovered-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", side_effect=[server_error, ok]):
            with patch("ebay_fetch.time.sleep"):
                token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "recovered-token"

    def test_exhausted_retries_exits(self, tmp_path, monkeypatch):
        """If every attempt is rate-limited, sys.exit(1) after the budget is exhausted."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        rate_limited = MagicMock()
        rate_limited.status_code = 429

        # 3 retries → 3 rate-limited responses
        with patch("ebay_fetch.requests.post", return_value=rate_limited):
            with patch("ebay_fetch.time.sleep"):
                with pytest.raises(SystemExit):
                    ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

    def test_non_retryable_4xx_exits_immediately(self, tmp_path, monkeypatch):
        """A 401 is not retryable; must exit after the first attempt (no backoff sleep)."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        unauthorized = MagicMock()
        unauthorized.status_code = 401

        with patch("ebay_fetch.requests.post", return_value=unauthorized) as mock_post:
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                with pytest.raises(SystemExit):
                    ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        # Called once only — no retry on non-retryable 4xx
        assert mock_post.call_count == 1
        mock_sleep.assert_not_called()

    # ── BUI-299: network-exception guard on the token POST ───────────────────

    def test_network_error_retries_then_succeeds(self, tmp_path, monkeypatch):
        """A transient ConnectionError on the token POST must be retried with
        backoff, not crash the run — same budget as the 429/5xx branches."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"access_token": "network-recovered-token", "expires_in": 7200}

        with patch(
            "ebay_fetch.requests.post",
            side_effect=[requests.exceptions.ConnectionError("timeout"), ok],
        ):
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "network-recovered-token"
        mock_sleep.assert_called_once_with(1)

    def test_network_error_exhausted_retries_exits(self, tmp_path, monkeypatch, capsys):
        """If every attempt hits a network error, exit cleanly (sys.exit) instead
        of propagating an unhandled RequestException."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        with patch(
            "ebay_fetch.requests.post",
            side_effect=requests.exceptions.ConnectionError("no route to host"),
        ):
            with patch("ebay_fetch.time.sleep"):
                with pytest.raises(SystemExit):
                    ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert "Network error" in capsys.readouterr().err

    # ── BUI-299: malformed token cache treated as a cache miss ───────────────

    def test_invalid_json_cache_is_cache_miss(self, tmp_path, monkeypatch):
        """Syntactically invalid JSON (the original JSONDecodeError case the
        narrower except used to cover) must still be treated as a cache miss
        after broadening to a bare `except Exception`."""
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text("{not valid json")
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "recovered-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "recovered-token"

    def test_cache_missing_access_token_key_is_cache_miss(self, tmp_path, monkeypatch):
        """A fresh (unexpired) cache dict missing 'access_token' (the original
        KeyError case) must still be treated as a cache miss."""
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text(json.dumps({"expires_at": time.time() + 3600}))
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "recovered-token-2", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "recovered-token-2"

    def test_malformed_cache_non_numeric_expires_at_is_cache_miss(self, tmp_path, monkeypatch):
        """Valid JSON but wrong shape (expires_at not a number) previously raised
        TypeError comparing it to time.time(); must now be treated as a miss."""
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text(json.dumps({
            "access_token": "stale-token",
            "expires_at": "not-a-number",
        }))
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "fresh-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "fresh-token"

    def test_malformed_cache_non_dict_json_is_cache_miss(self, tmp_path, monkeypatch):
        """Valid JSON that isn't an object (e.g. a list) previously raised
        AttributeError on cache.get(); must now be treated as a miss."""
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text(json.dumps(["not", "a", "dict"]))
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "fresh-token-2", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "fresh-token-2"

    # ── BUI-299: malformed 200 token response body ────────────────────────────

    def test_malformed_200_body_exits_cleanly(self, tmp_path, monkeypatch, capsys):
        """A 200 response with a non-JSON body must exit cleanly (sys.exit),
        not propagate an unhandled JSONDecodeError and kill the whole run."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.side_effect = ValueError("Expecting value: line 1 column 1")

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            with pytest.raises(SystemExit):
                ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert "Malformed token response" in capsys.readouterr().err

    def test_200_body_missing_access_token_exits_cleanly(self, tmp_path, monkeypatch, capsys):
        """A 200 response whose JSON body is missing 'access_token' must exit
        cleanly instead of propagating an unhandled KeyError."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"expires_in": 7200}  # no access_token

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            with pytest.raises(SystemExit):
                ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert "Malformed token response" in capsys.readouterr().err

    # ── BUI-299: cache-write failure must not discard a live token ───────────

    def test_cache_write_failure_does_not_lose_token(self, tmp_path, monkeypatch, capsys):
        """An OSError writing the token cache (disk full, permission denied, ...)
        must not discard a token already obtained from eBay — best-effort write."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "live-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            with patch("ebay_fetch.os.open", side_effect=OSError("disk full")):
                token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "live-token"
        assert "could not write token cache" in capsys.readouterr().err

    # ── BUI-312: token-cache write is atomic (tmp + replace) ─────────────────

    def test_cache_write_is_atomic_tmp_then_replace(self, tmp_path, monkeypatch):
        """The cache write must go through a tmp file + atomic replace (mirrors
        _aspects_cache_put's tmp→rename idiom), not an in-place truncating
        write: the final file holds the new token and no tmp file is left
        behind after a clean write."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)
        cache_file = tmp_path / "token_cache_production.json"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "atomic-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "atomic-token"
        assert json.loads(cache_file.read_text())["access_token"] == "atomic-token"
        assert _leftover_tmp_files(cache_file) == []

    def test_crash_before_replace_leaves_old_cache_intact(self, tmp_path, monkeypatch, capsys):
        """If the process is interrupted after the tmp file is written but
        before the atomic replace lands (simulated by making Path.replace
        raise), the previously-cached token on disk must be untouched — not a
        half-written new file — while the live token from this call is still
        returned (best-effort write, BUI-299)."""
        monkeypatch.setattr(ebay_fetch, "CONFIG_DIR", tmp_path)
        cache_file = tmp_path / "token_cache_production.json"
        cache_file.write_text(json.dumps({
            "access_token": "old-cached-token",
            "expires_at": time.time() - 100,  # expired -> forces the refresh path
        }))

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "new-live-token", "expires_in": 7200}

        with patch("ebay_fetch.requests.post", return_value=mock_resp):
            with patch.object(ebay_fetch.Path, "replace", side_effect=OSError("crash before rename")):
                token = ebay_fetch.get_token("id", "secret", ebay_fetch.PRODUCTION_BASE)

        assert token == "new-live-token"
        assert json.loads(cache_file.read_text())["access_token"] == "old-cached-token"
        assert "could not write token cache" in capsys.readouterr().err

    # ── BUI-184 Item 2: null title in parse_item_summary ─────────────────────

    def test_null_title_becomes_empty_string(self):
        """Browse API can return 'title': null; parse_item_summary must coerce it to ''
        so downstream .lower() calls never raise AttributeError."""
        item = {
            "itemId": "v1|999|0",
            "title": None,  # explicit null from the API
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": "10.00", "currency": "USD"},
            "itemEndDate": "2026-06-01T12:00:00.000Z",
            "itemWebUrl": "https://www.ebay.com/itm/999",
            "seller": {"username": "testseller"},
        }
        parsed = ebay_fetch.parse_item_summary(item)
        # title must be a string, never None
        assert parsed["title"] == ""
        assert isinstance(parsed["title"], str)
        # .lower() must not raise
        _ = parsed["title"].lower()


class TestSearchByKeyword:
    """Unit tests for search_by_keyword() — all network calls mocked."""

    # ── helpers ──────────────────────────────────────────────────────────────

    def _make_item(self, item_id, title="Comic Book"):
        """Minimal itemSummary dict accepted by parse_item_summary()."""
        return {
            "itemId": f"v1|{item_id}|0",
            "title": title,
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": "10.00", "currency": "USD"},
            "itemEndDate": "2026-12-01T00:00:00.000Z",
            "itemWebUrl": f"https://www.ebay.com/itm/{item_id}",
            "seller": {"username": "testseller"},
        }

    def _make_resp(self, items, total=None):
        """Build a MagicMock response whose .json() returns {itemSummaries, total}."""
        if total is None:
            total = len(items)
        mock = MagicMock()
        mock.status_code = 200
        mock.json.return_value = {"itemSummaries": items, "total": total}
        return mock

    # ── encoding tests ───────────────────────────────────────────────────────

    def test_hash_encoded_as_percent23(self):
        """'#' in keyword must be encoded to '%23' so it isn't silently dropped
        as a URL fragment separator."""
        mock_resp = self._make_resp([])
        with patch("ebay_fetch.requests.get", return_value=mock_resp) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "Amazing Spider-Man #129", "tok", ebay_fetch.PRODUCTION_BASE
                )
        params = mock_get.call_args[1]["params"]
        assert "%23" in params, f"Expected %23 in params, got: {params}"
        assert "q=" in params
        # The issue number must survive encoding (not truncated at '#')
        assert "129" in params

    def test_spaces_encoded(self):
        """Spaces in keyword must be percent-encoded, not left raw."""
        mock_resp = self._make_resp([])
        with patch("ebay_fetch.requests.get", return_value=mock_resp) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "Amazing Spider-Man", "tok", ebay_fetch.PRODUCTION_BASE
                )
        params = mock_get.call_args[1]["params"]
        # quote(safe="") encodes spaces as %20
        assert "%20" in params, f"Expected %20 in params, got: {params}"

    def test_buying_options_braces_are_literal(self):
        """The buyingOptions:{...} braces must reach eBay unencoded."""
        mock_resp = self._make_resp([])
        with patch("ebay_fetch.requests.get", return_value=mock_resp) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE
                )
        params = mock_get.call_args[1]["params"]
        assert "buyingOptions:{" in params, (
            f"Expected literal 'buyingOptions:{{' in params, got: {params}"
        )

    # ── filter content tests ─────────────────────────────────────────────────

    def test_default_filter_includes_auction_and_fixed_price(self):
        """Default buying_options must be AUCTION|FIXED_PRICE (NOT auction-only)."""
        mock_resp = self._make_resp([])
        with patch("ebay_fetch.requests.get", return_value=mock_resp) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE
                )
        params = mock_get.call_args[1]["params"]
        assert "AUCTION|FIXED_PRICE" in params, (
            f"Expected AUCTION|FIXED_PRICE in params, got: {params}"
        )

    def test_custom_buying_options(self):
        """Caller can override buying_options to AUCTION-only."""
        mock_resp = self._make_resp([])
        with patch("ebay_fetch.requests.get", return_value=mock_resp) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE,
                    buying_options="AUCTION",
                )
        params = mock_get.call_args[1]["params"]
        assert "buyingOptions:{AUCTION}" in params
        assert "FIXED_PRICE" not in params

    def test_marketplace_header_set(self):
        """X-EBAY-C-MARKETPLACE-ID must be EBAY_US."""
        mock_resp = self._make_resp([])
        with patch("ebay_fetch.requests.get", return_value=mock_resp) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "spider-man", "mytoken", ebay_fetch.PRODUCTION_BASE
                )
        headers = mock_get.call_args[1]["headers"]
        assert headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
        assert headers["Authorization"] == "Bearer mytoken"

    # ── pagination / max_results tests ───────────────────────────────────────

    def test_pagination_stops_at_max_results(self):
        """Pagination must stop once max_results accumulated items are collected."""
        # 3 pages × 200 items = 600 total; max_results=500 → expect exactly 500 returned
        # and exactly 3 calls (offsets 0, 200, 400).
        items_batch = [self._make_item(i) for i in range(200)]
        resps = [
            self._make_resp(items_batch, total=600),  # page 1: offset 0
            self._make_resp(items_batch, total=600),  # page 2: offset 200
            self._make_resp(items_batch, total=600),  # page 3: offset 400 → offset becomes 600 >= 500
        ]
        with patch("ebay_fetch.requests.get", side_effect=resps) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE, max_results=500
                )
        assert len(results) == 500
        assert mock_get.call_count == 3

    def test_pagination_stops_when_total_exhausted(self):
        """If the API reports fewer results than max_results, stop naturally."""
        items = [self._make_item(i) for i in range(5)]
        mock_resp = self._make_resp(items, total=5)
        with patch("ebay_fetch.requests.get", return_value=mock_resp) as mock_get:
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE, max_results=500
                )
        assert len(results) == 5
        assert mock_get.call_count == 1

    # ── empty result ─────────────────────────────────────────────────────────

    def test_empty_result_handled_gracefully(self):
        """An empty itemSummaries list must return [] without error."""
        mock_resp = self._make_resp([])
        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "nonexistent xzxzxz", "tok", ebay_fetch.PRODUCTION_BASE
                )
        assert results == []

    # ── sleep tests ───────────────────────────────────────────────────────────

    def test_sleep_called_after_each_page(self):
        """time.sleep(2) must be called after every successful page fetch."""
        pages = [
            self._make_resp([self._make_item(i) for i in range(200)], total=400),
            self._make_resp([self._make_item(i) for i in range(200, 400)], total=400),
        ]
        with patch("ebay_fetch.requests.get", side_effect=pages):
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE, max_results=1000
                )
        # 2 pages → 2 sleeps
        assert mock_sleep.call_count == 2
        mock_sleep.assert_called_with(2)

    def test_sleep_is_always_2_seconds(self):
        """The per-page sleep must be exactly 2 s (not the backoff sleep)."""
        mock_resp = self._make_resp([self._make_item(1)], total=1)
        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                ebay_fetch.search_by_keyword(
                    "x-men", "tok", ebay_fetch.PRODUCTION_BASE
                )
        # Only one page — sleep(2) called once, never sleep(1) or sleep(4) (backoff)
        mock_sleep.assert_called_once_with(2)

    # ── return shape tests ────────────────────────────────────────────────────

    def test_returns_parsed_dicts_with_seller(self):
        """Returned dicts must be from parse_item_summary(), including seller field."""
        item = self._make_item(12345, title="Amazing Spider-Man #1")
        mock_resp = self._make_resp([item], total=1)
        with patch("ebay_fetch.requests.get", return_value=mock_resp):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE
                )
        assert len(results) == 1
        r = results[0]
        assert r["item_id"] == "12345"
        assert r["title"] == "Amazing Spider-Man #1"
        assert r["seller"] == "testseller"
        assert "listing_url" in r
        assert "current_price" in r

    # ── error / retry tests ───────────────────────────────────────────────────

    def test_429_retried_then_succeeds(self):
        """A 429 on the first attempt must be retried; result returned on success."""
        rate_limited = MagicMock()
        rate_limited.status_code = 429

        ok = self._make_resp([self._make_item(1)], total=1)

        with patch("ebay_fetch.requests.get", side_effect=[rate_limited, ok]):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE, retries=2
                )
        assert len(results) == 1

    def test_http_error_returns_partial_results(self, capsys):
        """A non-retryable error mid-pagination returns items collected so far."""
        # Page 1 succeeds, page 2 fails → should return page 1's items
        page1 = self._make_resp([self._make_item(i) for i in range(5)], total=10)
        page2_err = MagicMock()
        page2_err.status_code = 500
        page2_err.text = "Internal Server Error"

        with patch("ebay_fetch.requests.get", side_effect=[page1, page2_err]):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE
                )
        # Returns the 5 items from page 1
        assert len(results) == 5
        assert "Error searching by keyword" in capsys.readouterr().err

    def test_network_error_on_second_page_returns_first_page(self, capsys):
        """ConnectionError mid-pagination returns whatever was collected so far without raising."""
        page1 = self._make_resp([self._make_item(i) for i in range(5)], total=10)

        with patch(
            "ebay_fetch.requests.get",
            side_effect=[page1, requests.exceptions.ConnectionError("timeout")],
        ):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE
                )
        assert len(results) == 5
        assert "Network error" in capsys.readouterr().err

    def test_network_error_on_first_page_returns_empty(self, capsys):
        """ConnectionError on the very first page returns [] without raising."""
        with patch(
            "ebay_fetch.requests.get",
            side_effect=requests.exceptions.ConnectionError("no route to host"),
        ):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE
                )
        assert results == []
        assert "Network error" in capsys.readouterr().err

    # ── on_error hook (BUI-971) ──────────────────────────────────────────

    def test_on_error_called_once_with_the_http_message(self, capsys):
        """A non-200 status invokes `on_error` with the same one-line message
        it prints — the hook a caller that only sees a COUNT needs to tell a
        failed search from an empty one."""
        err_resp = MagicMock()
        err_resp.status_code = 401
        err_resp.text = "Invalid access token"
        seen = []
        with patch("ebay_fetch.requests.get", return_value=err_resp):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE,
                    on_error=seen.append,
                )
        assert results == []
        assert len(seen) == 1
        assert "HTTP 401" in seen[0]
        assert "Invalid access token" in seen[0]
        # Still printed to stderr as before — the hook adds a channel, it
        # does not replace the existing one.
        assert "HTTP 401" in capsys.readouterr().err

    def test_on_error_called_once_on_a_transport_error(self):
        seen = []
        with patch(
            "ebay_fetch.requests.get",
            side_effect=requests.exceptions.ConnectionError("no route to host"),
        ):
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE,
                    on_error=seen.append,
                )
        assert len(seen) == 1
        assert "Network error" in seen[0]

    def test_on_error_called_once_when_the_rate_limit_outlasts_retries(self):
        """A 429 that never lets up ends as RetryExhausted → the non-200
        branch → exactly one `on_error` call, not one per attempt."""
        rate_limited = MagicMock()
        rate_limited.status_code = 429
        rate_limited.text = "Too Many Requests"
        seen = []
        with patch("ebay_fetch.requests.get", return_value=rate_limited):
            with patch("ebay_fetch.time.sleep"):
                ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE,
                    retries=2, on_error=seen.append,
                )
        assert len(seen) == 1
        assert "HTTP 429" in seen[0]

    def test_on_error_not_called_on_a_clean_empty_search(self):
        """A search that runs fine and matches nothing is not an error —
        this is the distinction the whole hook exists to draw."""
        seen = []
        with patch("ebay_fetch.requests.get", return_value=self._make_resp([])):
            with patch("ebay_fetch.time.sleep"):
                results = ebay_fetch.search_by_keyword(
                    "spider-man", "tok", ebay_fetch.PRODUCTION_BASE,
                    on_error=seen.append,
                )
        assert results == []
        assert seen == []


class TestActiveAsks:
    """BUI-954: the active-ask ceiling — `search_active_asks` and its
    identity filter `_title_matches_ask_identity`, all network mocked."""

    # ── usd_price ─────────────────────────────────────────

    def test_price_parses_usd(self):
        assert ebay_fetch.usd_price(
            {"current_price": "$1,495.00"}
        ) == 1495.00

    def test_price_rejects_non_usd(self):
        """A non-USD price (GBP 25.00, no leading '$') is never counted —
        no FX conversion, and a display-only ceiling must not blend
        currencies (same posture as BUI-675's raw-comp currency gate)."""
        assert ebay_fetch.usd_price(
            {"current_price": "GBP 25.00"}
        ) is None

    def test_price_rejects_missing_or_unparseable(self):
        assert ebay_fetch.usd_price({}) is None
        assert ebay_fetch.usd_price(
            {"current_price": "$not-a-number"}
        ) is None

    # ── _title_matches_ask_identity ─────────────────────────────────────

    def test_raw_target_drops_slab_ask(self):
        """A raw refused row must never count a slab ask, whatever its
        grade — the two are different markets."""
        assert not ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 CGC 4.5",
            grade=4.5, certifier=None, label=None,
        )

    def test_raw_target_matches_same_grade_raw_ask(self):
        assert ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 VG/FN 4.5 Kingpin",
            grade=4.5, certifier=None, label=None,
        )

    def test_raw_target_drops_wrong_grade(self):
        assert not ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 6.0 Kingpin",
            grade=4.5, certifier=None, label=None,
        )

    def test_raw_target_drops_title_with_no_readable_grade(self):
        """No numeric grade in the title at all — dropped rather than
        guessed at (conservative-by-design, see the function's docstring)."""
        assert not ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 Kingpin app",
            grade=4.5, certifier=None, label=None,
        )

    def test_certified_target_matches_same_certifier_label_grade(self):
        assert ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 CGC 4.5 Signature Series",
            grade=4.5, certifier="cgc", label="signature_series",
        )

    def test_certified_target_drops_wrong_grade(self):
        """The ticket's own example: a CGC 4.5 row must never count a CGC
        6.0 ask."""
        assert not ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 CGC 6.0 Signature Series",
            grade=4.5, certifier="cgc", label="signature_series",
        )

    def test_certified_target_drops_wrong_certifier(self):
        assert not ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 CBCS 4.5 Signature Series",
            grade=4.5, certifier="cgc", label="signature_series",
        )

    def test_certified_target_drops_wrong_label(self):
        assert not ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 CGC 4.5",  # plain Universal label
            grade=4.5, certifier="cgc", label="signature_series",
        )

    def test_certified_target_drops_raw_ask(self):
        assert not ebay_fetch._title_matches_ask_identity(
            "Amazing Spider-Man #50 4.5 Kingpin",
            grade=4.5, certifier="cgc", label="universal",
        )

    # ── search_active_asks ───────────────────────────────────────────────

    def _item(self, title, price):
        return {"title": title, "current_price": price}

    def test_returns_lowest_ask_and_count_among_matches(self):
        items = [
            self._item("Amazing Spider-Man #50 CGC 4.5 Signature Series", "$1,495.00"),
            self._item("Amazing Spider-Man #50 CGC 4.5 Signature Series", "$1,600.00"),
            # wrong grade — excluded from both low and n
            self._item("Amazing Spider-Man #50 CGC 6.0 Signature Series", "$500.00"),
        ]
        with patch("ebay_fetch.search_by_keyword", return_value=items):
            result = ebay_fetch.search_active_asks(
                "Amazing Spider-Man #50", "tok", ebay_fetch.PRODUCTION_BASE,
                grade=4.5, certifier="cgc", label="signature_series",
            )
        assert result == {"low": 1495.00, "n": 2}

    def test_no_matches_returns_zero_n_and_none_low(self):
        items = [
            self._item("Amazing Spider-Man #50 CGC 6.0 Signature Series", "$500.00"),
        ]
        with patch("ebay_fetch.search_by_keyword", return_value=items):
            result = ebay_fetch.search_active_asks(
                "Amazing Spider-Man #50", "tok", ebay_fetch.PRODUCTION_BASE,
                grade=4.5, certifier="cgc", label="signature_series",
            )
        assert result == {"low": None, "n": 0}

    def test_raw_search_excludes_slab_asks_from_the_ceiling(self):
        items = [
            self._item("Amazing Spider-Man #50 4.5 Kingpin", "$650.00"),
            self._item("Amazing Spider-Man #50 CGC 4.5 Signature Series", "$1,495.00"),
        ]
        with patch("ebay_fetch.search_by_keyword", return_value=items):
            result = ebay_fetch.search_active_asks(
                "Amazing Spider-Man #50", "tok", ebay_fetch.PRODUCTION_BASE,
                grade=4.5,
            )
        assert result == {"low": 650.00, "n": 1}

    def test_forwards_fixed_price_buying_option_and_max_results(self):
        with patch("ebay_fetch.search_by_keyword", return_value=[]) as mock_search:
            ebay_fetch.search_active_asks(
                "Amazing Spider-Man #50", "tok", ebay_fetch.PRODUCTION_BASE,
                grade=4.5, max_results=25,
            )
        _, kwargs = mock_search.call_args
        assert kwargs["buying_options"] == "FIXED_PRICE"
        assert kwargs["max_results"] == 25

    # ── errored search vs genuine zero (BUI-971) ────────────────────────

    def test_browse_http_error_returns_an_error_key_and_never_n_zero(
            self, capsys):
        """The ticket's core invariant: a Browse HTTP failure must NOT come
        back looking like a book with no live asks. `n` is null (not 0) so
        even a consumer that ignores the `error` key cannot misread it."""
        err_resp = MagicMock()
        err_resp.status_code = 401
        err_resp.text = "Invalid access token"
        with patch("ebay_fetch.requests.get", return_value=err_resp):
            with patch("ebay_fetch.time.sleep"):
                result = ebay_fetch.search_active_asks(
                    "Amazing Spider-Man #50", "bad-token",
                    ebay_fetch.PRODUCTION_BASE, grade=4.5,
                )
        assert result["n"] is None
        assert result["low"] is None
        assert "HTTP 401" in result["error"]
        assert result != {"low": None, "n": 0}
        assert "HTTP 401" in capsys.readouterr().err

    def test_transport_error_returns_an_error_key(self):
        with patch(
            "ebay_fetch.requests.get",
            side_effect=requests.exceptions.ConnectionError("no route to host"),
        ):
            with patch("ebay_fetch.time.sleep"):
                result = ebay_fetch.search_active_asks(
                    "Amazing Spider-Man #50", "tok",
                    ebay_fetch.PRODUCTION_BASE, grade=4.5,
                )
        assert result["n"] is None
        assert "Network error" in result["error"]

    def test_a_genuine_zero_carries_no_error_key(self):
        """A search that ran fine and matched nothing keeps the pre-BUI-971
        shape exactly — `{"low": None, "n": 0}`, no `error` key — so it
        still reads as 'nothing to show' and stays silent downstream."""
        with patch("ebay_fetch.search_by_keyword", return_value=[]):
            result = ebay_fetch.search_active_asks(
                "Amazing Spider-Man #50", "tok", ebay_fetch.PRODUCTION_BASE,
                grade=4.5,
            )
        assert result == {"low": None, "n": 0}
        assert "error" not in result

    def test_a_partial_page_before_an_error_still_reports_the_error(self):
        """An error on page 2 leaves page 1's items in hand. Reporting their
        count as if the search completed would understate the market — the
        count is the whole output, so any failure invalidates it."""
        page1_items = [
            {"itemId": "v1|1|0", "title": "Amazing Spider-Man #50 4.5 Kingpin",
             "buyingOptions": ["FIXED_PRICE"],
             "price": {"value": "650.00", "currency": "USD"},
             "itemWebUrl": "https://www.ebay.com/itm/1",
             "seller": {"username": "s"}},
        ]
        page1 = MagicMock()
        page1.status_code = 200
        page1.json.return_value = {"itemSummaries": page1_items, "total": 400}
        page2_err = MagicMock()
        page2_err.status_code = 500
        page2_err.text = "Internal Server Error"
        with patch("ebay_fetch.requests.get", side_effect=[page1, page2_err]):
            with patch("ebay_fetch.time.sleep"):
                result = ebay_fetch.search_active_asks(
                    "Amazing Spider-Man #50", "tok",
                    ebay_fetch.PRODUCTION_BASE, grade=4.5, max_results=400,
                )
        assert result["n"] is None
        assert result["low"] is None
        assert "HTTP 500" in result["error"]

    # ── main()'s --active-asks wiring ────────────────────────────────────

    def test_main_default_cap_is_one_full_browse_page(self):
        """The Browse page is 200 items and best-match order puts the graded
        listings anywhere in it. A 50-item default truncated the page before
        them: FF #93 at 6.0 found 0 asks at 50 and 5 at 200 (2026-09-22)."""
        with patch("ebay_fetch.load_config",
                   return_value=("id", "secret", ebay_fetch.PRODUCTION_BASE)):
            with patch("ebay_fetch.get_token", return_value="tok"):
                with patch("ebay_fetch.search_active_asks",
                           return_value={"low": None, "n": 0}) as mock_search:
                    ebay_fetch.main(["--active-asks", "Fantastic Four #93",
                                     "--grade", "6.0"])
        assert mock_search.call_args.kwargs["max_results"] == 200

    def test_main_requires_grade_with_active_asks(self, capsys):
        with pytest.raises(SystemExit) as exc:
            ebay_fetch.main(["--active-asks", "Amazing Spider-Man #50"])
        assert exc.value.code == 2
        assert "--grade" in capsys.readouterr().err

    def test_main_prints_json_and_never_touches_positional_items(self, capsys):
        with patch("ebay_fetch.load_config",
                   return_value=("id", "secret", ebay_fetch.PRODUCTION_BASE)):
            with patch("ebay_fetch.get_token", return_value="tok"):
                with patch(
                    "ebay_fetch.search_active_asks",
                    return_value={"low": 1495.0, "n": 3},
                ) as mock_search:
                    ebay_fetch.main([
                        "--active-asks", "Amazing Spider-Man #50",
                        "--grade", "4.5", "--certifier", "cgc",
                        "--label", "signature_series",
                    ])
        out = json.loads(capsys.readouterr().out)
        assert out == {"low": 1495.0, "n": 3}
        _, kwargs = mock_search.call_args
        assert kwargs["grade"] == 4.5
        assert kwargs["certifier"] == "cgc"
        assert kwargs["label"] == "signature_series"

    def test_main_prints_the_error_json_and_still_exits_zero(self, capsys):
        """The JSON is the whole contract (BUI-971): the error travels in the
        payload, not the exit code, so `_fetch_active_asks` can name WHICH
        failure it was instead of collapsing it into its generic 'exit N'
        branch."""
        with patch("ebay_fetch.load_config",
                   return_value=("id", "secret", ebay_fetch.PRODUCTION_BASE)):
            with patch("ebay_fetch.get_token", return_value="tok"):
                with patch(
                    "ebay_fetch.search_active_asks",
                    return_value={"low": None, "n": None,
                                  "error": "Error searching by keyword: "
                                           "HTTP 401: Invalid access token"},
                ):
                    ebay_fetch.main(["--active-asks", "Amazing Spider-Man #50",
                                     "--grade", "4.5"])
        out = json.loads(capsys.readouterr().out)
        assert out["n"] is None
        assert "HTTP 401" in out["error"]


# ============================================================
# Integration Tests — hit real eBay API
# ============================================================

# Skip integration tests if credentials aren't available
_has_credentials = ebay_fetch.CONFIG_FILE.exists() or (
    os.environ.get("EBAY_CLIENT_ID") and os.environ.get("EBAY_CLIENT_SECRET")
)
skip_integration = pytest.mark.skipif(
    not _has_credentials,
    reason="eBay credentials not configured",
)


# ─── BUI-539: recorded-fixture replacements for the live-item integration
# tests below. TestIntegrationFetch/TestIntegrationCLI pinned their assertions
# to live eBay item 298217294954, which — like every eBay listing — has since
# expired (404 as of BUI-539). The classes were never marked
# `@pytest.mark.integration` at the class level, so pyproject.toml's default
# `-m 'not integration'` gate never deselected them: only `skip_integration`
# (skipif no credentials) applied, which means CI (no credentials) skipped
# them and stayed green while every credentialed developer machine ran them
# live and failed against the dead ID. The parse/CLI-plumbing behavior these
# tests actually cared about doesn't need a live listing at all, so it's
# re-asserted here against a frozen recorded response — these run
# unconditionally (no marker, no credentials) and stay green forever.
# ────────────────────────────────────────────────────────────────────────────

_RECORDED_ITEM_ID = "298217294954"


def _recorded_auction_response():
    """A frozen snapshot of the Browse API getItem response eBay used to
    return for item 298217294954 (an Amazing Spider-Man #300 auction) before
    the listing expired. Shape mirrors TestParseItem's auction_response
    fixture above, which was modeled on the same real listing."""
    return {
        "itemId": f"v1|{_RECORDED_ITEM_ID}|0",
        "title": "AMAZING SPIDER-MAN # 300 - (NM-) -MCFARLANE-VENOM",
        "buyingOptions": ["AUCTION"],
        "currentBidPrice": {"value": "296.00", "currency": "USD"},
        "price": {"value": "500.00", "currency": "USD"},
        "bidCount": 35,
        "itemEndDate": "2026-04-19T19:23:00.000Z",
        "condition": "Like New",
        "conditionId": "2750",
        "localizedAspects": [
            {"name": "Series Title", "value": "Amazing Spider-Man"},
            {"name": "Issue Number", "value": "300"},
        ],
        "shortDescription": "First appearance of Venom",
        "itemWebUrl": f"https://www.ebay.com/itm/{_RECORDED_ITEM_ID}",
    }


class TestFetchAndParseFromRecordedFixture:
    """Offline replacement for TestIntegrationFetch::test_fetch_single_item /
    test_fetch_and_parse (BUI-539). Same fetch_item()/parse_item() assertions,
    against a recorded response instead of a live network call."""

    def _mock_get(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = _recorded_auction_response()
        return mock_resp

    def test_fetch_single_item(self):
        with patch("ebay_fetch.requests.get", return_value=self._mock_get()):
            data = ebay_fetch.fetch_item(_RECORDED_ITEM_ID, "fake-token", ebay_fetch.PRODUCTION_BASE)
        assert data is not None
        assert "title" in data
        assert "SPIDER-MAN" in data["title"].upper()

    def test_fetch_and_parse(self):
        with patch("ebay_fetch.requests.get", return_value=self._mock_get()):
            data = ebay_fetch.fetch_item(_RECORDED_ITEM_ID, "fake-token", ebay_fetch.PRODUCTION_BASE)
        parsed = ebay_fetch.parse_item(data)
        assert parsed["item_id"] == _RECORDED_ITEM_ID
        assert parsed["listing_type"] in ("Auction", "BIN")
        assert parsed["current_price"].startswith("$")
        assert parsed["grade"] is not None


class TestCLIPlumbingFromRecordedFixture:
    """Offline replacement for TestIntegrationCLI::test_table_output /
    test_json_output / test_url_input / test_fields_filter (BUI-539).

    Drives ebay_fetch.main() in-process rather than via subprocess, with
    load_config()/get_token()/requests.get() mocked, so the real argparse,
    JSON, table, and --fields code paths all run — deterministically, without
    a live listing or credentials.
    """

    def _run_main(self, argv, capsys):
        with patch(
            "ebay_fetch.load_config",
            return_value=("fake-id", "fake-secret", ebay_fetch.PRODUCTION_BASE),
        ):
            with patch("ebay_fetch.get_token", return_value="fake-token"):
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = _recorded_auction_response()
                with patch("ebay_fetch.requests.get", return_value=mock_resp):
                    ebay_fetch.main(argv)
        return capsys.readouterr()

    def test_table_output(self, capsys):
        captured = self._run_main([_RECORDED_ITEM_ID], capsys)
        assert "SPIDER-MAN" in captured.out.upper()
        assert _RECORDED_ITEM_ID in captured.out

    def test_identify_output(self, capsys):
        """BUI-900: --identify prints the /comic:identify markdown table from
        one fetch — the row links the listing, series/issue come from
        comic_identity, and the Ends cell is relative to --now."""
        captured = self._run_main(
            ["--identify", "--now", "2020-01-01T00:00:00Z", _RECORDED_ITEM_ID], capsys
        )
        lines = captured.out.strip().splitlines()
        assert lines[0] == "| " + " | ".join(ebay_fetch.IDENTIFY_COLUMNS) + " |"
        assert lines[1] == "|" + "---|" * len(ebay_fetch.IDENTIFY_COLUMNS)
        assert lines[2].startswith(f"| [1](https://www.ebay.com/itm/{_RECORDED_ITEM_ID}) | ")
        cells = [c.strip() for c in lines[2].strip().strip("|").split(" | ")]
        assert "SPIDER-MAN" in cells[1].upper()
        assert cells[2] == "#300"
        assert cells[6] == "Auction"
        assert re.fullmatch(r"\d+d", cells[10])   # fixture auction ends years after --now: a plain day count
        assert len(lines) == 3

    def test_json_output(self, capsys):
        captured = self._run_main(["--json", _RECORDED_ITEM_ID], capsys)
        data = json.loads(captured.out)
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["item_id"] == _RECORDED_ITEM_ID

    def test_url_input(self, capsys):
        captured = self._run_main(
            ["--json", f"https://www.ebay.com/itm/{_RECORDED_ITEM_ID}"], capsys,
        )
        data = json.loads(captured.out)
        assert data[0]["item_id"] == _RECORDED_ITEM_ID

    def test_fields_filter(self, capsys):
        captured = self._run_main(
            ["--json", "--fields", "item_id,title", _RECORDED_ITEM_ID], capsys,
        )
        data = json.loads(captured.out)
        assert set(data[0].keys()) == {"item_id", "title"}

    def test_no_args_shows_help(self):
        """No positional items and closed stdin: help-and-exit-1. Genuinely
        network-free (main() exits at the "no raw_items" guard before ever
        loading config), so this runs as a real subprocess rather than through
        _run_main() — there's nothing to mock."""
        result = subprocess.run(
            [sys.executable, _MODULE],
            capture_output=True, text=True, timeout=10,
            input="",  # empty stdin
        )
        assert result.returncode != 0


# ─── Genuinely-live integration tests: opt-in only ────────────────────────
#
# Everything below hits real eBay (OAuth + Browse API) and is gated by BOTH
# `-m integration` (pyproject.toml's default addopts deselects it otherwise)
# AND `skip_integration` (skipif no credentials are configured). Run
# explicitly with `uv run --with pytest pytest -m integration` on a
# credentialed machine.


@skip_integration
class TestIntegrationAuth:
    pytestmark = pytest.mark.integration

    def test_get_token_real(self):
        client_id, client_secret, base_url = ebay_fetch.load_config()
        token = ebay_fetch.get_token(client_id, client_secret, base_url)
        assert token is not None
        assert len(token) > 50  # OAuth tokens are long


@skip_integration
class TestIntegrationFetch:
    pytestmark = pytest.mark.integration

    @pytest.fixture(scope="class")
    def auth(self):
        client_id, client_secret, base_url = ebay_fetch.load_config()
        token = ebay_fetch.get_token(client_id, client_secret, base_url)
        return token, base_url

    def test_fetch_single_item(self, auth):
        token, base_url = auth
        data = ebay_fetch.fetch_item("298217294954", token, base_url)
        assert data is not None
        assert "title" in data
        assert "SPIDER-MAN" in data["title"].upper()

    def test_fetch_and_parse(self, auth):
        token, base_url = auth
        data = ebay_fetch.fetch_item("298217294954", token, base_url)
        parsed = ebay_fetch.parse_item(data)
        assert parsed["item_id"] == "298217294954"
        assert parsed["listing_type"] in ("Auction", "BIN")
        assert parsed["current_price"].startswith("$")
        assert parsed["grade"] is not None

    def test_fetch_invalid_item(self, auth):
        token, base_url = auth
        result = ebay_fetch.fetch_item("1", token, base_url)
        assert result is None

    def test_fetch_multiple_items(self, auth):
        token, base_url = auth
        ids = ["298217294954", "298210880012", "306871783258"]
        results = []
        for item_id in ids:
            data = ebay_fetch.fetch_item(item_id, token, base_url)
            if data:
                results.append(ebay_fetch.parse_item(data))
        assert len(results) == 3
        assert all(r["item_id"] in ids for r in results)


@skip_integration
class TestIntegrationCLI:
    """Test the CLI end-to-end as a subprocess."""

    pytestmark = pytest.mark.integration

    def test_table_output(self):
        result = subprocess.run(
            [sys.executable, _MODULE, "298217294954"],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0
        assert "SPIDER-MAN" in result.stdout.upper()
        assert "298217294954" in result.stdout

    def test_json_output(self):
        result = subprocess.run(
            [sys.executable, _MODULE, "--json", "298217294954"],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["item_id"] == "298217294954"

    def test_multiple_items(self):
        result = subprocess.run(
            [sys.executable, _MODULE, "--json",
             "298217294954", "298210880012"],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert len(data) == 2

    def test_url_input(self):
        result = subprocess.run(
            [sys.executable, _MODULE, "--json",
             "https://www.ebay.com/itm/298217294954"],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data[0]["item_id"] == "298217294954"

    def test_fields_filter(self):
        result = subprocess.run(
            [sys.executable, _MODULE, "--json",
             "--fields", "item_id,title", "298217294954"],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert set(data[0].keys()) == {"item_id", "title"}


# ─── BUI-538: stdin is a fallback, not an unconditional read ──────────────────


class TestStdinIsOnlyAFallback:
    """main() must not read stdin when positional items were given (BUI-538).

    These are deliberately network-free: every case uses an argument that
    fails extract_item_id(), so main() exits at the "No valid item IDs found"
    guard before it ever loads config or requests a token. That keeps the
    regression test fast and runnable offline while still exercising the exact
    argv/stdin branch that hung.
    """

    # Generous enough to absorb interpreter startup on a loaded machine, far
    # below the unbounded block the bug produced.
    _TIMEOUT = 20

    def _run_with_open_stdin(self, tmp_path, *args):
        """Run the CLI with stdin held open as a pipe that never sees EOF.

        This is the shape every non-interactive caller inherits (agent shell,
        `for` loop, CI, cron) and the one the bug hung on.

        Two details are load-bearing, and getting either wrong makes this test
        silently pass against the buggy code:

        * stdin must stay open. subprocess.run(input=...) and
          Popen.communicate() both CLOSE stdin, which hands the child an
          immediate EOF — exactly the workaround that hid this bug in
          test_no_args_shows_help. So: Popen with stdin=PIPE, then wait(),
          never communicate().
        * stdout/stderr go to files, not pipes. With wait() nothing is draining
          the pipes, so a pipe-buffered child could deadlock for a reason that
          has nothing to do with stdin and look like the bug.
        """
        out_path = tmp_path / "stdout.txt"
        err_path = tmp_path / "stderr.txt"
        with open(out_path, "w") as out_f, open(err_path, "w") as err_f:
            proc = subprocess.Popen(
                [sys.executable, _MODULE, *args],
                stdin=subprocess.PIPE,  # left open on purpose — never written, never closed
                stdout=out_f,
                stderr=err_f,
                text=True,
            )
            try:
                proc.wait(timeout=self._TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                pytest.fail(
                    f"ebay-fetch {args!r} blocked on an open stdin pipe for "
                    f"{self._TIMEOUT}s — it drained stdin despite being given "
                    f"positional item IDs (BUI-538)"
                )
            finally:
                proc.stdin.close()
        return proc.returncode, out_path.read_text(), err_path.read_text()

    def test_positional_arg_does_not_block_on_open_stdin(self, tmp_path):
        """The regression: an item ID in argv must never wait on stdin."""
        returncode, _stdout, stderr = self._run_with_open_stdin(tmp_path, "notanitemid")
        # Reached the ID-extraction guard, which proves stdin was never read.
        assert returncode == 1
        assert "No valid item IDs found" in stderr

    def test_flags_before_positional_arg_also_do_not_block(self, tmp_path):
        """--json (etc.) must not change the argv-vs-stdin decision."""
        returncode, _stdout, stderr = self._run_with_open_stdin(tmp_path, "--json", "notanitemid")
        assert returncode == 1
        assert "No valid item IDs found" in stderr

    def test_stdin_still_read_when_no_positional_args(self):
        """The pipeline invocation `echo <id> | ebay-fetch` keeps working.

        Asserts on the ID-extraction error rather than the help text: reaching
        that guard at all means stdin was read and produced a raw item, which
        is what distinguishes "stdin consumed" from "fell through to help".
        """
        result = subprocess.run(
            [sys.executable, _MODULE],
            capture_output=True, text=True, timeout=self._TIMEOUT,
            input="notanitemid\n",
        )
        assert result.returncode == 1
        assert "No valid item IDs found" in result.stderr

    def test_no_args_and_empty_stdin_still_shows_help(self):
        """Closed, empty stdin and no args remains a help-and-exit-1."""
        result = subprocess.run(
            [sys.executable, _MODULE],
            capture_output=True, text=True, timeout=self._TIMEOUT,
            input="",
        )
        assert result.returncode == 1
        assert "usage:" in (result.stdout + result.stderr).lower()


# ─── BUI-229: get_item_aspects ────────────────────────────────────────────────


class TestGetItemAspects:
    """get_item_aspects fetches and parses eBay localizedAspects (BUI-229)."""

    def _mock_200(self, aspects_list):
        """Return a mock 200 response with localizedAspects."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"localizedAspects": aspects_list}
        return mock_resp

    def test_parses_localized_aspects_to_flat_dict(self, tmp_path, monkeypatch):
        """A 200 response with localizedAspects is parsed into {name: value}."""
        monkeypatch.setattr(ebay_fetch, "_ASPECTS_CACHE_DIR", tmp_path / "aspects")
        aspects_list = [
            {"type": "STRING", "name": "Publication Year", "value": "2014"},
            {"type": "STRING", "name": "Era", "value": "Modern Age (1992-Now)"},
            {"type": "STRING", "name": "Series Title", "value": "Amazing Spider-Man"},
        ]
        with patch("requests.get", return_value=self._mock_200(aspects_list)):
            result = ebay_fetch.get_item_aspects("123456", "tok", "https://api.ebay.com")
        assert result == {
            "Publication Year": "2014",
            "Era": "Modern Age (1992-Now)",
            "Series Title": "Amazing Spider-Man",
        }

    def test_returns_none_on_non_200(self, tmp_path, monkeypatch):
        """Non-200 response → None (fail-open)."""
        monkeypatch.setattr(ebay_fetch, "_ASPECTS_CACHE_DIR", tmp_path / "aspects")
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        with patch("requests.get", return_value=mock_resp):
            result = ebay_fetch.get_item_aspects("999", "tok", "https://api.ebay.com")
        assert result is None

    def test_returns_none_on_network_error(self, tmp_path, monkeypatch):
        """Network error (ConnectionError) → None (fail-open).

        BUI-323: get_item_aspects() passes retry_network_errors=False, so a
        network error must fail on the very first attempt — spending none of
        the retry budget — matching search_by_keyword()'s fail-fast shape.
        Asserting call_count == 1 and that time.sleep was never invoked is
        what would actually catch a future regression that flipped this
        call site to retry_network_errors=True; get_item_aspects()'s single
        `except (RequestException, RetryExhausted): return None` collapses
        both outcomes to the same return value, so `result is None` alone
        can't distinguish "failed fast" from "retried, then gave up"."""
        import requests as req
        monkeypatch.setattr(ebay_fetch, "_ASPECTS_CACHE_DIR", tmp_path / "aspects")
        with patch(
            "requests.get", side_effect=req.exceptions.ConnectionError("down")
        ) as mock_get:
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                result = ebay_fetch.get_item_aspects("999", "tok", "https://api.ebay.com")
        assert result is None
        assert mock_get.call_count == 1
        mock_sleep.assert_not_called()

    def test_returns_none_when_no_localized_aspects(self, tmp_path, monkeypatch):
        """200 response without a localizedAspects key → None (fail-open)."""
        monkeypatch.setattr(ebay_fetch, "_ASPECTS_CACHE_DIR", tmp_path / "aspects")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"title": "Amazing Spider-Man #7"}
        with patch("requests.get", return_value=mock_resp):
            result = ebay_fetch.get_item_aspects("888", "tok", "https://api.ebay.com")
        assert result is None

    def test_disk_cache_hit_skips_network(self, tmp_path, monkeypatch):
        """A fresh cache file is returned without making an HTTP request."""
        monkeypatch.setattr(ebay_fetch, "_ASPECTS_CACHE_DIR", tmp_path / "aspects")
        cached_aspects = {"Publication Year": "1964", "Era": "Silver Age (1956-1969)"}
        path = ebay_fetch._aspects_cache_path("777")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cached_aspects))

        with patch("requests.get") as mock_get:
            result = ebay_fetch.get_item_aspects("777", "tok", "https://api.ebay.com")

        mock_get.assert_not_called()
        assert result == cached_aspects

    def test_result_written_to_disk_cache(self, tmp_path, monkeypatch):
        """A successful fetch writes the aspects to the disk cache."""
        monkeypatch.setattr(ebay_fetch, "_ASPECTS_CACHE_DIR", tmp_path / "aspects")
        aspects_list = [{"name": "Publication Year", "value": "1975"}]
        with patch("requests.get", return_value=self._mock_200(aspects_list)):
            ebay_fetch.get_item_aspects("42", "tok", "https://api.ebay.com")

        cached = ebay_fetch._aspects_cache_get("42")
        assert cached == {"Publication Year": "1975"}


# ─── BUI-968: get_condition_description ────────────────────────────────────────


class TestGetConditionDescription:
    """get_condition_description fetches the raw conditionDescription text
    (BUI-968) — the seller-scan/wishlist-sellers counterpart to
    /comic:buy Step 1.5's ebay-fetch --json field, sourced from the same
    getItem endpoint get_item_aspects() uses."""

    def _mock_200(self, condition_description):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"conditionDescription": condition_description}
        return mock_resp

    def test_parses_condition_description(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        with patch("requests.get", return_value=self._mock_200("rusty staple")):
            result = ebay_fetch.get_condition_description("123456", "tok", "https://api.ebay.com")
        assert result == "rusty staple"

    def test_returns_none_on_non_200(self, tmp_path, monkeypatch):
        """Non-200 response → None (fail-open)."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        with patch("requests.get", return_value=mock_resp):
            result = ebay_fetch.get_condition_description("999", "tok", "https://api.ebay.com")
        assert result is None

    def test_returns_none_on_network_error(self, tmp_path, monkeypatch):
        """Network error → None (fail-open), failing fast (no retry budget
        spent — retry_network_errors=False, mirrors get_item_aspects())."""
        import requests as req
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        with patch(
            "requests.get", side_effect=req.exceptions.ConnectionError("down")
        ) as mock_get:
            with patch("ebay_fetch.time.sleep") as mock_sleep:
                result = ebay_fetch.get_condition_description("999", "tok", "https://api.ebay.com")
        assert result is None
        assert mock_get.call_count == 1
        mock_sleep.assert_not_called()

    def test_returns_none_when_no_condition_description(self, tmp_path, monkeypatch):
        """200 response with no conditionDescription key → None (the common
        case — most listings carry no seller note at all)."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"title": "Amazing Spider-Man #7"}
        with patch("requests.get", return_value=mock_resp):
            result = ebay_fetch.get_condition_description("888", "tok", "https://api.ebay.com")
        assert result is None

    def test_disk_cache_hit_skips_network(self, tmp_path, monkeypatch):
        """A fresh cache file is returned without making an HTTP request."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        path = ebay_fetch._condition_cache_path("777")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"condition_description": "water damage to cover"}))

        with patch("requests.get") as mock_get:
            result = ebay_fetch.get_condition_description("777", "tok", "https://api.ebay.com")

        mock_get.assert_not_called()
        assert result == "water damage to cover"

    def test_disk_cache_hit_on_no_note_skips_network(self, tmp_path, monkeypatch):
        """A cached 'no note' outcome (None) is itself a cache HIT — unlike
        the aspects cache, which never caches a None result — so a listing
        with no conditionDescription is not re-fetched on every scan."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        path = ebay_fetch._condition_cache_path("778")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"condition_description": None}))

        with patch("requests.get") as mock_get:
            result = ebay_fetch.get_condition_description("778", "tok", "https://api.ebay.com")

        mock_get.assert_not_called()
        assert result is None

    def test_result_written_to_disk_cache(self, tmp_path, monkeypatch):
        """A successful fetch writes the condition description to the disk
        cache, wrapped in {"condition_description": ...} (not a bare value —
        see the module comment on why a bare None would be ambiguous with a
        cache miss)."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        with patch("requests.get", return_value=self._mock_200("mildew smell")):
            ebay_fetch.get_condition_description("42", "tok", "https://api.ebay.com")

        cached = ebay_fetch._condition_cache_get("42")
        assert cached == {"condition_description": "mildew smell", "description": None}

    def test_no_note_result_also_written_to_disk_cache(self, tmp_path, monkeypatch):
        """A successful fetch with NO conditionDescription still writes a
        cache entry (payload {"condition_description": None}), distinct from
        no cache file at all — this is what makes the "no note" outcome a
        cache hit on the next call (see test_disk_cache_hit_on_no_note_skips_network)."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        with patch("requests.get", return_value=self._mock_200(None)):
            ebay_fetch.get_condition_description("43", "tok", "https://api.ebay.com")

        cached = ebay_fetch._condition_cache_get("43")
        assert cached == {"condition_description": None, "description": None}
        assert ebay_fetch._condition_cache_path("43").exists()

    def test_get_condition_texts_returns_stripped_description(self, tmp_path, monkeypatch):
        """BUI-1471: the listing body rides the same getItem call, is stripped
        to text, and is cached as text (never raw HTML)."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        resp = self._mock_200("note")
        resp.json.return_value["description"] = "<p>Covers detached &amp; loose</p><script>x()</script>"
        with patch("requests.get", return_value=resp):
            texts = ebay_fetch.get_condition_texts("50", "tok", "https://api.ebay.com")
        assert texts == ("note", "Covers detached & loose")
        assert ebay_fetch._condition_cache_get("50")["description"] == "Covers detached & loose"

    def test_old_cache_payload_is_a_miss_for_description_but_a_hit_for_the_note(self, tmp_path, monkeypatch):
        """A pre-BUI-1471 cache file has no `description` key. Reading only the
        note still skips the network; reading the description refetches."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        path = ebay_fetch._condition_cache_path("51")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"condition_description": "old note"}))
        with patch("requests.get") as mock_get:
            assert ebay_fetch.get_condition_description("51", "tok", "https://api.ebay.com") == "old note"
        mock_get.assert_not_called()

        resp = self._mock_200("old note")
        resp.json.return_value["description"] = "<b>Covers detached from interior.</b>"
        with patch("requests.get", return_value=resp) as mock_get:
            texts = ebay_fetch.get_condition_texts("51", "tok", "https://api.ebay.com")
        mock_get.assert_called_once()
        assert texts == ("old note", "Covers detached from interior.")

    def test_failed_refetch_keeps_old_cached_condition_note(self, tmp_path, monkeypatch):
        """BUI-1471 review: an old payload plus a failed refetch must still
        return the cached note, not fail the safety gate open."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        path = ebay_fetch._condition_cache_path("52")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"condition_description": "rusty staple"}))
        bad = MagicMock()
        bad.status_code = 500
        with patch("requests.get", return_value=bad):
            texts = ebay_fetch.get_condition_texts("52", "tok", "https://api.ebay.com")
        assert texts == ("rusty staple", None)

    def test_uses_separate_cache_namespace_from_aspects(self, tmp_path, monkeypatch):
        """The condition-description cache and the aspects cache never
        collide, even for the same item_id — separate directories."""
        monkeypatch.setattr(ebay_fetch, "_CONDITION_CACHE_DIR", tmp_path / "condition")
        monkeypatch.setattr(ebay_fetch, "_ASPECTS_CACHE_DIR", tmp_path / "aspects")
        assert ebay_fetch._condition_cache_path("1") != ebay_fetch._aspects_cache_path("1")
        assert ebay_fetch._CONDITION_CACHE_DIR != ebay_fetch._ASPECTS_CACHE_DIR


# --- BUI-900: the identification table, built by the CLI ---------------------

class TestFormatTimeRemaining:
    NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)

    def test_under_an_hour_is_minutes_with_warning(self):
        assert ebay_fetch.format_time_remaining("2026-09-07T12:47:30Z", self.NOW) == "\u26a0\ufe0f 47m"

    def test_under_a_day_is_hours_with_warning(self):
        assert ebay_fetch.format_time_remaining("2026-09-08T06:00:00Z", self.NOW) == "\u26a0\ufe0f 18h"

    def test_a_day_or_more_is_days_without_warning(self):
        assert ebay_fetch.format_time_remaining("2026-09-09T13:00:00Z", self.NOW) == "2d"

    def test_ended_auction_says_so(self):
        assert ebay_fetch.format_time_remaining("2026-09-07T11:59:00Z", self.NOW) == "\u26a0\ufe0f ended"

    def test_seconds_left_rounds_up_to_one_minute(self):
        assert ebay_fetch.format_time_remaining("2026-09-07T12:00:20Z", self.NOW) == "\u26a0\ufe0f 1m"

    def test_offset_timestamps_are_honoured(self):
        # 14:00 at +02:00 is 12:00Z + 0 -> ended? No: 14:00+02:00 == 12:00Z, so ended.
        assert ebay_fetch.format_time_remaining("2026-09-07T14:00:00+02:00", self.NOW) == "\u26a0\ufe0f ended"
        assert ebay_fetch.format_time_remaining("2026-09-08T14:00:00+02:00", self.NOW) == "1d"

    @pytest.mark.parametrize("bad", [None, "", "not-a-date", 12345])
    def test_unusable_end_date_is_none(self, bad):
        assert ebay_fetch.format_time_remaining(bad, self.NOW) is None


def _identify_item(**overrides):
    base = {
        "item_id": "298217294954",
        "title": "AMAZING SPIDER-MAN #300 NM Marvel 1988 VENOM",
        "listing_type": "Auction",
        "current_price": "$102.50",
        "bid_count": 12,
        "end_date_iso": "2026-09-09T13:00:00Z",
        "grade": "NM",
        "grade_source": "item_specifics",
        "grade_from_description": None,
        "variant": None,
        "cover_year": 1988,
        "seller": "beatlebluecat",
    }
    base.update(overrides)
    return base


class TestIdentifyRow:
    NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)

    def _cells(self, row):
        return [c.strip() for c in row.strip().strip("|").split(" | ")]

    def test_clean_auction_row(self):
        """BUI-923: Cert/PQ are appended at the END of the row (not inserted
        after Grade), specifically so every other identify_row test's
        positional cells[N] assertions keep working unchanged \u2014 a raw
        (uncertified) item renders both new columns as a blank dash.

        BUI-919 added Defects BETWEEN Notes and Cert for the mirror-image
        reason: cells[11] (Notes) and cells[-2]/cells[-1] (Cert/PQ) both stay
        valid that way, and only this full-row literal moves. A listing with
        no seller-disclosed defect renders it as a blank dash."""
        row = ebay_fetch.identify_row(1, _identify_item(), self.NOW)
        cells = self._cells(row)
        assert cells == [
            "[1](https://www.ebay.com/itm/298217294954)", "AMAZING SPIDER-MAN", "#300",
            "1988", "NM", "\u2014", "Auction", "$102.50", "12", "beatlebluecat", "2d", "\u2014",
            "\u2014", "\u2014", "\u2014",
        ]

    def test_grade_from_title_is_noted(self):
        row = ebay_fetch.identify_row(1, _identify_item(grade="VF", grade_source="title"), self.NOW)
        cells = self._cells(row)
        assert cells[4] == "VF"
        assert cells[11] == "grade from title"

    def test_description_grade_is_a_weak_signal_not_no_grade(self):
        row = ebay_fetch.identify_row(
            1, _identify_item(grade=None, grade_source="missing", grade_from_description="FN+"), self.NOW
        )
        cells = self._cells(row)
        assert cells[4] == "FN+"
        assert cells[11] == "grade from description only"   # light note, no warning mark

    def test_no_grade_anywhere_is_flagged(self):
        row = ebay_fetch.identify_row(
            1, _identify_item(grade=None, grade_source="missing", grade_from_description=None), self.NOW
        )
        cells = self._cells(row)
        assert cells[4] == "\u2014"
        assert "\u26a0\ufe0f Grade not stated" in cells[11]

    def test_bin_listing_has_dash_ends_and_a_flag(self):
        row = ebay_fetch.identify_row(
            1, _identify_item(listing_type="BIN", bid_count=None, end_date_iso=None), self.NOW
        )
        cells = self._cells(row)
        assert cells[6] == "BIN"
        assert cells[8] == "\u2014"   # bids: null renders as dash
        assert cells[10] == "\u2014"  # ends
        assert "\u26a0\ufe0f Buy It Now" in cells[11]

    def test_zero_bids_renders_zero_not_blank(self):
        row = ebay_fetch.identify_row(1, _identify_item(bid_count=0), self.NOW)
        assert self._cells(row)[8] == "0"

    def test_null_cover_year_is_a_dash_never_a_guess(self):
        row = ebay_fetch.identify_row(1, _identify_item(cover_year=None), self.NOW)
        assert self._cells(row)[3] == "\u2014"

    def test_lot_listing_shows_range_and_flag(self):
        row = ebay_fetch.identify_row(
            1, _identify_item(title="Fantastic Four #48-50 lot Marvel 1966"), self.NOW
        )
        cells = self._cells(row)
        assert cells[2] == "#48-50"
        assert "Lot listing" in cells[11]

    def test_unparseable_title_is_flagged_not_guessed(self):
        row = ebay_fetch.identify_row(1, _identify_item(title="Ephemera and postcards, no title"), self.NOW)
        cells = self._cells(row)
        assert cells[2] == "\u2014"
        assert "Could not parse series/issue from title" in cells[11]

    def test_lot_with_unparsed_contents_is_still_flagged_as_a_lot(self):
        row = ebay_fetch.identify_row(1, _identify_item(title="Huge Spider-Man Comic Lot!!"), self.NOW)
        cells = self._cells(row)
        assert cells[2] == "\u2014"
        assert "Lot listing" in cells[11]

    def test_non_contiguous_lot_lists_its_members_not_a_range(self):
        row = ebay_fetch.identify_row(
            1, _identify_item(title="Amazing Spider-Man 33,45,50,53 lot Marvel"), self.NOW
        )
        cells = self._cells(row)
        assert cells[2] == "#33, #45, #50, #53"
        assert "Lot listing" in cells[11]

    def test_lot_issue_cell_shapes(self):
        assert ebay_fetch._lot_issue_cell([]) is None
        assert ebay_fetch._lot_issue_cell(["7"]) == "#7"
        assert ebay_fetch._lot_issue_cell(["48", "49", "50"]) == "#48-50"
        assert ebay_fetch._lot_issue_cell(["66", "64", "65"]) == "#66, #64, #65"
        assert ebay_fetch._lot_issue_cell(["1", "Annual 2"]) == "#1, #Annual 2"

    def test_pipes_in_values_cannot_break_the_row(self):
        row = ebay_fetch.identify_row(1, _identify_item(seller="a|b", variant="x|y"), self.NOW)
        assert row.count(" | ") == len(ebay_fetch.IDENTIFY_COLUMNS) - 1
        assert "a\\|b" in row


class TestFormatIdentifyTable:
    NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)

    def test_header_rows_and_failure_lines(self):
        out = ebay_fetch.format_identify_table(
            [_identify_item(), _identify_item(item_id="111")], self.NOW, failed=["999"]
        )
        lines = out.splitlines()
        assert lines[0] == "| " + " | ".join(ebay_fetch.IDENTIFY_COLUMNS) + " |"
        assert lines[2].startswith("| [1](https://www.ebay.com/itm/298217294954) |")
        assert lines[3].startswith("| [2](https://www.ebay.com/itm/111) |")
        assert lines[4].startswith("\u26a0\ufe0f Item 999: fetch failed")
        assert len(lines) == 5

    def test_no_items_means_only_failure_lines_and_no_header(self):
        out = ebay_fetch.format_identify_table([], self.NOW, failed=["1", ("junk", "could not parse an item id from this input")])
        assert "| # |" not in out
        assert out.count("fetch failed") == 1
        assert "\u26a0\ufe0f Item junk: could not parse an item id from this input" in out


class TestIdentifyMainFailures:
    def _run(self, argv, capsys, responses):
        """responses: item_id -> status code (200 uses the recorded body)."""
        def fake_get(url, *a, **k):
            resp = MagicMock()
            item_id = str((k.get("params") or {}).get("legacy_item_id", ""))
            code = responses.get(item_id, 200)
            resp.status_code = code
            resp.json.return_value = _recorded_auction_response() if code == 200 else {}
            resp.text = ""
            return resp
        with patch("ebay_fetch.load_config", return_value=("id", "secret", ebay_fetch.PRODUCTION_BASE)):
            with patch("ebay_fetch.get_token", return_value="tok"):
                with patch("ebay_fetch.requests.get", side_effect=fake_get):
                    with patch("ebay_fetch.time.sleep"):
                        try:
                            ebay_fetch.main(argv)
                            code = 0
                        except SystemExit as exc:
                            code = exc.code
        return code, capsys.readouterr()

    def test_a_dropped_item_gets_a_failure_line_under_the_table(self, capsys):
        code, captured = self._run(
            ["--identify", "--now", "2020-01-01T00:00:00Z", _RECORDED_ITEM_ID, "123456789"],
            capsys, {"123456789": 404},
        )
        assert code == 0
        lines = captured.out.strip().splitlines()
        assert lines[2].startswith(f"| [1](https://www.ebay.com/itm/{_RECORDED_ITEM_ID}) |")
        assert lines[3].startswith("\u26a0\ufe0f Item 123456789: fetch failed")

    def test_every_item_failing_exits_nonzero_with_no_table(self, capsys):
        code, captured = self._run(
            ["--identify", "--now", "2020-01-01T00:00:00Z", "123456789"], capsys, {"123456789": 404}
        )
        assert code == 1
        assert "| # |" not in captured.out
        assert "Item 123456789: fetch failed" in captured.out

    def test_bad_now_is_a_usage_error_before_any_fetch(self, capsys):
        calls = []
        with patch("ebay_fetch.load_config", return_value=("id", "secret", ebay_fetch.PRODUCTION_BASE)):
            with patch("ebay_fetch.get_token", side_effect=lambda *a, **k: calls.append("token") or "tok"):
                with patch("ebay_fetch.requests.get", side_effect=lambda *a, **k: calls.append("get")):
                    with pytest.raises(SystemExit) as exc:
                        ebay_fetch.main(["--identify", "--now", "yesterday", _RECORDED_ITEM_ID])
        assert exc.value.code == 2
        assert "--now is not an ISO-8601 timestamp" in capsys.readouterr().err
        assert calls == []   # rejected before auth and before any API call

    def test_unparseable_input_gets_its_own_line_under_the_table(self, capsys):
        code, captured = self._run(
            ["--identify", "--now", "2020-01-01T00:00:00Z", _RECORDED_ITEM_ID, "not-an-item"], capsys, {}
        )
        assert code == 0
        lines = captured.out.strip().splitlines()
        assert lines[2].startswith(f"| [1](https://www.ebay.com/itm/{_RECORDED_ITEM_ID}) |")
        assert lines[3] == "\u26a0\ufe0f Item not-an-item: could not parse an item id from this input"


class TestSplitGradeTitles:
    """BUI-1223: a split grade keeps both halves and maps to its CGC midpoint."""

    @pytest.mark.parametrize("title,expected", [
        ("Green Lantern #87 VG/Fine Cond", 5.0),
        ("Green Lantern #87 VG/FN", 5.0),
        ("Fantastic Four #50 Fine/VF Cond", 7.0),
        ("Fantastic Four #50 FN/VF Cond", 7.0),
        ("New Mutants Annual # 2 - 1st Psylocke VF/NM Cond", 9.0),
        ("Hulk #181 (VG/Fine)", 5.0),
        ("Hulk #181 Very Fine/Near Mint", 9.0),
        ("Hulk #181 NM/M", 9.6),
        ("Hulk #181 F/VF+", 7.5),
        ("Hulk #181 VG/FN+", 5.5),
    ])
    def test_split_grade_midpoint(self, title, expected):
        grade, source, _ = ebay_fetch.extract_grade([], title)
        assert grade == expected
        assert source == "title"

    @pytest.mark.parametrize("title,expected", [
        ("Hulk #181 VG Cond", "VG"),
        ("Hulk #181 Fine Cond", "Fine"),
        ("Hulk #181 VF+ Cond", "VF+"),
        ("Hulk #181 Fine/Good Cond", "Fine"),   # reversed pair is not a known split
        ("Hulk #181 VF/NM+ Cond", "VF"),        # "NM+" modifier on a split is not a grade
    ])
    def test_non_split_unchanged(self, title, expected):
        assert ebay_fetch.extract_grade([], title)[0] == expected

    def test_item_specifics_still_win(self):
        grade, source, _ = ebay_fetch.extract_grade(
            [{"name": "Grade", "value": "NM"}], "Hulk #181 VG/Fine")
        assert (grade, source) == ("NM", "item_specifics")


class TestIdentifyAnnualSeries:
    """BUI-1224: the table's series cell keeps "Annual"."""
    NOW = datetime(2026, 10, 11, 12, 0, 0, tzinfo=timezone.utc)

    def test_new_mutants_annual_2(self):
        title = "New Mutants Annual # 2 - 1st Psylocke VF/NM Cond"
        grade, source, _ = ebay_fetch.extract_grade([], title)
        row = ebay_fetch.identify_row(
            1, _identify_item(title=title, grade=grade, grade_source=source), self.NOW)
        cells = [c.strip() for c in row.strip().strip("|").split(" | ")]
        assert cells[1].upper() == "NEW MUTANTS ANNUAL"
        assert cells[2] == "#2"
        assert cells[4] == "9.0"

    def test_non_annual_series_untouched(self):
        row = ebay_fetch.identify_row(1, _identify_item(), self.NOW)
        assert "Annual" not in row


class TestEditionWarning:
    """BUI-1438: advisory edition warning in parse_item JSON and identify Notes."""
    NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)

    def _parse(self, title, aspects=()):
        return ebay_fetch.parse_item({
            "itemId": "v1|123|0", "title": title,
            "buyingOptions": ["AUCTION"],
            "currentBidPrice": {"value": "50.00", "currency": "USD"},
            "itemEndDate": "2026-09-09T13:00:00.000Z",
            "localizedAspects": list(aspects),
        })

    def test_variant_title_warns_in_json_and_notes(self):
        item = self._parse("Amazing Spider-Man #300 CGC 9.8 Virgin Variant 1988")
        assert item["edition_warning"] and item["edition_warning"].startswith("marker:")
        row = ebay_fetch.identify_row(1, item, self.NOW)
        assert f"{ebay_fetch._WARN} Edition: {item['edition_warning']}" in row

    def test_plain_copy_is_clean(self):
        item = self._parse("Amazing Spider-Man #300 CGC 9.8 1988")
        assert item["edition_warning"] is None
        assert "Edition:" not in ebay_fetch.identify_row(1, item, self.NOW)

    def test_publication_year_far_after_cover_year_warns(self):
        # Called directly: parse_item's confident_cover_year already nulls a
        # cover year that conflicts with Publication Year, so the pubyear rule
        # only fires when a caller supplies both.
        reason = ebay_fetch.edition_warning(
            "Amazing Spider-Man #300 CGC 9.8 1988", {"Publication Year": "2019"},
        )
        assert reason == "pubyear 2019"

    def test_adjacency_reasons_are_suppressed(self, monkeypatch):
        for reason in ("series absent", "another #299 before series",
                       "no adjacent series+issue"):
            monkeypatch.setattr(ebay_fetch, "slab_edition_reason",
                                lambda *a, _r=reason, **k: _r)
            assert ebay_fetch.edition_warning("Amazing Spider-Man #300 CGC 9.8", {}) is None

    def test_lot_is_not_double_warned(self):
        item = _identify_item(title="Amazing Spider-Man #298-#300 lot", edition_warning="lot")
        row = ebay_fetch.identify_row(1, item, self.NOW)
        assert "Edition:" not in row
        assert ebay_fetch.edition_warning("Amazing Spider-Man lot #298-#300", {}) is None

    def test_pubyear_conflict_warns_through_parse_item(self):
        item = self._parse("Amazing Spider-Man #300 CGC 9.8 1988",
                           [{"name": "Publication Year", "value": "2015"}])
        assert item["edition_warning"] == "pubyear 2015"

    def test_mmyy_conflict_warns_through_parse_item(self):
        # Called directly: parse_item's cover_year reads "3/91" itself as 1991
        # on a slab, so the mmyy rule only fires with the bare title year.
        reason = ebay_fetch.edition_warning("X-Men #1 1963 CGC 6.0 3/91", {})
        assert reason.startswith("mmyy")

    def test_matching_publication_year_is_clean(self):
        item = self._parse("Amazing Spider-Man #300 CGC 9.8 1988",
                           [{"name": "Publication Year", "value": "1988"}])
        assert item["edition_warning"] is None

    @pytest.mark.parametrize("title,pub", [
        ("Amazing Spider-Man (1963) #300 CGC 9.8", "1988"),
        ("Amazing Spider-Man #300 (1963 Series) CGC 9.8", "1988"),
        ("Fantastic Four Vol 1 #48 (1961) CGC 7.0", "1966"),
        ("Amazing Spider-Man #129 (1963) 2/74 CGC 9.0", None),
    ])
    def test_series_start_year_does_not_warn(self, title, pub):
        aspects = [{"name": "Publication Year", "value": pub}] if pub else []
        assert self._parse(title, aspects)["edition_warning"] is None

    def test_lot_not_masked_by_adjacency_miss(self, monkeypatch):
        monkeypatch.setattr(ebay_fetch, "slab_edition_reason",
                            lambda *a, **k: "series absent")
        assert ebay_fetch.edition_warning(
            "Amazing Spider-Man #300 CGC 9.8 and #301 CGC 9.6", {}) == "lot"

    def test_marker_not_masked_by_adjacency_miss(self, monkeypatch):
        monkeypatch.setattr(ebay_fetch, "slab_edition_reason",
                            lambda *a, **k: "series absent")
        reason = ebay_fetch.edition_warning(
            "Amazing Spider-Man #300 CGC 9.8 Virgin Variant", {})
        assert reason and reason.startswith("marker:")
