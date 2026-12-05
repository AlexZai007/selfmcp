"""``/p/<token>[/<path>]``: the read-only public page of one note or folder (ADR 0097).

No sign-in, no script, no images, nothing loaded from elsewhere (own CSP), ``noindex``.
Only notes inside the shared path are served, and never one that ``permissions.yaml``
hides from everyone (``read: none``). Links to notes outside the share are plain text;
"linked from" lists shared notes only. Unknown, expired and revoked tokens get one and the
same answer, and a client guessing tokens is slowed down per address.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from markupsafe import Markup

from selfmcp_server.modules.notes.paths import PathError
from selfmcp_server.modules.notes.service import TEXT_SUFFIXES, is_inside
from selfmcp_server.modules.notes_web.graph import Resolver
from selfmcp_server.modules.notes_web.owner_ops import OwnerNotes, iter_notes
from selfmcp_server.modules.notes_web.public import PUBLIC_PREFIX, PublicLink, PublicLinks
from selfmcp_server.modules.notes_web.render import render, split_front_matter

CSP = ("default-src 'none'; style-src 'self'; img-src 'none'; form-action 'none'; "
       "frame-ancestors 'none'; base-uri 'none'")
HEADERS = {"Content-Security-Policy": CSP, "Cache-Control": "no-store",
           "X-Robots-Tag": "noindex, nofollow, noarchive", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
UNKNOWN_PER_IP_PER_MIN = 10
MAX_FOLDER_NOTES = 2000


class Guesses:
    """Unknown tokens per client address in the last minute (before any store lookup)."""

    def __init__(self, limit: int = UNKNOWN_PER_IP_PER_MIN,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.limit, self.clock = limit, clock
        self.seen: dict[str, deque[float]] = {}

    def blocked(self, ip: str) -> bool:
        q = self.seen.get(ip)
        if q is None:
            return False
        now = self.clock()
        while q and now - q[0] > 60:
            q.popleft()
        return len(q) >= self.limit

    def miss(self, ip: str) -> None:
        if len(self.seen) > 10_000:
            self.seen.clear()
        self.seen.setdefault(ip, deque()).append(self.clock())


class PublicPages:
    def __init__(self, store: Callable[[], PublicLinks | None],
                 notes: Callable[[], OwnerNotes | None], env: Any,
                 client_ip: Callable[[Request], str]) -> None:
        self.store = store
        self.notes = notes
        self.env = env
        self.client_ip = client_ip
        self.guesses = Guesses()

    def html(self, template: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        body = self.env.get_template(template).render(**ctx)
        return HTMLResponse(body, status, headers=HEADERS)

    def gone(self) -> HTMLResponse:
        return self.html("public_gone.html", 404)

    def mount(self) -> APIRouter:
        router = APIRouter()

        @router.get(PUBLIC_PREFIX + "{token}", include_in_schema=False)
        async def top(request: Request, token: str) -> Response:
            return await self.serve(request, token, "")

        @router.get(PUBLIC_PREFIX + "{token}/{rest:path}", include_in_schema=False)
        async def inner(request: Request, token: str, rest: str) -> Response:
            return await self.serve(request, token, rest)

        return router

    async def serve(self, request: Request, token: str, rest: str) -> Response:
        ip = self.client_ip(request)
        if self.guesses.blocked(ip):
            return self.html("public_gone.html", 429)
        store, svc = self.store(), self.notes()
        link = store.resolve(token) if store is not None else None
        if link is None or svc is None:
            self.guesses.miss(ip)
            return self.gone()
        perms = await svc._ready()
        shared = await self._shared(svc, link, perms)
        if shared is None:
            return self.gone()
        base = f"{PUBLIC_PREFIX}{token}"
        if link.is_folder and not rest.strip("/"):
            folder = link.path.rstrip("/")
            items = [{"href": f"{base}/{quote(p[len(folder) + 1:], safe='/')}",
                      "name": p[len(folder) + 1:]} for p in sorted(shared)]
            return self.html("public_folder.html", title=PurePosixPath(folder).name,
                             items=items)
        rel = self._target(svc, link, rest)
        if rel is None or rel not in shared:
            return self.gone()
        try:
            note = await svc.read(rel)
        except Exception:
            return self.gone()
        href = self._href(link, base)
        resolver = Resolver(sorted(shared))

        def rewrite(target: str) -> str | None:
            hit = resolver.relative(rel, target)
            return href(hit) if hit is not None else None

        backlinks = []
        if link.is_folder:
            for p in sorted(shared):
                if p != rel and rel in resolver.links(p, shared[p]):
                    backlinks.append({"href": href(p), "name": PurePosixPath(p).stem})
        _, body = split_front_matter(note.text)
        return self.html("public_note.html", title=PurePosixPath(rel).stem,
                         html=Markup(render(body, rewrite=rewrite)),  # noqa: S704 - nh3-sanitized
                         backlinks=backlinks,
                         index=base if link.is_folder else None)

    @staticmethod
    def _href(link: PublicLink, base: str) -> Callable[[str], str]:
        def href(path: str) -> str:
            if not link.is_folder:
                return base
            return f"{base}/{quote(path[len(link.path):], safe='/')}"

        return href

    @staticmethod
    def _target(svc: OwnerNotes, link: PublicLink, rest: str) -> str | None:
        if not link.is_folder:
            return link.path if not rest.strip("/") else None
        try:
            rel = svc.s.validator.normalize(link.path + rest)
            return svc.s.validator.canonical(rel)
        except PathError:
            return None

    @staticmethod
    async def _shared(svc: OwnerNotes, link: PublicLink, perms: Any) -> dict[str, str] | None:
        """path -> text of every note the link exposes, or None when the path is gone or
        hidden from everyone (``read: none`` is never public)."""
        import asyncio

        root = svc.s.root
        if not link.is_folder:
            if not link.path.lower().endswith(TEXT_SUFFIXES) \
                    or not perms.readable_for_someone(link.path):
                return None
            try:
                note = await svc.read(link.path)
            except Exception:
                return None
            return {link.path: note.text} if note.path == link.path else None
        folder = link.path.rstrip("/")
        try:
            if not perms.readable_for_someone(folder) \
                    or not svc.s.validator.resolve(folder).is_dir():
                return None
        except PathError:
            return None

        def collect() -> dict[str, str]:
            out: dict[str, str] = {}
            for p, t in iter_notes(root, folder):
                if is_inside(p, folder) and perms.readable_for_someone(p):
                    out[p] = t
                    if len(out) >= MAX_FOLDER_NOTES:
                        break
            return out

        return await asyncio.to_thread(collect)
