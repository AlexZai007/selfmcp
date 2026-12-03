"""Minimal blocking HTTP/1.1 (standard library only, one request per connection).

The bridge needs a few JSON routes and one SSE stream. asyncio alone would put the bridge at
~23 MB RSS (it imports ssl and much more), over the 15 MB budget (ADR 0020 #34), so the bridge
uses threads and this parser. Every limit is a hard cap: the peer is not trusted.
"""

from __future__ import annotations

import json
from _operator import _compare_digest  # what hmac.compare_digest falls back to; no OpenSSL
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any, BinaryIO

MAX_HEADER_LINE = 8 * 1024
MAX_HEADERS = 64
READ_TIMEOUT_S = 30.0

REASONS = {200: "OK", 202: "Accepted", 204: "No Content", 400: "Bad Request",
           401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
           408: "Request Timeout", 409: "Conflict", 413: "Payload Too Large",
           415: "Unsupported Media Type", 429: "Too Many Requests",
           500: "Internal Server Error", 502: "Bad Gateway", 503: "Service Unavailable",
           504: "Gateway Timeout"}


class HttpError(Exception):
    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message or REASONS.get(status, "error"))
        self.status = status
        self.message = message or REASONS.get(status, "error")


class Request:
    __slots__ = ("body", "headers", "method", "path", "query")

    def __init__(self, method: str, path: str, query: dict[str, str],
                 headers: dict[str, str], body: bytes = b"") -> None:
        self.method, self.path, self.query = method, path, query
        self.headers, self.body = headers, body

    def json(self) -> Any:
        try:
            return json.loads(self.body or b"null")
        except (ValueError, UnicodeDecodeError):
            raise HttpError(400, "body is not JSON") from None


def _line(rfile: BinaryIO) -> bytes:
    line = rfile.readline(MAX_HEADER_LINE + 1)
    if len(line) > MAX_HEADER_LINE:
        raise HttpError(413, "header line too long")
    if not line:
        raise HttpError(400, "incomplete request")
    return line


def read_request(rfile: BinaryIO, max_body: int) -> Request:
    first = _line(rfile).decode("latin-1").rstrip("\r\n")
    parts = first.split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise HttpError(400, "bad request line")
    method, target = parts[0].upper(), parts[1]
    headers: dict[str, str] = {}
    while True:
        line = _line(rfile).decode("latin-1").rstrip("\r\n")
        if not line:
            break
        if ":" not in line or len(headers) >= MAX_HEADERS:
            raise HttpError(400, "bad header")
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    if "transfer-encoding" in headers:
        raise HttpError(400, "chunked bodies are not accepted")
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        raise HttpError(400, "bad content-length") from None
    if length < 0:
        raise HttpError(400, "bad content-length")
    if length > max_body:
        raise HttpError(413, f"body over {max_body} bytes")
    body = rfile.read(length) if length else b""
    if len(body) != length:
        raise HttpError(400, "incomplete body")
    path, _, qs = target.partition("?")
    query = {}
    for pair in qs.split("&"):
        if pair:
            k, _, v = pair.partition("=")
            query[k] = v  # values are plain numbers; nothing is percent-decoded
    return Request(method=method, path=path, query=query, headers=headers, body=body)


def encode_response(status: int, body: bytes | Any = b"", *, content_type: str | None = None,
                    headers: dict[str, str] | None = None) -> bytes:
    if not isinstance(body, bytes):
        body = json.dumps(body, separators=(",", ":")).encode()
        content_type = content_type or "application/json"
    lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}",
             f"Content-Length: {len(body)}", "Connection: close"]
    if content_type:
        lines.append(f"Content-Type: {content_type}")
    for k, v in (headers or {}).items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def sse_head(headers: dict[str, str] | None = None) -> bytes:
    lines = ["HTTP/1.1 200 OK", "Content-Type: text/event-stream", "Cache-Control: no-store",
             "Connection: close"]
    for k, v in (headers or {}).items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def sse_event(data: Any, pending: Any = None) -> bytes:
    """One message event. ``pending`` (the ids of the app's requests that were waiting for
    the child when it sent this) travels as an extra SSE field, outside the message."""
    tag = b"" if pending is None else \
        b"pending: " + json.dumps(pending, separators=(",", ":")).encode() + b"\n"
    return b"event: message\n" + tag + b"data: " + \
        json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


def bearer_ok(req: Request, token: str) -> bool:
    if not token:
        return False
    got = req.headers.get("authorization", "")
    if not got.lower().startswith("bearer "):
        return False
    return bool(_compare_digest(got[7:].strip().encode(), token.encode()))
