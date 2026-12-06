"""``/setup/api/*`` (ADR 0071). JSON in and out; errors are ``{"error": "<plain reason>"}``
(plus ``"reauth": true`` when the installer must sign in again). Wire format of the owner
setup calls: ``selfmcp_installer.wizard.owner_api``; of the installer API:
``selfmcp_installer.upload.http``.

Nothing here is cached by a browser or a proxy (``Cache-Control: no-store``), and no
secret a call receives is ever logged: bodies are read here and passed on, never echoed.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from selfmcp_server.setup_api.service import SetupError, SetupService

MAX_JSON = 1_000_000
MAX_FILE = 50_000_000
MAX_DOC_JSON = 70_000_000  # a 50 MB document, base64
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers=NO_STORE)


def _err(e: SetupError) -> JSONResponse:
    body: dict[str, Any] = {"error": str(e)}
    if e.reauth:
        body["reauth"] = True
    return _json(body, e.status)


def _bearer(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h[:7].lower() == "bearer " else None


def _ip(request: Request) -> str:
    from selfmcp_server.auth.clientip import current_client_ip

    return current_client_ip() or (request.client.host if request.client else "unknown")


async def read_limited(request: Request, limit: int) -> bytes:
    """The body, refused as soon as it passes ``limit`` (never buffered whole first):
    ``POST /session`` takes anonymous callers."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise SetupError(413, "the request is too large")
        except ValueError:
            raise SetupError(400, "bad Content-Length") from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise SetupError(413, "the request is too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _body(request: Request, limit: int = MAX_JSON) -> dict[str, Any]:
    raw = await read_limited(request, limit)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise SetupError(400, "the request is not JSON") from None
    if not isinstance(data, dict):
        raise SetupError(400, "the request must be a JSON object")
    return data


Handler = Callable[[Request], Awaitable[Any]]


def build_router(svc: SetupService) -> APIRouter:
    router = APIRouter(prefix="/setup/api", include_in_schema=False)

    def setup_call(fn: Handler) -> Callable[[Request], Awaitable[Response]]:
        """Owner setup: the one-time setup token is the bearer."""
        async def run(request: Request) -> Response:
            if not svc.tokens.check(_bearer(request)):
                return _json({"error": "the setup token is missing, wrong or expired"}, 401)
            try:
                return _json(await fn(request))
            except SetupError as e:
                return _err(e)
        return run

    def installer_call(fn: Callable[[Request, Any], Awaitable[Any]], *,
                       approve: bool = False) -> Callable[[Request], Awaitable[Response]]:
        """Installer API: an owner session is the bearer (``approve``: a recent one)."""
        async def run(request: Request) -> Response:
            try:
                sess = svc.session(_bearer(request), approve=approve, ip=_ip(request))
                out = await fn(request, sess)
            except SetupError as e:
                return _err(e)
            return out if isinstance(out, Response) else _json(out)
        return run

    # ---------------------------------------------------------- owner setup

    async def status(rq: Request) -> Any:
        return await svc.status()

    async def owner(rq: Request) -> Any:
        b = await _body(rq)
        vp = b.get("vault_password")
        return {"recovery_phrase": await svc.create_owner(
            b.get("password"), vp if isinstance(vp, str) and vp else None)}

    async def passkey_link(rq: Request) -> Any:
        b = await _body(rq)
        return {"url": await svc.passkey_link(str(b.get("device") or ""))}

    async def totp(rq: Request) -> Any:
        return await svc.totp_begin()

    async def totp_confirm(rq: Request) -> Any:
        b = await _body(rq)
        return await svc.totp_confirm(b.get("code"), _ip(rq))

    async def statistics(rq: Request) -> Any:
        b = await _body(rq)
        await svc.set_statistics(b.get("enabled"))
        return {}

    async def backup(rq: Request) -> Any:
        b = await _body(rq)
        return await svc.set_backup(b.get("kind"), b.get("settings") or {},
                                    b.get("secrets") or {})

    async def rotate(rq: Request) -> Any:
        b = await _body(rq)
        vp = b.get("vault_password")
        return {"recovery_phrase": await svc.rotate_recovery(
            str(b.get("password") or ""), _ip(rq),
            vp if isinstance(vp, str) and vp else None)}

    async def backup_password(rq: Request) -> Any:
        b = await _body(rq)
        return {"restic_password": await svc.backup_password(str(b.get("password") or ""),
                                                             _ip(rq))}

    async def recovery_codes(rq: Request) -> Any:
        b = await _body(rq)
        return {"recovery_codes": await svc.new_recovery_codes(
            str(b.get("password") or ""), _ip(rq))}

    for path, fn, method in (
            ("/status", status, "GET"), ("/owner", owner, "POST"),
            ("/passkey-link", passkey_link, "POST"), ("/totp", totp, "POST"),
            ("/totp/confirm", totp_confirm, "POST"), ("/statistics", statistics, "POST"),
            ("/backup", backup, "POST"), ("/recovery/rotate", rotate, "POST"),
            ("/backup/password", backup_password, "POST"),
            ("/totp/recovery-codes", recovery_codes, "POST")):
        router.add_api_route(path, setup_call(fn), methods=[method])

    # ---------------------------------------------------------- sign-in

    @router.post("/session")
    async def session(request: Request) -> Response:
        try:
            b = await _body(request)
            vp = b.get("vault_password")
            raw, s = await svc.sign_in(str(b.get("password") or ""), str(b.get("code") or ""),
                                       vp if isinstance(vp, str) and vp else None,
                                       _ip(request))
        except SetupError as e:
            return _err(e)
        return _json({"session": raw, "session_id": s.id, "factor": s.factor,
                      "authenticated_at": s.authenticated_at.isoformat(),
                      "expires_at": s.expires_at.isoformat()})

    @router.delete("/session")
    async def sign_out(request: Request) -> Response:
        """Sign the installer out (it does so when the install is done)."""
        return _json({"signed_out": svc.sign_out(_bearer(request))})

    # ---------------------------------------------------------- installer API

    async def register_device(rq: Request, s: Any) -> Any:
        b = await _body(rq)
        return await svc.register_device(b.get("name"), b.get("os"), b.get("facts") or {},
                                         s)

    async def issue_token(rq: Request, s: Any) -> Any:
        b = await _body(rq)
        return await svc.issue_token(rq.path_params["device_id"], b.get("purpose"),
                                     b.get("client"), b.get("ttl_days"), s)

    async def put_local_entries(rq: Request, _s: Any) -> Any:
        b = await _body(rq)
        return await svc.put_local_entries(rq.path_params["device_id"], b.get("entries"))

    async def put_secret(rq: Request, _s: Any) -> Any:
        b = await _body(rq)
        return {"ref": await svc.put_secret(b.get("title"), b.get("value"), b.get("kind"))}

    async def read_secret(rq: Request, _s: Any) -> Any:
        b = await _body(rq)
        return {"value": await svc.read_secret(b.get("ref"))}

    async def put_document(rq: Request, _s: Any) -> Any:
        b = await _body(rq, MAX_DOC_JSON)
        try:
            data = base64.b64decode(str(b.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise SetupError(400, "data must be base64") from None
        return {"ref": await svc.put_document(b.get("title"), b.get("filename"), data)}

    async def create_draft(rq: Request, _s: Any) -> Any:
        b = await _body(rq)
        return {"id": await svc.create_draft(b.get("manifest"), b.get("secret_refs") or {},
                                             b.get("origin"))}

    async def connect(rq: Request, _s: Any) -> Any:
        b = await _body(rq)
        return await svc.connect(b.get("entry"), b.get("files"), b.get("origin"))

    async def connections(rq: Request, _s: Any) -> Any:
        return {"connections": await svc.connections()}

    async def put_file(rq: Request, _s: Any) -> Any:
        path = rq.query_params.get("path") or ""
        try:
            data = await read_limited(rq, MAX_FILE)
        except SetupError as e:
            if e.status != 413:
                raise
            raise SetupError(413, "the file is larger than 50 MB") from None
        return {"sha256": await svc.put_file(path, data)}

    async def manifest(rq: Request, _s: Any) -> Any:
        return {"files": await svc.manifest()}

    async def backup_status(rq: Request, _s: Any) -> Any:
        return await svc.backup_status()

    for path, ifn, method, approve in (
            ("/devices", register_device, "POST", True),
            ("/devices/{device_id}/tokens", issue_token, "POST", True),
            ("/devices/{device_id}/local-mcps", put_local_entries, "PUT", False),
            ("/vault/items", put_secret, "POST", False),
            ("/vault/items/read", read_secret, "POST", True),
            ("/vault/documents", put_document, "POST", False),
            ("/drafts", create_draft, "POST", False),
            ("/connect", connect, "POST", True),
            ("/connections", connections, "GET", False),
            ("/files", put_file, "PUT", False),
            ("/manifest", manifest, "GET", False),
            ("/backup/status", backup_status, "GET", False)):
        router.add_api_route(path, installer_call(ifn, approve=approve), methods=[method])
    return router
