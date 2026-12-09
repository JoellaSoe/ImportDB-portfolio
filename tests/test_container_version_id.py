import ast
import unittest
from pathlib import Path

from container_sources import function_source


ROOT = Path(__file__).resolve().parents[1]
FORMS_PATH = ROOT / "current_app" / "forms.py"
CONTAINER_TEMPLATE_PATH = ROOT / "current_app" / "templates" / "container_import_view.html"
PRODUCT_TEMPLATE_PATH = ROOT / "current_app" / "templates" / "product_detail.html"


def product_function_source(name, path):
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    return ast.get_source_segment(source, function)


class ContainerVersionIdTests(unittest.TestCase):
    def test_product_info_exposes_and_saves_version_id(self):
        forms = FORMS_PATH.read_text(encoding="utf-8")
        product_template = PRODUCT_TEMPLATE_PATH.read_text(encoding="utf-8")
        details = ROOT / "current_app" / "routes" / "product_details.py"
        update_source = product_function_source("handle_product_form_submit", details)

        self.assertIn("version_id = StringField('Version ID'", forms)
        self.assertIn("product_form.version_id", product_template)
        self.assertIn('"version_id": product_form.version_id.data', update_source)

    def test_container_table_has_matching_version_id_column(self):
        template = CONTAINER_TEMPLATE_PATH.read_text(encoding="utf-8")

        self.assertIn("<th>Versie-ID</th>", template)
        self.assertIn("{ data: 'version_id', render: renderInput('version_id') }", template)
        self.assertIn("inputCell('version_id', line.version_id || '')", template)

    def test_excel_import_and_export_include_version_id(self):
        importer = function_source("container_import")
        exporter = function_source("container_import_export_excel")

        self.assertIn('"version_id": "version_id"', importer)
        self.assertIn('"VersionId": "version_id"', importer)
        self.assertIn('"Version ID": "version_id"', importer)
        self.assertIn('payload["version_id"]', importer)
        self.assertIn('"version_id"', exporter)
        self.assertIn('line.get("version_id")', exporter)

    def test_inline_updates_and_new_lines_preserve_version_id(self):
        updater = function_source("container_import_update_line")
        creator = function_source("container_import_create_line")

        self.assertIn('"version_id": "version_id"', updater)
        self.assertIn('"hs_code": ("HSCode", "str")', updater)
        self.assertIn('"version_id": ("version_id", "str")', updater)
        self.assertIn("SELECT idProductInfo, usa_carton, version_id", creator)
        self.assertIn('_safe_str(prod.get("version_id"))', creator)


if __name__ == "__main__":
    unittest.main()
