"""Panel plumbing: session lookup, CSRF + Origin + Sec-Fetch-Site (S15), strict CSP,
rendering through ``t()``, and the approval step in front of dangerous actions (§7.1).

Rules every route gets from here:
* GET never performs an action.
* An unsafe request needs the owner session cookie, ``Origin`` equal to our origin,
  ``Sec-Fetch-Site: same-origin`` and the CSRF token derived from the session secret.
* A dangerous action is parked as a ``Pending`` behind an ``ApprovalService`` challenge and
  runs only after ``verify`` + ``consume`` with a passkey assertion or a typed TOTP code.
  Actions of ARCH §5.4 (revoke-all, scopes, effects) take a passkey only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from markupsafe import Markup

from selfmcp_core.contracts.approvals import (
    ApprovalAction,
    ApprovalError,
    ApprovalProof,
    ApprovalRateLimited,
    ApprovalRejected,
    ApprovalTarget,
    ApprovalToken,
    PasskeyProof,
    TotpProof,
)
from selfmcp_core.contracts.panel import SESSION_COOKIE, SESSION_TTL, PanelSession
from selfmcp_server.panel.deps import PanelDeps
from selfmcp_server.panel.i18n import Strings, load_strings

HERE = Path(__file__).parent
log = logging.getLogger("selfmcp.panel")
PLAIN_COOKIE = "selfmcp_panel"  # http (local dev): a ``__Host-`` cookie needs https
MAX_FORM_BYTES = 640 * 1024  # config files up to 8 x 64 KB (ADR 0100)
MAX_PENDING = 50
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; manifest-src 'self'; worker-src 'self'; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")
HEADERS = {"Content-Security-Policy": CSP, "Cache-Control": "no-store",
           "X-Frame-Options": "DENY",
           # not ``no-referrer``: with it browsers send ``Origin: null`` on our own form
           # posts and the S15 origin check would refuse the owner
           "Referrer-Policy": "same-origin",
           "X-Content-Type-Options": "nosniff",
           "Permissions-Policy": "publickey-credentials-get=(self), "
                                 "publickey-credentials-create=(self)"}
HSTS = "max-age=31536000"
# ADR 0099: a sidebar of eight places; everything about the server itself sits in
# Settings (tabs), sharing in Sharing (tabs). Old screens keep their URLs.
NAV = ("home", "inbox", "mcp", "vault", "notes", "skills", "sharing", "settings")
NAV_PATHS = {"home": "/panel/", "inbox": "/panel/inbox", "mcp": "/panel/mcp",
             "vault": "/panel/vault", "notes": "/notes/", "skills": "/panel/skills",
             "sharing": "/panel/share", "settings": "/panel/devices"}
TABS = {
    # ADR 0101: one Settings page with a left sub-nav, in this order
    "settings": (("devices", "/panel/devices"), ("permissions", "/panel/permissions"),
                 ("security", "/panel/advanced/security"), ("telegram", "/panel/telegram"),
                 ("activity", "/panel/activity"), ("backups", "/panel/backups"),
                 ("updates", "/panel/updates"), ("advanced", "/panel/advanced")),
    "sharing": (("groups", "/panel/share"), ("public", "/notes/public")),
}
SECTION_NAV = {"share": "sharing", "activity": "settings", "devices": "settings",
               "permissions": "settings", "updates": "settings", "backups": "settings",
               "advanced": "settings", "security": "settings", "telegram": "settings"}


def _compact(n: Any) -> str:
    from selfmcp_server.panel.charts import compact

    return compact(n) if isinstance(n, int | float) else ""


def nav_state(section: str, here: str) -> dict[str, Any]:
    """Which sidebar item is current, and the tab row of its area (ADR 0099)."""
    item = SECTION_NAV.get(section, section)
    if here.startswith("/notes/public"):
        item = "sharing"
    tabs = TABS.get(item, ())
    best = max((t for t in tabs if here == t[1] or here.startswith(t[1].rstrip("/") + "/")),
               key=lambda t: len(t[1]), default=None)
    return {"item": item, "tabs": tabs, "tab": best[0] if best else "",
            "side": item == "settings"}


def origin_of(url: str) -> str:
    from selfmcp_server.auth.guard import origin_of as _origin

    return _origin(url)


def csrf_token(session: PanelSession) -> str:
    return hmac.new(session.csrf_secret, b"selfmcp-panel-csrf-v1", hashlib.sha256).hexdigest()


@dataclass
class Rq:
    """One request after the checks: the owner session (None on public pages) and, for
    unsafe methods, the parsed form."""

    request: Request
    session: PanelSession | None
    cookie: str = ""
    form: Mapping[str, str] = field(default_factory=dict)
    ip: str = "unknown"

    @property
    def owner(self) -> PanelSession:
        assert self.session is not None
        return self.session

    @property
    def htmx(self) -> bool:
        return self.request.headers.get("hx-request") == "true"

    def path(self, name: str) -> str:
        return str(self.request.path_params[name])

    def query(self, name: str, default: str = "") -> str:
        return self.request.query_params.get(name, default)

    def field(self, name: str, default: str = "") -> str:
        return str(self.form.get(name, default)).strip()

    def fields(self, prefix: str) -> dict[str, str]:
        return {k[len(prefix):]: str(v) for k, v in self.form.items() if k.startswith(prefix)}


Runner = Callable[[ApprovalToken], Awaitable[str]]  # -> URL to go to afterwards


@dataclass
class Pending:
    """A dangerous action waiting for the human factor."""

    challenge_id: str
    session_hash: bytes
    action: ApprovalAction
    target: ApprovalTarget
    summary: str  # translated, built by the route from core data
    run: Runner
    back: str
    expires_at: datetime
    methods: tuple[str, ...]
    public_key: Mapping[str, Any] | None
    consume: bool = True  # False when the acting module consumes the token itself
    details: Sequence[tuple[str, str]] = ()  # (translated label, value)
    require_passkey: bool = False  # ARCH §5.4: a typed code is not enough
    preview: str | None = None  # untrusted text of what is decided (a draft's content)


Handler = Callable[[Rq], Awaitable[Response]]


class Panel:
    def __init__(self, deps: PanelDeps, *, strings: Strings | None = None) -> None:
        self.d = deps
        self.strings = strings or load_strings("en")
        self.router = APIRouter()
        self.origin = origin_of(deps.public_url)
        self.https = deps.public_url.startswith("https://")
        self.cookie_name = SESSION_COOKIE if self.https else PLAIN_COOKIE
        self.pending: dict[str, Pending] = {}
        # (session hash, page path) -> why the last action there failed, in the words of
        # the module that refused (ADR 0096: never only "it failed"); shown once as data
        self.problems: dict[tuple[bytes, str], str] = {}
        self.setup_sessions: dict[tuple[bytes, str], str] = {}
        self.asset_v = hashlib.sha256(b"".join(
            p.read_bytes() for p in sorted((HERE / "static").iterdir())
            if p.is_file())).hexdigest()[:12]
        self.env = Environment(loader=FileSystemLoader(HERE / "templates"),
                               autoescape=select_autoescape(default=True,
                                                            default_for_string=True),
                               undefined=StrictUndefined, trim_blocks=True,
                               lstrip_blocks=True)
        self.env.globals.update(t=self.t, tn=self.tn, label=self.label, v=_value,
                                dt=_time, nav=NAV, nav_paths=NAV_PATHS,
                                nav_state=nav_state, compact=_compact)

    # ---- strings (looked up per call so tests can swap the table)
    def t(self, key: str, /, **values: Any) -> str:
        return self.strings.t(key, **values)

    def tn(self, key: str, n: int, /, **values: Any) -> str:
        return self.strings.tn(key, n, **values)

    def label(self, group: str, value: object) -> str:
        return self.strings.label(group, value)

    # ---- responses
    @property
    def headers(self) -> dict[str, str]:
        return {**HEADERS, **({"Strict-Transport-Security": HSTS} if self.https else {})}

    def html(self, body: str, status: int = 200, **headers: str) -> HTMLResponse:
        return HTMLResponse(body, status, headers={**self.headers, **headers})

    def page(self, rq: Rq, template: str, *, status: int = 200, **ctx: Any) -> HTMLResponse:
        flash = rq.query("m")
        count = rq.query("n")
        problem = self.problems.pop((rq.session.id_hash, rq.request.url.path), None) \
            if flash and rq.session is not None else None
        base = {
            "flash_n": int(count) if count.isdigit() and len(count) < 7 else 0,
            "csrf": csrf_token(rq.session) if rq.session else "",
            "signed_in": rq.session is not None, "asset_v": self.asset_v,
            "flash": flash if flash and self.strings.has(f"flash.{flash}") else None,
            "failure_reason": problem,
            "here": rq.request.url.path,
            "section": ctx.pop("section", ""), "push_key": self.d.push.public_key
            if self.d.push is not None else "",
        }
        return self.html(self.env.get_template(template).render(**base, **ctx), status)

    def fragment(self, template: str, **ctx: Any) -> HTMLResponse:
        return self.html(self.env.get_template(template).render(**ctx))

    def message(self, rq: Rq, key: str, status: int, *, back: str = "/panel/") -> HTMLResponse:
        return self.page(rq, "message.html", status=status, title_key="message.title",
                         text=self.t(key), back=back)

    def problem(self, session_hash: bytes, url: str, exc: BaseException) -> None:
        """Remember why an action failed, for the next view of ``url`` by this owner."""
        if len(self.problems) >= MAX_PENDING:
            self.problems.pop(next(iter(self.problems)))
        path = url.split("?", 1)[0]
        self.problems[(session_hash, path)] = (str(exc) or type(exc).__name__)[:300]

    def go(self, url: str, flash: str | None = None) -> Response:
        if flash:
            url += ("&" if "?" in url else "?") + "m=" + quote(flash)
        return RedirectResponse(url, 303, headers={"Cache-Control": "no-store"})

    # ---- request checks
    def same_origin(self, request: Request) -> bool:
        o = request.headers.get("origin", "")
        return bool(o) and origin_of(o) == self.origin \
            and request.headers.get("sec-fetch-site") == "same-origin"

    def client_ip(self, request: Request) -> str:
        from selfmcp_server.auth.clientip import current_client_ip

        return current_client_ip() or (request.client.host if request.client else "unknown")

    async def _session(self, request: Request) -> tuple[PanelSession | None, str]:
        value = request.cookies.get(self.cookie_name, "")
        if not value or self.d.sessions is None:
            return None, ""
        return await self.d.sessions.get(value), value

    async def _enter(self, request: Request, *, unsafe: bool, public: bool,
                     max_bytes: int = MAX_FORM_BYTES) -> Rq | Response:
        rq = Rq(request, None, ip=self.client_ip(request))
        if unsafe and not self.same_origin(request):
            return self.message(rq, "error.cross_origin", 403)
        rq.session, rq.cookie = await self._session(request)
        if rq.session is None and not public:
            if unsafe or request.headers.get("hx-request") == "true":
                return self.html("", 401, **{"HX-Redirect": "/panel/login"})
            return self.go("/panel/login")
        if unsafe:
            try:
                size = int(request.headers.get("content-length", "0"))
            except ValueError:
                size = max_bytes + 1
            if size > max_bytes:
                return self.message(rq, "error.too_large", 413)
            ctype = request.headers.get("content-type", "")
            if ctype.startswith("application/json"):
                try:
                    data = json.loads(await request.body() or b"{}")
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    return self.message(rq, "error.bad_request", 400)
                rq.form = {"json": json.dumps(data)}
            else:
                rq.form = {k: v for k, v in (await request.form()).items()
                           if isinstance(v, str)}
            if rq.session is not None:
                sent = rq.form.get("csrf") or request.headers.get("x-csrf-token", "")
                if not hmac.compare_digest(str(sent), csrf_token(rq.session)):
                    return self.message(rq, "error.csrf", 403)
        return rq

    def _route(self, method: str, path: str, public: bool,
               max_bytes: int = MAX_FORM_BYTES) -> Callable[[Handler], Handler]:
        def deco(fn: Handler) -> Handler:
            async def handler(request: Request) -> Response:
                rq = await self._enter(request, unsafe=method == "POST", public=public,
                                       max_bytes=max_bytes)
                return rq if isinstance(rq, Response) else await fn(rq)

            self.router.add_api_route(path, handler, methods=[method],
                                      include_in_schema=False)
            return fn

        return deco

    def get(self, path: str, *, public: bool = False) -> Callable[[Handler], Handler]:
        return self._route("GET", path, public)

    def post(self, path: str, *, public: bool = False,
             max_bytes: int = MAX_FORM_BYTES) -> Callable[[Handler], Handler]:
        """``max_bytes``: a larger body for an upload form (Skills import)."""
        return self._route("POST", path, public, max_bytes)

    # ---- session cookie
    def set_cookie(self, resp: Response, value: str) -> None:
        resp.set_cookie(self.cookie_name, value, httponly=True, secure=self.https,
                        samesite="lax", path="/", max_age=int(SESSION_TTL.total_seconds()))

    def clear_cookie(self, resp: Response) -> None:
        resp.delete_cookie(self.cookie_name, path="/", secure=self.https, httponly=True,
                           samesite="lax")

    # ---- the approval step
    async def confirm(self, rq: Rq, action: ApprovalAction, target: ApprovalTarget | str, *,
                      summary: str, run: Runner, back: str, consume: bool = True,
                      details: Sequence[tuple[str, str]] = (),
                      require_passkey: bool = False,
                      preview: str | None = None) -> Response:
        """Park ``run`` behind a challenge for exactly (action, target) and send the owner
        to the confirm page. Nothing has happened yet when this returns.
        ``require_passkey``: only a passkey assertion runs it (ARCH §5.4)."""
        if self.d.approvals is None:
            return self.message(rq, "error.no_approvals", 503, back=back)
        now = self.d.clock.now()
        for key in [k for k, p in self.pending.items() if p.expires_at <= now]:
            del self.pending[key]
        if len(self.pending) >= MAX_PENDING:
            return self.message(rq, "error.busy", 429, back=back)
        try:
            ch = await self.d.approvals.challenge(action, target)
        except ApprovalRateLimited:
            return self.message(rq, "error.rate_limited", 429, back=back)
        except ApprovalError:
            return self.message(rq, "error.no_approvals", 503, back=back)
        methods = tuple(m for m in ch.methods if m == "passkey" or not require_passkey)
        if require_passkey and "passkey" not in methods:
            return self.message(rq, "confirm.needs_passkey", 409, back=back)
        self.pending[ch.id] = Pending(
            challenge_id=ch.id, session_hash=rq.owner.id_hash, action=action,
            target=ApprovalTarget.of(target), summary=summary, run=run, back=back,
            expires_at=ch.expires_at, methods=methods, public_key=ch.public_key,
            consume=consume, details=tuple(details), require_passkey=require_passkey,
            preview=preview)
        return self.go(f"/panel/confirm/{ch.id}")

    def pending_for(self, rq: Rq, challenge_id: str) -> Pending | None:
        p = self.pending.get(challenge_id)
        if p is None or p.expires_at <= self.d.clock.now() \
                or not hmac.compare_digest(p.session_hash, rq.owner.id_hash):
            return None
        return p

    def confirm_page(self, rq: Rq, p: Pending, *, error: str | None = None,
                     status: int = 200) -> Response:
        return self.page(rq, "confirm.html", status=status, title_key="confirm.title", p=p,
                         error=error, options=json.dumps(dict(p.public_key))
                         if p.public_key is not None and "passkey" in p.methods else "")

    async def finish_confirm(self, rq: Rq, challenge_id: str) -> Response:
        p = self.pending_for(rq, challenge_id)
        if p is None or self.d.approvals is None:
            return self.message(rq, "confirm.gone", 410)
        proof: ApprovalProof
        raw = rq.field("credential")
        if raw:
            try:
                cred = json.loads(raw)
            except ValueError:
                cred = None
            if not isinstance(cred, dict):
                return self.confirm_page(rq, p, error=self.t("confirm.rejected"), status=400)
            proof = PasskeyProof(cred)
        elif rq.field("totp") and "totp" in p.methods:
            proof = TotpProof(rq.field("totp").replace(" ", ""))
        else:
            return self.confirm_page(rq, p, error=self.t("confirm.rejected"), status=400)
        try:
            token = await self.d.approvals.verify(challenge_id, proof)
        except ApprovalRejected:
            # a wrong proof does not burn the challenge; nothing says which part was wrong
            return self.confirm_page(rq, p, error=self.t("confirm.rejected"), status=403)
        except ApprovalRateLimited:
            self.pending.pop(challenge_id, None)
            return self.message(rq, "error.rate_limited", 429, back=p.back)
        except ApprovalError:
            self.pending.pop(challenge_id, None)
            return self.message(rq, "confirm.gone", 410, back=p.back)
        self.pending.pop(challenge_id, None)  # one approval, one action
        if token.method not in p.methods:  # e.g. a code where only a passkey counts
            return self.message(rq, "confirm.gone", 410, back=p.back)
        try:
            if p.consume:
                await self.d.approvals.consume(token, p.action, p.target)
        except ApprovalError:
            return self.message(rq, "confirm.gone", 410, back=p.back)
        if self.d.sessions is not None and rq.cookie and token.method == "passkey":
            await self.d.sessions.mark_fresh(rq.cookie)
        try:
            url = await p.run(token)
        except Exception as exc:
            # The approval is spent and cannot be replayed; say so instead of a 500.
            log.warning("panel action failed after approval", extra={"fields": {
                "event": "panel_action_failed", "module": "panel", "action": p.action,
                "error": type(exc).__name__}})
            if _domain_error(exc):  # a refusal written for people; never a stray crash
                self.problem(rq.owner.id_hash, p.back, exc)
            return self.go(p.back, "action_failed")
        return self.go(url)


def _domain_error(exc: BaseException) -> bool:
    from selfmcp_core.contracts.connectors import ConnectorError
    from selfmcp_core.contracts.secrets import SecretError
    from selfmcp_core.contracts.vault import VaultError

    return isinstance(exc, ConnectorError | SecretError | VaultError)


def _value(x: object) -> Markup:
    """Dynamic data in a page: always inside ``<span data-v>`` so nothing a connector, a
    client or a model wrote can pass for panel wording (and tests can tell them apart)."""
    return Markup('<span data-v>{}</span>').format("" if x is None else x)


def _time(x: datetime | None) -> Markup:
    if x is None:
        return Markup("")
    return Markup('<time datetime="{}">{}</time>').format(
        x.isoformat(), x.strftime("%Y-%m-%d %H:%M UTC"))
