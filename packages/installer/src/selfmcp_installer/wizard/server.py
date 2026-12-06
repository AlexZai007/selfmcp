"""The local wizard (ARCH §13.2, S19): ``http://127.0.0.1:<random>/<token>``.

* Binds 127.0.0.1 only; every request's ``Host`` must be ``127.0.0.1:<port>`` or
  ``localhost:<port>`` (DNS rebinding), every POST's ``Origin`` the same origin.
* The URL token is single use: the first load swaps it for an HttpOnly, SameSite=Strict
  session cookie and the token is spent. ``resume`` mints a new link.
* Every POST carries the session's CSRF token (compared in constant time).
* Secrets typed here go to the phase in memory (``SecretStr``) and to the owner's server;
  they never pass through the installing agent, the state file or the log, and a page that
  failed validation never echoes a secret back.
* Strict CSP (no script at all), ``no-store``, ``frame-ancestors 'none'``.
* ``finish`` shuts the server down after DONE.

``WebWizard`` is the ``WizardBridge`` of the real install and the ``DownloadSink`` of the
recovery kit.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import secrets
import socket
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from selfmcp_installer.contracts.ui import Answers, AnswersInvalid, Form, validate_answers
from selfmcp_installer.wizard.render import (
    answers_from_post,
    page,
    render_done,
    render_form,
    render_log,
)

COOKIE = "selfmcp_wizard"
TOKEN_TTL = 15 * 60.0
MAX_BODY = 64 * 1024


@dataclass
class _Pending:
    form: Form
    future: asyncio.Future[Answers]
    error: str | None = None


@dataclass
class _Download:
    filename: str
    data: bytes
    media_type: str


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class WebWizard:
    def __init__(self, *, port: int = 0, on_retry: Callable[[], None] | None = None,
                 status: Callable[[], str] | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        self.port = port
        self.on_retry = on_retry
        self.status = status or (lambda: "")
        self._clock = clock
        self._tokens: dict[str, float] = {}  # sha256(token) -> expiry
        self._sessions: dict[str, str] = {}  # sha256(session) -> csrf
        self._pending: _Pending | None = None
        self._needs: str | None = None
        self._lines: deque[str] = deque(maxlen=200)
        self._downloads: dict[str, _Download] = {}
        self._done = False
        self._summary: list[str] = []
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None
        self.app = Starlette(routes=[
            Route("/", self._home, methods=["GET"]),
            Route("/form/{form_id}", self._submit, methods=["POST"]),
            Route("/retry", self._retry, methods=["POST"]),
            Route("/download/{key}", self._download, methods=["GET"]),
            Route("/{token}", self._enter, methods=["GET"]),
        ])

    # ----------------------------------------------------------------- lifecycle

    def _now(self) -> float:
        if self._clock is not None:
            return self._clock()
        import time

        return time.monotonic()

    @property
    def origins(self) -> frozenset[str]:
        return frozenset({f"127.0.0.1:{self.port}", f"localhost:{self.port}"})

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def sessions(self) -> int:
        return len(self._sessions)

    async def start(self) -> None:
        import uvicorn

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        self.port = sock.getsockname()[1]
        config = uvicorn.Config(self.app, log_level="warning", access_log=False,
                                lifespan="off", server_header=False, date_header=False)
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        for _ in range(100):
            if self._server.started:
                return
            await asyncio.sleep(0.02)

    def show_summary(self, lines: list[str]) -> None:
        """What the done page shows (``summary.summary_lines``: names and counts)."""
        self._summary = list(lines)
        self._finale = getattr(lines, "finale", None)  # summary.SummaryLines: last screen

    async def finish(self, *, grace: float = 0.0) -> None:
        self._done = True
        if grace > 0:
            await asyncio.sleep(grace)
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(Exception):
                await self._task
        if self._pending is not None and not self._pending.future.done():
            self._pending.future.cancel()

    def mint_url(self) -> str:
        """A fresh one-time link (``start`` opens it; ``resume`` mints another)."""
        token = secrets.token_urlsafe(32)
        now = self._now()
        self._tokens = {k: v for k, v in self._tokens.items() if v > now}
        self._tokens[_digest(token)] = now + TOKEN_TTL
        return f"{self.base}/{token}"

    # ----------------------------------------------------------------- bridge

    async def ask(self, form: Form) -> Answers:
        if self._pending is not None and not self._pending.future.done():
            raise RuntimeError("one form at a time")
        fut: asyncio.Future[Answers] = asyncio.get_running_loop().create_future()
        self._pending = _Pending(form, fut)
        try:
            return await fut
        finally:
            self._pending = None

    def progress(self, line: str) -> None:
        self._lines.append(line)

    async def needs_user(self, msg: str) -> None:
        self._needs = msg

    # ----------------------------------------------------------------- downloads

    def offer(self, filename: str, data: bytes, media_type: str) -> str:
        key = secrets.token_urlsafe(16)
        self._downloads[key] = _Download(filename, data, media_type)
        return f"/download/{key}"

    def withdraw(self, link: str) -> None:
        self._downloads.pop(link.rsplit("/", 1)[-1], None)

    # ----------------------------------------------------------------- checks

    def _headers(self, nonce: str | None = None) -> dict[str, str]:
        style = f"'nonce-{nonce}'" if nonce else "'none'"
        return {
            "Content-Security-Policy": (f"default-src 'none'; style-src {style}; "
                                        "img-src 'self' data:; form-action 'self'; "
                                        "frame-ancestors 'none'; base-uri 'none'"),
            "Cache-Control": "no-store",
            # not "no-referrer": with it browsers send "Origin: null" on form POSTs and
            # _origin_ok refuses every step; same-origin still leaks nothing to other sites
            "Referrer-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
        }

    def _host_ok(self, rq: Request) -> bool:
        return rq.headers.get("host", "") in self.origins

    def _origin_ok(self, rq: Request) -> bool:
        origin = rq.headers.get("origin", "")
        return origin in {f"http://{h}" for h in self.origins}

    def _session(self, rq: Request) -> str | None:
        sid = rq.cookies.get(COOKIE)
        if not sid:
            return None
        key = _digest(sid)
        return key if key in self._sessions else None

    def _html(self, title: str, body: str, status: int = 200, *,
              refresh: int | None = None) -> HTMLResponse:
        nonce = secrets.token_urlsafe(12)
        return HTMLResponse(page(title, body, nonce=nonce, refresh=refresh),
                            status_code=status, headers=self._headers(nonce))

    def _refuse(self, status: int, text: str) -> HTMLResponse:
        return self._html("Not allowed", f"<h1>Not allowed</h1><p>{text}</p>", status)

    def _gate(self, rq: Request, *, post: bool) -> HTMLResponse | str:
        if not self._host_ok(rq):
            return self._refuse(421, "Wrong address. Use the link the installer opened.")
        if post and not self._origin_ok(rq):
            return self._refuse(403, "Request from another site refused.")
        sid = self._session(rq)
        if sid is None:
            return self._refuse(401, "This window is not signed in. Run "
                                "<code>selfmcp-install resume</code> to open a new one.")
        return sid

    async def _post_data(self, rq: Request, sid: str) -> tuple[dict[str, str],
                                                               dict[str, list[str]]] | None:
        if int(rq.headers.get("content-length") or 0) > MAX_BODY:
            return None
        form = await rq.form(max_files=0, max_fields=200)
        data = {k: v for k, v in form.items() if isinstance(v, str)}
        lists = {k: [v for v in form.getlist(k) if isinstance(v, str)] for k in form}
        csrf = data.get("csrf", "")
        if not hmac.compare_digest(csrf.encode(), self._sessions[sid].encode()):
            return None
        return data, lists

    # ----------------------------------------------------------------- routes

    async def _enter(self, rq: Request) -> Response:
        if not self._host_ok(rq):
            return self._refuse(421, "Wrong address. Use the link the installer opened.")
        token = rq.path_params["token"]
        key = _digest(token)
        expiry = self._tokens.pop(key, None)  # spent on first use, valid or not
        if expiry is None or expiry < self._now():
            return self._refuse(403, "This link was already used or has expired. Run "
                                "<code>selfmcp-install resume</code> to open a new one.")
        sid = secrets.token_urlsafe(32)
        self._sessions[_digest(sid)] = secrets.token_urlsafe(32)
        resp = RedirectResponse("/", status_code=303, headers=self._headers())
        resp.set_cookie(COOKIE, sid, httponly=True, samesite="strict", path="/")
        return resp

    async def _home(self, rq: Request) -> Response:
        got = self._gate(rq, post=False)
        if not isinstance(got, str):
            return got
        csrf = self._sessions[got]
        log = render_log(list(self._lines)[-12:])
        if self._done or self._summary:
            fin = getattr(self, "_finale", None)
            return self._html("Ready", render_done(self._summary, fin) + log)
        p = self._pending
        if p is not None and not p.future.done():
            return self._html(p.form.title, render_form(p.form, csrf=csrf, error=p.error)
                              + log)
        status = self.status()
        if self._needs or status.startswith(("NEEDS_USER:", "FAILED:")):
            text = self._needs or status.split(":", 1)[1].strip()
            head = "Something needs you" if not status.startswith("FAILED") else "Stopped"
            body = (f"<h1>{head}</h1><div class=\"card\"><p>{_esc(text)}</p>"
                    "<form method=\"post\" action=\"/retry\"><input type=\"hidden\" "
                    f"name=\"csrf\" value=\"{_esc(csrf)}\"><button type=\"submit\">"
                    "I did it, retry</button></form></div>")
            return self._html(head, body + log)
        body = ("<h1>Installing SelfMCP</h1><p class=\"muted\">Working. This page refreshes "
                f"by itself.</p><p>{_esc(status)}</p>")
        return self._html("Installing", body + log, refresh=2)

    async def _submit(self, rq: Request) -> Response:
        got = self._gate(rq, post=True)
        if not isinstance(got, str):
            return got
        posted = await self._post_data(rq, got)
        if posted is None:
            return self._refuse(403, "The form expired. Reload the page and try again.")
        p = self._pending
        if p is None or p.future.done() or p.form.id != rq.path_params["form_id"]:
            return RedirectResponse("/", status_code=303, headers=self._headers())
        try:
            answers = validate_answers(p.form, answers_from_post(p.form, *posted))
        except AnswersInvalid as e:
            p.error = str(e)
            return RedirectResponse("/", status_code=303, headers=self._headers())
        p.error = None
        p.future.set_result(answers)
        return RedirectResponse("/", status_code=303, headers=self._headers())

    async def _retry(self, rq: Request) -> Response:
        got = self._gate(rq, post=True)
        if not isinstance(got, str):
            return got
        if await self._post_data(rq, got) is None:
            return self._refuse(403, "The form expired. Reload the page and try again.")
        self._needs = None
        if self.on_retry is not None:
            self.on_retry()
        return RedirectResponse("/", status_code=303, headers=self._headers())

    async def _download(self, rq: Request) -> Response:
        got = self._gate(rq, post=False)
        if not isinstance(got, str):
            return got
        d = self._downloads.get(rq.path_params["key"])
        if d is None:
            return self._refuse(404, "This download is no longer available.")
        headers = {**self._headers(),
                   "Content-Disposition": f'attachment; filename="{d.filename}"'}
        return Response(d.data, media_type=d.media_type, headers=headers)


def _esc(text: str) -> str:
    from html import escape

    return escape(text)
