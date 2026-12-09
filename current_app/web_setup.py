"""Flask construction and framework extension setup."""

import logging
import os

from flask import Flask, current_app, render_template, request
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from whitenoise import WhiteNoise

from app_logging import setup_shipments_logger
from config import Config
from db import close_db
from security import apply_security_headers, is_production, redact_sensitive, require_authenticated_internal_route
from shipment_display import amsterdam_shipment_name

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
except ImportError:
    Limiter = None
    get_remote_address = None

try:
    from flask_talisman import Talisman
except ImportError:
    Talisman = None


class _NoopLimiter:
    def limit(self, *_args, **_kwargs):
        def decorator(func):
            return func
        return decorator


def create_web_app(import_name):
    # Demo mode reads the environment at import time, after app.py loads dotenv.
    from demo_mode import register_demo_mode

    app = Flask(import_name, static_folder="static", static_url_path="/static")
    app.add_template_filter(amsterdam_shipment_name, "amsterdam_shipment_name")
    setup_shipments_logger(app)
    register_demo_mode(app)
    app.wsgi_app = WhiteNoise(app.wsgi_app, root=app.static_folder, prefix="static/")
    return app


def configure_web_app(app):
    app.config.from_object(Config)
    app.config["UPLOAD_FOLDER"] = os.path.join(app.static_folder, "uploads")
    app.config["PRODUCT_DOCS_FOLDER"] = os.path.join(app.config["UPLOAD_FOLDER"], "product_docs")
    app.config["WTF_CSRF_TIME_LIMIT"] = 12 * 60 * 60

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    os.makedirs(app.config["PRODUCT_DOCS_FOLDER"], exist_ok=True)
    app.config["INVOICE_UPLOAD_DIR"] = os.path.join(app.config["UPLOAD_FOLDER"], "invoices")
    os.makedirs(app.config["INVOICE_UPLOAD_DIR"], exist_ok=True)
    csrf = CSRFProtect(app)

    if Talisman is not None:
        Talisman(
            app,
            content_security_policy=None,
            force_https=is_production(),
            session_cookie_secure=is_production(),
            frame_options="SAMEORIGIN",
            strict_transport_security=is_production(),
            strict_transport_security_include_subdomains=True,
        )
    app.after_request(apply_security_headers)

    limiter = Limiter(get_remote_address, app=app, default_limits=[]) if Limiter is not None else _NoopLimiter()
    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = "login"
    return csrf, limiter, login_manager


def utility_processor():
    def zip_lists(a, b):
        if a is None or b is None:
            return iter([])  # Return an empty iterator to avoid NoneType errors
        return zip(a, b)
    return dict(zip_lists=zip_lists)


def page_not_found(e):
    return render_template('404.html'), 404


def _who_calls_auto_print():
    if request.endpoint == "auto_print_labels":
        logging.warning(
            "auto_print_labels TRIGGERED: method=%s referrer=%s ua=%s args=%s form=%s",
            request.method, request.referrer, request.user_agent.string,
            redact_sensitive(dict(request.args)), redact_sensitive(dict(request.form)),
        )


def _log_stored_name_request():
    if request.path.endswith("/stored_name"):
        current_app.logger.warning("HIT %s %s", request.method, request.path)



def register_request_hooks(app, login_manager, load_user, unauthorized, forbidden):
    app.before_request(require_authenticated_internal_route)
    app.before_request(_who_calls_auto_print)
    app.before_request(_log_stored_name_request)
    app.teardown_appcontext(close_db)
    app.context_processor(utility_processor)
    app.register_error_handler(401, unauthorized)
    app.register_error_handler(403, forbidden)
    app.register_error_handler(404, page_not_found)
    login_manager.user_loader(load_user)
