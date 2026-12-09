import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
sys.path.insert(0, str(APP_DIR))

from scrape_policy_compliance import (
    CLICK_INTERNAL_PAGE_SCRIPT,
    CLICK_MARKETPLACE_OPTION_SCRIPT,
    CLICK_MARKETPLACE_SWITCHER_SCRIPT,
    CLICK_NEXT_SCRIPT,
    EXTRACT_ROWS_SCRIPT,
    EXPAND_VISIBLE_DETAILS_SCRIPT,
    INTERNAL_PAGINATORS_SCRIPT,
    PAGINATION_STATE_SCRIPT,
    SCROLL_INTERNAL_GROUP_SCRIPT,
    enrich_issue_row,
    filter_issue_rows,
    first_asin,
    marketplace_url,
    marketplace_picker_required,
    marketplace_name_matches,
    marketplace_option_matches,
    normalize_marketplace_label,
    parse_marketplaces,
    row_signature,
    sanitize_url,
    scrape_marketplace,
    seller_name_from_switcher,
    write_exports,
)


class PolicyComplianceScraperTests(unittest.TestCase):
    def test_marketplace_switcher_targets_marketplace_id(self):
        self.assertIn("switch accounts", CLICK_MARKETPLACE_SWITCHER_SCRIPT)
        self.assertIn("marketplaceId", CLICK_MARKETPLACE_OPTION_SCRIPT)
        self.assertIn("closest", CLICK_MARKETPLACE_OPTION_SCRIPT)

    def test_modern_switcher_targets_observed_click_container(self):
        source = (APP_DIR / "scrape_policy_compliance.py").read_text(encoding="utf-8")

        self.assertIn('root.find_elements(By.ID, "dropdown-account-switcher-container")', source)

    def test_seller_name_is_separated_from_current_marketplace(self):
        self.assertEqual(seller_name_from_switcher("Importtoys Germany", "Germany"), "Importtoys")
        self.assertEqual(seller_name_from_switcher("A different seller", ""), "A different seller")

    def test_marketplace_name_matches_country_alias(self):
        united_kingdom = parse_marketplaces("UK")[0]

        self.assertTrue(marketplace_name_matches("United Kingdom", united_kingdom))
        self.assertFalse(marketplace_name_matches("Germany", united_kingdom))

    def test_marketplace_name_matches_localized_country_alias(self):
        belgium = parse_marketplaces("BE")[0]

        self.assertTrue(marketplace_name_matches("België", belgium))
        self.assertTrue(marketplace_name_matches("Belgique", belgium))
        self.assertTrue(marketplace_name_matches("Belgien", belgium))
        self.assertEqual(normalize_marketplace_label("  BELGIË "), "belgie")

    def test_marketplace_option_prefers_stable_marketplace_id(self):
        belgium = parse_marketplaces("BE")[0]

        self.assertTrue(marketplace_option_matches(
            "Completely translated label",
            f'<div data-marketplace-id="{belgium["id"]}">',
            belgium,
        ))
        self.assertFalse(marketplace_option_matches(
            "Deutschland",
            '<div data-marketplace-id="A1PA6795UKMFR9">',
            belgium,
        ))

    def test_amazon_country_picker_is_detected(self):
        class Driver:
            current_url = "https://sellercentral.amazon.com/merchant-picker"

            def execute_script(self, _script):
                return ""

        self.assertTrue(marketplace_picker_required(Driver()))

    def test_leaf_policy_rows_are_preferred_over_accordion_containers(self):
        self.assertIn('deepQuery(document, ".ahd-product-policy-table-row")', EXTRACT_ROWS_SCRIPT)
        self.assertIn("leafRows.length", EXTRACT_ROWS_SCRIPT)

    def test_grouped_asin_accordions_are_expanded(self):
        self.assertIn(".ahd-accordion__button[role='button'][aria-label='expand']", EXPAND_VISIBLE_DETAILS_SCRIPT)

    def test_main_pagination_excludes_accordion_paginators(self):
        self.assertIn("ahd-pp-pagination-katal-control", CLICK_NEXT_SCRIPT)
        self.assertIn("pagination.shadowRoot", CLICK_NEXT_SCRIPT)
        self.assertIn("ahd-pp-pagination-katal-control", PAGINATION_STATE_SCRIPT)

    def test_internal_accordion_pagination_is_supported(self):
        self.assertIn("ahd-nested-pagination-page-select", INTERNAL_PAGINATORS_SCRIPT)
        self.assertIn('getAttribute("total-items")', INTERNAL_PAGINATORS_SCRIPT)
        self.assertIn('getAttribute("items-per-page")', INTERNAL_PAGINATORS_SCRIPT)
        self.assertIn("dataset.importtoysGroupId", INTERNAL_PAGINATORS_SCRIPT)
        self.assertIn("groupId", INTERNAL_PAGINATORS_SCRIPT)
        self.assertIn("pagination.shadowRoot", CLICK_INTERNAL_PAGE_SCRIPT)
        self.assertIn("pagination-nav-right", CLICK_INTERNAL_PAGE_SCRIPT)
        self.assertIn("scrollIntoView", SCROLL_INTERNAL_GROUP_SCRIPT)

    def test_marketplace_domains_and_selection(self):
        selected = parse_marketplaces("DE,US,UK")
        urls = {item["code"]: marketplace_url(item) for item in selected}

        self.assertEqual(
            urls["DE"],
            "https://sellercentral.amazon.de/performance/account/health/product-policies?t=",
        )
        self.assertIn("sellercentral.amazon.com/", urls["US"])
        self.assertIn("sellercentral.amazon.co.uk/", urls["UK"])

    def test_manual_marketplace_does_not_navigate(self):
        class Driver:
            current_url = "https://sellercentral.amazon.de/performance/account/health/product-policies?t="

            def get(self, _url):
                raise AssertionError("manual marketplace mode must not navigate")

        with (
            patch("scrape_policy_compliance.wait_for_document"),
            patch("scrape_policy_compliance.verify_policy_page"),
            patch("scrape_policy_compliance.wait_for_policy_table"),
        ):
            self.assertEqual(
                scrape_marketplace(Driver(), parse_marketplaces("ES")[0], 0, navigate=False),
                [],
            )

    def test_unknown_marketplace_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_marketplaces("DE,XX")

    def test_sensitive_url_query_is_removed(self):
        self.assertEqual(
            sanitize_url("https://sellercentral.amazon.de/action?id=123&token=secret#top"),
            "https://sellercentral.amazon.de/action",
        )

    def test_asin_is_extracted(self):
        self.assertEqual(first_asin("Policy issue for ASIN: b0test0017 in Germany"), "B0TEST0017")
        self.assertEqual(first_asin("US listing ASIN B0TEST0010 SKU: ZI-HIUN-KAA9"), "B0TEST0010")
        self.assertEqual(first_asin("No product identifier"), "")
        self.assertEqual(first_asin("BRETTSPIEL is not an ASIN label"), "")

    def test_issue_fields_are_extracted_from_observed_row(self):
        row = enrich_issue_row({
            "text": (
                "GPSR: warning and safety information 14 Jul 2026 Doors Plush "
                "ASIN: B0TEST0017 SKU: YV-ITGS-2WEM 54,64 EUR "
                "Listing at risk of removal (Address issues by 13 Dec 2024) "
                "No impact View listing Status: Your submission is required."
            )
        })

        self.assertEqual(row["asin"], "B0TEST0017")
        self.assertEqual(row["sku"], "YV-ITGS-2WEM")
        self.assertEqual(row["policy"], "GPSR: warning and safety information")
        self.assertEqual(row["reported_date"], "14 Jul 2026")
        self.assertEqual(row["product_title"], "Doors Plush")
        self.assertEqual(row["deadline"], "13 Dec 2024")
        self.assertEqual(row["impact"], "No impact")
        self.assertEqual(row["status"], "Your submission is required.")

    def test_localized_issue_date_and_status_are_extracted(self):
        row = enrich_issue_row({
            "text": (
                "Productveiligheid Details bekijken 14 juli 2026 Knuffel "
                "ASIN: B0TEST0017 SKU: YV-ITGS-2WEM "
                "Status: Je inzending is vereist."
            )
        })

        self.assertEqual(row["policy"], "Productveiligheid")
        self.assertEqual(row["reported_date"], "14 juli 2026")
        self.assertEqual(row["product_title"], "Knuffel")
        self.assertEqual(row["status"], "Je inzending is vereist.")

    def test_nested_rows_are_removed(self):
        parent = {"code": "DE", "page": 1, "asin": "B0TEST0017", "text": "Policy 14 Jul 2026 Product ASIN: B0TEST0017 Status: Required"}
        child = {"code": "DE", "page": 1, "asin": "B0TEST0017", "text": "Product ASIN: B0TEST0017"}

        self.assertEqual(len(filter_issue_rows([parent, child])), 1)

    def test_smallest_valid_leaf_row_is_preferred(self):
        child_text = "Policy 14 Jul 2026 Product ASIN: B0TEST0017 Status: Required"
        aggregate = {
            "code": "BE",
            "page": 1,
            "text": f"70 ASINs impacted {child_text} Another aggregate value",
        }
        child = {"code": "BE", "page": 1, "text": child_text}

        filtered = filter_issue_rows([aggregate, child])

        self.assertEqual([row["text"] for row in filtered], [child_text])

    def test_page_signature_ignores_calendar_rows(self):
        rows = [
            {"text": "1 2 3 4 5 6 7"},
            {"text": "Policy ASIN: B0TEST0017"},
        ]

        self.assertEqual(row_signature(rows), "Policy ASIN: B0TEST0017")

    def test_issue_messages_are_preserved(self):
        row = enrich_issue_row({
            "text": "Policy 4 Jul 2026 Product ASIN: B0TEST0005 Status: Required",
            "messages": ["You must provide documents related to Children's Toys."],
        })

        self.assertEqual(row["messages"], ["You must provide documents related to Children's Toys."])

    def test_failed_export_does_not_replace_latest_success(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            latest = output_dir / "policy_compliance_DE_latest.json"
            latest.write_text("successful", encoding="utf-8")

            json_path, csv_path = write_exports(output_dir, [], [{"code": "DE", "error": "failed"}])

            self.assertEqual(latest.read_text(encoding="utf-8"), "successful")
            self.assertIn("policy_compliance_DE_", json_path.name)
            self.assertIn("policy_compliance_DE_", csv_path.name)


if __name__ == "__main__":
    unittest.main()
