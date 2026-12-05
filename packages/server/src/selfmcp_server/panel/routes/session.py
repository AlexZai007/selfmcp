"""Sign-in (password + authenticator code), sign-out, the approval step and the PWA
files. Passkey sign-in is the approvals workstream's page; this is the fallback factor."""

from __future__ import annotations

import hashlib
import json
import os
import time

from fastapi.responses import FileResponse, Response

from selfmcp_core.contracts.vault import VaultBadCredentials, VaultError
from selfmcp_server.panel.core import HERE, Panel, Rq

MAX_FAILURES_IP = 5  # per client address, 15 min
MAX_FAILURES_ALL = 20  # all clients together, 15 min
WINDOW_S = 900.0


class Limiter:
    def __init__(self) -> None:
        self.fails: dict[str, list[float]] = {}

    def blocked(self, key: str, limit: int, now: float) -> bool:
        recent = [t for t in self.fails.get(key, []) if now - t < WINDOW_S]
        self.fails[key] = recent
        return len(recent) >= limit

    def failed(self, key: str, now: float) -> None:
        self.fails.setdefault(key, []).append(now)


def add(p: Panel) -> None:
    lim = Limiter()
    salt = os.urandom(16)

    def login_page(rq: Rq, *, error: str | None = None, status: int = 200) -> Response:
        return p.page(rq, "login.html", status=status, title_key="login.title", error=error,
                      available=p.d.sessions is not None and p.d.login is not None)

    @p.get("/panel/login", public=True)
    async def login_get(rq: Rq) -> Response:
        if rq.session is not None:
            return p.go("/panel/")
        return login_page(rq)

    @p.post("/panel/login", public=True)
    async def login_post(rq: Rq) -> Response:
        if p.d.sessions is None or p.d.login is None:
            return login_page(rq, status=503)
        now = time.monotonic()
        keys = ((f"ip:{rq.ip}", MAX_FAILURES_IP), ("all", MAX_FAILURES_ALL))
        wait = WINDOW_S if any(lim.blocked(k, n, now) for k, n in keys) \
            else p.d.login.throttled(rq.ip)
        if wait > 0:
            resp = login_page(rq, error=p.t("login.throttled"), status=429)
            resp.headers["Retry-After"] = str(int(wait) + 1)
            return resp
        owner_id = await p.d.login.verify(rq.field("password"), rq.field("totp"), ip=rq.ip)
        if owner_id is None:
            for k, _ in keys:
                lim.failed(k, now)
            return login_page(rq, error=p.t("login.wrong"), status=403)
        value, _sess = await p.d.sessions.create(
            owner_id, "password+totp", ip=rq.ip,
            user_agent=rq.request.headers.get("user-agent", "")[:200] or None)
        flash = await auto_unlock(rq.field("password"))
        resp = p.go("/panel/", flash)
        p.set_cookie(resp, value)
        return resp

    tried: set[bytes] = set()  # salted digests of sign-in passwords the vault refused

    async def auto_unlock(password: str) -> str | None:
        """ADR 0098: signing in also unlocks a locked vault when the vault password is the
        sign-in password. A password the vault refused once is not tried again (until a
        restart), so differing passwords never use up the vault's unlock attempts."""
        if p.d.vault is None or not password:
            return None
        mark = hashlib.sha256(salt + password.encode()).digest()
        if mark in tried:
            return None
        try:
            st = await p.d.vault.status()
            if getattr(st, "state", None) != "locked":
                return None
            await p.d.vault.unlock(password=password)
        except VaultBadCredentials:
            tried.add(mark)
            return None
        except VaultError:
            return None
        return "vault_unlocked_signin"

    @p.post("/panel/logout")
    async def logout(rq: Rq) -> Response:
        if p.d.sessions is not None:
            await p.d.sessions.revoke(rq.cookie)
        resp = p.go("/panel/login")
        p.clear_cookie(resp)
        return resp

    # ---- approval step
    @p.get("/panel/confirm/{challenge_id}")
    async def confirm_get(rq: Rq) -> Response:
        pend = p.pending_for(rq, rq.path("challenge_id"))
        if pend is None:
            return p.message(rq, "confirm.gone", 410)
        return p.confirm_page(rq, pend)

    @p.post("/panel/confirm/{challenge_id}")
    async def confirm_post(rq: Rq) -> Response:
        return await p.finish_confirm(rq, rq.path("challenge_id"))

    @p.post("/panel/confirm/{challenge_id}/cancel")
    async def confirm_cancel(rq: Rq) -> Response:
        pend = p.pending_for(rq, rq.path("challenge_id"))
        if pend is None:
            return p.go("/panel/")
        p.pending.pop(pend.challenge_id, None)
        return p.go(pend.back, "cancelled")

    # ---- PWA files (public: they hold no data)
    static = HERE / "static"
    cached = {"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"}

    @p.get("/panel/static/{name}", public=True)
    async def static_file(rq: Rq) -> Response:
        name = rq.path("name")
        path = static / name
        if "/" in name or name.startswith(".") or not path.is_file():
            return p.html("", 404)
        return FileResponse(path, headers=cached)

    @p.get("/panel/sw.js", public=True)
    async def service_worker(rq: Rq) -> Response:
        return FileResponse(static / "sw.js", media_type="text/javascript", headers={
            "Cache-Control": "no-cache", "Service-Worker-Allowed": "/panel/",
            "X-Content-Type-Options": "nosniff"})

    @p.get("/panel/manifest.webmanifest", public=True)
    async def manifest(rq: Rq) -> Response:
        body = {"name": p.t("app.name"), "short_name": p.t("app.name"),
                "start_url": "/panel/", "scope": "/panel/", "display": "standalone",
                "background_color": "#ffffff", "theme_color": "#1f2933",
                "icons": [{"src": "/panel/static/icon.svg", "sizes": "any",
                           "type": "image/svg+xml", "purpose": "any"},
                          {"src": "/panel/static/icon-180.png", "sizes": "180x180",
                           "type": "image/png", "purpose": "any"},
                          {"src": "/panel/static/icon-512.png", "sizes": "512x512",
                           "type": "image/png", "purpose": "any"}]}
        return Response(json.dumps(body), media_type="application/manifest+json",
                        headers={**p.headers, "Cache-Control": "public, max-age=3600"})
