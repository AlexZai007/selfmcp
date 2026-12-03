"""Files store and signed URLs (PLAN M4; ARCH §4.12, §16 ``file``; ADR 0050).

Large results (> 200 KB text or any binary) and connector attachments go to
``/data/files/<yyyy>/<id>`` (not git) and reach the model as ``{url, mime, size, preview}``
with a signed, expiring URL. Files are collected after 30 days unless saved.
The signing rule is here (pure, stdlib) so the app, the panel and tests share it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol

FILE_ID_RE = re.compile(r"^f_[A-Za-z0-9_-]{16,40}$")
FILES_ROOT = "files"  # under the data dir
URL_PREFIX = "/files/"
URL_TTL = timedelta(hours=24)
URL_TTL_MAX = timedelta(days=7)
FILE_TTL = timedelta(days=30)  # GC unless ``saved``
LARGE_TEXT_BYTES = 200 * 1024  # results above this go to the store (ARCH §4.12)
MAX_FILE_BYTES = 100 * 1024 * 1024
PREVIEW_CHARS = 400
SIG_KEY_BYTES = 32

Disposition = Literal["inline", "attachment"]
# MIME types served ``inline``; everything else is forced to ``attachment`` so an uploaded
# HTML/SVG can never run script on the panel origin.
INLINE_MIME: frozenset[str] = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf", "text/plain",
    "audio/mpeg", "audio/ogg", "video/mp4",
})


class FileNotFound(LookupError):
    pass


class FileTooLarge(ValueError):
    pass


class BadSignature(PermissionError):
    pass


@dataclass(frozen=True)
class FileRecord:
    id: str
    mime: str
    size: int
    sha256: str
    name: str  # display name, sanitised; never a path
    created_at: datetime
    expires_at: datetime | None  # None when saved
    saved: bool = False
    principal_id: str = "owner"
    upstream_id: str | None = None  # connector instance that produced it
    call_id: str | None = None


@dataclass(frozen=True)
class GcReport:
    removed: int
    freed_bytes: int
    kept_saved: int


def effective_disposition(mime: str, wanted: Disposition) -> Disposition:
    return wanted if mime in INLINE_MIME else "attachment"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _mac(key: bytes, file_id: str, exp: int, disposition: Disposition) -> str:
    msg = b"selfmcp.file.v1\x00" + b"\x00".join(
        (file_id.encode(), str(exp).encode(), disposition.encode()))
    return _b64(hmac.new(key, msg, hashlib.sha256).digest()[:24])


def sign_url(key: bytes, file_id: str, *, now: datetime, ttl: timedelta = URL_TTL,
             disposition: Disposition = "inline") -> str:
    """``/files/<id>?e=<unix>&d=<i|a>&s=<mac>``: relative; the caller prefixes the host."""
    if len(key) < SIG_KEY_BYTES:
        raise ValueError("signing key too short")
    if not FILE_ID_RE.fullmatch(file_id):
        raise ValueError("bad file id")
    ttl = min(ttl, URL_TTL_MAX)
    exp = int((now + ttl).timestamp())
    d = "a" if disposition == "attachment" else "i"
    return f"{URL_PREFIX}{file_id}?e={exp}&d={d}&s={_mac(key, file_id, exp, disposition)}"


_EXPIRY_RE = re.compile(r"[0-9]{1,12}")


def verify_url(key: bytes, file_id: str, *, e: str, d: str, s: str,
               now: datetime) -> Disposition:
    """Check a signed URL's parts; returns the signed disposition or raises
    ``BadSignature``. Constant-time compare; expiry checked after the MAC."""
    # ASCII digits only: str.isdigit() accepts e.g. superscripts that int() rejects
    if (not FILE_ID_RE.fullmatch(file_id) or d not in ("i", "a")
            or not _EXPIRY_RE.fullmatch(e)):
        raise BadSignature("malformed")
    disposition: Disposition = "attachment" if d == "a" else "inline"
    if not hmac.compare_digest(_mac(key, file_id, int(e), disposition), s):
        raise BadSignature("signature")
    if int(e) < int(now.timestamp()):
        raise BadSignature("expired")
    return disposition


class FileStore(Protocol):
    """WS-Files. ``put`` streams to disk, hashes, and writes the ``file`` row; ``gc`` removes
    expired, unsaved files (server data under ``/data/files``, not user documents)."""

    async def put(self, data: bytes | AsyncIterator[bytes], *, mime: str, name: str,
                  principal_id: str = "owner", upstream_id: str | None = None,
                  call_id: str | None = None, ttl: timedelta = FILE_TTL) -> FileRecord: ...
    async def get(self, file_id: str) -> FileRecord | None: ...
    def open(self, file_id: str) -> AsyncIterator[bytes]: ...
    async def save(self, file_id: str) -> FileRecord: ...  # keep forever
    async def signed_url(self, file_id: str, *, ttl: timedelta = URL_TTL,
                         disposition: Disposition = "inline") -> str: ...
    async def gc(self, now: datetime) -> GcReport: ...
