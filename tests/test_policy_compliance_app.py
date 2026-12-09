import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
sys.path.insert(0, str(APP_DIR))

from policy_compliance_app import (
    AppSettings,
    MARKETPLACE_SELECTION_ATTEMPTS,
    load_latest_rows,
    load_settings,
    marketplace_batches,
    open_marketplace_policy_page,
    open_selected_marketplace_policy_page,
    save_settings,
    wait_for_manual_marketplace_selection,
)
from scrape_policy_compliance import parse_marketplaces


class PolicyComplianceAppTests(unittest.TestCase):
    def test_country_selection_is_attempted_three_times_before_manual_fallback(self):
        self.assertEqual(MARKETPLACE_SELECTION_ATTEMPTS, 3)

    def test_marketplaces_are_batched_europe_before_north_america(self):
        selected = parse_marketplaces("CA,DE,US,FR")

        batches = marketplace_batches(selected)

        self.assertEqual([batch[0] for batch in batches], ["Europe", "North America"])
        self.assertEqual([item["code"] for item in batches[0][2]], ["FR", "DE"])
        self.assertEqual([item["code"] for item in batches[1][2]], ["CA", "US"])
        self.assertEqual(batches[0][1]["code"], "DE")
        self.assertEqual(batches[1][1]["code"], "US")

    def test_country_switch_reopens_region_policy_page(self):
        class Driver:
            def __init__(self):
                self.urls = []

            def get(self, url):
                self.urls.append(url)

        driver = Driver()
        germany = parse_marketplaces("DE")[0]
        spain = parse_marketplaces("ES")[0]

        with (
            patch("policy_compliance_app.switch_marketplace") as switch,
            patch("policy_compliance_app.verify_marketplace_selection", return_value="Spain") as selection,
            patch("policy_compliance_app.verify_policy_page") as verify,
        ):
            url = open_marketplace_policy_page(driver, germany, spain)

        switch.assert_called_once_with(driver, spain)
        verify.assert_called_once_with(driver)
        selection.assert_called_once_with(driver, spain)
        self.assertEqual(driver.urls, ["https://sellercentral.amazon.de/performance/account/health/product-policies?t="])
        self.assertEqual(url, driver.urls[0])

    def test_selected_country_reopens_policy_page_without_switching_again(self):
        class Driver:
            def __init__(self):
                self.urls = []

            def get(self, url):
                self.urls.append(url)

        driver = Driver()
        germany = parse_marketplaces("DE")[0]
        spain = parse_marketplaces("ES")[0]

        with (
            patch("policy_compliance_app.switch_marketplace") as switch,
            patch("policy_compliance_app.verify_marketplace_selection", return_value="Spain"),
            patch("policy_compliance_app.verify_policy_page"),
        ):
            open_selected_marketplace_policy_page(driver, germany, spain)

        switch.assert_not_called()
        self.assertEqual(driver.urls, ["https://sellercentral.amazon.de/performance/account/health/product-policies?t="])

    def test_manual_country_selection_waits_until_requested_country_is_active(self):
        class Driver:
            window_handles = ["seller-central"]

        spain = parse_marketplaces("ES")[0]
        selections = iter(["Germany", "Spain"])

        with (
            patch("policy_compliance_app.current_marketplace_name", side_effect=lambda *_args, **_kwargs: next(selections)),
            patch("policy_compliance_app.time.sleep"),
        ):
            selected = wait_for_manual_marketplace_selection(
                Driver(),
                spain,
                threading.Event(),
            )

        self.assertEqual(selected, "Spain")

    def test_settings_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            expected = AppSettings(
                output_dir="C:/Exports",
                inventory_file="C:/inventory.csv",
                selected_marketplaces=["DE", "FR"],
            )

            save_settings(expected, path)

            self.assertEqual(load_settings(path), expected)

    def test_invalid_saved_marketplace_codes_are_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"selected_marketplaces": ["XX", "US"]}), encoding="utf-8")

            self.assertEqual(load_settings(path).selected_marketplaces, ["US"])

    def test_latest_rows_are_combined_by_selected_country(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            for code in ("DE", "FR"):
                (output / f"policy_compliance_{code}_latest.json").write_text(
                    json.dumps({"rows": [{"code": code, "asin": f"B{code:0<9}"}]}),
                    encoding="utf-8",
                )

            rows = load_latest_rows(output, ["DE", "FR"])

            self.assertEqual([row["code"] for row in rows], ["DE", "FR"])

    def test_missing_latest_country_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(FileNotFoundError, "DE"):
                load_latest_rows(Path(directory), ["DE"])


if __name__ == "__main__":
    unittest.main()
