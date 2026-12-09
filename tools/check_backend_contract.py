"""Check Flask routing in a credential-free process."""

import difflib
import json
import logging
import os
from pathlib import Path
import socket
import sys
import tempfile

import dotenv

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
BASELINE = ROOT / "tests" / "fixtures" / "backend-contract.json"


def disable_connections(*args, **kwargs):
    raise OSError("Network is disabled for the backend contract check")


def capture_routes():
    credential_prefixes = (
        "DB_", "CLONE_DB_", "AWS_", "AMAZON_", "OPENAI_", "DPD_", "FBA_", "REDIS_",
    )
    for name in tuple(os.environ):
        if name.startswith(credential_prefixes):
            del os.environ[name]

    with tempfile.TemporaryDirectory(prefix="importdb-contract-") as directory:
        os.environ.update(
            APP_ENV="development",
            FLASK_ENV="development",
            SECRET_KEY="offline-backend-contract-check",
            SUPERUSER_TOTP_SECRET="",
            USE_CLONE="0",
            DEMO_MODE="0",
            APP_LOG_PATH=str(Path(directory) / "app.log"),
            AWS_EC2_METADATA_DISABLED="true",
        )
        dotenv.load_dotenv = lambda *args, **kwargs: False
        socket.socket.connect = socket.socket.connect_ex = disable_connections

        import mysql.connector

        mysql.connector.connect = disable_connections
        sys.path.insert(0, str(APP_DIR))
        from app import app, shutdown_logging

        try:
            return [
                {
                    "rule": rule.rule,
                    "endpoint": rule.endpoint,
                    "methods": sorted(rule.methods or ()),
                    "defaults": rule.defaults,
                    "strict_slashes": rule.strict_slashes,
                    "subdomain": rule.subdomain,
                    "redirect_to": rule.redirect_to,
                    "websocket": rule.websocket,
                    "provide_automatic_options": rule.provide_automatic_options,
                }
                for rule in app.url_map.iter_rules()
            ]
        finally:
            shutdown_logging()
            logging.shutdown()


def format_contract(routes):
    workers = {}
    return "\n".join([
        "{",
        '  "workers": ' + json.dumps(workers, sort_keys=True) + ",",
        '  "routes": [',
        ",\n".join("    " + json.dumps(rule, sort_keys=True) for rule in routes),
        "  ]",
        "}",
    ])


def main():
    routes = capture_routes()
    actual = format_contract(routes).splitlines()
    expected = BASELINE.read_text(encoding="utf-8").splitlines()
    if expected != actual:
        print("\n".join(difflib.unified_diff(expected, actual, "baseline", "current")))
        return 1
    print(f"Backend contract matches ({len(routes)} Flask rules).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
