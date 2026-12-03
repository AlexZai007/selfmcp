"""``GET /files/<id>?e=&d=&s=``: serve a stored file to whoever holds a valid signed URL.

The signature is the only credential (models and clients fetch without a session), so:
constant-time check before any lookup result is revealed, one answer (403) for a bad,
expired or foreign signature, ``Content-Disposition`` from the *signed* disposition and
the MIME allow-list (HTML/SVG/JS are always downloads), ``nosniff`` and a sandboxing CSP
so nothing served here can run script on our origin.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse

from selfmcp_core.contracts.files import (
    URL_PREFIX,
    BadSignature,
    FileNotFound,
    effective_disposition,
    verify_url,
)

FILE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "private, max-age=300",
}


def _disposition(kind: str, name: str) -> str:
    ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\;' else "_" for c in name)
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def _deny(status: int) -> Response:
    return Response(status_code=status, headers={"Cache-Control": "no-store",
                                                 "X-Content-Type-Options": "nosniff"})


def build_router(store: Callable[[], Any]) -> APIRouter:
    """``store()`` returns the ``DiskFileStore`` (resolved per request)."""
    router = APIRouter()

    async def serve(request: Request, file_id: str) -> Response:
        fs = store()
        q = request.query_params
        try:
            signed = verify_url(fs.key, file_id, e=q.get("e", ""), d=q.get("d", ""),
                                s=q.get("s", ""), now=fs.clock.now())
        except BadSignature:
            return _deny(403)
        rec = await fs.get(file_id)
        if rec is None:
            return _deny(404)  # valid signature, file collected: say gone, nothing else
        kind = effective_disposition(rec.mime, signed)
        headers = {**FILE_HEADERS, "Content-Disposition": _disposition(kind, rec.name),
                   "Content-Length": str(rec.size), "ETag": f"\"{rec.sha256[:32]}\""}
        mime = rec.mime if kind == "inline" else (
            rec.mime if rec.mime not in ("text/html", "image/svg+xml", "application/xhtml+xml",
                                         "text/javascript", "application/javascript")
            else "application/octet-stream")
        if request.method == "HEAD":
            return Response(status_code=200, headers=headers, media_type=mime)
        body = fs.open(file_id)
        try:
            first = await body.__anext__()
        except StopAsyncIteration:
            first = b""
        except FileNotFound:
            return _deny(404)

        async def stream() -> Any:
            if first:
                yield first
            async for chunk in body:
                yield chunk

        return StreamingResponse(stream(), status_code=200, headers=headers, media_type=mime)

    router.add_api_route(URL_PREFIX + "{file_id}", serve, methods=["GET", "HEAD"],
                         include_in_schema=False)
    return router
