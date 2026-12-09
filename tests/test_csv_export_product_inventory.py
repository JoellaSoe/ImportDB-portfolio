import unittest


class CsvExportProductInventoryTests(unittest.TestCase):
    def test_product_inventory_joins_directly_to_product_info(self):
        from app import build_multiple_csv_export_query

        query, headers = build_multiple_csv_export_query(
            ["ProductInfo", "Inventory", "ProductInventory"],
            [
                "ProductInfo.ASIN",
                "Inventory.Importtoys",
                "ProductInventory.GlobalUSA",
                "ProductInventory.outbound",
            ],
        )

        self.assertIn(
            "LEFT JOIN `ProductInventory` AS `pinv` ON "
            "`pr`.`idProductInfo` = `pinv`.`idProductInfo`",
            query,
        )
        self.assertIn(
            "LEFT JOIN `Inventory` AS `invt` ON "
            "`pr`.`inventory_item_id` = `invt`.`inventory_item_id`",
            query,
        )
        self.assertEqual(
            headers,
            ["pr_ASIN", "invt_Importtoys", "pinv_GlobalUSA", "pinv_outbound"],
        )

    def test_legacy_stock_columns_read_current_product_inventory(self):
        from app import build_multiple_csv_export_query

        tables = ["ProductInfo", "Inventory"]
        query, headers = build_multiple_csv_export_query(
            tables,
            ["ProductInfo.ASIN", "Inventory.Importtoys", "Inventory.GlobalUSA",
             "Inventory.reserved_usa", "Inventory.Amazon", "Inventory.Zapfilment",
             "Inventory.outbound", "Inventory.printed_usa"],
        )
        self.assertIn("`invt`.`Importtoys` AS `invt_Importtoys`", query)
        for field in ("GlobalUSA", "reserved_usa", "Amazon", "Zapfilment", "outbound", "printed_usa"):
            self.assertIn(f"`pinv`.`{field}` AS `invt_{field}`", query)
            self.assertIn(f"invt_{field}", headers)
        self.assertIn("LEFT JOIN `ProductInventory` AS `pinv`", query)
        self.assertEqual(tables, ["ProductInfo", "Inventory"])

    def test_product_inventory_audit_joins_directly_to_product_info(self):
        from app import build_multiple_csv_export_query

        query, headers = build_multiple_csv_export_query(
            ["ProductInfo", "ProductInventory_Audit"],
            ["ProductInfo.ASIN", "ProductInventory_Audit.action"],
        )

        self.assertIn(
            "LEFT JOIN `ProductInventory_Audit` AS `pinva` ON "
            "`pr`.`idProductInfo` = `pinva`.`idProductInfo`",
            query,
        )
        self.assertEqual(headers, ["pr_ASIN", "pinva_action"])


if __name__ == "__main__":
    unittest.main()
