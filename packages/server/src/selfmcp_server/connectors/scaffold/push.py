"""``selfmcp connector push <dir>`` (ARCH §4.14 item 3, ADR 0057).

Device side: ``pack_folder`` makes the same deterministic tar.gz the server packs (no
``.git``, ``node_modules``, caches or symlinks) and ``push_folder`` POSTs it to
``<server>/api/connectors/push`` with an owner token that has ``connectors:write``. Server
side: ``build_push_router`` checks the bearer token and files an install review (trust
``user``); nothing installs until the owner approves it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.scaffold import PUSH_MAX_BYTES, ScaffoldRefused
from selfmcp_core.contracts.scopes import expand

PUSH_PATH = "/api/connectors/push"
SCOPE = "connectors:write"

Verify = Callable[[str], Awaitable[Principal | None]]
Push = Callable[[bytes], Awaitable[str]]


def pack_folder(folder: Path) -> bytes:
    from selfmcp_server.connectors.runner import pack_dir

    if not (folder / "selfmcp.connector.yaml").is_file():
        raise ScaffoldRefused("bad_manifest", "selfmcp.connector.yaml missing in the folder")
    data = pack_dir(folder)
    if len(data) > PUSH_MAX_BYTES:
        raise ScaffoldRefused("too_large", f"folder packs to more than {PUSH_MAX_BYTES} bytes")
    return data


async def push_folder(folder: Path, server: str, token: str, *,
                      transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    data = pack_folder(folder)
    async with httpx.AsyncClient(base_url=server.rstrip("/"), transport=transport,
                                 timeout=120) as c:
        r = await c.post(PUSH_PATH, content=data,
                         headers={"Authorization": f"Bearer {token}",
                                  "Content-Type": "application/gzip"})
    try:
        body: dict[str, Any] = r.json()
    except ValueError:
        body = {"error": r.text[:200]}
    if r.status_code >= 400:
        raise ScaffoldRefused(str(body.get("error", "push_failed")), str(body.get("detail", "")))
    return body


def build_push_router(verify: Verify, push: Push, *, review_url: Callable[[str], str]
                      ) -> APIRouter:
    router = APIRouter()

    @router.post(PUSH_PATH)
    async def push_route(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization", "")
        principal = await verify(auth[7:]) if auth.startswith("Bearer ") else None
        if principal is None:
            return JSONResponse({"error": "unauthorized"}, 401,
                                headers={"WWW-Authenticate": "Bearer"})
        if not principal.is_owner or SCOPE not in expand(principal.scopes):
            return JSONResponse({"error": "insufficient_scope", "detail": SCOPE}, 403)
        length = request.headers.get("content-length") or "0"
        if not length.isdigit():
            return JSONResponse({"error": "bad_request", "detail": "Content-Length"}, 400)
        if int(length) > PUSH_MAX_BYTES:
            return JSONResponse({"error": "too_large"}, 413)
        buf = bytearray()
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > PUSH_MAX_BYTES:
                return JSONResponse({"error": "too_large"}, 413)
        try:
            rid = await push(bytes(buf))
        except ScaffoldRefused as e:
            return JSONResponse({"error": e.code, "detail": e.detail[:300]}, 422)
        return JSONResponse({"review_id": rid, "review_url": review_url(rid),
                             "status": "pending_review"}, 202)

    return router
