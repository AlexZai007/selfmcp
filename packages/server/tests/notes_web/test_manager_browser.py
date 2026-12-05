"""ADR 0097 in Chromium under the real CSP: the file manager's select-all and drag and
drop, a multi-delete with its "are you sure" and the revert, the graph drawn by the
self-hosted script (a click opens the note), and a public link opened by a stranger.
Skips without Chromium (``make playwright-install``)."""

from __future__ import annotations

import asyncio
import os
import socket
import threading
import uuid
from typing import Any

import pytest

from selfmcp_core.settings import Settings
from selfmcp_core.testing.browser import require_browser
from selfmcp_core.testing.m3_fakes import FakePanelSessions
from selfmcp_server.app import create_app
from selfmcp_server.panel import PanelDeps, make_register
from selfmcp_server.panel.core import PLAIN_COOKIE

from .conftest import needs_git

pytestmark = [pytest.mark.m4, pytest.mark.files, pytest.mark.browser, needs_git,
              pytest.mark.timeout(180)]


async def _shot(page: Any, name: str) -> None:
    out = os.environ.get("SELFMCP_PANEL_SHOTS")
    if out:  # Playwright creates the folder
        await page.screenshot(path=os.path.join(out, f"notes-{name}.png"), full_page=True)


async def test_notes_manager_in_a_browser(settings: Settings) -> None:
    await require_browser()
    import uvicorn
    from playwright.async_api import async_playwright

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://localhost:{port}"
    sessions = FakePanelSessions()
    deps = PanelDeps(public_url=base, sessions=sessions)
    deps.settings = deps.settings.model_copy(update={"push": False})
    app = create_app(settings, modules=["selfmcp_server.modules.notes",
                                        make_register(deps=deps),
                                        "selfmcp_server.modules.notes_web"])
    from selfmcp_server.modules.notes_web import notes_service

    svc = notes_service(app.state.ctx)
    await svc.start()
    root = settings.notes_dir
    for rel, text in (("A/a.md", "# A\nsee [[b]]"), ("A/b.md", "back to [[a]]"),
                      ("B/c.md", "c"), ("loose.md", "[[a]]")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
        await svc.git.commit_paths([rel], author="t <t@example.test>", message=f"seed {rel}")
    cookie, _ = await sessions.create(uuid.UUID(int=7), "password")

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            try:
                ctx = await browser.new_context()
                await ctx.add_cookies([{"name": PLAIN_COOKIE, "value": cookie,
                                        "url": base}])
                page = await ctx.new_page()
                problems: list[str] = []
                page.on("console",
                        lambda msg: problems.append(msg.text) if msg.type == "error" else None)
                page.on("pageerror", lambda e: problems.append(str(e)))
                page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))

                # ---- select all (notes.js under the CSP)
                await page.goto(base + "/notes/")
                await _shot(page, "manager")
                await page.check("#select-all")
                assert all([await b.is_checked() for b in await page.query_selector_all(
                    "input.sel")])
                await page.uncheck("#select-all")

                # ---- drag a note onto a folder row: one move commit
                await page.drag_and_drop('tr[data-path="loose.md"]', 'tr[data-path="B"]')
                await page.wait_for_url("**/notes/tree/B?m=items_moved")
                assert (root / "B/loose.md").exists() and not (root / "loose.md").exists()

                # ---- tick two items, delete (confirm), then revert from the commit page
                await page.goto(base + "/notes/")
                await page.check('input.sel[value="A"]')
                await page.check('input.sel[value="B"]')
                await page.click('button[value="delete"]')
                await page.wait_for_url("**/notes/commit/**m=items_deleted")
                assert not (root / "A").exists() and not (root / "B").exists()
                await page.click('form[action^="/notes/revert/"] button')
                await page.wait_for_url("**m=note_reverted")
                assert (root / "A/a.md").exists() and (root / "B/loose.md").exists()

                # ---- the graph: drawn by graph.js on a canvas; the file tree lists the
                # same notes, a click opens one in the side panel, Open goes to its page
                await page.goto(base + "/notes/graph")
                await page.wait_for_selector("#graph[data-ready]")
                assert await page.get_attribute("#graph", "data-ready") == "4"
                assert int(await page.get_attribute("#graph", "data-links") or 0) >= 2
                assert len(await page.query_selector_all("#graph-files a[data-path]")) == 4
                await page.click('#graph-files a[data-path="A/b.md"]')
                await page.wait_for_selector('#graph-peek-body[data-path="A/b.md"]')
                await _shot(page, "graph")
                # a click on the dot itself selects it too (Escape closes the panel first)
                await page.keyboard.press("Escape")
                await page.wait_for_selector("#graph-peek", state="hidden")
                await page.wait_for_timeout(500)  # the centring glide ends
                xy = await page.evaluate(
                    "(() => { const g = window.selfmcpGraph, n = g.nodes[g.byId['A/a.md']];"
                    " return [n.x * g.k + g.tx, n.y * g.k + g.ty]; })()")
                box = await page.query_selector("#graph")
                await box.click(position={"x": xy[0], "y": xy[1]})
                await page.wait_for_selector('#graph-peek-body[data-path="A/a.md"]')
                await page.click('#graph-peek-body a[href="/notes/view/A/a.md"]')
                await page.wait_for_url("**/notes/view/A/a.md")

                # ---- a public link, opened by someone without a session
                await page.goto(base + "/notes/item/A")
                await _shot(page, "item")
                await page.check('input[name="understand"]')
                await page.click('form[action="/notes/public/new"] button')
                await page.wait_for_selector("#public-url")
                url = (await page.inner_text("#public-url")).strip()
                stranger = await browser.new_context()
                spage = await stranger.new_page()
                spage.on("console", lambda msg: problems.append(msg.text)
                         if msg.type == "error" else None)
                await spage.goto(url + "/a.md")
                assert "back to" not in await spage.inner_text("main")
                assert await spage.get_attribute('a[href$="/b.md"]', "href") == \
                    url.removeprefix(base) + "/b.md"
                assert await spage.query_selector("script") is None
                await _shot(spage, "public")
                assert problems == [], problems
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)
