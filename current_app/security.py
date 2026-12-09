import logging
import os
from collections.abc import Mapping
from functools import wraps

from flask import abort, redirect, request, session, url_for
from flask_login import current_user, logout_user

from roles import ROLE_SUPERUSER


PUBLIC_ENDPOINTS = frozenset({
    "static",
    "favicon",
    "login",
    "two_factor_login",
})

PUBLIC_PATH_PREFIXES = (
    "/static/",
)

SENSITIVE_KEYS = {
    "access_token",
    "api_key",
    "auth_token",
    "authorization",
    "cookie",
    "csrf_token",
    "password",
    "refresh_token",
    "secret",
    "token",
}


def is_production():
    env = (
        os.getenv("APP_ENV")
        or os.getenv("FLASK_ENV")
        or os.getenv("ENV")
        or ""
    ).strip().lower()
    return env in {"prod", "production"}


def configured_secret_key():
    secret = os.getenv("SECRET_KEY")
    if secret:
        return secret
    if is_production():
        raise RuntimeError("SECRET_KEY must be set when APP_ENV/FLASK_ENV/ENV is production.")
    return "dev-only-secret-key-change-me"


def is_public_request_endpoint(endpoint=None, path=None):
    endpoint = endpoint if endpoint is not None else request.endpoint
    path = path if path is not None else request.path

    if endpoint is None:
        return True
    if endpoint in PUBLIC_ENDPOINTS:
        return True
    return any(path.startswith(prefix) for prefix in PUBLIC_PATH_PREFIXES)


def require_authenticated_internal_route():
    if is_public_request_endpoint():
        return None

    wants_json = request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html
    if not current_user.is_authenticated:
        if wants_json:
            abort(401)
        return redirect(url_for("login", next=request.full_path.rstrip("?")))

    if (
        getattr(current_user, "role", None) == ROLE_SUPERUSER
        and not session.get("two_factor_verified")
    ):
        logout_user()
        session.clear()
        if wants_json:
            abort(401)
        return redirect(url_for("login"))

    if (
        getattr(current_user, "must_change_password", False)
        and request.endpoint not in {"change_password", "logout"}
    ):
        if wants_json:
            abort(403, description="Password change required.")
        return redirect(url_for("change_password"))

    return None


def pii_access_required(view):
    """Restrict PII to a fully authenticated, 2FA-verified superuser."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)
        if getattr(current_user, "role", None) != ROLE_SUPERUSER:
            abort(403)
        if not session.get("two_factor_verified"):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def apply_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if request.endpoint in {"login", "two_factor_login"}:
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "img-src 'self' data:; "
            "object-src 'none'; "
            "frame-ancestors 'self'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
    else:
        # Invoice upload previews use a local object URL before the PDF is saved.
        frame_policy = (
            "frame-src 'self' blob:; "
            if request.endpoint in {"invoices_new", "invoice_edit"}
            else "frame-src 'self'; "
        )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://code.jquery.com https://cdnjs.cloudflare.com https://cdn.datatables.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://cdn.datatables.net https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            "img-src 'self' data: https:; "
            "connect-src 'self'; " + frame_policy +
            "object-src 'none'; "
            "frame-ancestors 'self'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if is_production():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.endpoint in {"login", "two_factor_login", "change_password"}:
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def redact_sensitive(value):
    if isinstance(value, Mapping):
        redacted = {}
        for key, item in value.items():
            key_text = str(key).lower()
            if any(sensitive in key_text for sensitive in SENSITIVE_KEYS):
                redacted[key] = "[REDACTED]"
            else:
                redacted[key] = redact_sensitive(item)
        return redacted
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_sensitive(item) for item in value)
    return value


def audit_route_auth(app):
    missing_allowlist = []
    registered_public = []
    protected = []

    for rule in app.url_map.iter_rules():
        endpoint = rule.endpoint
        if endpoint == "static" or endpoint.startswith("static."):
            continue

        allowed_public = endpoint in PUBLIC_ENDPOINTS

        if allowed_public:
            registered_public.append(endpoint)
        else:
            protected.append(endpoint)
        if allowed_public and endpoint not in app.view_functions:
            missing_allowlist.append(endpoint)

    return {
        "protected_by_default": sorted(set(protected)),
        "registered_public": sorted(set(registered_public)),
        "missing_allowlist": sorted(set(missing_allowlist)),
    }


class RedactingLogFilter(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, Mapping):
            record.args = redact_sensitive(record.args)
        elif isinstance(record.args, tuple):
            record.args = tuple(redact_sensitive(arg) for arg in record.args)
        return True
