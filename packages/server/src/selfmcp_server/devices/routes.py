"""``POST /api/device/facts`` (ARCH §5.5, ADR 0020 #30, IMP-3/IMP-4).

Only a token whose scope set is exactly ``{device:facts}`` is accepted (the ``mcp``
catch-all and Full-assistant tokens are refused), only for the token's own device, only
for owners. The body may name ``device_id``; it must equal the token's device. Facts are
validated against the vocabulary; dropped values are never echoed back.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from selfmcp_server.devices.identity import DEVICE_CLAIM, PRINCIPAL_CLAIM, DeviceAwareVerifier
from selfmcp_server.devices.identity import is_facts_only as _facts_only
from selfmcp_server.devices.registry import DeviceError

MAX_BODY = 16384
NO_STORE = {"Cache-Control": "no-store"}


def _err(status: int, error: str, description: str) -> JSONResponse:
    headers = dict(NO_STORE)
    if status == 401:
        headers["WWW-Authenticate"] = 'Bearer error="invalid_token"'
    elif status == 403:
        headers["WWW-Authenticate"] = (f'Bearer error="{error}", scope="device:facts"'
                                       if error == "insufficient_scope" else "Bearer")
    return JSONResponse({"error": error, "error_description": description},
                        status_code=status, headers=headers)


def build_router(verifier: DeviceAwareVerifier) -> APIRouter:
    """``verifier`` must be built with ``allow_facts_only=True``."""
    router = APIRouter()

    @router.post("/api/device/facts", include_in_schema=False)
    async def report_facts(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return _err(401, "invalid_token", "bearer token required")
        at = await verifier.verify_token(auth[7:].strip())
        if at is None or not at.claims:
            return _err(401, "invalid_token", "token is invalid, expired or revoked")
        principal = at.claims.get(PRINCIPAL_CLAIM)
        device = at.claims.get(DEVICE_CLAIM)
        if principal is None or not principal.is_owner:
            return _err(403, "forbidden", "guests cannot report device facts")
        if not _facts_only(principal.scopes):
            return _err(403, "insufficient_scope",
                        "this endpoint accepts only a device helper token "
                        "(scope exactly device:facts)")
        if device is None:
            return _err(403, "forbidden", "token is not bound to a registered device")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _err(413, "invalid_request", "body too large")
        try:
            body: Any = json.loads(raw or b"{}")
        except ValueError:
            return _err(400, "invalid_request", "body must be JSON")
        if not isinstance(body, dict) or not isinstance(body.get("facts"), dict):
            return _err(400, "invalid_request", 'body must be {"facts": {...}}')
        named = body.get("device_id")
        if named is not None:
            try:
                same = uuid.UUID(str(named)) == device.id
            except ValueError:
                same = False
            if not same:
                return _err(403, "forbidden", "a token can only report its own device")
        try:
            rep = await verifier.registry.report_facts(device.id, body["facts"],
                                                       source="helper")
        except DeviceError:
            return _err(401, "invalid_token", "device is revoked")
        return JSONResponse({"device_id": str(device.id), "accepted": len(rep.accepted),
                             "dropped": rep.dropped}, headers=NO_STORE)

    return router
