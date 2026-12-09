import unittest
from pathlib import Path

from container_sources import function_source


ROOT = Path(__file__).resolve().parents[1]
FORMS_PATH = ROOT / "current_app" / "forms.py"
CONTAINER_TEMPLATE_PATH = ROOT / "current_app" / "templates" / "container_import_view.html"
PRODUCT_TEMPLATE_PATH = ROOT / "current_app" / "templates" / "product_detail.html"
HISTORY_TEMPLATE_PATH = ROOT / "current_app" / "templates" / "product_history.html"


class ContainerReservationTests(unittest.TestCase):
    def test_reconciliation_counts_only_unprinted_active_container_products(self):
        source = function_source("reconcile_container_reservations_tx")
        self.assertIn("u.shipping_status = 'not_shipped'", source)
        self.assertIn("COALESCE(l.printed, 0) = 0", source)
        self.assertIn("l.items, 0), 0) * GREATEST(COALESCE(m.cartons, 0)", source)
        self.assertIn("WHERE l.idProductInfo = %s", source)

    def test_reconciliation_moves_delta_between_available_and_reserved(self):
        source = function_source("reconcile_container_reservations_tx")
        self.assertIn("desired_reserved - current_reserved", source)
        self.assertIn("delta_units = delta_products * inventory_multiplier", source)
        self.assertIn("Importtoys = COALESCE(Importtoys, 0) - %s", source)
        self.assertIn("UPDATE ProductInventory SET reserved_usa = %s", source)
        self.assertIn('"reserved_delta": delta_products', source)
        self.assertIn('action="UPDATE"', source)

    def test_printing_moves_reserved_to_printed(self):
        for name in ("container_import_transfer_only", "container_import_mixed_box_transfer"):
            source = function_source(name)
            self.assertIn("reserved_usa = reserved_usa - %s", source)
            self.assertIn("printed_usa = printed_usa + %s", source)
            self.assertIn("UPDATE ProductInventory", source)
            self.assertNotIn("SET Importtoys  = Importtoys - %s", source)
            self.assertIn("reserved USA", source)
            self.assertIn("printed USA", source)

    def test_reverting_print_returns_to_reserved_not_available(self):
        for name in ("container_import_revert_printed", "container_import_mixed_box_revert_printed"):
            source = function_source(name)
            self.assertIn("printed_usa = printed_usa - %s", source)
            self.assertIn("reserved_usa = reserved_usa + %s", source)
            self.assertIn("UPDATE ProductInventory", source)
            self.assertNotIn("Importtoys  = Importtoys + %s", source)

    def test_deleting_container_records_releases_reservations(self):
        for name in (
            "container_product_queue_return_to_queue",
            "container_import_delete_line",
            "container_import_delete_upload",
        ):
            source = function_source(name)
            self.assertIn("reconcile_container_reservations_tx", source)
            self.assertIn("Released reservation", source)

    def test_quantity_and_mixed_box_changes_reconcile_reservations(self):
        for name in (
            "container_import_update_line",
            "container_import_create_mixed_box",
            "container_import_update_mixed_box",
            "container_import_delete_mixed_box",
        ):
            self.assertIn("reconcile_container_reservations_tx", function_source(name))

    def test_existing_active_containers_are_synchronized_on_open(self):
        for name in ("container_import_ui", "container_import_ui_view"):
            self.assertIn("reconcile_container_reservations", function_source(name))

    def test_reserved_inventory_is_visible_but_not_manually_editable(self):
        forms = FORMS_PATH.read_text(encoding="utf-8")
        product_template = PRODUCT_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn("reserved_usa = IntegerField", forms)
        self.assertIn("inventory_form.reserved_usa", product_template)
        self.assertIn("readonly=True", product_template)
        self.assertNotIn("adjust_reserved_usa", product_template)

    def test_all_seven_inventory_fields_fit_in_a_responsive_grid(self):
        product_template = PRODUCT_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn("grid-template-columns: repeat(7, minmax(0, 1fr))", product_template)
        self.assertEqual(product_template.count('class="inventory-field"'), 7)
        self.assertNotIn('class="col-md-1"', product_template)

    def test_product_history_names_reservation_and_reason(self):
        product_admin = ROOT / "current_app" / "routes" / "product_admin.py"
        history_source = product_admin.read_text(encoding="utf-8")
        history_template = HISTORY_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn("'reserved_usa': 'Reserved for USA containers'", history_source)
        self.assertIn("record['inventory_reason']", history_source)
        self.assertIn("record.inventory_reason", history_template)

    def test_print_ui_reports_reservation_inconsistency_without_clamping(self):
        source = CONTAINER_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn("gereserveerde USA-voorraad klopt niet", source)
        self.assertNotIn("transfer what's available (clamp)", source)

    def test_product_inventory_migration_contains_reserved_bucket(self):
        source = (ROOT / "docs" / "product_inventory_migration.sql").read_text(encoding="utf-8")
        self.assertIn("reserved_usa INT NOT NULL DEFAULT 0", source)


if __name__ == "__main__":
    unittest.main()
