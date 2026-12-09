import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "current_app" / "routes" / "container_uploads.py"
TEMPLATE_PATH = ROOT / "current_app" / "templates" / "container_import_view.html"


class ContainerExcelExportTests(unittest.TestCase):
    def test_export_keeps_item_weight_in_grams(self):
        tree = ast.parse(APP_PATH.read_text(encoding="utf-8"))
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "container_import_export_excel"
        )
        source = ast.get_source_segment(APP_PATH.read_text(encoding="utf-8"), function)

        self.assertIn('"weight in grams"', source)
        self.assertIn('"total weight in kg"', source)
        self.assertIn('weight_grams if weight_grams is not None else ""', source)
        self.assertNotIn("453.59237", source)

    def test_frontend_accepts_new_units_and_legacy_pounds(self):
        source = TEMPLATE_PATH.read_text(encoding="utf-8")

        self.assertIn("map['weight in grams']", source)
        self.assertIn("map['total weight in kg']", source)
        self.assertIn("map['weight in pounds']", source)
        self.assertIn("weightGrams !== ''", source)
        self.assertIn("totalWeightKg !== ''", source)


if __name__ == "__main__":
    unittest.main()
