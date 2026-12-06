"""Notes web viewer ``/notes/*`` (ARCH §8.4): tree, rendered Markdown, backlinks, history
with diffs, revert, plain textarea editor. Owner panel session only; the panel's request
checks (session cookie, Origin + ``Sec-Fetch-Site``, CSRF on every POST) and its CSP apply,
because every route is registered through the panel's own ``get``/``post``.
"""

from __future__ import annotations

import asyncio
import hashlib
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import FileResponse, Response
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape
from markupsafe import Markup

from selfmcp_core.brand import FAVICON_LINK, brand_html
from selfmcp_server.modules.notes_web.graph import Resolver
from selfmcp_server.modules.notes_web.owner_ops import OwnerNotes, OwnerOpError, iter_note_paths
from selfmcp_server.modules.notes_web.public import PublicLinks
from selfmcp_server.modules.notes_web.render import diff_lines, render, split_front_matter
from selfmcp_server.panel.core import Panel, Rq, csrf_token
from selfmcp_server.panel.i18n import Strings

HERE = Path(__file__).parent
PANEL_TEMPLATES = Path(__file__).parents[2] / "panel" / "templates"
SECTION = "notes"


def load_table() -> dict[str, Any]:
    with (HERE / "strings" / "en.toml").open("rb") as fh:
        return tomllib.load(fh)


def merged_strings(panel: Strings) -> Strings:
    s = Strings({}, panel.lang)
    s.flat = {**panel.flat, **Strings(load_table()).flat}
    return s


def _crumbs(path: str, *, include_last: bool) -> list[dict[str, str]]:
    parts = [p for p in path.split("/") if p]
    if not include_last:
        parts = parts[:-1]
    return [{"name": p, "href": quote("/".join(parts[: i + 1]), safe="/"),
             "path": "/".join(parts[: i + 1])}
            for i, p in enumerate(parts)]


class NotesViewer:
    def __init__(self, panel: Panel, notes: Callable[[], OwnerNotes | None], *,
                 public_store: Callable[[], PublicLinks | None] = lambda: None) -> None:
        self.panel = panel
        self.notes = notes
        self.public_store = public_store
        self.tree_handler: Callable[[Rq, str], Awaitable[Response]] | None = None
        self.strings = merged_strings(panel.strings)
        self.env = Environment(
            loader=ChoiceLoader([FileSystemLoader(HERE / "templates"),
                                 FileSystemLoader(PANEL_TEMPLATES)]),
            autoescape=select_autoescape(default=True, default_for_string=True),
            undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True)
        self.env.globals.update(panel.env.globals)
        self.env.globals.update(brand=brand_html(), favicon=FAVICON_LINK)
        self.env.globals.update(t=self.strings.t, tn=self.strings.tn, label=self.strings.label)
        self.css_v = hashlib.sha256(b"".join(  # cache key of every file in static/
            f.read_bytes() for f in sorted((HERE / "static").iterdir()) if f.is_file())
        ).hexdigest()[:12]

    # ---- rendering (same base context as Panel.page)
    def page(self, rq: Rq, template: str, *, status: int = 200, **ctx: Any) -> Response:
        flash = rq.query("m")
        base = {"flash_n": 0, "csrf": csrf_token(rq.session) if rq.session else "",
                "signed_in": rq.session is not None, "asset_v": self.panel.asset_v,
                "flash": flash if flash and self.strings.has(f"flash.{flash}") else None,
                "section": SECTION, "push_key": "", "title_key": "notes_web.title",
                "css_v": self.css_v, "here": rq.request.url.path}
        body = self.env.get_template(template).render(**{**base, **ctx})
        return self.panel.html(body, status)

    def error(self, rq: Rq, code: str, status: int, back: str = "/notes/") -> Response:
        text = self.strings.t(f"notes_web.error.{code}") if self.strings.has(
            f"notes_web.error.{code}") else self.strings.t("error.bad_request")
        return self.page(rq, "message.html", status=status, text=text, back=back)

    async def _resolve(self, svc: OwnerNotes, raw: str) -> str | None:
        """The real path of a note a link names only by its name (Obsidian style)."""
        root = svc.s.root

        def find() -> str | None:
            hit = Resolver(list(iter_note_paths(root))).find(raw)
            return hit if hit != raw else None

        return await asyncio.to_thread(find)

    def _svc(self, rq: Rq) -> OwnerNotes | Response:
        svc = self.notes()
        if svc is None:
            return self.page(rq, "message.html", status=503,
                             text=self.strings.t("notes_web.unavailable"), back="/panel/")
        return svc

    # ---- routes
    def mount(self) -> APIRouter:
        p = self.panel
        router = APIRouter()

        @router.get("/notes/static/notes.css", include_in_schema=False)
        async def css() -> Response:
            return FileResponse(HERE / "static" / "notes.css", media_type="text/css",
                                headers={"Cache-Control": "public, max-age=86400",
                                         "X-Content-Type-Options": "nosniff"})

        @p.get("/notes/")
        async def root(rq: Rq) -> Response:
            return await self.tree(rq, "")

        @p.get("/notes/tree/{path:path}")
        async def tree(rq: Rq) -> Response:
            return await self.tree(rq, rq.path("path"))

        @p.get("/notes/view/{path:path}")
        async def view(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            try:
                note = await svc.read(rq.path("path"))
            except OwnerOpError as exc:
                found = (await self._resolve(svc, rq.path("path"))
                         if exc.code in ("not_found", "invalid_path") else None)
                if found:  # a wikilink by note name: go to the note's real path
                    return self.panel.go("/notes/view/" + quote(found, safe="/"))
                return self.error(rq, exc.code, 404 if exc.code == "not_found" else 400)
            front, _ = split_front_matter(note.text)
            return self.page(rq, "notes_view.html", note=note, html=Markup(render(note.text)),  # noqa: S704 - nh3-sanitized
                             front=front.strip().strip("-").strip(),
                             backlinks=await svc.backlinks(note.path),
                             crumbs=_crumbs(note.path, include_last=False))

        @p.get("/notes/peek/{path:path}")
        async def peek(rq: Rq) -> Response:
            """The side panel of the graph (ADR 0099): one note, rendered, as a fragment."""
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            try:
                note = await svc.read(rq.path("path"))
            except OwnerOpError as exc:
                found = (await self._resolve(svc, rq.path("path"))
                         if exc.code in ("not_found", "invalid_path") else None)
                if not found:
                    return self.panel.html("", 404 if exc.code == "not_found" else 400)
                note = await svc.read(found)
            body = self.env.get_template("notes_peek.html").render(
                note=note, html=Markup(render(note.text)),  # noqa: S704 - nh3-sanitized
                backlinks=await svc.backlinks(note.path))
            return self.panel.html(body)

        @p.get("/notes/edit/{path:path}")
        async def edit_form(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            try:
                note = await svc.read(rq.path("path"))
            except OwnerOpError as exc:
                return self.error(rq, exc.code, 404 if exc.code == "not_found" else 400)
            return self.editor(rq, path=note.path, content=note.text, version=note.version)

        @p.post("/notes/edit/{path:path}")
        async def edit_save(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            path = rq.path("path")
            content = _text(rq)
            try:
                sha = await svc.write(path, content, version=rq.field("version") or None)
            except OwnerOpError as exc:
                return self.editor(rq, path=path, content=content,
                                   version=rq.field("version"), error=exc.code,
                                   status=409 if exc.code == "conflict" else 400)
            return p.go(f"/notes/view/{quote(path, safe='/')}",
                        "note_saved" if sha else "note_unchanged")

        @p.get("/notes/new")
        async def new_form(rq: Rq) -> Response:
            folder = rq.query("folder").strip("/")
            return self.editor(rq, path=f"{folder}/" if folder else "", content="",
                               version="", create=True)

        @p.post("/notes/new")
        async def new_save(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            path = rq.field("path")
            content = _text(rq)
            try:
                await svc.write(path, content, version=None, create=True)
                note = await svc.read(path)
            except OwnerOpError as exc:
                return self.editor(rq, path=path, content=content, version="", create=True,
                                   error=exc.code, status=400)
            return p.go(f"/notes/view/{quote(note.path, safe='/')}", "note_created")

        @p.post("/notes/delete/{path:path}")
        async def delete(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            path = rq.path("path")
            try:
                sha = await svc.delete(path)
            except OwnerOpError as exc:
                return self.error(rq, exc.code, 404 if exc.code == "not_found" else 400,
                                  back=f"/notes/item/{quote(path, safe='/')}")
            if sha:  # the delete commit's page: its Revert button brings the note back
                return p.go(f"/notes/commit/{sha}", "note_deleted")
            folder = path.rsplit("/", 1)[0] if "/" in path else ""
            return p.go(f"/notes/tree/{quote(folder, safe='/')}" if folder else "/notes/",
                        "note_unchanged")

        @p.get("/notes/history/{path:path}")
        async def history(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            try:
                commits = await svc.history(rq.path("path"))
            except OwnerOpError as exc:
                return self.error(rq, exc.code, 400)
            return self.page(rq, "notes_history.html", path=rq.path("path"), commits=commits)

        @p.get("/notes/commit/{sha}")
        async def commit(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            try:
                c, patch = await svc.commit(rq.path("sha"))
            except OwnerOpError as exc:
                return self.error(rq, exc.code, 404)
            return self.page(rq, "notes_commit.html", commit=c, rows=diff_lines(patch))

        @p.post("/notes/revert/{sha}")
        async def revert(rq: Rq) -> Response:
            svc = self._svc(rq)
            if isinstance(svc, Response):
                return svc
            try:
                new = await svc.revert(rq.path("sha"))
            except OwnerOpError as exc:
                return self.error(rq, exc.code, 409 if exc.code == "conflict" else 400,
                                  back=f"/notes/commit/{rq.path('sha')}")
            return p.go(f"/notes/commit/{new}" if new else "/notes/history/",
                        "note_reverted" if new else "note_unchanged")

        from selfmcp_server.modules.notes_web.manager import add_routes

        add_routes(self, router)
        return router

    async def tree(self, rq: Rq, folder: str) -> Response:
        assert self.tree_handler is not None  # the file manager (ADR 0097), set by mount()
        return await self.tree_handler(rq, folder)

    def editor(self, rq: Rq, *, path: str, content: str, version: str,
               create: bool = False, error: str | None = None, status: int = 200) -> Response:
        action = "/notes/new" if create else f"/notes/edit/{quote(path, safe='/')}"
        back = "/notes/" if create else f"/notes/view/{quote(path, safe='/')}"
        return self.page(rq, "notes_edit.html", status=status, path=path, content=content,
                         version=version, create=create, error=error, action=action,
                         back=back)


def _text(rq: Rq) -> str:
    """Textarea value as stored: browsers send CRLF; notes keep LF."""
    return str(rq.form.get("content", "")).replace("\r\n", "\n")
