"""Gunicorn and development entry point for ImportToysDB."""

import atexit
import os

from dotenv import load_dotenv

from app_logging import resolve_log_path, setup_logging, shutdown_logging
from csv_exports import build_multiple_csv_export_query
from db import fetch_all
from product_inventory import update_all_inventories
from routes.amazon_listings import amazon_bp
from sales_dashboard import sales_bp
from security import is_production
from shipment_catalog import get_product_id, get_product_image, get_product_title
from web_setup import configure_web_app, create_web_app, register_request_hooks

load_dotenv()

app = create_web_app(__name__)
app.register_blueprint(amazon_bp)
app.register_blueprint(sales_bp)
APP_LOG_PATH = resolve_log_path()
setup_logging(app=app, log_path=APP_LOG_PATH)
atexit.register(shutdown_logging)

csrf, limiter, login_manager = configure_web_app(app)
app.config["APP_LOG_PATH"] = APP_LOG_PATH

# These modules use settings loaded above when creating their process-wide objects.
from amazon_web_client import AmazonAPI, amazon_api, amazon_api_na
from routes.authentication import User, forbidden, load_user, unauthorized
from web_routes import register_web_routes

app.amazon_api = amazon_api
app.jinja_env.globals.update(
    get_product_id=get_product_id,
    get_product_image=get_product_image,
    get_product_title=get_product_title,
)
register_request_hooks(app, login_manager, load_user, unauthorized, forbidden)
register_web_routes(app, limiter)


if __name__ == "__main__":
    debug_enabled = os.getenv("FLASK_DEBUG", "0") == "1" and not is_production()
    app.run(debug=debug_enabled, host="0.0.0.0", port=5001)
