import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "current_app" / "routes" / "product_admin.py"
TEMPLATE_PATH = ROOT / "current_app" / "templates" / "product_detail.html"


class ProductSetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_source = APP_PATH.read_text(encoding="utf-8")
        tree = ast.parse(cls.app_source)
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "add_product_set"
        )
        cls.route_source = ast.get_source_segment(cls.app_source, function)

    def test_route_accepts_one_as_the_minimum_amount(self):
        self.assertIn("if set_amount < 1:", self.route_source)
        self.assertNotIn("if set_amount < 2:", self.route_source)

    def test_amount_one_uses_us_title_suffix(self):
        self.assertIn(
            'title_suffix = "US" if set_amount == 1 else f"Set of {set_amount}"',
            self.route_source,
        )
        self.assertIn(
            'new_title = f"{base_title} - {title_suffix}" if base_title else title_suffix',
            self.route_source,
        )

    def test_amount_one_clones_product_metadata(self):
        self.assertIn("cloned_product = dict(original)", self.route_source)
        self.assertIn('cloned_product.pop("idProductInfo", None)', self.route_source)
        self.assertIn('"ASIN_US": None', self.route_source)
        self.assertIn('"inventory_multiplier": 1', self.route_source)

    def test_source_us_asin_is_migrated_without_ambiguity(self):
        self.assertIn("migrates_source_us_asin", self.route_source)
        self.assertIn("SET ASIN_US = NULL", self.route_source)
        self.assertIn("conn.autocommit = False", self.route_source)
        self.assertIn("conn.rollback()", self.route_source)

    def test_conflict_feedback_identifies_field_and_owner(self):
        self.assertIn("matched_field", self.route_source)
        self.assertIn("owner_title", self.route_source)
        self.assertIn("is already used in", self.route_source)

    def test_form_allows_amount_one(self):
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn('name="set_amount"', template)
        self.assertIn('min="1"', template)

    def test_product_detail_does_not_render_flash_messages(self):
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertNotIn(
            "get_flashed_messages(with_categories=true)",
            template,
        )
        self.assertNotIn('class="flash {{ category }}"', template)


if __name__ == "__main__":
    unittest.main()
