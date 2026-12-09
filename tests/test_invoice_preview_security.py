import sys
import unittest
from pathlib import Path

from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "current_app"))
from security import apply_security_headers


class InvoicePreviewSecurityTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.after_request(apply_security_headers)
        for endpoint in ("invoices_new", "invoice_edit", "invoice_detail", "login", "search"):
            self.app.add_url_rule("/" + endpoint, endpoint, lambda: "OK")
        self.client = self.app.test_client()

    def test_local_pdf_preview_allowed_only_on_invoice_upload_pages(self):
        for endpoint in ("invoices_new", "invoice_edit"):
            with self.subTest(endpoint=endpoint):
                response = self.client.get("/" + endpoint)
                policy = response.headers["Content-Security-Policy"]
                self.assertIn("frame-src 'self' blob:;", policy)
                self.assertIn("object-src 'none';", policy)
                self.assertIn("frame-ancestors 'self';", policy)
                self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")

    def test_other_pages_do_not_allow_blob_frames(self):
        for endpoint in ("invoice_detail", "login", "search"):
            with self.subTest(endpoint=endpoint):
                policy = self.client.get("/" + endpoint).headers["Content-Security-Policy"]
                self.assertNotIn("blob:", policy)
                self.assertIn("object-src 'none';", policy)


if __name__ == "__main__":
    unittest.main()
