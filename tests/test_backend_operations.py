"""HTTP behavior of the operational endpoints with an offline test user."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


class BackendOperationsTests(unittest.TestCase):
    def setUp(self):
        from app import User, app

        self.app = app
        self.client = app.test_client()
        self.user = User(101, "operations-test", 0)
        loader = patch.object(app.login_manager, "_user_callback", lambda _: self.user)
        loader.start()
        self.addCleanup(loader.stop)

    def authenticate(self, *, role=0, verified=False):
        self.user.role = role
        with self.client.session_transaction() as session:
            session["_user_id"] = self.user.get_id()
            session["_fresh"] = True
            session["two_factor_verified"] = verified

    def test_anonymous_operational_requests_redirect_to_login(self):
        for url in ("/app.log", "/__routes", "/log-test", "/ops/cron-health"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.location, f"/login?next={url}")

    def test_login_still_protects_posts_with_csrf(self):
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.post("/login", data={}).status_code, 400)

    def test_user_cannot_access_admin_and_cron_views(self):
        self.authenticate()
        with patch.dict("os.environ", {"CRON_HEALTH_ALLOWED_USERS": "someone-else",
                                         "CRON_HEALTH_ALLOWED_USER_IDS": "999"}):
            for url in ("/app.log", "/__routes", "/ops/cron-health"):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)

    def test_admin_can_list_routes_and_read_log_tail(self):
        self.authenticate(role=1)
        self.assertIn(b"/ops/cron-health", self.client.get("/__routes").data)
        with TemporaryDirectory() as directory:
            log = Path(directory) / "app.log"
            log.write_bytes(b"a" * 200_000 + b"recent")
            with patch("app.APP_LOG_PATH", log), patch.dict(self.app.config, APP_LOG_PATH=log):
                response = self.client.get("/app.log")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(len(response.data), 200_000)
        self.assertTrue(response.data.endswith(b"recent"))

    def test_superuser_operational_access_requires_verified_totp(self):
        self.authenticate(role=2)
        response = self.client.get("/__routes")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/login")

        self.authenticate(role=2, verified=True)
        self.assertEqual(self.client.get("/__routes").status_code, 200)

    def test_allowed_user_can_view_fixture_cron_job(self):
        self.authenticate()
        with TemporaryDirectory() as directory:
            cron = Path(directory) / "crontab"
            cron.write_text("# Fixture cron job\n15 8 * * * /usr/bin/true\n", encoding="utf-8")
            settings = {
                "CRON_HEALTH_ALLOWED_USERS": self.user.username,
                "CRON_HEALTH_ALLOWED_USER_IDS": "999",
                "CRON_HEALTH_CRONTAB_PATH": str(cron),
            }
            with patch.dict("os.environ", settings):
                response = self.client.get("/ops/cron-health")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Fixture cron job", response.data)
        self.assertIn(b"/usr/bin/true", response.data)
