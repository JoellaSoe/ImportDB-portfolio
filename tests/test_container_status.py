import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "current_app" / "routes" / "container_lines.py"
TEMPLATE_PATH = ROOT / "current_app" / "templates" / "container_import_view.html"


class ContainerStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_source = APP_PATH.read_text(encoding="utf-8")
        tree = ast.parse(cls.app_source)
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "container_import_update_status"
        )
        cls.route_source = ast.get_source_segment(cls.app_source, function)
        cls.template_source = TEMPLATE_PATH.read_text(encoding="utf-8")

    def test_unprinted_response_has_message_and_product_details(self):
        self.assertIn('"code": "NOT_ALL_PRINTED"', self.route_source)
        self.assertIn('"error": "Nog niet alle producten zijn geprint."', self.route_source)
        for field in ("line_id", "idProductInfo", "ASIN", "ProductTitle"):
            self.assertIn(f'"{field}"', self.route_source)

    def test_page_renders_unprinted_product_warning(self):
        self.assertIn('data?.code === "NOT_ALL_PRINTED"', self.template_source)
        self.assertIn("showUnprintedProducts(data.items)", self.template_source)
        self.assertIn(
            "Status niet gewijzigd: nog niet alles is geprint.",
            self.template_source,
        )
        self.assertIn("item.ProductTitle", self.template_source)
        self.assertIn("item.ASIN", self.template_source)


if __name__ == "__main__":
    unittest.main()
