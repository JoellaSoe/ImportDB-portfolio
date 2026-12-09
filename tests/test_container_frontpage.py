import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTAINER_TEMPLATE = (
    ROOT / "current_app" / "templates" / "container_import_view.html"
)
FRONTPAGE_TEMPLATE = ROOT / "current_app" / "templates" / "frontpage_form.html"


class ContainerFrontpageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.container_source = CONTAINER_TEMPLATE.read_text(encoding="utf-8")
        cls.frontpage_source = FRONTPAGE_TEMPLATE.read_text(encoding="utf-8")

    def test_container_separates_per_pallet_boxes_from_total_boxes(self):
        self.assertIn(
            "function dozenPerPalletValue(palletValue, totalBoxesValue)",
            self.container_source,
        )
        self.assertIn(
            "dozen_per_pallet: dozenPerPalletValue(palletLetters, boxes)",
            self.container_source,
        )
        self.assertIn(
            "total_boxes_override: boxes",
            self.container_source,
        )

    def test_frontpage_keeps_total_boxes_separate(self):
        self.assertIn(
            'id="total_boxes_override"',
            self.frontpage_source,
        )
        self.assertIn(
            "numericPer * Math.max(1, palletCount)",
            self.frontpage_source,
        )


if __name__ == "__main__":
    unittest.main()
