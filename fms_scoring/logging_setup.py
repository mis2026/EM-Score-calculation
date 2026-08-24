"""Rotating file logging, so a failed overnight run leaves a trail."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FILE = "fms_scoring.log"
_CONFIGURED = False


def setup_logging(level: int = logging.INFO, log_file: str = LOG_FILE) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return

    formatter = logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    root = logging.getLogger("fms_scoring")
    root.setLevel(level)

    try:
        handler = RotatingFileHandler(
            Path(log_file), maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
    except OSError:
        # A read-only deployment target must not stop the app from running.
        pass

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    _CONFIGURED = True
