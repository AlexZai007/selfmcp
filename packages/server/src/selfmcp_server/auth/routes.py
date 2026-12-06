"""HTTP surface: metadata, /oauth/authorize, /oauth/token, /oauth/register, /oauth/revoke.

ARCH §5.1. Errors before the redirect URI is validated render a page (never redirect);
after that they go back to the client with ``error`` + ``state`` + ``iss`` (RFC 9207).
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
from typing import Any
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from mcp.shared.auth import ProtectedResourceMetadata
from pydantic import AnyHttpUrl

from selfmcp_server.auth import scopes as sc
from selfmcp_server.auth.clientip import parse_networks, resolve_client_ip
from selfmcp_server.auth.clients import ClientError, ClientInfo
from selfmcp_server.auth.crypto import token_hash, valid_challenge
from selfmcp_server.auth.guard import origin_of
from selfmcp_server.auth.service import (
    MODES,
    AuthService,
    OAuthError,
    connection_id_for_code,
    default_mode,
)
from selfmcp_server.auth.templates import consent_page, device_picker_page, error_page
from selfmcp_server.auth.verifier import resource_metadata_url
from selfmcp_server.devices.config import CONSENT_PAGE_MAX_TTL_S, ConsentSettings, LoginFactor
from selfmcp_server.devices.consent import (
    ChoiceError,
    account_surface_name,
    can_trust_as,
    consent_devices,
    default_preset,
    is_official_app,
    parse_choice,
    picker_model,
    request_info,
    resolve_choice,
)
from selfmcp_server.devices.identity import FAMILY_NAMES
from selfmcp_server.devices.registry import ConnIdentity

log = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
HSTS = "max-age=31536000"
# Consent page: ``same-origin`` keeps ``Origin`` on its own form POST (``no-referrer`` would
# make browsers send ``Origin: null`` and the Origin guard would reject the consent), while
# sending nothing to the client when we redirect back to it.
CONSENT_REFERRER_POLICY = "same-origin"
# Owner factor the consent form uses. M2a: password + TOTP on every consent; M3 replaces
# this with the factor of the passkey assertion (ADR 0021).
CONSENT_FACTOR: LoginFactor = "password_totp"
# Step 2 (device picker) must be submitted within this many seconds of the login.
PICKER_TTL_S = 300


def _client_creds(request: Request, form: dict[str, str]) -> tuple[str | None, str | None]:
    """Form credentials (client_secret_post / public); HTTP Basic accepted as a fallback."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            raw = base64.b64decode(auth[6:].strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None, None
        cid, _, secret = raw.partition(":")
        return unquote_plus(cid) or None, unquote_plus(secret) or None
    return form.get("client_id"), form.get("client_secret")


def _json_error(exc: OAuthError) -> JSONResponse:
    headers = dict(NO_STORE)
    if exc.status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="oauth"'
    return JSONResponse({"error": exc.error, "error_description": exc.description},
                        status_code=exc.status, headers=headers)


def _with_params(uri: str, params: dict[str, str]) -> str:
    u = urlsplit(uri)
    query = parse_qsl(u.query, keep_blank_values=True) + list(params.items())
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(query), ""))


def _html(body: str, status: int = 200, *, form_target: str | None = None,
          https: bool = False, nonce: str | None = None) -> HTMLResponse:
    form_action = "'self'" + (f" {origin_of(form_target)}" if form_target else "")
    script = f"script-src 'nonce-{nonce}'; " if nonce else ""
    csp = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
           f"{script}frame-ancestors 'none'; "
           f"base-uri 'none'; form-action {form_action}")
    headers = {**NO_STORE, "Content-Security-Policy": csp, "X-Frame-Options": "DENY",
               "Referrer-Policy": CONSENT_REFERRER_POLICY, "X-Content-Type-Options": "nosniff"}
    if https:
        headers["Strict-Transport-Security"] = HSTS
    return HTMLResponse(body, status_code=status, headers=headers)


def build_router(svc: AuthService) -> APIRouter:
    router = APIRouter()
    https = svc.issuer.startswith("https://")
    csrf_cookie = "__Host-selfmcp_csrf" if https else "selfmcp_csrf"
    trusted = parse_networks(svc.config.trusted_proxies)

    def _ip(request: Request) -> str:
        """Client address for per-IP limits (X-Forwarded-For only from trusted proxies)."""
        return resolve_client_ip(request.client.host if request.client else None,
                                 request.headers.get("x-forwarded-for"), trusted)

    def html(body: str, status: int = 200, *, form_target: str | None = None,
             nonce: str | None = None) -> HTMLResponse:
        return _html(body, status, form_target=form_target, https=https, nonce=nonce)

    async def passkey_offer() -> dict[str, str] | None:
        """Sign-in options for the owner's passkeys, or None (no approvals module, no
        owner, no passkey yet, or anything failing: the password form always works)."""
        pk = svc.passkeys
        if pk is None:
            return None
        try:
            owner = await svc.store.get_owner()
            if owner is None or not await pk.list(owner.id):
                return None
            opts, state = await pk.login_options(owner.id)
        except Exception as exc:
            log.info("passkey sign-in not offered on consent",
                     extra={"fields": {"error": type(exc).__name__}})
            return None
        from selfmcp_server.modules.approvals.page import embed_json

        return {"data": embed_json({"publicKey": opts, "state": state}),
                "nonce": secrets.token_urlsafe(16)}

    async def passkey_owner(field: dict[str, str]) -> Any:
        """The owner when the form carries a valid passkey assertion; None otherwise."""
        from selfmcp_server.auth.passkeys import PasskeyError

        pk = svc.passkeys
        if pk is None:
            return None
        try:
            cred = json.loads(field.get("pk_credential") or "null")
            if not isinstance(cred, dict):
                return None
            got = await pk.verify_login(cred, field.get("pk_state", ""))
        except (ValueError, PasskeyError):
            return None
        owner = await svc.store.get_owner()
        if owner is None or got.passkey.owner_id != owner.id:
            return None
        from selfmcp_server.modules.approvals.login import login_pinned

        vault_of = getattr(pk, "_vault", None)
        vault = vault_of() if callable(vault_of) else None
        if await login_pinned(vault, got) is False:  # a row vaultd never pinned
            return None
        return owner

    # ------------------------------------------------------------------ metadata
    def as_metadata() -> dict[str, Any]:
        base = svc.issuer
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            "scopes_supported": list(sc.SCOPES_SUPPORTED),
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        }

    def prm() -> dict[str, Any]:
        md = ProtectedResourceMetadata(
            resource=AnyHttpUrl(svc.resource), authorization_servers=[AnyHttpUrl(svc.issuer)],
            scopes_supported=list(sc.SCOPES_SUPPORTED), resource_name="SelfMCP")
        out: dict[str, Any] = md.model_dump(mode="json", exclude_none=True)
        out["resource"] = svc.resource  # exact canonical string, no trailing slash
        out["authorization_servers"] = [svc.issuer]
        return out

    async def get_as_metadata() -> JSONResponse:
        return JSONResponse(as_metadata(), headers={"Cache-Control": "public, max-age=300"})

    async def get_prm() -> JSONResponse:
        return JSONResponse(prm(), headers={"Cache-Control": "public, max-age=300"})

    router.add_api_route("/.well-known/oauth-authorization-server", get_as_metadata,
                         methods=["GET"], include_in_schema=False)
    router.add_api_route("/.well-known/openid-configuration", get_as_metadata,
                         methods=["GET"], include_in_schema=False)
    prm_path = urlsplit(resource_metadata_url(svc)).path
    router.add_api_route(prm_path, get_prm, methods=["GET"], include_in_schema=False)
    if prm_path != "/.well-known/oauth-protected-resource":
        router.add_api_route("/.well-known/oauth-protected-resource", get_prm,
                             methods=["GET"], include_in_schema=False)

    # ------------------------------------------------------------------ authorize
    async def resolve(client_id: str | None, redirect_uri: str | None,
                      ip: str) -> tuple[ClientInfo, str] | str:
        if not client_id:
            return "Missing client_id."
        try:
            client = await svc.clients.get(client_id, ip=ip)
        except ClientError as exc:
            return f"This application could not be identified ({exc.description})."
        if client is None:
            return "Unknown application (client_id)."
        effective = client.match_redirect(redirect_uri)
        if effective is None:
            return "The redirect address is not registered for this application."
        return client, effective

    def back(redirect: str, state: str | None, **params: str) -> RedirectResponse:
        out = dict(params)
        if state is not None:
            out["state"] = state
        out["iss"] = svc.issuer
        headers = {**NO_STORE, "Referrer-Policy": "no-referrer"}
        if https:
            headers["Strict-Transport-Security"] = HSTS
        return RedirectResponse(_with_params(redirect, out), status_code=302, headers=headers)

    def consent_settings() -> ConsentSettings:
        dev = consent_devices(svc)
        return dev.settings if dev is not None else ConsentSettings()

    def ttl_s() -> int:
        return min(svc.config.txn_ttl_s, CONSENT_PAGE_MAX_TTL_S)

    async def render(client: ClientInfo, redirect: str, txn: str, *, preset: str, mode: str,
                     label: str, error: str | None = None, status: int = 200,
                     request: Request | None = None,
                     picked: frozenset[str] = frozenset(),
                     upstreams: str = "", error_pw: bool = False) -> HTMLResponse:
        dev = consent_devices(svc)
        req = None
        if request is not None:
            req = request_info(_ip(request), request.headers.get("user-agent"),
                               dev.country_lookup if dev is not None else None)
        offer = await passkey_offer()
        page = consent_page(client=client, redirect_host=urlsplit(redirect).netloc, txn=txn,
                            preset=preset, mode=mode, label=label, error=error,
                            choices=sc.CUSTOM_CHOICES, picked=picked, upstreams=upstreams,
                            official=is_official_app(client, consent_settings()),
                            devices=dev is not None, req=req,
                            ttl_min=max(1, ttl_s() // 60), passkey=offer, error_pw=error_pw)
        return html(page, status, form_target=redirect,
                    nonce=offer["nonce"] if offer else None)

    async def render_picker(client: ClientInfo, redirect: str, txn: str, auth: str, *,
                            preset: str, error: str | None = None,
                            status: int = 200) -> HTMLResponse:
        dev = consent_devices(svc)
        assert dev is not None
        trust = can_trust_as(client)
        page = device_picker_page(
            client=client, txn=txn, auth=auth, error=error,
            picker=await picker_model(dev.registry, client),
            preset_label=sc.PRESET_TITLES.get(preset, preset),
            account_name=account_surface_name(), trust_as=trust,
            trust_name=FAMILY_NAMES.get(trust or "", ""))
        return html(page, status, form_target=redirect)

    @router.get("/oauth/authorize", include_in_schema=False)
    async def authorize_get(request: Request) -> Response:
        q = request.query_params
        got = await resolve(q.get("client_id"), q.get("redirect_uri"), _ip(request))
        if isinstance(got, str):
            return html(error_page(got), 400)
        client, redirect = got
        state = q.get("state")
        if q.get("response_type") != "code":
            return back(redirect, state, error="unsupported_response_type",
                        error_description="response_type must be code")
        challenge = q.get("code_challenge") or ""
        if q.get("code_challenge_method") != "S256" or not valid_challenge(challenge):
            return back(redirect, state, error="invalid_request",
                        error_description="PKCE with S256 is required")
        resource = q.get("resource")
        if not svc.resource_ok(resource):
            return back(redirect, state, error="invalid_target",
                        error_description="resource is not this server")
        requested = sc.parse(q.get("scope"))
        if requested and not (requested & set(sc.SCOPES_SUPPORTED)):
            return back(redirect, state, error="invalid_scope",
                        error_description="no supported scope requested")
        nonce = request.cookies.get(csrf_cookie) or secrets.token_urlsafe(24)
        txn = svc.key.sign({
            "cid": client.client_id, "ru": redirect, "cc": challenge, "st": state,
            "sc": q.get("scope"), "rs": svc.resource, "csrf": nonce,
            "exp": int(svc.clock.now().timestamp()) + ttl_s()})
        # ADR 0021: Full assistant only for official apps with a strong owner login.
        preset = default_preset(client, CONSENT_FACTOR, consent_settings())
        resp = await render(client, redirect, txn, preset=preset,
                            mode=default_mode(client.family), label=client.name,
                            request=request)
        resp.set_cookie(csrf_cookie, nonce, httponly=True, secure=https, samesite="strict",
                        path="/", max_age=ttl_s())
        return resp

    @router.post("/oauth/authorize", include_in_schema=False)
    async def authorize_post(request: Request) -> Response:
        form = await request.form()
        field = {k: v for k, v in form.items() if isinstance(v, str)}
        txn_raw = field.get("txn", "")
        txn = svc.key.unsign(txn_raw)
        now_ts = int(svc.clock.now().timestamp())
        if txn is None or int(txn.get("exp", 0)) < now_ts:
            return html(error_page("This sign-in page expired. Start the connection again."),
                         400)
        cookie = request.cookies.get(csrf_cookie, "")
        if not cookie or not secrets.compare_digest(cookie, str(txn.get("csrf", ""))):
            return html(error_page("Security check failed (CSRF). Start again."), 403)
        got = await resolve(str(txn["cid"]), str(txn["ru"]), _ip(request))
        if isinstance(got, str):
            return html(error_page(got), 400)
        client, redirect = got
        state = txn.get("st")
        dev = consent_devices(svc)
        step2 = None
        if dev is not None and field.get("auth"):
            step2 = svc.key.unsign(field["auth"])
            if (step2 is None or step2.get("typ") != "consent_device"
                    or step2.get("txn") != token_hash(txn_raw).hex()
                    or int(step2.get("exp", 0)) < now_ts):
                return html(error_page("This sign-in page expired. Start the connection "
                                       "again."), 400)
        src = step2 if step2 is not None else field
        preset = str(src.get("preset", "read-only"))
        mode = str(src.get("mode", default_mode(client.family)))
        label = (str(src.get("label") or "") or client.name).strip()[:80] or client.name
        if preset not in sc.CONSENT_PRESETS or mode not in MODES:
            return html(error_page("Invalid choice."), 400)
        # Custom preset (ARCH §5.3): the scopes ticked on step 1, carried signed to step 2.
        picked = frozenset(
            str(v) for v in (step2.get("scopes") or () if step2 is not None
                             else form.getlist("scope")) if isinstance(v, str))
        # Per-connection upstream allow-list (ARCH §5.3): instance ids or namespaces typed
        # on step 1, carried signed to step 2. Empty = every upstream.
        upstreams_raw = (" ".join(str(v) for v in step2.get("allow") or ())
                         if step2 is not None else field.get("upstreams", ""))[:4000]
        if field.get("action") != "approve":
            await svc.store.log_event("consent_deny", ok=True, ip=_ip(request),
                                      client_id=client.client_id)
            return back(redirect, state, error="access_denied",
                        error_description="the owner denied the request")
        if dev is not None and step2 is not None:
            return await finish_with_device(client, redirect, state, txn, txn_raw, step2,
                                            field, request)

        async def again(msg: str, status: int, *, error_pw: bool = False) -> HTMLResponse:
            return await render(client, redirect, txn_raw, preset=preset, mode=mode,
                                label=label, error=msg, status=status, request=request,
                                picked=picked, upstreams=upstreams_raw, error_pw=error_pw)

        try:
            allowed = sc.consent_scopes(preset, picked)
            upstream_allow = sc.parse_upstream_allow(upstreams_raw)
        except sc.ScopeError as exc:
            return await again(str(exc), 400)
        ip = _ip(request)
        wait = max(svc.limits.lockout.retry_after(ip), svc.limits.login.retry_after(ip))
        if wait > 0 or not svc.limits.login.hit(ip):
            await svc.store.log_event("login_throttled", ok=False, ip=ip,
                                      client_id=client.client_id)
            resp = await again(f"Too many attempts. Wait {int(wait) + 1} seconds and try "
                               "again.", 429)
            resp.headers["Retry-After"] = str(int(wait) + 1)
            return resp
        factor: LoginFactor = CONSENT_FACTOR
        if field.get("pk_credential"):
            owner = await passkey_owner(field)
            if owner is None:
                svc.limits.lockout.failure(ip)
                await svc.store.log_event("login", ok=False, ip=ip,
                                          client_id=client.client_id, detail="passkey")
                return await again("That passkey did not work here. Try again, or use your "
                                   "password and authenticator code.", 401)
            factor = "passkey"
        else:
            owner = await svc.store.get_owner()
            async with svc.limits.login_slots:
                pw_ok = await svc.owner.verify_password(owner, field.get("password", ""))
            code = "".join(field.get("totp", "").split())
            ok = (pw_ok and owner is not None
                  and await svc.owner.verify_totp(owner, code))
            if not ok or owner is None:
                svc.limits.lockout.failure(ip)
                await svc.store.log_event("login", ok=False, ip=ip,
                                          client_id=client.client_id)
                return await again("The password or the authenticator code is wrong. A code "
                                   "works once: wait for the next one and try again.", 401,
                                   error_pw=True)
        svc.limits.lockout.success(ip)
        await svc.store.log_event("login", ok=True, ip=ip, client_id=client.client_id,
                                  detail="passkey" if factor == "passkey" else None)
        try:
            granted = sc.grant(allowed, sc.parse(txn.get("sc")))
        except sc.ScopeError as exc:
            return back(redirect, state, error="invalid_scope", error_description=str(exc))
        if dev is not None:
            # Owner authenticated: now (and only now) show the device picker (step 2).
            auth = svc.key.sign({"typ": "consent_device", "txn": token_hash(txn_raw).hex(),
                                 "owner": str(owner.id), "nonce": secrets.token_urlsafe(12),
                                 "factor": factor, "preset": preset, "mode": mode,
                                 "scopes": sorted(picked), "allow": upstream_allow or [],
                                 "label": label, "exp": now_ts + PICKER_TTL_S})
            return await render_picker(client, redirect, txn_raw, auth, preset=preset)
        code = await svc.issue_code(client=client, owner=owner, redirect_uri=redirect,
                                    code_challenge=str(txn["cc"]), resource=str(txn["rs"]),
                                    scopes=granted, label=label, mode=mode,
                                    upstream_allow=upstream_allow)
        done = back(redirect, state, code=code)
        done.delete_cookie(csrf_cookie, path="/", secure=https, httponly=True,
                           samesite="strict")
        return done

    async def finish_with_device(client: ClientInfo, redirect: str, state: Any,
                                 txn: dict[str, Any], txn_raw: str, step2: dict[str, Any],
                                 field: dict[str, str], request: Request) -> Response:
        """Step 2: device picker answer. The owner authenticated on step 1 (signed ``auth``
        bound to this transaction and its CSRF cookie); no device is ever pre-selected."""
        dev = consent_devices(svc)
        assert dev is not None
        preset, mode, label = str(step2["preset"]), str(step2["mode"]), str(step2["label"])
        owner = await svc.store.get_owner()
        if owner is None or str(owner.id) != step2.get("owner"):
            return html(error_page("Sign-in is no longer valid. Start again."), 400)
        try:
            choice = parse_choice(field)
        except ChoiceError as exc:
            return await render_picker(client, redirect, txn_raw, field["auth"],
                                       preset=preset, error=str(exc), status=400)
        # One step-2 blob = one answer: a replayed form never issues a second code.
        if not dev.used.first_use(token_hash(field["auth"]).hex()):
            return html(error_page("This consent was already used. Start the connection "
                                   "again."), 400)
        try:
            device = await resolve_choice(
                dev.registry, choice,
                approved_by="passkey" if step2.get("factor") == "passkey" else "totp")
        except ChoiceError as exc:
            fresh = svc.key.sign({**step2, "nonce": secrets.token_urlsafe(12)})
            return await render_picker(client, redirect, txn_raw, fresh,
                                       preset=preset, error=str(exc), status=400)
        trusted = bool(field.get("trust_as")) and field.get("trust_as") == can_trust_as(client)
        try:
            granted = sc.grant(sc.consent_scopes(preset, step2.get("scopes") or ()),
                               sc.parse(txn.get("sc")))
            upstream_allow = sc.parse_upstream_allow(
                [str(v) for v in step2.get("allow") or ()])
        except sc.ScopeError as exc:
            return back(redirect, state, error="invalid_scope", error_description=str(exc))
        code = await svc.issue_code(client=client, owner=owner, redirect_uri=redirect,
                                    code_challenge=str(txn["cc"]), resource=str(txn["rs"]),
                                    scopes=granted, label=label, mode=mode,
                                    upstream_allow=upstream_allow)
        dev.pending.put(connection_id_for_code(token_hash(code)), ConnIdentity(
            client_verified=client.verified or trusted, device_id=device.id))
        await svc.store.log_event("consent_device", ok=True, ip=_ip(request),
                                  client_id=client.client_id,
                                  detail=f"device={device.id} trusted_as={int(trusted)}")
        done = back(redirect, state, code=code)
        done.delete_cookie(csrf_cookie, path="/", secure=https, httponly=True,
                           samesite="strict")
        return done

    # ------------------------------------------------------------------ token
    @router.post("/oauth/token", include_in_schema=False)
    async def token(request: Request) -> Response:
        if not svc.limits.token.hit(_ip(request)):
            return _json_error(OAuthError("slow_down", "too many requests", 429))
        ctype = request.headers.get("content-type", "")
        if not ctype.startswith("application/x-www-form-urlencoded"):
            return _json_error(OAuthError("invalid_request",
                                          "body must be application/x-www-form-urlencoded"))
        form = await request.form()
        f = {k: v for k, v in form.items() if isinstance(v, str)}
        try:
            client = await svc.authenticate_client(*_client_creds(request, f))
            grant_type = f.get("grant_type")
            if grant_type == "authorization_code":
                if not f.get("code"):
                    raise OAuthError("invalid_request", "code is required")
                body = await svc.exchange_code(client, code=f["code"],
                                               code_verifier=f.get("code_verifier"),
                                               redirect_uri=f.get("redirect_uri"),
                                               resource=f.get("resource"))
                dev = consent_devices(svc)
                if dev is not None:  # bind the consent's device choice to the connection
                    await dev.complete(connection_id_for_code(token_hash(f["code"])))
            elif grant_type == "refresh_token":
                if not f.get("refresh_token"):
                    raise OAuthError("invalid_request", "refresh_token is required")
                body = await svc.refresh(client, refresh_token=f["refresh_token"],
                                         scope=f.get("scope"), resource=f.get("resource"))
            else:
                raise OAuthError("unsupported_grant_type", "use authorization_code or "
                                 "refresh_token")
        except OAuthError as exc:
            return _json_error(exc)
        return JSONResponse(body, headers=NO_STORE)

    # ------------------------------------------------------------------ register (DCR)
    @router.post("/oauth/register", include_in_schema=False)
    async def register(request: Request) -> Response:
        ip = _ip(request)
        if not svc.limits.dcr.hit(ip):
            await svc.store.log_event("dcr_throttled", ok=False, ip=ip)
            return JSONResponse({"error": "too_many_requests",
                                 "error_description": "registration rate limit"},
                                status_code=429, headers={**NO_STORE, "Retry-After": "3600"})
        raw = await request.body()
        if len(raw) > 16384:
            return JSONResponse({"error": "invalid_client_metadata",
                                 "error_description": "body too large"}, status_code=400)
        try:
            body = await request.json()
            out = await svc.clients.register(body)
        except ValueError:
            return JSONResponse({"error": "invalid_client_metadata",
                                 "error_description": "body must be JSON"}, status_code=400)
        except ClientError as exc:
            return JSONResponse({"error": exc.error, "error_description": exc.description},
                                status_code=400, headers=NO_STORE)
        await svc.store.log_event("dcr", ok=True, ip=ip, client_id=out["client_id"])
        return JSONResponse(out, status_code=201, headers=NO_STORE)

    # ------------------------------------------------------------------ revoke (RFC 7009)
    @router.post("/oauth/revoke", include_in_schema=False)
    async def revoke(request: Request) -> Response:
        form = await request.form()
        f = {k: v for k, v in form.items() if isinstance(v, str)}
        try:
            client = await svc.authenticate_client(*_client_creds(request, f))
        except OAuthError as exc:
            return _json_error(exc)
        if f.get("token"):
            await svc.revoke(client, f["token"])
        return Response(status_code=200, headers=NO_STORE)

    return router
