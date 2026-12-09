import unittest
from pathlib import Path

from container_sources import function_source


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = ROOT / "current_app" / "templates" / "container_import_view.html"


class ContainerCartonSnapshotTests(unittest.TestCase):
    def test_legacy_printed_rows_are_repaired_once_before_display(self):
        source = function_source("backfill_printed_container_carton_snapshots")
        self.assertIn("AND l.in_carton IS NULL", source)
        self.assertIn("items % cartons == 0", source)
        self.assertIn("recovered = items // cartons", source)
        self.assertIn('recovered = _safe_int(row.get("usa_carton"))', source)
        self.assertIn("SET in_carton = %s", source)

        reader = function_source("get_container_upload_lines_with_mixes")
        self.assertIn("backfill_printed_container_carton_snapshots(upload_id)", reader)

    def test_printed_container_reads_only_the_historical_line_snapshot(self):
        for function_name in (
            "get_container_upload_lines_with_mixes",
            "container_import_update_line",
            "container_import_create_line",
        ):
            source = function_source(function_name)
            self.assertIn(
                "WHEN COALESCE(l.printed, 0) = 1",
                source,
            )
            self.assertIn("COALESCE(l.in_carton_override, 0) = 1", source)
            self.assertIn("THEN COALESCE(l.in_carton, p.usa_carton)", source)
            self.assertIn("ELSE p.usa_carton", source)

    def test_marking_single_line_printed_freezes_missing_carton_snapshot(self):
        source = function_source("container_import_transfer_only")
        self.assertIn(
            "WHEN COALESCE(l.in_carton_override, 0) = 1 THEN l.in_carton",
            source,
        )
        self.assertIn("ELSE p.usa_carton", source)
        self.assertIn("l.printed = 1", source)

    def test_marking_mixed_box_printed_freezes_child_carton_snapshots(self):
        source = function_source("container_import_mixed_box_transfer")
        self.assertIn(
            "WHEN COALESCE(l.in_carton_override, 0) = 1 THEN l.in_carton",
            source,
        )
        self.assertIn("ELSE p.usa_carton", source)
        self.assertIn("l.printed = 1", source)

    def test_normal_edit_snapshots_row_and_updates_future_default(self):
        source = function_source("container_import_update_line")
        line_snapshot = 'l_sets.append("in_carton=%s")'
        product_default = 'p_sets.append("usa_carton=%s")'

        self.assertIn(line_snapshot, source)
        self.assertIn("if final_override == 0:", source)
        self.assertIn(product_default, source)
        self.assertLess(source.index(line_snapshot), source.index(product_default))

    def test_new_manual_line_snapshots_the_current_product_default(self):
        source = function_source("container_import_create_line")
        self.assertIn("SELECT idProductInfo, usa_carton", source)
        self.assertIn('_safe_int(prod.get("usa_carton"))', source)

    def test_checkbox_explains_that_it_only_changes_current_row(self):
        source = TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn("Wijzigingen gelden alleen voor deze containerregel", source)
        self.assertIn("de standaardwaarde voor toekomstige regels behouden", source)


if __name__ == "__main__":
    unittest.main()
