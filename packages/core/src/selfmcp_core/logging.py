"""One structured logger: allow-listed fields only, every line scrubbed (ARCH §12.1)."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from selfmcp_core.scrub import scrub, scrub_obj

# Extra fields a log call may attach (``log.info("x", extra={"fields": {...}})``).
ALLOWED_FIELDS = frozenset({
    "module", "event", "call_id", "job_id", "draft_id", "tool", "upstream", "status",
    "duration_ms", "client_family", "connection_id", "version", "count", "error_code",
    "path", "method", "http_status",
})


class ScrubbingJsonFormatter(logging.Formatter):
    def __init__(self, as_json: bool = True) -> None:
        super().__init__()
        self.as_json = as_json

    def format(self, record: logging.LogRecord) -> str:
        fields: dict[str, Any] = getattr(record, "fields", None) or {}
        kept = {k: scrub_obj(v) for k, v in fields.items() if k in ALLOWED_FIELDS}
        msg = scrub(record.getMessage())
        if record.exc_info:
            msg += " | " + scrub(self.formatException(record.exc_info))
        if not self.as_json:
            extra = " ".join(f"{k}={v}" for k, v in kept.items())
            return f"{record.levelname} {record.name}: {msg} {extra}".rstrip()
        doc = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": msg,
            **kept,
        }
        return json.dumps(doc, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", as_json: bool = True) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ScrubbingJsonFormatter(as_json=as_json))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
