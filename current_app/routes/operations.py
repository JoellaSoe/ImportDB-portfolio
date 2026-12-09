"""Operational views with their original endpoint names registered by the app."""

from datetime import datetime
import logging
import os
from pathlib import Path
import re

from flask import Response, abort, current_app, render_template
from flask_login import current_user, login_required


def serve_app_log():
    log_path = current_app.config["APP_LOG_PATH"]
    if not log_path.exists():
        abort(404, description="Log file not found.")

    # Tail last ~200KB to avoid huge responses
    def tail_bytes(path, max_bytes=200_000):
        with open(path, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            return f.read()

    data = tail_bytes(str(log_path))
    resp = Response(data, mimetype='text/plain')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _cron_health_allowed_user():
    usernames = {
        item.strip().lower()
        for item in os.getenv("CRON_HEALTH_ALLOWED_USERS", "joel").split(",")
        if item.strip()
    }
    user_ids = {
        item.strip()
        for item in os.getenv("CRON_HEALTH_ALLOWED_USER_IDS", "13").split(",")
        if item.strip()
    }
    current_username = str(getattr(current_user, "username", "") or "").lower()
    current_user_id = str(getattr(current_user, "id", "") or "")
    return current_username in usernames or current_user_id in user_ids


def _tail_text_file(path, max_lines=12, max_bytes=120_000):
    try:
        file_path = Path(path)
        if not file_path.exists() or not file_path.is_file():
            return []
        with file_path.open("rb") as fh:
            try:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
            except OSError:
                fh.seek(0)
            text = fh.read().decode("utf-8", errors="replace")
        return text.splitlines()[-max_lines:]
    except Exception as exc:
        return [f"Could not read log: {exc}"]


def _parse_cron_health_jobs(crontab_path):
    if not crontab_path.exists():
        return []

    jobs = []
    last_comment = ""
    cron_text = crontab_path.read_text(encoding="utf-8", errors="replace")
    for raw_line in cron_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            comment = line.lstrip("#").strip()
            if comment and not set(comment) <= {"#", "-"}:
                last_comment = comment
            continue
        if "=" in line and not re.match(r"(@\w+|\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+", line):
            continue

        parts = line.split()
        if not parts:
            continue
        if parts[0].startswith("@"):
            schedule = parts[0]
            command = " ".join(parts[1:])
        elif len(parts) >= 6:
            schedule = " ".join(parts[:5])
            command = " ".join(parts[5:])
        else:
            continue

        log_path = ""
        redirect_match = re.search(r"(?:>>|>)\s*(\S+)", command)
        if redirect_match:
            log_path = redirect_match.group(1)

        display_command = re.sub(r"\s*(?:>>|>)\s*\S+\s*2>&1\s*$", "", command).strip()
        display_command = re.sub(r"\s*2>&1\s*$", "", display_command).strip()
        log_lines = _tail_text_file(log_path) if log_path else []
        error_lines = [
            line for line in log_lines
            if re.search(r"\b(error|exception|traceback|failed|critical)\b", line, re.IGNORECASE)
        ]

        log_stat = None
        if log_path:
            try:
                p = Path(log_path)
                if p.exists():
                    st = p.stat()
                    log_stat = {
                        "size": st.st_size,
                        "modified_at": datetime.fromtimestamp(st.st_mtime),
                    }
            except Exception:
                log_stat = None

        jobs.append({
            "label": last_comment or "Cron job",
            "schedule": schedule,
            "command": display_command,
            "log_path": log_path,
            "log_stat": log_stat,
            "log_lines": log_lines,
            "error_lines": error_lines,
            "status": "warning" if error_lines else "ok" if log_stat else "unknown",
        })

    return jobs


@login_required
def cron_health():
    if not _cron_health_allowed_user():
        abort(403)

    repo_root = Path(current_app.root_path).parent
    crontab_path = Path(
        os.getenv("CRON_HEALTH_CRONTAB_PATH") or repo_root / "deploy" / "crontab"
    )
    jobs = _parse_cron_health_jobs(crontab_path)
    summary = {
        "total": len(jobs),
        "ok": sum(1 for job in jobs if job["status"] == "ok"),
        "warning": sum(1 for job in jobs if job["status"] == "warning"),
        "unknown": sum(1 for job in jobs if job["status"] == "unknown"),
    }
    return render_template(
        "cron_health.html",
        crontab_path=str(crontab_path),
        jobs=jobs,
        summary=summary,
        generated_at=datetime.now(),
    )


@login_required
def log_test():
    log = logging.getLogger("health")
    log.debug("LOG-TEST DEBUG")
    log.info("LOG-TEST INFO")
    log.warning("LOG-TEST WARNING")
    log.error("LOG-TEST ERROR")
    return "Emitted logs at DEBUG/INFO/WARNING/ERROR. Check terminal and /app.log"


def list_registered_routes():
    return "<br>".join(sorted(str(r) for r in current_app.url_map.iter_rules()))
