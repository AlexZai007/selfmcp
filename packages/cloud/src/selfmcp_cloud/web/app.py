"""SelfMCP Cloud web: the landing and sign-up on the site hosts, the owner console on the
admin hosts, and the front proxy's on-demand TLS ``ask`` (ADR 0104).

Server-rendered pages (Jinja2, autoescape), one stylesheet, one small script; no inline
script or style, so the CSP stays strict. Forms carry a CSRF token (console) or a
sign-up cookie (sign-up)."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from selfmcp_cloud.control import Control, SignupError, connect_lines
from selfmcp_cloud.names import NameRefused
from selfmcp_cloud.web.auth import AdminAuth, RateLimiter
from selfmcp_cloud.web.client import ProvisionerError

HERE = Path(__file__).parent
SIGNUP_COOKIE = "smc_signup"
ADMIN_COOKIE = "smc_admin"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
           "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
_PRIVATE = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
                                              "192.168.0.0/16", "::1/128", "fc00::/7")]


def client_ip(request: Request) -> str:
    """The front proxy is the only peer; trust its X-Forwarded-For (right-most entry)."""
    peer = request.client.host if request.client else "unknown"
    try:
        trusted = any(ipaddress.ip_address(peer) in n for n in _PRIVATE)
    except ValueError:
        trusted = False
    xff = request.headers.get("x-forwarded-for", "")
    if trusted and xff:
        return xff.split(",")[-1].strip() or peer
    return peer


def _age(ts: float | None) -> str:
    if not ts:
        return "-"
    d = time.time() - ts
    if d < 120:
        return "just now"
    if d < 7200:
        return f"{int(d // 60)} min ago"
    if d < 172800:
        return f"{int(d // 3600)} h ago"
    return f"{int(d // 86400)} days ago"


def _iso_age(s: str | None) -> str:
    if not s:
        return "never"
    try:
        return _age(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return "-"


def _date(ts: float | None) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d") if ts else "-"


def create_app(control: Control, *, run_loop: bool = True) -> Starlette:
    cfg = control.cfg
    store = control.store
    auth = AdminAuth(store)
    limiter = RateLimiter()
    env = Environment(loader=FileSystemLoader(HERE / "templates"),
                      autoescape=select_autoescape(["html"]))
    env.filters.update(age=_age, iso_age=_iso_age, date=_date)

    def is_admin_host(rq: Request) -> bool:
        host = (rq.headers.get("host") or "").split(":")[0].lower()
        return host.startswith("admin.")

    def page(tpl: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        html = env.get_template(tpl).render(**ctx)
        return HTMLResponse(html, status_code=status, headers=HEADERS)

    def cookie(resp: Response, name: str, value: str, max_age: int, *,
               strict: bool = False) -> None:
        resp.set_cookie(name, value, max_age=max_age, httponly=True,
                        secure=cfg.secure_cookies, samesite="strict" if strict else "lax",
                        path="/")

    def go(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303, headers=HEADERS)

    # ================================================================== landing / sign-up
    async def landing(rq: Request) -> Response:
        if is_admin_host(rq):
            return await console(rq)
        cap = await control.capacity()
        return page("landing.html", cap=cap, error=None, code="")

    async def join(rq: Request) -> Response:
        form = await rq.form()
        code = str(form.get("code") or "")[:40]
        ip = client_ip(rq)
        cap = await control.capacity()
        if not limiter.allow("invite", ip, 10, 600):
            return page("landing.html", 429, cap=cap, code="",
                        error="Too many tries. Wait ten minutes and try again.")
        try:
            invite_id = control.check_invite(code)
        except SignupError as exc:
            return page("landing.html", 400, cap=cap, code=code, error=str(exc))
        sid = store.new_signup(invite_id)
        resp = go("/join/name")
        cookie(resp, SIGNUP_COOKIE, sid, 7 * 86400)
        return resp

    def signup_sid(rq: Request) -> str:
        sid = rq.cookies.get(SIGNUP_COOKIE, "")
        return sid if store.signup(sid) is not None else ""

    async def name_page(rq: Request) -> Response:
        sid = signup_sid(rq)
        if not sid:
            return go("/")
        if control.tenant_for_signup(sid) is not None:
            return go("/join/status")
        if rq.method == "GET":
            return page("join_name.html", error=None, name="",
                        domain=control.primary_domain(), cap=await control.capacity())
        form = await rq.form()
        name = str(form.get("name") or "")[:40]
        if not limiter.allow("name", client_ip(rq), 30, 600):
            return page("join_name.html", 429, error="Too many tries. Wait a few minutes.",
                        name=name, domain=control.primary_domain(), cap=None)
        try:
            await control.claim_name(sid, name)
        except (SignupError, NameRefused) as exc:
            return page("join_name.html", 400, error=str(exc), name=name,
                        domain=control.primary_domain(), cap=None)
        return go("/join/status")

    async def status_page(rq: Request) -> Response:
        sid = signup_sid(rq)
        t = control.tenant_for_signup(sid) if sid else None
        if t is None:
            return go("/")
        prog = await control.progress(t) if t.status == "provisioning" else {}
        t = control.tenant_for_signup(sid) or t
        return page("status.html", t=t, prog=prog, link=control.setup_link(t, sid),
                    lines=connect_lines(t), events=store.events(t.name, 20))

    async def status_json(rq: Request) -> Response:
        sid = signup_sid(rq)
        t = control.tenant_for_signup(sid) if sid else None
        if t is None:
            return JSONResponse({"state": "none"}, headers=HEADERS)
        prog = await control.progress(t) if t.status == "provisioning" else {}
        t = control.tenant_for_signup(sid) or t
        return JSONResponse({"status": t.status, "steps": prog.get("steps", []),
                             "error": t.last_error or prog.get("error", ""),
                             "reload": t.status != "provisioning"}, headers=HEADERS)

    async def retry(rq: Request) -> Response:
        sid = signup_sid(rq)
        t = control.tenant_for_signup(sid) if sid else None
        if t is None:
            return go("/")
        if not limiter.allow("retry", client_ip(rq), 5, 600):
            return go("/join/status")
        with contextlib.suppress(SignupError):
            await control.retry(t)
        return go("/join/status")

    async def new_link(rq: Request) -> Response:
        sid = signup_sid(rq)
        t = control.tenant_for_signup(sid) if sid else None
        if t is None or t.status != "ready" or t.setup_done:
            return go("/join/status")
        if limiter.allow("link", client_ip(rq), 5, 3600):
            with contextlib.suppress(ProvisionerError):
                await control.new_setup_link(t)
        return go("/join/status")

    # ================================================================== front's ask
    async def tls_ask(rq: Request) -> Response:
        host = rq.query_params.get("domain", "")
        ok = control.tls_allowed(host)
        return Response("ok" if ok else "no", status_code=200 if ok else 403)

    # ================================================================== console
    def admin_session(rq: Request) -> Any:
        return auth.session(rq.cookies.get(ADMIN_COOKIE))

    def guarded(fn: Callable[[Request, Any], Awaitable[Response]]
                ) -> Callable[[Request], Awaitable[Response]]:
        async def run(rq: Request) -> Response:
            if not is_admin_host(rq):
                return Response("not found", status_code=404)
            sess = admin_session(rq)
            if sess is None:
                return go("/")
            if rq.method == "POST":
                form = await rq.form()
                if str(form.get("csrf") or "") != sess.csrf:
                    return page("message.html", 403, title="Expired form",
                                text="This form expired. Go back and try again.", back="/")
            return await fn(rq, sess)
        return run

    async def console(rq: Request) -> Response:
        if not auth.exists():
            return page("console_message.html", title="Console not set up",
                        text="On the host run: docker compose -f compose.cloud.yaml exec web "
                             "selfmcp-cloud admin-setup — and open the link it prints.")
        sess = admin_session(rq)
        if sess is None:
            return page("console_login.html", error=None)
        with contextlib.suppress(ProvisionerError):
            await control.stats()
        cap = await control.capacity()
        try:
            release = await control.prov.call("/v1/release")
        except ProvisionerError as exc:
            release = {"error": str(exc)}
        try:
            trash = (await control.prov.call("/v1/trash")).get("trash", [])
        except ProvisionerError:
            trash = []
        new_code = rq.query_params.get("new")
        return page("console.html", s=sess, rows=control.rows(), invites=store.invites(),
                    host=(control._stats or {}).get("host", {}), cap=cap, release=release,
                    trash=trash, rollout=control.rollout,
                    stats_url=cfg.stats_url or (f"{control.admin_url()}/stats"
                                                if cfg.telemetry_upstream else ""),
                    site_url=control.site_url(), audits=store.audits(15),
                    now=time.time(), flash=rq.query_params.get("m", ""),
                    new_code=new_code if new_code and len(new_code) < 20 else "")

    async def login(rq: Request) -> Response:
        if not is_admin_host(rq):
            return Response("not found", status_code=404)
        form = await rq.form()
        ip = client_ip(rq)
        if not limiter.allow("login", ip, 5, 900) or not limiter.allow("login", "*", 30, 900):
            return page("console_login.html", 429,
                        error="Too many tries. Wait fifteen minutes.")
        ok = await asyncio.to_thread(auth.check, str(form.get("password") or ""),
                                     str(form.get("code") or ""))
        if not ok:
            store.audit("console", "login.failed", ip)
            return page("console_login.html", 401,
                        error="The password or the code is wrong.")
        store.audit("owner", "login", ip)
        resp = go("/")
        cookie(resp, ADMIN_COOKIE, auth.new_session(), 12 * 3600, strict=True)
        return resp

    async def logout(rq: Request, sess: Any) -> Response:
        auth.end(rq.cookies.get(ADMIN_COOKIE))
        resp = go("/")
        resp.delete_cookie(ADMIN_COOKIE, path="/")
        return resp

    async def setup(rq: Request) -> Response:
        if not is_admin_host(rq):
            return Response("not found", status_code=404)
        token = rq.query_params.get("t", "")
        if rq.method == "GET":
            if not auth.setup_valid(token):
                return page("console_message.html", 400, title="Link expired",
                            text="This setup link is wrong or expired. Run admin-setup again.")
            secret = auth.setup_secret(token)
            return page("console_setup.html", token=token, secret=secret,
                        uri=_otpauth(secret, control.primary_domain()) if secret else "",
                        error=None)
        if not limiter.allow("setup", client_ip(rq), 10, 900):
            return page("console_message.html", 429, title="Too many tries",
                        text="Wait fifteen minutes.")
        form = await rq.form()
        try:
            if form.get("step") == "password":
                p1, p2 = str(form.get("password") or ""), str(form.get("password2") or "")
                if p1 != p2:
                    raise ValueError("The two passwords differ.")
                secret = await asyncio.to_thread(auth.setup_password, token, p1)
                return page("console_setup.html", token=token, secret=secret,
                            uri=_otpauth(secret, control.primary_domain()), error=None)
            if auth.setup_confirm(token, str(form.get("code") or "")):
                return page("console_message.html", title="Console ready",
                            text="Sign in with your password and a fresh code.", back="/")
            secret = auth.setup_secret(token)
            return page("console_setup.html", 400, token=token, secret=secret,
                        uri=_otpauth(secret, control.primary_domain()),
                        error="That code is wrong. Use the newest one.")
        except ValueError as exc:
            return page("console_setup.html", 400, token=token,
                        secret=auth.setup_secret(token), uri="", error=str(exc))

    async def invite_new(rq: Request, sess: Any) -> Response:
        form = await rq.form()
        try:
            uses = max(1, min(100, int(str(form.get("uses") or "1"))))
            days = max(0.0, min(365.0, float(str(form.get("days") or "14"))))
        except ValueError:
            return go("/?m=bad_invite")
        inv, code = store.create_invite(note=str(form.get("note") or "")[:120],
                                        max_uses=uses, ttl_days=days or None)
        store.audit("owner", "invite.create", f"#{inv.id} uses={uses} note={inv.note}")
        return go(f"/?new={code}#invites")

    async def invite_revoke(rq: Request, sess: Any) -> Response:
        form = await rq.form()
        store.revoke_invite(int(str(form.get("id") or "0")))
        store.audit("owner", "invite.revoke", str(form.get("id")))
        return go("/?m=revoked#invites")

    async def tenant_action(rq: Request, sess: Any) -> Response:
        form = await rq.form()
        name = rq.path_params["name"]
        action = str(form.get("action") or "")
        t = store.tenant(name)
        if t is None:
            return go("/?m=unknown")
        try:
            if action == "suspend":
                await control.suspend(t)
            elif action == "resume":
                await control.resume(t)
            elif action == "retry":
                await control.retry(t)
            elif action == "limits":
                await control.set_limits(t, {k: form.get(k) for k in (
                    "app_mb", "worker_mb", "postgres_mb", "orchestrator_mb", "cpus",
                    "disk_mb", "max_mcps") if form.get(k)})
            elif action == "delete":
                if str(form.get("confirm") or "") != t.name:
                    return go("/?m=confirm_name")
                await control.delete(t)
            elif action == "setup_link":
                link = await control.new_setup_link(t)
                return page("console_message.html", title=f"New setup link for {t.name}",
                            text="Send this link to the tester. It works once, for two "
                                 "hours, until the owner is set up.", code=link, back="/")
            else:
                return go("/?m=unknown")
        except (ProvisionerError, SignupError, ValueError) as exc:
            store.event(t.name, action, "failed", str(exc))
            return page("console_message.html", 502, title=f"{action} failed",
                        text=str(exc), back="/")
        return go(f"/?m={action}_ok")

    async def rollout(rq: Request, sess: Any) -> Response:
        control.start_rollout()
        return go("/?m=rollout#release")

    async def purge(rq: Request, sess: Any) -> Response:
        form = await rq.form()
        tid = str(form.get("id") or "")
        if str(form.get("confirm") or "") != tid:
            return go("/?m=confirm_name#trash")
        try:
            await control.purge(tid)
        except ProvisionerError as exc:
            return page("console_message.html", 502, title="Purge failed", text=str(exc),
                        back="/")
        return go("/?m=purged#trash")

    async def admin_check(rq: Request) -> Response:
        """The front's forward_auth for the statistics dashboard: a console session."""
        if admin_session(rq) is None:
            return RedirectResponse("/", status_code=303)
        return Response("ok")

    async def healthz(rq: Request) -> Response:
        return JSONResponse({"status": "ok"})

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        task = asyncio.create_task(control.loop()) if run_loop else None
        try:
            yield
        finally:
            if task:
                task.cancel()

    G = ["GET", "POST"]
    routes = [
        Route("/", landing),
        Route("/join", join, methods=["POST"]),
        Route("/join/name", name_page, methods=G),
        Route("/join/status", status_page),
        Route("/join/status.json", status_json),
        Route("/join/retry", retry, methods=["POST"]),
        Route("/join/new-link", new_link, methods=["POST"]),
        Route("/internal/tls-ask", tls_ask),
        Route("/internal/admin-check", admin_check),
        Route("/healthz", healthz),
        Route("/login", login, methods=["POST"]),
        Route("/logout", guarded(logout), methods=["POST"]),
        Route("/setup", setup, methods=G),
        Route("/invites", guarded(invite_new), methods=["POST"]),
        Route("/invites/revoke", guarded(invite_revoke), methods=["POST"]),
        Route("/tenants/{name}", guarded(tenant_action), methods=["POST"]),
        Route("/rollout", guarded(rollout), methods=["POST"]),
        Route("/trash/purge", guarded(purge), methods=["POST"]),
        Mount("/static", StaticFiles(directory=HERE / "static"), name="static"),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def _otpauth(secret: str, domain: str) -> str:
    import pyotp

    return pyotp.TOTP(secret).provisioning_uri(name="owner", issuer_name=f"SelfMCP Cloud "
                                                                         f"{domain}")
