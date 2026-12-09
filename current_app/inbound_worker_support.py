"""Shared logging and credential-file loading for the inbound shipment scripts."""

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import time



class SafeRotatingFileHandler(RotatingFileHandler):
    def doRollover(self):
        if self.stream:
            try:
                self.stream.flush()
            finally:
                try:
                    self.stream.close()
                finally:
                    self.stream = None
        for i in range(self.backupCount - 1, 0, -1):
            sfn = f"{self.baseFilename}.{i}"
            dfn = f"{self.baseFilename}.{i+1}"
            if os.path.exists(sfn):
                try:
                    if os.path.exists(dfn):
                        os.remove(dfn)
                    os.replace(sfn, dfn)
                except PermissionError:
                    time.sleep(0.1)
        dfn = f"{self.baseFilename}.1"
        if os.path.exists(self.baseFilename):
            try:
                if os.path.exists(dfn):
                    os.remove(dfn)
                os.replace(self.baseFilename, dfn)
            except PermissionError:
                time.sleep(0.1)
        self.mode = "a"
        self.stream = self._open()


def configure_fetch_logger(log_path) -> logging.Logger:
    """
    Ensure 'fetch_shipments' logger has our rotating file handler attached.
    Safe to call multiple times (idempotent).
    """
    lg = logging.getLogger("fetch_shipments")
    lg.setLevel(logging.INFO)
    have_fh = any(isinstance(h, logging.FileHandler) for h in lg.handlers)
    if not have_fh:
        fh = SafeRotatingFileHandler(log_path, maxBytes=10_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        lg.addHandler(fh)
    lg.propagate = False
    return lg


def load_config(file_path):
    if os.path.exists(file_path):
        with open(file_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}
