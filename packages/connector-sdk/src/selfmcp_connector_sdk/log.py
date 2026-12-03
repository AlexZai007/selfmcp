"""Logging that never prints registered secrets (setup answers, secret outputs).

Core scrubs runner output again before persisting it (ARCH §4.11); this is the first line.
"""

from __future__ import annotations

import logging
import threading

MIN_LEN = 4
_lock = threading.Lock()
_values: set[str] = set()
REDACTED = "[redacted]"


def register_secret(value: str) -> None:
    if value and len(value) >= MIN_LEN:
        with _lock:
            _values.add(value)


def redact(text: str) -> str:
    with _lock:
        values = sorted(_values, key=len, reverse=True)
    for v in values:
        if v in text:
            text = text.replace(v, REDACTED)
    return text


class ScrubFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        return True


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not any(isinstance(f, ScrubFilter) for f in logger.filters):
        logger.addFilter(ScrubFilter())
    return logger
