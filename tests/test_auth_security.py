import sys
import unittest
from pathlib import Path

import pyotp
from flask import Flask


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
sys.path.insert(0, str(APP_DIR))

from auth_security import (
    password_strength_errors,
    pending_2fa_is_valid,
    safe_next_path,
    verify_totp,
)
from forms import CreateUserForm


class AuthSecurityTests(unittest.TestCase):
    def test_password_policy_accepts_a_long_passphrase(self):
        self.assertEqual(password_strength_errors("correct horse battery staple"), [])

    def test_password_policy_rejects_short_common_and_username_passwords(self):
        self.assertTrue(password_strength_errors("short"))
        self.assertTrue(password_strength_errors("password123!"))
        self.assertTrue(password_strength_errors("joel-has-a-long-password", "joel"))

    def test_totp_verification(self):
        secret = pyotp.random_base32()
        code = pyotp.TOTP(secret).now()
        self.assertTrue(verify_totp(secret, code))
        self.assertFalse(verify_totp(secret, "000000") if code != "000000" else verify_totp(secret, "111111"))
        self.assertFalse(verify_totp(secret, "not-a-code"))

    def test_pending_challenge_expiry(self):
        self.assertTrue(pending_2fa_is_valid(1000, now=1299))
        self.assertFalse(pending_2fa_is_valid(1000, now=1301))
        self.assertFalse(pending_2fa_is_valid(None, now=1000))

    def test_next_path_rejects_external_redirects(self):
        self.assertEqual(safe_next_path("/issues", "/"), "/issues")
        self.assertEqual(safe_next_path("https://example.com", "/"), "/")
        self.assertEqual(safe_next_path("//example.com", "/"), "/")
        self.assertEqual(safe_next_path("/\\example.com", "/"), "/")

    def test_create_user_form_accepts_user_role_and_rejects_superuser_role(self):
        app = Flask(__name__)
        app.config.update(SECRET_KEY="test", WTF_CSRF_ENABLED=False)
        valid_data = {
            "username": "new.user",
            "role": "0",
            "password": "temporary passphrase 8451",
            "confirm_password": "temporary passphrase 8451",
        }

        with app.test_request_context(method="POST", data=valid_data):
            form = CreateUserForm()
            self.assertTrue(form.validate(), form.errors)
            self.assertEqual(form.role.data, 0)

        with app.test_request_context(method="POST", data={**valid_data, "role": "2"}):
            form = CreateUserForm()
            self.assertFalse(form.validate())
            self.assertIn("role", form.errors)


if __name__ == "__main__":
    unittest.main()
