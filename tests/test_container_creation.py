import unittest
from pathlib import Path

from container_sources import function_source


ROOT = Path(__file__).resolve().parents[1]
UPLOADS_TEMPLATE = ROOT / "current_app" / "templates" / "container_import_uploads.html"


class ContainerCreationTests(unittest.TestCase):
    def test_ui_asks_for_and_submits_a_container_name(self):
        source = UPLOADS_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("window.prompt('Naam voor de nieuwe container:')", source)
        self.assertIn("JSON.stringify({ name: containerName })", source)
        self.assertIn("if (!containerName)", source)
        self.assertIn("containerName.length > 255", source)

    def test_backend_requires_and_stores_the_supplied_name(self):
        source = function_source("container_import_ui_create_empty")
        self.assertIn('data.get("name")', source)
        self.assertIn('"Vul een containernaam in"', source)
        self.assertIn("len(container_name) > 255", source)
        self.assertIn("(container_name, synthetic_name", source)
        self.assertNotIn('("(manual container)", synthetic_name', source)


if __name__ == "__main__":
    unittest.main()
