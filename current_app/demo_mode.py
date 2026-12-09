# demo_mode.py
import os
from flask import request, abort
from flask_login import UserMixin, login_user, current_user

DEMO_MODE = os.getenv("DEMO_MODE", "0") == "1"
BLOCKED_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

class DemoUser(UserMixin):
    def __init__(self):
        # Use a low-priv role (e.g., ROLE_ADMIN=2, ROLE_SUPERUSER=3 in your app).
        # Set role to the lowest level you want viewers to have (read-only pages).
        self.id = "demo"
        self.username = "demo"
        self.role = 1  # adjust to your minimum-safe read role

def register_demo_mode(app):
    if not DEMO_MODE:
        return

    @app.before_request
    def _demo_autologin_and_block_mutations():
        # 1) Read-only: block state-changing methods globally
        if request.method in BLOCKED_METHODS:
            abort(403)

        # 2) Auto-login a demo user so @login_required pages work
        if not current_user.is_authenticated:
            login_user(DemoUser(), remember=False, force=True)

    @app.after_request
    def _demo_noindex(resp):
        # Keep the demo out of search engines by default
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp
