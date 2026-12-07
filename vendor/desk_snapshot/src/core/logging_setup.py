"""Consistent, auditable logging for the paper trading daemons.

The supervisor redirects each daemon's stdout/stderr into an individual log
file.  This module gives those records an unambiguous UTC timestamp, process
identity, and supervisor run identifier so an appended log cannot be mistaken
for a single uninterrupted session.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import TextIO


def current_run_id() -> str:
    """Return the supervisor-provided run id, or a safe direct-run fallback."""
    return (
        os.environ.get("SMART_TRADING_RUN_ID")
        or f"manual-{os.getpid()}"
    )


class UTCFormatter(logging.Formatter):
    """Formatter that always emits ISO-8601 UTC timestamps."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        value = datetime.fromtimestamp(record.created, timezone.utc)
        return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class RunContextFilter(logging.Filter):
    """Attach stable run/process context to every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = current_run_id()
        return True


LOG_FORMAT = "%(asctime)s run=%(run_id)s pid=%(process)d %(levelname)s %(name)s %(message)s"


def configure_logging(*, level: int = logging.INFO, stream: TextIO | None = None) -> None:
    """Configure a daemon root logger without disturbing test-installed handlers."""
    root = logging.getLogger()
    if root.handlers:
        return

    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(UTCFormatter(LOG_FORMAT))
    handler.addFilter(RunContextFilter())
    root.addHandler(handler)
    root.setLevel(level)
