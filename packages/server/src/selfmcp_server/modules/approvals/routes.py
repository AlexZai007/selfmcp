"""``GET /i/<id>`` shows what is to be approved; ``POST /i/<id>`` decides (ARCH §7.1).

GET never acts: it loads the pending item and opens a challenge. POST needs, together:
``Origin`` = our origin, ``Sec-Fetch-Site: same-origin``, the CSRF token of this page
bound to the page cookie and to the challenge, and a proof that verifies (passkey
assertion with user verification, or a TOTP code). No session, cookie, button press or
link is a proof, so a notify sink, a model with a browser or another site cannot approve.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from selfmcp_core.contracts.approvals import (
    ApprovalError,
    ApprovalProof,
    ApprovalRateLimited,
    ApprovalRejected,
    ApprovalUsed,
    ChallengeExpired,
    ChallengeNotFound,
    PasskeyProof,
    TotpProof,
)
from selfmcp_core.scrub import scrub
from selfmcp_server.auth.guard import origin_of
from selfmcp_server.auth.passkeys import Signer
from selfmcp_server.modules.approvals.page import approve_page, result_page
from selfmcp_server.modules.approvals.service import Approvals
from selfmcp_server.modules.approvals.subjects import (
    Outcome,
    Pending,
    Subject,
    SubjectError,
    SubjectRegistry,
)

log = logging.getLogger(__name__)
MAX_BODY = 64 * 1024
COOKIE_TTL_S = 3600
UNAVAILABLE = "This cannot be approved right now: the vault service did not answer."
GONE = "Nothing is waiting for approval here. It may have been decided or expired."
_MESSAGES: dict[type[Exception], tuple[int, str]] = {
    ChallengeNotFound: (410, "This page expired. Open it again."),
    ChallengeExpired: (410, "This page expired. Open it again."),
    ApprovalUsed: (409, "This page was already used. Open it again."),
    ApprovalRateLimited: (429, "Too many attempts. Wait a few minutes and open it again."),
    ApprovalRejected: (403, "Not approved: the passkey or code did not verify."),
}


def _headers(nonce: str | None = None) -> dict[str, str]:
    # Referrer-Policy is ``same-origin``, not ``no-referrer``: with the latter a browser
    # sends ``Origin: null`` on the page's own form post, and the origin check below would
    # refuse the owner's typed code. Other origins still learn nothing (ADR 0049 #10).
    script = f"script-src 'nonce-{nonce}'; " if nonce else ""
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; {script}style-src 'unsafe-inline'; img-src data:; "
            "connect-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
        "Cache-Control": "no-store", "Referrer-Policy": "same-origin",
        "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff"}


def build_router(service: Approvals, subjects: SubjectRegistry, signer: Signer, *,
                 public_url: str) -> APIRouter:
    router = APIRouter()
    own_origin = origin_of(public_url)
    secure = urlsplit(public_url).scheme == "https"
    # ``__Host-`` needs Secure + Path=/; plain http (dev, tests) gets a path-scoped cookie
    cookie = "__Host-selfmcp_approve" if secure else "selfmcp_approve"

    def csrf_for(sid: str, challenge_id: str) -> str:
        return signer.sign({"t": "i-csrf", "ch": challenge_id,
                            "h": hashlib.sha256(sid.encode()).hexdigest()})

    def csrf_ok(request: Request, token: str, challenge_id: str) -> bool:
        sid = request.cookies.get(cookie) or ""
        data = signer.unsign(token) if token and sid else None
        return bool(data is not None and data.get("t") == "i-csrf"
                    and data.get("ch") == challenge_id and hmac.compare_digest(
                        str(data.get("h")), hashlib.sha256(sid.encode()).hexdigest()))

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin", "")
        return bool(origin and origin_of(origin) == own_origin
                    and request.headers.get("sec-fetch-site") == "same-origin")

    def html(body: str, status: int = 200, nonce: str | None = None) -> HTMLResponse:
        return HTMLResponse(body, status_code=status, headers=_headers(nonce))

    def answer(request: Request, wants_json: bool, status: int, *, ok: bool, message: str,
               outcome: Outcome | None = None, retry: str | None = None) -> Response:
        if wants_json:
            return JSONResponse(
                {"ok": ok, "message": message, "status": outcome.status if outcome else None,
                 "next": outcome.next_path if outcome else None},
                status_code=status, headers=_headers())
        return html(result_page(ok=ok, message=message, retry=retry,
                                next_path=outcome.next_path if outcome else None), status)

    @router.get("/i/{item_id}", include_in_schema=False)
    async def show(item_id: str, request: Request) -> Response:
        found = await subjects.find(item_id)
        if found is None:
            return html(result_page(ok=False, message=GONE), 404)
        _, pending = found
        try:
            ch = await service.challenge(pending.action, pending.target)
        except ApprovalRateLimited:
            return html(result_page(ok=False, message=_MESSAGES[ApprovalRateLimited][1]), 429)
        except ApprovalError:  # e.g. a vault action while vaultd does not answer
            return html(result_page(ok=False, message=UNAVAILABLE), 503)
        sid = request.cookies.get(cookie) or secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(16)
        resp = html(approve_page(pending=pending, methods=ch.methods, challenge=ch.id,
                                 csrf=csrf_for(sid, ch.id), public_key=ch.public_key,
                                 nonce=nonce), nonce=nonce)
        resp.set_cookie(cookie, sid, max_age=COOKIE_TTL_S, httponly=True, secure=secure,
                        samesite="strict", path="/" if secure else "/i")
        return resp

    async def read(request: Request) -> tuple[dict[str, Any], bool] | None:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return None
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype == "application/json":
            try:
                data = json.loads(raw)
            except ValueError:
                return None
            return (data, True) if isinstance(data, dict) else None
        form = await request.form()
        return {k: v for k, v in form.items() if isinstance(v, str)}, False

    @router.post("/i/{item_id}", include_in_schema=False)
    async def decide(item_id: str, request: Request) -> Response:
        if not same_origin(request):
            return JSONResponse({"error": "forbidden",
                                 "error_description": "cross-origin request rejected"},
                                status_code=403, headers=_headers())
        got = await read(request)
        if got is None:
            return JSONResponse({"error": "invalid_request"}, status_code=400,
                                headers=_headers())
        body, wants_json = got
        retry = f"/i/{item_id}"
        challenge_id = str(body.get("challenge") or "")
        if not csrf_ok(request, str(body.get("csrf") or ""), challenge_id):
            return answer(request, wants_json, 403, ok=False, retry=retry,
                          message="This page is out of date. Open it again.")
        decision = body.get("decision")
        if decision not in ("approve", "reject"):
            return answer(request, wants_json, 400, ok=False, message="Nothing was approved.")
        found = await subjects.find(item_id)
        if found is None:
            return answer(request, wants_json, 404, ok=False, message=GONE)
        subject, pending = found
        if decision == "reject" and not pending.can_reject:
            return answer(request, wants_json, 400, ok=False, message="Nothing was approved.")
        proof: ApprovalProof
        if isinstance(body.get("credential"), dict):
            proof = PasskeyProof(body["credential"])
        elif isinstance(body.get("totp"), str) and body["totp"].strip():
            proof = TotpProof(body["totp"].strip().replace(" ", "")[:12])
        else:  # a bare "press": no proof, no approval
            return answer(request, wants_json, 400, ok=False, retry=retry,
                          message="Not approved: a passkey or authenticator code is needed.")
        try:
            token = await service.verify(challenge_id, proof)
        except ApprovalError as exc:
            status, message = _MESSAGES.get(type(exc), (403, "Not approved."))
            return answer(request, wants_json, status, ok=False, message=message, retry=retry)
        if not token.covers(pending.action, pending.target):
            return answer(request, wants_json, 409, ok=False, retry=retry,
                          message="This changed while the page was open. Open it again.")
        return await act(request, wants_json, subject, pending, token,
                         approve=decision == "approve", retry=retry)

    async def act(request: Request, wants_json: bool, subject: Subject, pending: Pending,
                  token: Any, *, approve: bool, retry: str) -> Response:
        try:
            outcome = await subject.decide(pending, token, approve=approve, approvals=service)
        except ApprovalError:
            return answer(request, wants_json, 409, ok=False, retry=retry,
                          message="This approval could not be used. Open the page again.")
        except SubjectError as exc:
            return answer(request, wants_json, 409, ok=False, message=scrub(str(exc))[:300])
        except Exception as exc:
            # the owning module refused (expired draft, budget, name taken ...): its
            # messages are core-written; anything else is reported without detail
            known = getattr(exc, "code", None) is not None
            log.warning("approved action failed", extra={"fields": {
                "subject": subject.name, "error": type(exc).__name__}})
            text = scrub(str(exc))[:300] if known else "see the server log"
            return answer(request, wants_json, 409, ok=False,
                          message=f"Approved, but it could not be completed: {text}")
        return answer(request, wants_json, 200, ok=outcome.ok, message=outcome.message,
                      outcome=outcome)

    return router
