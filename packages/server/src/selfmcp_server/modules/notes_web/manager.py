"""The notes file manager screens (ADR 0097), mounted by ``NotesViewer``.

Folder tree with multi-select delete/move, drag and drop (``notes.js``, a progressive
layer over plain forms), an item page (rename, move, delete, groups, public link), search,
recent changes with per-change revert, the link graph and the public-link list. Every
change is one git commit by ``owner via panel``; append-only folders refuse deletes and
moves away. Groups are M7 spaces (``PanelDeps.spaces``); "Share" opens the space's page.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse, Response

from selfmcp_core.contracts.notes_git import protected
from selfmcp_core.contracts.spaces import canonical_note_path
from selfmcp_core.scrub import register_secret
from selfmcp_server.modules.notes.service import is_inside
from selfmcp_server.modules.notes_web.graph import build_graph
from selfmcp_server.modules.notes_web.owner_ops import OwnerOpError, iter_notes
from selfmcp_server.modules.notes_web.public import MAX_DAYS, PUBLIC_PREFIX, PublicLinks
from selfmcp_server.panel.core import Rq

if TYPE_CHECKING:
    from selfmcp_server.modules.notes_web.viewer import NotesViewer

HERE = Path(__file__).parent
SHARE_HOME = "/panel/share"
MAX_SELECTED = 500


def q(path: str) -> str:
    return quote(path, safe="/")


def tree_url(folder: str) -> str:
    folder = folder.strip("/")
    return f"/notes/tree/{q(folder)}" if folder else "/notes/"


def parent_of(path: str) -> str:
    parent = str(PurePosixPath(path.strip("/")).parent)
    return "" if parent == "." else parent


def note_ref(path: str, is_dir: bool) -> str:
    """The space item ref of a note or folder ('X/' for a folder)."""
    return canonical_note_path(path.strip("/") + ("/" if is_dir else ""))


def memberships(index: Sequence[tuple[Any, Sequence[str]]], path: str,
                is_dir: bool) -> list[dict[str, Any]]:
    """Spaces whose notes items cover ``path``: ``direct`` when the item is this very
    note or folder, else ``via`` names the covering folder."""
    out = []
    for space, refs in index:
        hit: dict[str, Any] | None = None
        for ref in refs:
            if ref.endswith("/"):
                folder = ref[:-1]
                if is_dir and folder == path:
                    hit = {"s": space, "direct": True, "via": ref}
                    break
                if is_inside(path, folder) and hit is None:
                    hit = {"s": space, "direct": False, "via": ref}
            elif ref == path and not is_dir:
                hit = {"s": space, "direct": True, "via": ref}
                break
        if hit is not None:
            out.append(hit)
    return out


def selected(rq: Rq) -> list[str]:
    return [v for _, v in sorted(rq.fields("sel_").items()) if v.strip()][:MAX_SELECTED]


def add_routes(v: NotesViewer, router: APIRouter) -> None:
    p = v.panel

    for name, media in (("notes.js", "text/javascript"), ("graph.js", "text/javascript"),
                        ("public.css", "text/css")):
        def static(name: str = name, media: str = media) -> Response:
            return FileResponse(HERE / "static" / name, media_type=media,
                                headers={"Cache-Control": "public, max-age=86400",
                                         "X-Content-Type-Options": "nosniff"})

        router.add_api_route(f"/notes/static/{name}", static, methods=["GET"],
                             include_in_schema=False)

    def admin() -> Any:
        return p.d.spaces

    async def space_index() -> list[tuple[Any, list[str]]]:
        a = admin()
        if a is None:
            return []
        out = []
        for s in await a.list_spaces():
            out.append((s, [i.ref for i in await a.items(s.id) if i.kind == "notes"]))
        return out

    def store() -> PublicLinks | None:
        return v.public_store()

    def fail(rq: Rq, exc: OwnerOpError, back: str) -> Response:
        status = 404 if exc.code == "not_found" else 409 if exc.code in (
            "conflict", "exists") else 400
        return v.error(rq, exc.code, status, back=back)

    # ---- the tree (folder listing with actions)
    async def tree(rq: Rq, folder: str) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        try:
            entries = await svc.tree(folder)
            folders = await svc.folders()
        except OwnerOpError as exc:
            return fail(rq, exc, "/notes/")
        folder = folder.strip("/")
        index = await space_index()
        st = store()
        rows = []
        for e in entries:
            rows.append({"e": e, "spaces": memberships(index, e.path, e.is_dir),
                         "public": bool(st and st.covering(e.path))})
        from selfmcp_server.modules.notes_web.viewer import _crumbs

        return v.page(rq, "notes_manager.html", rows=rows, folder=folder, folders=folders,
                      crumbs=_crumbs(folder, include_last=True),
                      here_spaces=memberships(index, folder, True) if folder else [],
                      spaces_on=admin() is not None)

    v.tree_handler = tree

    # ---- one note or folder: rename, move, delete, groups, public link
    @p.get("/notes/item/{path:path}")
    async def item(rq: Rq) -> Response:
        return await item_view(rq, "notes_item.html")

    @p.get("/notes/share/{path:path}")
    async def share(rq: Rq) -> Response:
        """ADR 0101: one Share screen per note or folder: a public link, a group (people
        you share the group with), with the current state of each in plain words."""
        return await item_view(rq, "notes_share.html")

    async def item_view(rq: Rq, template: str) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        try:
            rel, is_dir = svc._item(rq.path("path"))
            folders = await svc.folders()
        except OwnerOpError as exc:
            return fail(rq, exc, "/notes/")
        perms = await svc._ready()
        index = await space_index()
        mine = memberships(index, rel, is_dir)
        in_ids = {m["s"].id for m in mine}
        st = store()
        return v.page(rq, template, path=rel, is_dir=is_dir,
                      name=PurePosixPath(rel).name, parent=parent_of(rel),
                      folders=[f for f in folders if not (is_dir and is_inside(f, rel))],
                      append_only=perms.append_only_at_or_under(rel),
                      ai_hidden=not perms.readable_for_someone(rel),
                      spaces=mine, other_spaces=[s for s, _ in index if s.id not in in_ids],
                      spaces_on=admin() is not None, public_on=st is not None,
                      public=st.covering(rel) if st else [], max_days=MAX_DAYS)

    # ---- new folder
    @p.post("/notes/folder/new")
    async def folder_new(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        parent, name = rq.field("parent").strip("/"), rq.field("name").strip("/")
        if not name or "/" in name:
            return v.error(rq, "bad_name", 400, back=tree_url(parent))
        try:
            rel = await svc.mkdir(f"{parent}/{name}" if parent else name)
        except OwnerOpError as exc:
            return fail(rq, exc, tree_url(parent))
        return p.go(tree_url(rel), "folder_created")

    # ---- several at once (checkboxes, drag and drop)
    @p.post("/notes/bulk")
    async def bulk(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        back = tree_url(rq.field("back"))
        paths = selected(rq)
        if not paths:
            return p.go(back, "nothing_selected")
        try:
            if rq.field("op") == "delete":
                sha = await svc.delete_many(paths)
                return p.go(f"/notes/commit/{sha}" if sha else back,
                            "items_deleted" if sha else "note_unchanged")
            if rq.field("op") == "move":
                sha, _ = await svc.move_many(paths, rq.field("dest"))
                return p.go(tree_url(rq.field("dest")) if sha else back,
                            "items_moved" if sha else "note_unchanged")
        except OwnerOpError as exc:
            return fail(rq, exc, back)
        return v.error(rq, "bad_request", 400, back=back)

    @p.post("/notes/rename/{path:path}")
    async def rename(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        path = rq.path("path")
        try:
            sha, _ = await svc.rename(path, rq.field("name"))
        except OwnerOpError as exc:
            return fail(rq, exc, f"/notes/item/{q(path)}")
        return p.go(tree_url(parent_of(path)), "item_renamed" if sha else "note_unchanged")

    @p.post("/notes/move/{path:path}")
    async def move(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        path = rq.path("path")
        try:
            sha, _ = await svc.move_many([path], rq.field("dest"))
        except OwnerOpError as exc:
            return fail(rq, exc, f"/notes/item/{q(path)}")
        return p.go(tree_url(rq.field("dest")), "items_moved" if sha else "note_unchanged")

    # ---- search and recent changes
    @p.get("/notes/search")
    async def search(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        query = rq.query("q")[:200]
        hits = await svc.search(query) if query.strip() else []
        return v.page(rq, "notes_search.html", query=query, hits=hits)

    @p.get("/notes/recent")
    async def recent(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        rows = await svc.recent(40)
        return v.page(rq, "notes_recent.html", rows=rows)

    # ---- graph
    @p.get("/notes/graph")
    async def graph(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        return v.page(rq, "notes_graph.html", folders=await svc.folders(),
                      spaces=[s for s, _ in await space_index()],
                      folder=rq.query("folder"), space=rq.query("space"))

    @p.get("/notes/graph.json")
    async def graph_json(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        await svc._ready()
        folder = rq.query("folder").strip("/")
        refs: list[str] | None = None
        if rq.query("space"):
            refs = []
            for s, r in await space_index():
                if str(s.id) == rq.query("space"):
                    refs = r

        def keep(path: str) -> bool:
            if folder and not is_inside(path, folder):
                return False
            if refs is not None:
                return any(is_inside(path, r[:-1]) if r.endswith("/") else r == path
                           for r in refs)
            return True

        data = await asyncio.to_thread(build_graph, iter_notes(svc.s.root), keep=keep)
        return JSONResponse(data, headers=p.headers)

    # ---- groups (spaces)
    async def ref_of(rq: Rq) -> tuple[str, bool, str] | Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        try:
            rel, is_dir = svc._item(rq.field("path"))
            ref = note_ref(rel, is_dir)
        except (OwnerOpError, ValueError):
            return v.error(rq, "invalid_path", 400)
        if protected(ref):
            return v.error(rq, "invalid_path", 400)
        return rel, is_dir, ref

    def space_id(rq: Rq) -> uuid.UUID | None:
        try:
            return uuid.UUID(rq.field("space_id"))
        except ValueError:
            return None

    @p.post("/notes/space/add")
    async def space_add(rq: Rq) -> Response:
        got = await ref_of(rq)
        if isinstance(got, Response):
            return got
        rel, _, ref = got
        a, sid = admin(), space_id(rq)
        if a is None or sid is None or await a.get_space(sid) is None:
            return v.error(rq, "no_space", 404, back=f"/notes/share/{q(rel)}")
        try:
            await a.add_item(sid, "notes", ref)
        except ValueError:
            return v.error(rq, "invalid_path", 400, back=f"/notes/share/{q(rel)}")
        return p.go(f"/notes/share/{q(rel)}", "space_item_added")

    @p.post("/notes/space/remove")
    async def space_remove(rq: Rq) -> Response:
        got = await ref_of(rq)
        if isinstance(got, Response):
            return got
        rel, _, ref = got
        a, sid = admin(), space_id(rq)
        if a is None or sid is None:
            return v.error(rq, "no_space", 404, back=f"/notes/share/{q(rel)}")
        removed = await a.remove_item(sid, "notes", ref)
        return p.go(f"/notes/share/{q(rel)}",
                    "space_item_removed" if removed else "note_unchanged")

    @p.post("/notes/space/new")
    async def space_new(rq: Rq) -> Response:
        from selfmcp_core.contracts.spaces import safe_display_name

        got = await ref_of(rq)
        if isinstance(got, Response):
            return got
        rel, _, ref = got
        a = admin()
        title = safe_display_name(rq.field("title"))
        if a is None or title is None:
            return v.error(rq, "bad_name", 400, back=f"/notes/share/{q(rel)}")
        try:
            s = await a.create_space(title)
            await a.add_item(s.id, "notes", ref)
        except ValueError:
            return v.error(rq, "bad_name", 400, back=f"/notes/share/{q(rel)}")
        return p.go(f"{SHARE_HOME}/{s.id}", "space_created")

    # ---- public links
    @p.get("/notes/public")
    async def public_list(rq: Rq) -> Response:
        st = store()
        now = p.d.clock.now()
        rows = [{"l": x, "state": x.state(now)} for x in (st.all() if st else [])]
        return v.page(rq, "notes_public.html", rows=rows, public_on=st is not None)

    @p.post("/notes/public/new")
    async def public_new(rq: Rq) -> Response:
        svc = v._svc(rq)
        if isinstance(svc, Response):
            return svc
        st = store()
        path = rq.field("path")
        back = f"/notes/share/{q(path)}"
        if st is None:
            return v.error(rq, "public_off", 400, back=back)
        if rq.field("understand") != "1":
            return v.error(rq, "public_confirm", 400, back=back)
        days_raw = rq.field("days")
        try:
            days = int(days_raw) if days_raw else None
            rel, is_dir = svc._item(path)
        except ValueError:
            return v.error(rq, "bad_days", 400, back=back)
        except OwnerOpError as exc:
            return fail(rq, exc, back)
        perms = await svc._ready()
        if not perms.readable_for_someone(rel) or protected(rel):
            return v.error(rq, "public_hidden", 400, back=back)
        try:
            link, token = st.create(rel + ("/" if is_dir else ""), days=days)
        except ValueError as exc:
            return v.error(rq, "too_many" if str(exc) == "too_many" else "bad_days", 400,
                           back=back)
        register_secret(token)  # never in a log line, even outside /p/ paths
        url = p.d.public_url.rstrip("/") + PUBLIC_PREFIX + token
        return v.page(rq, "notes_public_made.html", link=link, url=url, path=rel)

    @p.post("/notes/public/{link_id}/revoke")
    async def public_revoke(rq: Rq) -> Response:
        st = store()
        if st is None:
            return p.go("/notes/public")
        ok = st.revoke(rq.path("link_id"))
        back = rq.field("back")
        back = back if back.startswith("/notes/share/") else "/notes/public"
        return p.go(back, "public_revoked" if ok else "note_unchanged")
