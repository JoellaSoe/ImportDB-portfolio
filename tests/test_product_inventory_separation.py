import unittest
from pathlib import Path

from container_sources import function_source


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "docs" / "product_inventory_migration.sql"


class ProductInventorySeparationTests(unittest.TestCase):
    def test_only_importtoys_is_converted_between_pieces_and_sets(self):
        from product_inventory import (
            PRODUCT_INVENTORY_FIELDS, inventory_sets_to_units, inventory_units_to_sets,
        )
        raw = {
            "Importtoys": 10606,
            "reserved_usa": 3,
            "GlobalUSA": 0,
            "Amazon": 7,
            "Zapfilment": 2,
            "outbound": 4,
            "printed_usa": 5,
        }

        display = inventory_units_to_sets(raw, 10)
        self.assertEqual(display["Importtoys"], 1060)
        for field in PRODUCT_INVENTORY_FIELDS:
            self.assertEqual(display[field], raw[field])

        converted = inventory_sets_to_units(display, 10)
        self.assertEqual(converted["Importtoys"], 10600)
        for field in PRODUCT_INVENTORY_FIELDS:
            self.assertEqual(converted[field], raw[field])

    def test_migration_creates_per_product_inventory_and_selects_one_legacy_owner(self):
        migration = MIGRATION_PATH.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS ProductInventory", migration)
        self.assertIn("CREATE TABLE IF NOT EXISTS ProductInventory_Audit", migration)
        self.assertIn("PRIMARY KEY (idProductInfo)", migration)
        self.assertIn("action VARCHAR(64) NOT NULL", migration)
        self.assertIn("better.idProductInfo IS NULL", migration)
        self.assertIn("active.reserved_usa", migration)
        self.assertIn("active.printed_usa", migration)
        self.assertIn("active.outbound", migration)

    def test_reservations_draw_shared_pieces_but_store_product_counts(self):
        source = function_source("reconcile_container_reservations_tx")
        self.assertIn("delta_units = delta_products * inventory_multiplier", source)
        self.assertIn("Importtoys = COALESCE(Importtoys, 0) - %s", source)
        self.assertIn("UPDATE ProductInventory SET reserved_usa = %s", source)

    def test_print_and_shipping_stages_use_product_counts(self):
        print_source = function_source("container_import_transfer_only")
        self.assertIn("UPDATE ProductInventory", print_source)
        self.assertIn("(move_qty, move_qty, pid)", print_source)
        self.assertNotIn("amount_units", print_source)

        status_source = function_source("container_import_update_status")
        self.assertIn("qty_by_pid[pid] = qty_by_pid.get(pid, 0) + qty_products", status_source)
        self.assertNotIn("qty_units", status_source)
        self.assertIn("UPDATE ProductInventory", status_source)

    def test_usa_fba_deduction_uses_the_product_quantity(self):
        source = function_source("fba_usa_deduct_globalusa")
        self.assertIn("deduct_units = quantity", source)
        self.assertNotIn("deduct_units = quantity * multiplier", source)
        self.assertIn("UPDATE ProductInventory", source)


if __name__ == "__main__":
    unittest.main()
