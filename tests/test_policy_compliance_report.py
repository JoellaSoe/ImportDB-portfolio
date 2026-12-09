import csv
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

import sys


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
sys.path.insert(0, str(APP_DIR))

from policy_compliance_report import (
    InventoryFileError,
    aggregate_inventory,
    create_compliance_workbook,
    merge_issues_with_inventory,
    read_inventory_csv,
)


INVENTORY_HEADERS = [
    "invt_Importtoys",
    "invt_GlobalUSA",
    "invt_Amazon",
    "invt_Zapfilment",
    "pr_ASIN",
    "pr_Barcode",
    "pr_ProductTitle",
]


def write_inventory(path: Path):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=INVENTORY_HEADERS)
        writer.writeheader()
        writer.writerows([
            {
                "invt_Importtoys": "2",
                "invt_GlobalUSA": "3",
                "invt_Amazon": "4",
                "invt_Zapfilment": "5",
                "pr_ASIN": "b0test0001",
                "pr_Barcode": "111",
                "pr_ProductTitle": "First title",
            },
            {
                "invt_Importtoys": "7",
                "invt_GlobalUSA": "0",
                "invt_Amazon": "1",
                "invt_Zapfilment": "0",
                "pr_ASIN": "B0TEST0001",
                "pr_Barcode": "222",
                "pr_ProductTitle": "Second title",
            },
        ])


def issue_rows():
    return [{
        "marketplace_id": "A1PA6795UKMFR9",
        "country": "Germany",
        "code": "DE",
        "page": 1,
        "asin": "b0test0001",
        "sku": "SKU-1",
        "policy": "GPSR details",
        "reported_date": "20 Jul 2026",
        "product_title": "Scraped title",
        "enforcement": "Listing at risk of removal",
        "deadline": "30 Jul 2026",
        "impact": "No impact",
        "status": "Your submission is required.",
        "messages": ["Provide documents"],
        "text": "Raw policy row",
        "cells": ["Cell one"],
        "links": [{"url": "https://sellercentral.amazon.de/help"}],
    }]


class PolicyComplianceReportTests(unittest.TestCase):
    def test_duplicate_inventory_asins_are_aggregated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.csv"
            write_inventory(path)
            rows, _headers = read_inventory_csv(path)
            inventory = aggregate_inventory(rows)
            item = inventory["B0TEST0001"]

            self.assertEqual(item.match_count, 2)
            self.assertEqual(item.importtoys, 9)
            self.assertEqual(item.amazon, 5)
            self.assertEqual(item.total_inventory, 22)
            self.assertIn("111", item.barcodes)
            self.assertIn("Second title", item.titles)

    def test_issue_merge_uses_normalized_asin(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.csv"
            write_inventory(path)
            rows, _headers = read_inventory_csv(path)
            merged = merge_issues_with_inventory(issue_rows(), aggregate_inventory(rows))

            self.assertEqual(merged[0]["ASIN"], "B0TEST0001")
            self.assertEqual(merged[0]["Inventory Matches"], 2)
            self.assertEqual(merged[0]["Total Inventory"], 22)

    def test_workbook_contains_merge_summary_and_pivot_source(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            inventory = directory / "inventory.csv"
            output = directory / "report.xlsx"
            write_inventory(inventory)

            path, warning = create_compliance_workbook(
                issue_rows(),
                inventory,
                output,
                create_native_pivot=False,
            )
            workbook = load_workbook(path, data_only=False)

            self.assertIsNone(warning)
            self.assertEqual(
                workbook.sheetnames,
                ["Summary", "Pivot", "Merged Issues", "Product Scope", "Pivot Data", "Inventory Source"],
            )
            self.assertTrue(workbook["Summary"]["B5"].value.startswith("=COUNTA"))
            self.assertIn("'Product Scope'!I2:I", workbook["Summary"]["H5"].value)
            self.assertGreaterEqual(workbook["Summary"].column_dimensions["C"].width, 18)
            self.assertEqual(workbook["Merged Issues"]["V2"].value, 22)
            self.assertIn("PivotTable", workbook["Pivot"]["A1"].value)
            self.assertIn("MergedIssues", workbook["Merged Issues"].tables)
            self.assertIn("PivotData", workbook["Pivot Data"].tables)

    def test_missing_inventory_columns_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.csv"
            path.write_text("pr_ASIN,pr_ProductTitle\nB000000001,Title\n", encoding="utf-8")

            with self.assertRaises(InventoryFileError):
                read_inventory_csv(path)


if __name__ == "__main__":
    unittest.main()
