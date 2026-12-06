"""Notes web viewer ``/notes/*`` (ARCH §8.4): owner session only, sanitized rendering,
backlinks, history + diff, revert, textarea editor with a stale-edit check, panel CSRF."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from selfmcp_core.contracts.panel import SESSION_COOKIE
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
class Viewer:
    client: httpx.AsyncClient
    app: Any
    root: Path
    csrf: str = ""

    @property
    def service(self) -> Any:
        from selfmcp_server.modules.notes_web import notes_service

        return notes_service(self.app.state.ctx)

    async def post(self, path: str, data: dict[str, str], *, csrf: str | None = None,
                   headers: dict[str, str] | None = None) -> httpx.Response:
        return await self.client.post(path, data={"csrf": self.csrf if csrf is None else csrf,
                                                  **data},
                                      headers=SAME if headers is None else headers)


@pytest.fixture
async def viewer(settings: Settings) -> AsyncIterator[Viewer]:
    sessions = FakePanelSessions()
    deps = PanelDeps(public_url=ORIGIN, sessions=sessions)
    deps.settings = deps.settings.model_copy(update={"push": False})
    app = create_app(settings, modules=["selfmcp_server.modules.notes",
                                        make_register(deps=deps),
                                        "selfmcp_server.modules.notes_web"])
    cookie, _ = await sessions.create(uuid.UUID(int=7), "password")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                 cookies={SESSION_COOKIE: cookie}) as c:
        v = Viewer(c, app, settings.notes_dir)
        await v.service.start()
        page = await c.get("/notes/")
        assert page.status_code == 200, page.text
        m = _CSRF.search(page.text)
        v.csrf = m.group(1) if m else ""
        yield v


async def _seed(v: Viewer, rel: str, text: str) -> None:
    full = v.root / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text, encoding="utf-8")
    await v.service.git.commit_paths([rel], author="t <t@example.test>", message=f"seed {rel}")


async def test_requires_owner_session(settings: Settings, viewer: Viewer) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=viewer.app),
                                 base_url=ORIGIN) as anon:
        r = await anon.get("/notes/")
        assert r.status_code == 303 and r.headers["location"] == "/panel/login"
        r = await anon.post("/notes/new", data={"path": "x.md", "content": "x"}, headers=SAME)
        assert r.status_code == 401
        assert not (viewer.root / "x.md").exists()


async def test_tree_view_render_and_backlinks(viewer: Viewer) -> None:
    v = viewer
    await _seed(v, "AI/plan.md", "---\napplies_to: [os:macos]\n---\n# Plan\n\n"
                "<script>alert(1)</script>\n[x](javascript:alert(1)) **bold** "
                "<img src=x onerror=alert(1)>\n\n| a | b |\n|---|:-:|\n| 1 | 2 |\n")
    await _seed(v, "Journal/day.md", "see [[plan]] and [[AI/plan|the plan]]\n")
    await _seed(v, "Private/secret.md", "only me\n")

    r = await v.client.get("/notes/")
    assert r.status_code == 200
    assert "Private" in r.text and "Content-Security-Policy" in r.headers
    r = await v.client.get("/notes/tree/Private")
    assert "hidden from AI clients" in r.text  # default permissions: Private/ read none

    r = await v.client.get("/notes/view/AI/plan.md")
    assert r.status_code == 200
    body = r.text
    assert "<script>alert" not in body and 'href="javascript' not in body
    assert "<img src=x" not in body and "&lt;script&gt;" in body  # shown as text
    assert "<strong>bold</strong>" in body and "<table>" in body
    assert "applies_to" in body  # front matter shown apart, as text
    assert 'href="/notes/view/Journal/day.md"' in body  # backlink

    r = await v.client.get("/notes/view/Journal/day.md")
    assert 'href="/notes/view/plan.md"' in r.text and 'href="/notes/view/AI/plan.md"' in r.text

    r = await v.client.get("/notes/view/Private/secret.md")
    assert r.status_code == 200 and "AI clients cannot read this note" in r.text


async def test_bad_paths_never_reach_the_disk(viewer: Viewer) -> None:
    for path in ("../outside.md", ".selfmcp/permissions.yaml", ".git/config"):
        r = await viewer.client.get(f"/notes/view/{path}")
        assert r.status_code in (400, 404), path
    r = await viewer.post("/notes/new", {"path": ".selfmcp/permissions.yaml",
                                          "content": "default: {write: all}"})
    assert r.status_code == 400
    r = await viewer.post("/notes/new", {"path": "../x.md", "content": "x"})
    assert r.status_code == 400


async def test_edit_creates_commit_and_history_revert(viewer: Viewer) -> None:
    v = viewer
    await _seed(v, "Notes/a.md", "one\n")
    form = await v.client.get("/notes/edit/Notes/a.md")
    version = re.search(r'name="version" value="([0-9a-f]+)"', form.text)
    assert version
    r = await v.post("/notes/edit/Notes/a.md", {"content": "two\r\n",
                                                 "version": version.group(1)})
    assert r.status_code == 303 and "m=note_saved" in r.headers["location"]
    assert (v.root / "Notes" / "a.md").read_text(encoding="utf-8") == "two\n"
    log = await v.service.git.log("Notes/a.md", 5)
    assert log[0].author == "owner via panel"
    assert log[0].message == "panel edit: Notes/a.md"

    # stale editor: the note changed since the form was opened
    r = await v.post("/notes/edit/Notes/a.md", {"content": "three\n",
                                                 "version": version.group(1)})
    assert r.status_code == 409 and "changed since you opened it" in r.text
    assert (v.root / "Notes" / "a.md").read_text(encoding="utf-8") == "two\n"
    # an edit without a version never overwrites blindly
    for missing in ({"content": "four\n"}, {"content": "four\n", "version": ""}):
        r = await v.post("/notes/edit/Notes/a.md", missing)
        assert r.status_code == 409
    assert (v.root / "Notes" / "a.md").read_text(encoding="utf-8") == "two\n"

    r = await v.client.get("/notes/history/Notes/a.md")
    assert log[0].sha[:10] in r.text
    r = await v.client.get(f"/notes/commit/{log[0].sha}")
    assert r.status_code == 200 and '<span class="add">+two</span>' in r.text
    r = await v.post(f"/notes/revert/{log[0].sha}", {})
    assert r.status_code == 303 and "m=note_reverted" in r.headers["location"]
    assert (v.root / "Notes" / "a.md").read_text(encoding="utf-8") == "one\n"


async def test_delete_button_commits_and_revert_restores(viewer: Viewer) -> None:
    """ADR 0095: the viewer's Delete is one commit; reverting it brings the note back."""
    v = viewer
    await _seed(v, "Notes/del.md", "bye\n")
    page = await v.client.get("/notes/view/Notes/del.md")
    assert 'action="/notes/delete/Notes/del.md"' in page.text
    r = await v.post("/notes/delete/Notes/del.md", {}, csrf="0" * 64)
    assert r.status_code == 403 and (v.root / "Notes" / "del.md").exists()
    r = await v.post("/notes/delete/Notes/del.md", {})
    assert not (v.root / "Notes" / "del.md").exists()
    log = await v.service.git.log("Notes/del.md", 5)
    assert log[0].message == "panel delete: Notes/del.md"
    assert r.status_code == 303 and r.headers["location"] == \
        f"/notes/commit/{log[0].sha}?m=note_deleted"
    assert 'action="/notes/revert/' in (await v.client.get(r.headers["location"])).text
    r = await v.post(f"/notes/revert/{log[0].sha}", {})
    assert r.status_code == 303
    assert (v.root / "Notes" / "del.md").read_text(encoding="utf-8") == "bye\n"
    r = await v.post("/notes/delete/Notes/none.md", {})
    assert r.status_code == 404


async def test_create_and_csrf_origin_checks(viewer: Viewer) -> None:
    v = viewer
    r = await v.post("/notes/new", {"path": "Inbox/new", "content": "hello"})
    assert r.status_code == 303 and r.headers["location"] == \
        "/notes/view/Inbox/new.md?m=note_created"
    r = await v.post("/notes/new", {"path": "Inbox/new.md", "content": "again"})
    assert r.status_code == 400 and "already exists" in r.text
    r = await v.post("/notes/new", {"path": "Inbox/b.md", "content": "x"}, csrf="0" * 64)
    assert r.status_code == 403
    r = await v.post("/notes/new", {"path": "Inbox/c.md", "content": "x"},
                     headers={"Origin": "https://evil.example.test",
                              "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert not (v.root / "Inbox" / "b.md").exists()
    assert not (v.root / "Inbox" / "c.md").exists()


async def test_viewer_strings_come_from_the_table(viewer: Viewer) -> None:
    """Same rule as the panel (M3): templates carry no wording of their own."""
    from selfmcp_server.modules.notes_web.viewer import HERE

    letters = re.compile(r">\s*([^<{%\s][^<{]*?)\s*<")
    for tpl in sorted((HERE / "templates").glob("*.html")):
        text = re.sub(r"\{\{.*?\}\}|\{%.*?%\}", "", tpl.read_text(encoding="utf-8"), flags=re.S)
        stray = [m for m in letters.findall(text) if re.search(r"[A-Za-z]{2,}", m)]
        assert not stray, (tpl.name, stray)


async def test_wikilink_by_name_opens_the_note_in_its_folder(viewer: Viewer) -> None:
    """``[[plan]]`` renders as /notes/view/plan.md; the note lives in a folder, like in
    Obsidian. The view redirects to it and the graph side panel shows it."""
    v = viewer
    await _seed(v, "20 - Work/Halvo plan.md", "# Halvo\n")
    await _seed(v, "Ideas/Why？.md", "# Why\n")  # stored with the full-width "?"
    await _seed(v, "Journal/day.md", "see [[Halvo plan]] and [[Why?]]\n")

    r = await v.client.get("/notes/view/Halvo%20plan.md")
    assert r.status_code == 303
    assert r.headers["location"] == "/notes/view/20%20-%20Work/Halvo%20plan.md"
    r = await v.client.get("/notes/view/halvo%20PLAN.md")  # case, like Obsidian
    assert r.headers["location"] == "/notes/view/20%20-%20Work/Halvo%20plan.md"
    r = await v.client.get("/notes/view/Why%3F.md")
    assert r.status_code == 303 and r.headers["location"].endswith("/Ideas/Why%EF%BC%9F.md")

    r = await v.client.get("/notes/peek/Halvo%20plan.md")
    assert r.status_code == 200 and "20 - Work/Halvo plan.md" in r.text

    r = await v.client.get("/notes/view/Nothing%20here.md")
    assert r.status_code == 404
    r = await v.client.get("/notes/peek/Nothing%20here.md")
    assert r.status_code == 404
