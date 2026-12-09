import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "current_app" / "routes" / "issues.py"


class IssueFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app_source = APP_PATH.read_text(encoding="utf-8")
        tree = ast.parse(app_source)
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "issues_list"
        )
        cls.route_source = ast.get_source_segment(app_source, function)

    def test_assignee_options_require_a_real_named_user(self):
        self.assertIn("JOIN users u ON u.id = i.assigned_to", self.route_source)
        self.assertIn(
            "WHERE NULLIF(TRIM(u.username), '') IS NOT NULL",
            self.route_source,
        )

    def test_orphaned_assignee_is_treated_as_unassigned(self):
        self.assertIn("OR u_assigned.id IS NULL", self.route_source)
        self.assertIn(
            "OR NULLIF(TRIM(u_assigned.username), '') IS NULL",
            self.route_source,
        )


if __name__ == "__main__":
    unittest.main()
