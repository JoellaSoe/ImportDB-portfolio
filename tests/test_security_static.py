import ast
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
sys.path.insert(0, str(APP_DIR))

from security import PUBLIC_ENDPOINTS


def _source(path):
    return path.read_text(encoding="utf-8")


class SecurityStaticTests(unittest.TestCase):
    def test_public_endpoint_allowlist_is_minimal(self):
        self.assertEqual(PUBLIC_ENDPOINTS, {"static", "favicon", "login", "two_factor_login"})

    def test_app_has_central_auth_guard(self):
        source = _source(APP_DIR / "web_setup.py")
        tree = ast.parse(source)
        self.assertTrue(any(
            isinstance(node, ast.Call)
            and ast.unparse(node.func) == "app.before_request"
            and [ast.unparse(arg) for arg in node.args] == ["require_authenticated_internal_route"]
            for node in ast.walk(tree)
        ))

    def test_known_internal_routes_have_explicit_login_required(self):
        source = "\n".join(_source(APP_DIR / path) for path in ("app.py", "routes/invoices.py", "routes/fba_shipments.py", "routes/legacy_amazon_listings.py", "routes/amazon_fees.py", "routes/catalog_lookups.py"))
        tree = ast.parse(source)
        expected = {
            "toggle_invoice_complete",
            "amazon_marketplace_participations",
            "fees_estimate_for_asin_from_db",
            "nonstickered",
            "amazon_listings_restrictions",
            "view_dpd_data",
        }
        found = {}

        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name not in expected:
                continue
            found[node.name] = {ast.unparse(decorator) for decorator in node.decorator_list}

        self.assertEqual(set(found), expected)
        for name, decorators in found.items():
            self.assertIn("login_required", decorators, name)

    def test_shipments_blueprint_has_explicit_login_guard(self):
        source = _source(APP_DIR / "shipments_blueprint.py")
        tree = ast.parse(source)

        guarded = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            decorators = {ast.unparse(decorator) for decorator in node.decorator_list}
            if "ship_bp.before_request" in decorators:
                guarded.append(decorators)

        self.assertTrue(any("login_required" in decorators for decorators in guarded))

    def test_production_secret_key_has_no_hardcoded_fallback(self):
        config_source = _source(APP_DIR / "config.py")
        app_source = _source(APP_DIR / "app.py")

        self.assertNotIn("portfolio-test-secret-fixture", config_source)
        self.assertNotIn("fallback-secret-key", app_source)
        self.assertIn("configured_secret_key()", config_source)

    def test_upload_limit_and_secure_cookie_config_are_enabled(self):
        config_source = _source(APP_DIR / "config.py")

        self.assertIn("MAX_CONTENT_LENGTH", config_source)
        self.assertIn("SESSION_COOKIE_SECURE", config_source)
        self.assertIn("SESSION_COOKIE_HTTPONLY = True", config_source)
        self.assertIn('SESSION_COOKIE_SAMESITE = "Lax"', config_source)

    def test_login_rate_limit_is_configured(self):
        routes = _source(APP_DIR / "web_routes.py")

        self.assertIn('limiter.limit("10 per minute")(login)', routes)
        self.assertIn('limiter.limit("5 per minute")(two_factor_login)', routes)

    def test_pii_routes_require_verified_superuser(self):
        source = "\n".join(_source(APP_DIR / path) for path in ("routes/authentication.py", "routes/amazon_cases.py", "routes/amazon_tax_reports.py"))
        tree = ast.parse(source)
        expected = {
            "amazon_inbox",
            "amazon_cases",
            "amazon_case_detail",
            "amazon_cases_backfill",
            "manage_users",
            "update_user_role",
            "update_user_status",
            "tax_reports",
            "request_tax_report",
            "download_tax_report",
        }
        found = {}

        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name not in expected:
                continue
            found[node.name] = {ast.unparse(decorator) for decorator in node.decorator_list}

        self.assertEqual(set(found), expected)
        for name, decorators in found.items():
            self.assertIn("pii_access_required", decorators, name)

    def test_issue_and_compliance_routes_allow_admins(self):
        source = "\n".join(_source(APP_DIR / path) for path in ("routes/issues.py", "routes/compliance.py"))
        tree = ast.parse(source)
        expected = {
            "issue_translate_email",
            "issue_suggest_email_response",
            "issues_list",
            "issue_create",
            "issue_detail",
            "issue_claim",
            "issue_update",
            "issue_handover",
            "issue_link_product",
            "issue_add_comment",
            "issue_update_documents",
            "issue_marketplace_update",
            "compliance_requests",
            "compliance_request_send",
            "compliance_attachment_download",
            "compliance_attachment_classify",
            "compliance_attachment_dismiss",
        }
        found = {}

        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name not in expected:
                continue
            found[node.name] = {ast.unparse(decorator) for decorator in node.decorator_list}

        self.assertEqual(set(found), expected)
        for name, decorators in found.items():
            self.assertIn("role_required_minimum(ROLE_ADMIN)", decorators, name)

        template_source = _source(APP_DIR / "templates" / "base.html")
        self.assertIn("current_user.role >= 1", template_source)

    def test_tax_report_manager_uses_post_csrf_and_rdt_download(self):
        app_source = _source(APP_DIR / "routes" / "amazon_tax_reports.py")
        app_routes = _source(APP_DIR / "web_routes.py")
        template_source = _source(APP_DIR / "templates" / "tax_reports.html")

        self.assertIn('app.add_url_rule("/get-report/request", view_func=request_tax_report, methods=["POST"])', app_routes)
        self.assertIn("create_report_document_rdt(document_path)", app_source)
        self.assertIn("get_report_document_with_rdt(", app_source)
        self.assertIn('name="csrf_token"', template_source)
        self.assertIn("download_tax_report", template_source)

    def test_superuser_login_is_fail_closed(self):
        app_source = _source(APP_DIR / "routes" / "authentication.py")
        security_source = _source(APP_DIR / "security.py")

        self.assertIn('current_app.config.get("SUPERUSER_TOTP_SECRET")', app_source)
        self.assertIn('session["two_factor_verified"]', app_source)
        self.assertIn("ROLE_SUPERUSER", security_source)
        self.assertIn("pii_access_required", security_source)

    def test_inactive_accounts_cannot_authenticate(self):
        app_source = _source(APP_DIR / "routes" / "authentication.py")
        migration_source = _source(APP_DIR / "migrate_login_security.py")

        self.assertGreaterEqual(app_source.count("AND is_active = 1"), 3)
        self.assertIn('"is_active"', migration_source)
        self.assertIn("ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1", migration_source)

    def test_literal_password_generators_are_removed(self):
        self.assertFalse((APP_DIR / "password.py").exists())
        self.assertFalse((ROOT / "apis" / "api" / "password.py").exists())

    def test_sensitive_logging_patterns_are_not_reintroduced(self):
        forbidden_patterns = [
            "with params: {params}",
            "response: {resp.text",
            "json.dumps(token",
            "json.dumps(cached_token",
            "form=%s\", request.method, dict(request.form)",
            "csrf.exempt",
        ]
        combined = "\n".join(
            _source(path)
            for path in [
                APP_DIR / "app.py",
                APP_DIR / "web_setup.py",
                APP_DIR / "amazon_web_client.py",
                *sorted((APP_DIR / "routes").glob("*.py")),
                APP_DIR / "db.py",
                APP_DIR / "amazon_api.py",
                APP_DIR / "dpd.py",
                APP_DIR / "shipments_blueprint.py",
            ]
        )

        for pattern in forbidden_patterns:
            self.assertNotIn(pattern, combined)


if __name__ == "__main__":
    unittest.main()
