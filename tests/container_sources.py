"""Locate container functions for existing source-level assertions."""

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "current_app"
SOURCES = (
    APP_DIR / "container_data.py",
    APP_DIR / "container_reservations.py",
    APP_DIR / "routes" / "container_lines.py",
    APP_DIR / "routes" / "container_uploads.py",
    APP_DIR / "routes" / "container_queue.py",
    APP_DIR / "routes" / "fba_usa.py",
    APP_DIR / "app.py",
)


def function_source(name):
    for path in SOURCES:
        source = path.read_text(encoding="utf-8")
        for node in ast.parse(source).body:
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(source, node)
    raise AssertionError(f"Function not found: {name}")
