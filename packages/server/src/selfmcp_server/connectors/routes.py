"""Framed setup page ``/c/<instance>/setup`` (ARCH §4.6 "Rendering", ADR 0020 #17/#18/#21).

Owner only: the page asks for the owner password + TOTP (M2a; passkeys in M3) before it
shows anything a connector sent. The session is a server-key-signed cookie scoped to
``/c/<instance>/`` (30 min), unsafe requests need ``Origin`` = our origin,
``Sec-Fetch-Site: same-origin`` and the CSRF token from that cookie. The frame is drawn by
core; connector text is escaped plain text inside a separate box. Answers are passed to
``__setup`` once and never stored, logged or echoed back.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Any, Protocol

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, select_autoescape

from selfmcp_core.brand import brand_page
from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_server.auth.clientip import current_client_ip
from selfmcp_server.auth.guard import origin_of
from selfmcp_server.connectors import policy
from selfmcp_server.connectors.elicitation import Signer
from selfmcp_server.connectors.ports import OwnerVerifier
from selfmcp_server.connectors.setup import SetupDriver, SetupSession

COOKIE = "selfmcp_setup"
COOKIE_TTL_S = 30 * 60
MAX_LOGIN_FAILURES = 5  # per client IP, 15 min
MAX_LOGIN_FAILURES_ALL = 20  # all clients together, 15 min (distributed guessing)
CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="same-origin"><title>SelfMCP - connector setup</title>
<style>body{font-family:system-ui,sans-serif;max-width:36rem;margin:2rem auto;padding:0 1rem}
.frame{border:2px solid #444;border-radius:8px;padding:1rem}
.conn{background:#fff8e1;border:1px dashed #a67c00;padding:.75rem;margin:.75rem 0;
white-space:pre-wrap}.muted{color:#555;font-size:.9em}label{display:block;margin:.5rem 0}
input,select{width:100%;padding:.4rem}.err{color:#a00}</style></head><body>
<h1>Connector setup</h1>
<p class="muted">This page is drawn by SelfMCP. Text inside the dashed box comes from the
connector and is not verified.</p>
{% if started %}<p class="muted">Started by {{ started[0] }} on {{ started[1] }} at
{{ started[2] }}.</p>{% endif %}
<div class="frame"><p><b>{{ title }}</b> ({{ trust }}; {{ publisher }}) asks for:</p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
{% if view == "login" %}
<form method="post" action="{{ base }}/login">
<label>Owner password <input type="password" name="password" autocomplete="current-password"
required></label><label>Authenticator code <input name="totp" inputmode="numeric"
autocomplete="one-time-code" required></label>
<button>Continue</button></form>
{% elif view == "config" %}
<p>Settings for this connector (rendered by SelfMCP):</p>
<form method="post" action="{{ base }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="hidden" name="action" value="config">
{% for f in form.fields %}<label>{{ f.title }}{% if f.required %} *{% endif %}
{% if f.enum %}<select name="cfg.{{ f.name }}">{% for o in f.enum %}<option
{% if o == f.value %}selected{% endif %}>{{ o }}</option>{% endfor %}</select>
{% else %}<input name="cfg.{{ f.name }}" value="{{ f.value if f.value is not none else '' }}">
{% endif %}{% if f.help_host %}<span class="muted">Help: {{ f.help_host }}</span>{% endif %}
</label>{% endfor %}
{% for s in form.secrets %}<label>{{ s.label }}{% if s.required %} *{% endif %}
{% if s.bound %}<span class="muted">(stored; leave empty to keep)</span>{% endif %}
<input type="password" name="secret.{{ s.name }}" autocomplete="off"></label>{% endfor %}
<button>Save</button></form>
{% elif view == "step" %}
<div class="conn"><b>{{ step.title }}</b>
{{ step.message }}</div>
{% if retry %}<p class="muted">The service asks to wait {{ retry }} s before trying
again.</p>{% endif %}
<form method="post" action="{{ base }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="hidden" name="action" value="step">
{% for name, p in fields %}<label><span class="conn">{{ p.title or name }}</span>
{% if p.enum %}<select name="ans.{{ name }}">{% for o in p.enum %}<option>{{ o }}</option>
{% endfor %}</select>{% else %}<input name="ans.{{ name }}"
type="{{ 'password' if p.format == 'password' else 'text' }}" autocomplete="off">{% endif %}
{% if hosts.get(name) %}<span class="muted">Help: {{ hosts[name] }}</span>{% endif %}
</label>{% endfor %}<button>Continue</button></form>
{% elif view == "done" %}<p>Setup is finished. You can close this page.</p>
{% if account %}<p>Connected as (reported by the connector):</p>
<div class="conn">{{ account }}</div>{% endif %}
{% else %}<p>{{ message or "Setup stopped." }}</p>
<form method="post" action="{{ base }}"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="hidden" name="action" value="restart"><button>Start again</button></form>
{% endif %}</div></body></html>"""

_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_tpl = _env.from_string(brand_page(_PAGE))


class LoginLimiter(Protocol):
    def blocked(self, key: str) -> bool: ...
    def failed(self, key: str) -> None: ...
    def ok(self, key: str) -> None: ...


class SimpleLimiter:
    """Failure counter of the setup login, keyed ``ip:<addr>`` (5 per 15 min) and ``all``
    (20 per 15 min across every client and every instance). Never keyed by instance id:
    any id would otherwise give a fresh budget of guesses."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._fails: dict[str, list[float]] = {}

    def blocked(self, key: str) -> bool:
        now = self._clock()
        recent = [t for t in self._fails.get(key, []) if now - t < 900]
        if recent:
            self._fails[key] = recent
        else:
            self._fails.pop(key, None)
        limit = MAX_LOGIN_FAILURES_ALL if key == "all" else MAX_LOGIN_FAILURES
        return len(recent) >= limit

    def failed(self, key: str) -> None:
        self._fails.setdefault(key, []).append(self._clock())

    def ok(self, key: str) -> None:
        self._fails.pop(key, None)


def build_router(driver: SetupDriver, *, verifier: OwnerVerifier | None, signer: Signer,
                 public_url: str, owner_principal: Callable[[], Principal] | None = None,
                 limiter: LoginLimiter | None = None) -> APIRouter:
    router = APIRouter()
    https = public_url.startswith("https://")
    our_origin = origin_of(public_url)
    lim = limiter or SimpleLimiter(lambda: driver.clock.now().timestamp())

    def html(body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(body, status, headers={
            "Content-Security-Policy": CSP, "Cache-Control": "no-store",
            "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin"})

    async def frame(iid: str) -> dict[str, Any]:
        inst = await driver.registry.instance(iid)
        if inst is None or inst.state == "removed":
            raise KeyError(iid)
        mj = await driver.registry.manifest_json(iid)
        pub = mj.get("publisher") if isinstance(mj.get("publisher"), dict) else {}
        req = driver.last_request(iid)
        return {"title": inst.title, "trust": inst.trust,
                "publisher": policy.publisher_line(inst.trust, (pub or {}).get("name"),
                                                   server_hosts=driver.server_hosts),
                "base": f"/c/{iid}/setup", "account": inst.account_label,
                "started": (req[0], req[1], req[2].strftime("%Y-%m-%d %H:%M UTC"))
                if req else None}

    def session_of(request: Request, iid: str) -> tuple[SetupSession, str] | None:
        data = signer.unsign(request.cookies.get(COOKIE, ""))
        if not data or data.get("iid") != iid \
                or int(data.get("exp", 0)) < int(driver.clock.now().timestamp()):
            return None
        sess = driver.session(str(data.get("sid", "")))
        if sess is None or sess.instance_id != iid:
            return None
        return sess, str(data.get("csrf", ""))

    def client_ip(request: Request) -> str:
        return current_client_ip() or (request.client.host if request.client else "unknown")

    def same_origin(request: Request) -> bool:
        o = request.headers.get("origin", "")
        return bool(o) and origin_of(o) == our_origin \
            and request.headers.get("sec-fetch-site") == "same-origin"

    async def render(iid: str, sess: SetupSession | None, csrf: str = "",
                     error: str | None = None, status: int = 200) -> HTMLResponse:
        try:
            ctx = await frame(iid)
        except KeyError:
            return html("<p>Unknown connector.</p>", 404)
        if sess is None:
            return html(_tpl.render(view="login", error=error, **ctx), status)
        kw: dict[str, Any] = {"csrf": csrf, "error": error or sess.message, **ctx}
        if sess.phase == "config":
            try:
                kw["form"] = await driver.config_form(iid)
            except policy.SetupTextRejected:
                return html(_tpl.render(view="error", message="This connector's settings "
                                        "use wording SelfMCP does not allow.", **kw), 400)
            return html(_tpl.render(view="config", **kw), status)
        if sess.phase == "step" and sess.step is not None:
            props = sess.step.schema.get("properties") or {}
            hosts = {}
            for name, p in props.items():
                url = p.get("x-help-url") if isinstance(p, dict) else None
                if isinstance(url, str) and url in sess.help_hosts:
                    hosts[name] = sess.help_hosts[url]
            return html(_tpl.render(view="step", step=sess.step, retry=sess.retry_after_s,
                                    fields=[(n, p) for n, p in props.items()
                                            if isinstance(p, dict)],
                                    hosts=hosts, **kw), status)
        if sess.phase == "done":
            return html(_tpl.render(view="done", **kw), status)
        return html(_tpl.render(view="error", message=sess.message, **kw), status)

    @router.get("/c/{iid}/setup", include_in_schema=False)
    async def get_page(iid: str, request: Request) -> Response:
        got = session_of(request, iid)
        return await render(iid, got[0] if got else None, got[1] if got else "")

    @router.post("/c/{iid}/setup/login", include_in_schema=False)
    async def login(iid: str, request: Request) -> Response:
        if not same_origin(request):
            return html("<p>Cross-origin request rejected.</p>", 403)
        try:
            await frame(iid)  # unknown or removed: 404 before any password check
        except KeyError:
            return html("<p>Unknown connector.</p>", 404)
        if verifier is None:
            return await render(iid, None, error="Sign-in is not available.", status=503)
        ip = client_ip(request)
        keys = (f"ip:{ip}", "all")
        wait = 900.0 if any(lim.blocked(k) for k in keys) else verifier.throttled(ip)
        if wait > 0:
            slow = await render(iid, None, error="Too many attempts. Try again later.",
                                status=429)
            slow.headers["Retry-After"] = str(int(wait) + 1)
            return slow
        form = await request.form()
        pw, code = str(form.get("password", "")), str(form.get("totp", ""))
        if not await verifier.verify(pw, code, ip=ip):
            for k in keys:
                lim.failed(k)
            return await render(iid, None, error="Wrong password or code.", status=403)
        lim.ok(f"ip:{ip}")
        owner = owner_principal() if owner_principal else None
        try:
            sess = await driver.start(iid, principal=owner)
        except ConnectorError as exc:
            return await render(iid, None, error=str(exc), status=409)
        csrf = secrets.token_urlsafe(24)
        exp = int(driver.clock.now().timestamp()) + COOKIE_TTL_S
        resp = RedirectResponse(f"/c/{iid}/setup", 303)
        resp.set_cookie(COOKIE, signer.sign({"sid": sess.id, "iid": iid, "csrf": csrf,
                                             "exp": exp}),
                        httponly=True, secure=https, samesite="strict", path=f"/c/{iid}/",
                        max_age=COOKIE_TTL_S)
        return resp

    @router.post("/c/{iid}/setup", include_in_schema=False)
    async def post_page(iid: str, request: Request) -> Response:
        if not same_origin(request):
            return html("<p>Cross-origin request rejected.</p>", 403)
        got = session_of(request, iid)
        if got is None:
            return await render(iid, None, error="Sign in again.", status=401)
        sess, csrf = got
        form = await request.form()
        if not csrf or not secrets.compare_digest(str(form.get("csrf", "")), csrf):
            return html("<p>Security check failed (CSRF).</p>", 403)
        action = str(form.get("action", ""))
        try:
            if action == "config":
                cfg = {k[4:]: str(v) for k, v in form.items() if k.startswith("cfg.")}
                sec = {k[7:]: str(v) for k, v in form.items() if k.startswith("secret.")}
                await driver.submit_config(sess.id, cfg, sec)
            elif action == "step":
                ans = {k[4:]: str(v) for k, v in form.items() if k.startswith("ans.")}
                await driver.submit(sess.id, ans)
            elif action == "restart":
                owner = owner_principal() if owner_principal else None
                new = await driver.start(iid, principal=owner)
                resp = RedirectResponse(f"/c/{iid}/setup", 303)
                exp = int(driver.clock.now().timestamp()) + COOKIE_TTL_S
                resp.set_cookie(COOKIE, signer.sign({"sid": new.id, "iid": iid, "csrf": csrf,
                                                     "exp": exp}),
                                httponly=True, secure=https, samesite="strict",
                                path=f"/c/{iid}/", max_age=COOKIE_TTL_S)
                return resp
            else:
                return html("<p>Unknown action.</p>", 400)
        except ConnectorError as exc:
            return await render(iid, sess, csrf, error=str(exc), status=409)
        return RedirectResponse(f"/c/{iid}/setup", 303)

    return router
