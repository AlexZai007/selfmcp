"""ADR 0097: the notes file manager (folders, several items, search, recent changes), the
graph data, groups (M7 spaces) from the manager and public read-only links."""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from selfmcp_core.contracts.panel import SESSION_COOKIE
from selfmcp_core.contracts.spaces import Space, SpaceItem
from selfmcp_core.settings import Settings
from selfmcp_core.testing.m3_fakes import FakePanelSessions
from selfmcp_server.app import create_app
from selfmcp_server.panel import PanelDeps, make_register

from .conftest import needs_git

pytestmark = [pytest.mark.m4, pytest.mark.files, needs_git]

ORIGIN = "https://hub.example.test"
SAME = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
_CSRF = re.compile(r'name="csrf" value="([0-9a-f]{64})"')


@dataclass
class MiniSpaces:
    """The part of ``SpacesAdmin`` the notes manager uses."""

    spaces: dict[uuid.UUID, Space] = field(default_factory=dict)
    items_: dict[uuid.UUID, list[SpaceItem]] = field(default_factory=dict)

    async def list_spaces(self) -> list[Space]:
        return list(self.spaces.values())

    async def get_space(self, sid: uuid.UUID) -> Space | None:
        return self.spaces.get(sid)

    async def create_space(self, title: str, **_: Any) -> Space:
        s = Space(uuid.uuid4(), title)
        self.spaces[s.id] = s
        return s

    async def items(self, sid: uuid.UUID) -> list[SpaceItem]:
        return list(self.items_.get(sid, []))

    async def add_item(self, sid: uuid.UUID, kind: Any, ref: str) -> SpaceItem:
        it = SpaceItem(sid, kind, ref)
        self.items_.setdefault(sid, []).append(it)
        return it

    async def remove_item(self, sid: uuid.UUID, kind: Any, ref: str) -> bool:
        lst = self.items_.get(sid, [])
        it = SpaceItem(sid, kind, ref)
        if it in lst:
            lst.remove(it)
            return True
        return False


@dataclass
class M:
    client: httpx.AsyncClient
    app: Any
    root: Path
    data: Path
    spaces: MiniSpaces
    deps: PanelDeps
    csrf: str = ""

    @property
    def service(self) -> Any:
        from selfmcp_server.modules.notes_web import notes_service

        return notes_service(self.app.state.ctx)

    async def post(self, path: str, data: dict[str, str], **kw: Any) -> httpx.Response:
        return await self.client.post(path, data={"csrf": self.csrf, **data}, headers=SAME,
                                      **kw)

    async def seed(self, rel: str, text: str) -> None:
        full = self.root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
        await self.service.git.commit_paths([rel], author="t <t@example.test>",
                                            message=f"seed {rel}")

    async def head(self) -> str:
        return str(await self.service.git.head())


@pytest.fixture
async def m(settings: Settings) -> AsyncIterator[M]:
    sessions = FakePanelSessions()
    spaces = MiniSpaces()
    deps = PanelDeps(public_url=ORIGIN, sessions=sessions, spaces=spaces)
    deps.settings = deps.settings.model_copy(update={"push": False})
    app = create_app(settings, modules=["selfmcp_server.modules.notes",
                                        make_register(deps=deps),
                                        "selfmcp_server.modules.notes_web"])
    cookie, _ = await sessions.create(uuid.UUID(int=7), "password")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                 cookies={SESSION_COOKIE: cookie}) as c:
        mm = M(c, app, settings.notes_dir, settings.data_dir, spaces, deps)
        await mm.service.start()
        page = await c.get("/notes/")
        assert page.status_code == 200, page.text
        found = _CSRF.search(page.text)
        mm.csrf = found.group(1) if found else ""
        yield mm


# ------------------------------------------------------------------ file manager

async def test_manager_page_explains_itself_and_lists_items(m: M) -> None:
    await m.seed("Work/a.md", "a")
    r = await m.client.get("/notes/")
    assert r.status_code == 200
    assert "Every change is one git commit" in r.text  # notes_web.help.manager
    assert 'name="sel_0" value="Work"' in r.text and 'data-folder="Work"' in r.text
    # ADR 0098: a one-line help with a "?" toggle, a New folder button, note counts
    assert '<details class="help">' in r.text and '<details class="new-folder">' in r.text
    assert "1 note<" in r.text
    assert '/notes/static/notes.js' in r.text
    js = await m.client.get("/notes/static/notes.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]


async def test_new_folder_then_bulk_delete_is_one_commit_and_revertable(m: M) -> None:
    r = await m.post("/notes/folder/new", {"parent": "", "name": "Proj"})
    assert r.status_code == 303 and r.headers["location"] == "/notes/tree/Proj?m=folder_created"
    assert (m.root / "Proj").is_dir()
    await m.seed("Proj/x.md", "x")
    await m.seed("Proj/deep/y.md", "y")
    await m.seed("loose.md", "l")
    before = await m.head()
    r = await m.post("/notes/bulk", {"op": "delete", "sel_0": "Proj", "sel_1": "loose.md"})
    assert r.status_code == 303 and "m=items_deleted" in r.headers["location"]
    assert not (m.root / "Proj").exists() and not (m.root / "loose.md").exists()
    log = await m.service.git.log(None, 3)
    assert log[1].sha == before  # exactly one new commit
    assert log[0].message == "panel delete: 2 items (3 files)"
    r = await m.post(f"/notes/revert/{log[0].sha}", {})
    assert r.status_code == 303
    assert (m.root / "Proj/deep/y.md").read_text() == "y" and (m.root / "loose.md").exists()


async def test_append_only_folders_refuse_delete_and_move(m: M) -> None:
    await m.seed("Inbox/msg.md", "m")
    for form in ({"op": "delete", "sel_0": "Inbox"}, {"op": "delete", "sel_0": "Inbox/msg.md"},
                 {"op": "move", "sel_0": "Inbox/msg.md", "dest": "AI"}):
        r = await m.post("/notes/bulk", form)
        assert r.status_code == 400 and "append-only" in r.text, form
    r = await m.post("/notes/delete/Inbox/msg.md", {})
    assert r.status_code == 400
    assert (m.root / "Inbox/msg.md").exists()
    page = await m.client.get("/notes/item/Inbox")
    assert "never deleted or moved away" in page.text and "/notes/rename/" not in page.text
    # moving a note INTO an append-only folder is an addition: allowed
    await m.seed("AI/new.md", "n")
    r = await m.post("/notes/bulk", {"op": "move", "sel_0": "AI/new.md", "dest": "Inbox"})
    assert r.status_code == 303 and (m.root / "Inbox/new.md").exists()


async def test_move_rename_and_drag_drop_form(m: M) -> None:
    await m.seed("A/one.md", "[[two]]")
    await m.seed("A/sub/two.md", "2")
    await m.post("/notes/folder/new", {"parent": "", "name": "B"})
    r = await m.post("/notes/bulk", {"op": "move", "sel_0": "A/sub", "dest": "B"})
    assert r.status_code == 303 and r.headers["location"] == "/notes/tree/B?m=items_moved"
    assert (m.root / "B/sub/two.md").read_text() == "2"
    assert (await m.service.git.log(None, 1))[0].message == \
        "panel move: A/sub/ -> B/sub/ (1 files)"
    r = await m.post("/notes/rename/A/one.md", {"name": "first"})  # keeps .md
    assert r.status_code == 303 and (m.root / "A/first.md").exists()
    r = await m.post("/notes/move/B", {"dest": "B/sub"})
    assert r.status_code == 400 and "into itself" in r.text
    r = await m.post("/notes/rename/A/first.md", {"name": "../x"})
    assert r.status_code == 400
    r = await m.post("/notes/bulk", {"op": "move", "sel_0": "A/first.md", "dest": "../up"})
    assert r.status_code == 400
    assert await m.service.git.run("status", "--porcelain") == ""


async def test_panel_move_carries_guest_marks(m: M) -> None:
    carried: list[tuple[str, str]] = []

    class Prov:
        async def carry(self, src: str, dst: str) -> bool:
            carried.append((src, dst))
            return True

    m.deps.provenance = Prov()
    await m.seed("S/g.md", "guest text")
    r = await m.post("/notes/bulk", {"op": "move", "sel_0": "S", "dest": "AI"})
    assert r.status_code == 303 and carried == [("S/g.md", "AI/S/g.md")]


async def test_search_and_recent_changes_with_revert(m: M) -> None:
    await m.seed("Cook/soup.md", "Tomato soup with basil")
    r = await m.client.get("/notes/search", params={"q": "BASIL"})
    assert "Cook/soup.md" in r.text and "Tomato soup" in r.text
    r = await m.client.get("/notes/search", params={"q": "nothing-like-this"})
    assert "No note matches" in r.text
    sha = await m.head()
    r = await m.client.get("/notes/recent")
    assert f'action="/notes/revert/{sha}"' in r.text and "Cook/soup.md" in r.text


# ------------------------------------------------------------------ graph

async def test_graph_json_links_and_filters(m: M) -> None:
    await m.seed("G/a.md", "see [[b]] and [c](sub/c.md) and [[missing]]\n```\n[[d]]\n```")
    await m.seed("G/b.md", "back to [[G/a]]")
    await m.seed("G/sub/c.md", "c")
    await m.seed("G/d.md", "d")
    await m.seed("Other/z.md", "[[a]]")
    r = await m.client.get("/notes/graph.json")
    data = r.json()
    ids = [n["id"] for n in data["nodes"]]
    edges = {(ids[a], ids[b]) for a, b in data["links"]}
    assert ("G/a.md", "G/b.md") in edges and ("G/a.md", "G/sub/c.md") in edges
    assert ("G/b.md", "G/a.md") in edges and ("Other/z.md", "G/a.md") in edges
    assert not any(b == "G/d.md" for _, b in edges)  # code fences are not links
    r = await m.client.get("/notes/graph.json", params={"folder": "G/sub"})
    assert [n["id"] for n in r.json()["nodes"]] == ["G/sub/c.md"]
    s = await m.spaces.create_space("Fam")
    await m.spaces.add_item(s.id, "notes", "Other/")
    r = await m.client.get("/notes/graph.json", params={"space": str(s.id)})
    assert [n["id"] for n in r.json()["nodes"]] == ["Other/z.md"]
    assert data["groups"] == ["G", "Other"]
    page = await m.client.get("/notes/graph")
    assert "/notes/static/graph.js" in page.text and "Dot = note" in page.text
    peek = await m.client.get("/notes/peek/G/a.md")
    assert peek.status_code == 200 and "<article" in peek.text
    assert (await m.client.get("/notes/peek/G/nope.md")).status_code == 404


# ------------------------------------------------------------------ groups (spaces)

async def test_groups_add_remove_and_share_entry(m: M) -> None:
    await m.seed("Fam/r.md", "r")
    s = await m.spaces.create_space("Family")
    r = await m.post("/notes/space/add", {"path": "Fam", "space_id": str(s.id)})
    assert r.status_code == 303
    assert m.spaces.items_[s.id] == [SpaceItem(s.id, "notes", "Fam/")]
    tree = await m.client.get("/notes/")
    assert f'href="/panel/share/{s.id}"' in tree.text and "Family" in tree.text
    item = await m.client.get("/notes/item/Fam/r.md")  # covered through the folder
    assert "through the folder" in item.text and f"/panel/share/{s.id}" in item.text
    r = await m.post("/notes/space/remove", {"path": "Fam", "space_id": str(s.id)})
    assert r.status_code == 303 and m.spaces.items_[s.id] == []
    r = await m.post("/notes/space/new", {"path": "Fam/r.md", "title": "Recipes"})
    new = next(x for x in m.spaces.spaces.values() if x.title == "Recipes")
    assert r.headers["location"].startswith(f"/panel/share/{new.id}")
    assert m.spaces.items_[new.id] == [SpaceItem(new.id, "notes", "Fam/r.md")]


# ------------------------------------------------------------------ public links

async def _make_public(m: M, path: str, days: str = "") -> str:
    r = await m.post("/notes/public/new", {"path": path, "days": days, "understand": "1"})
    assert r.status_code == 200, r.text
    url = re.search(r'id="public-url">([^<]+)<', r.text)
    assert url
    return url.group(1).removeprefix(ORIGIN)


async def test_public_note_link_is_safe_read_only_and_revocable(m: M, caplog: Any) -> None:
    await m.seed("Pub/hello.md", "# Hi\n<script>alert(1)</script>\n![x](/panel/x.png)\n"
                 "[[secret]] and [out](../Private/p.md) and [web](https://example.org)")
    await m.seed("Private/p.md", "private")
    r = await m.post("/notes/public/new", {"path": "Pub/hello.md"})
    assert r.status_code == 400 and "Tick the box" in r.text  # explicit confirmation
    assert not (m.data / "notes-public" / "links.json").exists()
    path = await _make_public(m, "Pub/hello.md", "7")
    token = path.removeprefix("/p/")
    stored = (m.data / "notes-public" / "links.json").read_text()
    assert token not in stored and json.loads(stored)["links"][0]["path"] == "Pub/hello.md"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=m.app),
                                 base_url=ORIGIN) as anon:  # no session
        r = await anon.get(path)
        assert r.status_code == 200
        assert "noindex" in r.headers["x-robots-tag"]
        assert "script-src" not in r.headers["content-security-policy"]
        assert "default-src 'none'" in r.headers["content-security-policy"]
        assert r.headers["referrer-policy"] == "no-referrer"
        assert "<script>" not in r.text and "&lt;script&gt;" in r.text and "<img" not in r.text
        assert ">secret</span>" in r.text and ">out</span>" in r.text  # plain text
        assert 'href="https://example.org"' in r.text
        assert "/panel/" not in r.text.replace("/notes/static/public.css", "")
        assert (await anon.get(path + "/x.md")).status_code == 404
        # revoked: gone, same answer as an unknown token
        link_id = json.loads(stored)["links"][0]["id"]
        lst = await m.client.get("/notes/public")
        assert f'action="/notes/public/{link_id}/revoke"' in lst.text
        r = await m.post(f"/notes/public/{link_id}/revoke", {})
        assert r.status_code == 303
        r = await anon.get(path)
        assert r.status_code == 404 and "does not exist, has expired or was revoked" in r.text

    from selfmcp_core.logging import ScrubbingJsonFormatter

    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                            f'GET {path}/a.md HTTP/1.1', None, None)
    assert token not in ScrubbingJsonFormatter().format(rec)


async def test_public_folder_link_serves_only_its_folder(m: M) -> None:
    await m.seed("Share/a.md", "to [[b]] and [[Top]]")
    await m.seed("Share/sub/b.md", "b, back to [a](../a.md)")
    await m.seed("Top.md", "outside")
    path = await _make_public(m, "Share")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=m.app),
                                 base_url=ORIGIN) as anon:
        r = await anon.get(path)
        assert r.status_code == 200 and f'href="{path}/a.md"' in r.text
        assert f'href="{path}/sub/b.md"' in r.text
        r = await anon.get(path + "/a.md")
        assert f'href="{path}/sub/b.md"' in r.text and ">Top</span>" in r.text
        r = await anon.get(path + "/sub/b.md")
        assert f'href="{path}/a.md"' in r.text  # relative link and "linked from"
        for bad in ("/../Top.md", "/%2e%2e/Top.md", "/..%2fTop.md", "/.git/config"):
            assert (await anon.get(path + bad)).status_code == 404, bad
        # a note added later is in, a note hidden from everyone never is
        await m.seed("Share/new.md", "n")
        assert (await anon.get(path + "/new.md")).status_code == 200
        perms = m.root / ".selfmcp" / "permissions.yaml"
        perms.write_text(perms.read_text() + '  - {path: "Share/sub/", read: none}\n')
        assert (await anon.get(path + "/sub/b.md")).status_code == 404


async def test_public_link_expiry_hidden_notes_and_guessing(m: M) -> None:
    await m.seed("Private/p.md", "p")
    r = await m.post("/notes/public/new", {"path": "Private/p.md", "understand": "1"})
    assert r.status_code == 400 and "cannot be made public" in r.text
    await m.seed("Ex/e.md", "e")
    path = await _make_public(m, "Ex/e.md", "1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=m.app),
                                 base_url=ORIGIN) as anon:
        assert (await anon.get(path)).status_code == 200
        from selfmcp_server.modules.notes_web import public

        later = m.deps.clock.now() + timedelta(days=2)
        orig = m.deps.clock
        m.deps.clock = type("C", (), {"now": staticmethod(lambda: later)})()
        try:
            assert (await anon.get(path)).status_code == 404
        finally:
            m.deps.clock = orig
        assert public.PUBLIC_PREFIX == "/p/"
        codes = [(await anon.get("/p/" + "A" * 43)).status_code for _ in range(12)]
        assert codes[0] == 404 and codes[-1] == 429


async def test_one_share_screen_shows_states_and_both_ways(m: M) -> None:
    """ADR 0101: a Share button on a note and a folder opens one screen with the public
    link and the groups, each saying whether it is on; revoking returns to it."""
    await m.seed("Sh/a.md", "a")
    view = (await m.client.get("/notes/view/Sh/a.md")).text
    assert 'href="/notes/share/Sh/a.md"' in view
    assert 'href="/notes/share/Sh"' in (await m.client.get("/notes/tree/Sh")).text
    page = (await m.client.get("/notes/share/Sh/a.md")).text
    assert "Public link" in page and "People" in page and page.count(">Off<") == 2
    await _make_public(m, "Sh/a.md")
    page = (await m.client.get("/notes/share/Sh/a.md")).text
    assert "Public link is on" in page and ">On<" in page
    link = re.search(r'action="(/notes/public/[^/"]+/revoke)"', page)
    assert link
    r = await m.post(link.group(1), {"back": "/notes/share/Sh/a.md"})
    assert r.headers["location"].startswith("/notes/share/Sh/a.md")
    assert "Public link is on" not in (await m.client.get("/notes/share/Sh/a.md")).text
    graph = (await m.client.get("/notes/graph")).text
    assert 'href="/notes/"' in graph and 'aria-current="page"' in graph
