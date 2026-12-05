"""One structured logger: allow-listed fields only, every line scrubbed (ARCH §12.1)."""

from __future__ import annotations

import json
import logging
import re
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


# Share-link capability tokens (ARCH §15A.2, ADR 0088 #1, G1/G21): any ``/s/<segment>`` in
# a log line becomes ``/s/?`` (same rule as ``contracts.spaces.redact_share_path``; the
# uvicorn access log reaches this formatter too, since uvicorn runs with log_config=None).
# Public note links (``/p/<token>``, ADR 0097) follow the same rule.
_SHARE_SEG = re.compile(r"/([sp])/[^/?#\s\"']+")


def redact_paths(text: str) -> str:
    return _SHARE_SEG.sub(r"/\1/?", text) if "/s/" in text or "/p/" in text else text


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_paths(obj)
    if isinstance(obj, dict):
        return {k: _redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_redact_obj(v) for v in obj]
    return obj


class ScrubbingJsonFormatter(logging.Formatter):
    def __init__(self, as_json: bool = True) -> None:
        super().__init__()
        self.as_json = as_json

    def format(self, record: logging.LogRecord) -> str:
        fields: dict[str, Any] = getattr(record, "fields", None) or {}
        kept = {k: _redact_obj(scrub_obj(v)) for k, v in fields.items() if k in ALLOWED_FIELDS}
        msg = redact_paths(scrub(record.getMessage()))
        if record.exc_info:
            msg += " | " + redact_paths(scrub(self.formatException(record.exc_info)))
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
