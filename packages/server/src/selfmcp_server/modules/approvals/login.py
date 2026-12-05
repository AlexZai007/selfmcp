"""Passkey sign-in to the panel: ``GET/POST /i/login`` (ARCH §5.4, §6.3).

Passkey only: this page never asks for a password, so a link to it in a model-written
message cannot phish one (the password + code form is the panel's own ``/panel/login``).
A verified assertion creates a ``passkey`` panel session (``strong``, ``fresh``). When the
passkey carries a PRF output the vault is unlocked in the same tap, or - if the vault is
already unlocked - the passkey is enrolled for later one-tap unlocks. Vault trouble never
fails the sign-in.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import Environment, select_autoescape

from selfmcp_core.brand import brand_page
from selfmcp_core.contracts.approvals import (
    TOKEN_TTL,
    ApprovalTarget,
    ApprovalToken,
    PasskeyProof,
    b64url,
    b64url_decode,
    challenge_digest,
)
from selfmcp_core.contracts.panel import SESSION_COOKIE, SESSION_TTL, PanelSessions
from selfmcp_core.contracts.vault import VaultClient
from selfmcp_server.auth.guard import origin_of
from selfmcp_server.auth.passkeys import Assertion, PasskeyError, Passkeys, Signer
from selfmcp_server.auth.ratelimit import SlidingWindow
from selfmcp_server.modules.approvals.network import rate_key
from selfmcp_server.modules.approvals.page import _STYLE, SCRIPT, embed_json
from selfmcp_server.modules.approvals.routes import MAX_BODY, _headers

log = logging.getLogger(__name__)
PLAIN_COOKIE = "selfmcp_panel"  # http (local dev): a ``__Host-`` cookie needs https
PANEL_HOME = "/panel/"

_LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="same-origin"><title>SelfMCP - sign in</title>
<style>__STYLE__</style></head><body><div class="card" id="main">
<h1>Sign in to your SelfMCP panel</h1>
{% if ready %}<p id="msg" class="err" role="alert"></p>
<div class="row"><button type="button" id="approve">Sign in with passkey</button></div>
<noscript><p class="warn">Passkeys need JavaScript on this page.</p></noscript>
{% else %}<p class="warn">No passkey is registered on this server yet.</p>{% endif %}
<p><small><a href="/panel/login">Use your password and authenticator code instead</a>
</small></p></div>
{% if ready %}<script type="application/json" id="d">{{ data }}</script>
<script nonce="{{ nonce }}">{% raw %}__SCRIPT__{% endraw %}</script>{% endif %}</body></html>"""

_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_login = _env.from_string(brand_page(
    _LOGIN.replace("__STYLE__", _STYLE).replace("__SCRIPT__", SCRIPT)))


async def prf_challenge(passkeys: Passkeys, vault: VaultClient | None,
                        owner: uuid.UUID) -> tuple[bytes | None, dict[str, str]]:
    """The sign-in challenge that also enrols one key for one-tap unlock (ADR 0048 #1, #3).

    vaultd adds a PRF wrap only for a ``passkey.prf`` approval signed by that very key over
    a nonce it issued. So when the vault is open and a PRF-capable pinned key has no wrap
    yet, the sign-in assertion is made over exactly that challenge. The key that will sign
    is not known in advance: the first key without a wrap is the candidate, any other key
    just signs in and gets its turn on a later sign-in. Best effort."""
    if vault is None:
        return None, {}
    try:
        if (await vault.status()).state != "unlocked":
            return None, {}
        capable = {r.id for r in await passkeys.list(owner) if r.prf_salt is not None}
        cid = next((p.credential_id for p in await vault.passkey_list()
                    if p.prf is False and p.credential_id in capable), None)
        if cid is None:
            return None, {}
        nonce, _ = await vault.approval_challenge("passkey.prf", ApprovalTarget(cid))
    except Exception as exc:
        log.info("prf enrolment not offered",
                 extra={"fields": {"error": type(exc).__name__}})
        return None, {}
    return (challenge_digest("passkey.prf", ApprovalTarget(cid), nonce),
            {"p": cid, "n": b64url(nonce)})


def _prf_approval(passkeys: Passkeys, got: Assertion, credential: Mapping[str, Any],
                  state: str) -> ApprovalToken | None:
    extra = passkeys.state_extra(state)
    if extra.get("p") != got.passkey.id or not extra.get("n"):
        return None
    now = passkeys.clock.now()
    return ApprovalToken(
        challenge_id="i-login", action="passkey.prf", target=ApprovalTarget(got.passkey.id),
        method="passkey", nonce=b64url_decode(extra["n"]), issued_at=now,
        expires_at=now + TOKEN_TTL, verified_by="vaultd", credential_id=got.passkey.id,
        proof=PasskeyProof(credential))


async def vault_after_login(passkeys: Passkeys, vault: VaultClient | None, got: Assertion,
                            credential: Mapping[str, Any] | None = None,
                            state: str = "") -> str:
    """``unlocked`` | ``enrolled`` | ``none``. Best effort by design."""
    if vault is None or got.prf is None:
        return "none"
    try:
        status = await vault.status()
        if status.state == "locked":
            await passkeys.unlock_vault(got)
            return "unlocked"
        if status.state == "unlocked":
            pinned = {p.credential_id: p.prf for p in await vault.passkey_list()}
            approval = (_prf_approval(passkeys, got, credential, state)
                        if credential is not None else None)
            if pinned.get(got.passkey.id) is False and approval is not None:
                await passkeys.enroll_prf(got, approval=approval)
                return "enrolled"
    except Exception as exc:
        log.info("vault step after sign-in skipped",
                 extra={"fields": {"error": type(exc).__name__}})
    return "none"


async def login_pinned(vault: VaultClient | None, got: Assertion) -> bool | None:
    """Is the key that just signed one vaultd pinned (ADR 0045 #9)? A row put into the
    ``passkey`` table behind the app's back must not open a ``fresh`` panel session.
    True also without a vault or before it is initialized (no pins exist yet); None when
    vaultd cannot be asked."""
    if vault is None:
        return True
    try:
        if (await vault.status()).state == "uninitialized":
            return True
        return any(p.credential_id == got.passkey.id for p in await vault.passkey_list())
    except Exception as exc:
        log.warning("pin check at sign-in failed",
                    extra={"fields": {"error": type(exc).__name__}})
        return None


def build_login_router(passkeys: Passkeys, sessions: PanelSessions, signer: Signer, *,
                       public_url: str, owner_id: Callable[[], Awaitable[uuid.UUID | None]],
                       vault: Callable[[], VaultClient | None],
                       client_ip: Callable[[], str | None],
                       audit: Callable[[str, bool, str], Awaitable[None]] | None = None,
                       per_ip_per_min: int = 20) -> APIRouter:
    router = APIRouter()
    own_origin = origin_of(public_url)
    secure = urlsplit(public_url).scheme == "https"
    pre = "__Host-selfmcp_signin" if secure else "selfmcp_signin"
    session_cookie = SESSION_COOKIE if secure else PLAIN_COOKIE
    rate = SlidingWindow(per_ip_per_min, 60, passkeys.clock)
    # page loads that may ask vaultd for a nonce (it keeps at most 512 pending)
    offer = SlidingWindow(per_ip_per_min, 60, passkeys.clock)

    def csrf_for(sid: str, state: str) -> str:
        return signer.sign({"t": "i-login", "s": hashlib.sha256(state.encode()).hexdigest(),
                            "h": hashlib.sha256(sid.encode()).hexdigest()})

    def csrf_ok(request: Request, token: str, state: str) -> bool:
        sid = request.cookies.get(pre) or ""
        data = signer.unsign(token) if token and sid and state else None
        return bool(
            data is not None and data.get("t") == "i-login"
            and data.get("s") == hashlib.sha256(state.encode()).hexdigest()
            and hmac.compare_digest(str(data.get("h")),
                                    hashlib.sha256(sid.encode()).hexdigest()))

    @router.get("/i/login", include_in_schema=False)
    async def login_page(request: Request) -> Response:
        owner = await owner_id()
        ready = owner is not None and bool(await passkeys.list(owner))
        nonce = secrets.token_urlsafe(16)
        data, sid = "", request.cookies.get(pre) or secrets.token_urlsafe(32)
        if ready and owner is not None:
            from markupsafe import Markup

            challenge, extra = (await prf_challenge(passkeys, vault(), owner)
                                if offer.hit(rate_key(client_ip()) or "unknown")
                                else (None, {}))
            opts, state = await passkeys.login_options(
                owner, prf=vault() is not None, challenge=challenge, extra=extra)
            # ``challenge`` is what the shared page script posts back: here the state blob
            data = Markup(embed_json({  # noqa: S704 - embed_json escapes <, > and &
                "challenge": state, "csrf": csrf_for(sid, state), "publicKey": opts}))
        resp = HTMLResponse(_login.render(ready=ready, data=data, nonce=nonce),
                            headers=_headers(nonce))
        resp.set_cookie(pre, sid, max_age=600, httponly=True, secure=secure,
                        samesite="strict", path="/" if secure else "/i")
        return resp

    def refuse(status: int, message: str) -> JSONResponse:
        return JSONResponse({"ok": False, "message": message}, status_code=status,
                            headers=_headers())

    @router.post("/i/login", include_in_schema=False)
    async def login(request: Request) -> Response:
        origin = request.headers.get("origin", "")
        if (not origin or origin_of(origin) != own_origin
                or request.headers.get("sec-fetch-site") != "same-origin"):
            return refuse(403, "cross-origin request rejected")
        ip = client_ip()
        if not rate.hit(rate_key(ip) or "unknown"):
            return refuse(429, "Too many attempts. Wait a minute.")
        raw = await request.body()
        try:
            body = json.loads(raw) if len(raw) <= MAX_BODY else None
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("credential"), dict):
            return refuse(400, "Not signed in.")
        state = str(body.get("challenge") or "")
        if not csrf_ok(request, str(body.get("csrf") or ""), state):
            return refuse(403, "This page is out of date. Open it again.")
        try:
            got = await passkeys.verify_login(body["credential"], state)
        except PasskeyError:
            if audit is not None:
                await audit("login", False, "passkey")
            return refuse(403, "Not signed in: the passkey did not verify.")
        pinned = await login_pinned(vault(), got)
        if pinned is False:
            if audit is not None:
                await audit("login", False, "passkey not pinned")
            return refuse(403, "Not signed in: the passkey did not verify.")
        extra: dict[str, Any] = {}
        if pinned is None:
            # vaultd did not answer: vault trouble never fails a sign-in (ADR 0045 #10),
            # but an unconfirmed key gets no ``fresh`` window, so every dangerous action
            # asks for the factor again, and that check does reach vaultd.
            extra = {"fresh": False}
        try:
            value, _ = await sessions.create(
                got.passkey.owner_id, "passkey", ip=ip,
                user_agent=request.headers.get("user-agent"), **extra)
        except TypeError:  # a sessions implementation that cannot start a session stale
            return refuse(503, "Not signed in: the vault service did not answer. "
                               "Use your password in the panel.")
        vault_step = await vault_after_login(passkeys, vault(), got, body["credential"],
                                             state)
        if audit is not None:
            await audit("login", True, f"passkey vault={vault_step}")
        resp = JSONResponse({"ok": True, "message": "Signed in.", "status": "signed_in",
                             "next": PANEL_HOME, "vault": vault_step}, headers=_headers())
        resp.set_cookie(session_cookie, value, httponly=True, secure=secure, samesite="lax",
                        path="/", max_age=int(SESSION_TTL.total_seconds()))
        resp.delete_cookie(pre, path="/" if secure else "/i")
        return resp

    return router


__all__ = ["PANEL_HOME", "PLAIN_COOKIE", "build_login_router", "login_pinned",
           "prf_challenge", "vault_after_login"]
