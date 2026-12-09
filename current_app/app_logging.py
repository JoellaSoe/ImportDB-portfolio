"""Process and shipment logging for the Flask application."""

import logging
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
import time

from security import RedactingLogFilter

APP_NAME = "ImportToysDB"
_LOG_LISTENER = None


def setup_shipments_logger(app):
    # Put it under instance/logs/shipments.log
    log_dir = os.path.join(app.instance_path, "logs")
    os.makedirs(log_dir, exist_ok=True)

    log_path = os.path.join(log_dir, "shipments.log")

    shipments_logger = logging.getLogger("shipments")
    shipments_logger.setLevel(logging.INFO)

    # Avoid duplicates on reload
    if not any(getattr(h, "baseFilename", None) == log_path for h in shipments_logger.handlers):
        fh = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=5)
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s] %(message)s"
        ))
        shipments_logger.addHandler(fh)

    shipments_logger.propagate = False

    # Force-create the file immediately (so you can confirm it exists)
    shipments_logger.info("shipments logger initialized")


def _default_log_path() -> Path:
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or tempfile.gettempdir()
        p = Path(base) / APP_NAME / "logs" / "app.log"
    else:
        p = Path(__file__).resolve().parent / "app.log"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def resolve_log_path():
    return Path(os.getenv("APP_LOG_PATH") or _default_log_path())


class SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that retries on transient Windows file locks."""
    def doRollover(self):
        if self.stream:
            try:
                self.stream.flush()
            finally:
                try:
                    self.stream.close()
                finally:
                    self.stream = None

        # Shift backups
        for i in range(self.backupCount - 1, 0, -1):
            sfn = f"{self.baseFilename}.{i}"
            dfn = f"{self.baseFilename}.{i+1}"
            if os.path.exists(sfn):
                for _ in range(10):
                    try:
                        if os.path.exists(dfn):
                            os.remove(dfn)
                        os.replace(sfn, dfn)
                        break
                    except PermissionError:
                        time.sleep(0.1)

        # Current -> .1
        dfn = f"{self.baseFilename}.1"
        if os.path.exists(self.baseFilename):
            for _ in range(10):
                try:
                    if os.path.exists(dfn):
                        os.remove(dfn)
                    os.replace(self.baseFilename, dfn)
                    break
                except PermissionError:
                    time.sleep(0.1)

        self.mode = "a"
        self.stream = self._open()


def _hard_reset_all_handlers():
    """
    Close & remove handlers on root and every named logger,
    and force propagation downstream to the root.
    """
    def _clean(logger: logging.Logger):
        for h in list(logger.handlers):
            try:
                h.flush()
            except Exception:
                pass
            try:
                h.close()
            except Exception:
                pass
            logger.removeHandler(h)
        # Let root decide filtering; make sure records bubble up
        logger.setLevel(logging.NOTSET)
        logger.propagate = True

    # Root first
    _clean(logging.getLogger())
    # Every named logger
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger):
            _clean(obj)


def setup_logging(app=None, level=None, log_path: Path | None = None):
    global _LOG_LISTENER
    if _LOG_LISTENER is not None:
        return _LOG_LISTENER

    # Decide log level
    if level is None:
        # DEBUG in dev, INFO in prod
        level = logging.DEBUG if (app and getattr(app, "debug", False)) or os.getenv("FLASK_DEBUG") == "1" else logging.INFO

    env_flag = os.getenv("WERKZEUG_RUN_MAIN")
    is_dev_child = env_flag == "true"
    is_prod = env_flag is None
    if not (is_dev_child or is_prod):
        return None  # parent reloader process

    # Nuke all existing handlers everywhere and force propagation
    _hard_reset_all_handlers()
    logging.raiseExceptions = False
    logging.captureWarnings(True)  # route warnings to logging

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)  # handlers filter below

    # Outputs (fan-out targets)
    log_file = str((log_path or resolve_log_path()))

    file_handler = SafeRotatingFileHandler(
        log_file, maxBytes=10_000_000, backupCount=5, encoding="utf-8", delay=True
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s"
    ))

    file_handler.addFilter(DropLoggerNames({"fetch_shipments"}))

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(level)
    console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))

    # One queue entry point
    q = Queue(-1)
    qh = QueueHandler(q)
    qh.setLevel(logging.DEBUG)
    qh.addFilter(RedactingLogFilter())

    # Attach ONLY the queue to root
    root.addHandler(qh)

    # Quiet noisy libs (still propagate to root if >= WARNING)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    # Fan-out from the queue to BOTH file and console
    listener = QueueListener(q, file_handler, console, respect_handler_level=True)
    listener.start()
    _LOG_LISTENER = listener

    # Make Flask's app.logger forward to root
    if app is not None:
        app.logger.handlers = []
        app.logger.propagate = True
        app.logger.setLevel(level)

    # Sanity: prove both sinks work
    logging.getLogger(app.import_name if app is not None else 'app').info("Logging initialized. Writing to %s", log_file)
    return listener


def shutdown_logging():
    global _LOG_LISTENER
    if _LOG_LISTENER is not None:
        try:
            _LOG_LISTENER.stop()
        except Exception:
            pass
        _LOG_LISTENER = None


class DropLoggerNames(logging.Filter):
    def __init__(self, names):
        super().__init__()
        self.names = set(names)
    def filter(self, record: logging.LogRecord) -> bool:
        return record.name not in self.names
