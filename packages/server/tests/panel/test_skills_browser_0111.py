"""ADR 0111 in a real browser: the Skills screen under the panel's CSP. Search filters
rows, the on/off switch saves on click, Preview shows server-rendered Markdown, the
description counter counts, an edit marks the form unsaved. ``SELFMCP_PANEL_SHOTS=<dir>``
keeps screenshots (desktop light and dark, phone)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.testing.browser import require_browser
from selfmcp_server.devices.applies import Applicability
from selfmcp_server.modules.skills import DiskSkillStore, surfaces

from .conftest import PASSWORD
from .test_browser import running_panel

pytestmark = [pytest.mark.panel, pytest.mark.browser, pytest.mark.skills]

DEMO = {
    "weekly-review": ("Run a weekly review. Read this week's notes, list open loops and "
                      "plan next week. Use on Fridays or when asked for a weekly review.",
                      "# Steps\n\n1. Read the notes changed this week.\n2. List open loops."
                      "\n3. Propose three priorities for next week.\n\n"
                      "Use `references/checklist.md` for the final check.\n",
                      {"references/checklist.md": "# Checklist\n\n- Inbox empty\n- Calendar "
                       "checked\n", "templates/summary.md": "## Week summary\n"}),
    "release-notes": ("Write release notes from merged pull requests in a short, friendly "
                      "style. Use when preparing a release.", "1. Collect merged changes.\n",
                      {}),
    "meeting-notes": ("Turn a meeting transcript into notes with decisions and action "
                      "items.", "1. Find decisions.\n2. List action items with owners.\n", {}),
    "bug-triage": ("Sort new bug reports by severity and suggest the next step for each.",
                   "1. Read the report.\n", {"examples/good.md": "A good report.\n"}),
}


def seed(root: Path) -> None:
    for name, (desc, body, files) in DEMO.items():
        d = root / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\n{body}",
                                    encoding="utf-8")
        for rel, text in files.items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text, encoding="utf-8")
    bad = root / "Old_Skill"
    bad.mkdir()
    (bad / "SKILL.md").write_text("---\nname: Old_Skill\n---\nSteps from an old tool.\n",
                                  encoding="utf-8")


async def shot(page: Any, name: str) -> None:
    out = os.environ.get("SELFMCP_PANEL_SHOTS")
    if out:
        os.makedirs(out, exist_ok=True)
        await page.screenshot(path=str(Path(out) / f"{name}.png"), full_page=True)


async def test_skills_screen_in_a_browser(tmp_path: Path) -> None:
    await require_browser()
    from playwright.async_api import async_playwright

    root = tmp_path / "skills"
    seed(root)
    store = DiskSkillStore(root, Applicability(), min_rescan_s=0)
    for _ in range(7):
        await surfaces.get_skill(store, "weekly-review", None)
    await surfaces.get_skill(store, "bug-triage", None)
    async with running_panel(tmp_path) as (base, env), async_playwright() as p:
        env.deps.skills = store
        browser = await p.chromium.launch()
        try:
            ctx = await browser.new_context(viewport={"width": 1280, "height": 860})
            page = await ctx.new_page()
            problems: list[str] = []
            page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: problems.append(str(e)))
            await page.goto(base + "/panel/login")
            await page.fill('input[name="password"]', PASSWORD)
            await page.fill('input[name="totp"]', env.totp)
            await page.click("main form button")
            await page.wait_for_url(base + "/panel/")

            await page.goto(base + "/panel/skills")
            await shot(page, "skills-list")
            await page.fill("input[data-filter]", "release")
            visible = await page.locator(".sk-row:visible").count()
            assert visible == 1
            await page.fill("input[data-filter]", "zzzz")
            assert await page.locator("[data-nomatch-for]:visible").count() == 1
            await page.fill("input[data-filter]", "")
            # the switch saves on click (no extra button with script on)
            await page.locator('.sk-row:has(a[href="/panel/skills/meeting-notes"]) .switch'
                               ).click()
            await page.wait_for_url("**m=skill_off")
            assert "meeting-notes" not in [s.name for s in await store.list()]
            await shot(page, "skills-list-after-off")

            await page.goto(base + "/panel/skills/weekly-review")
            await shot(page, "skill-edit")
            assert await page.locator("[data-dirty]").is_hidden()
            await page.fill("#f-desc", "Short.")
            assert (await page.inner_text("#desc-count")).startswith("6 /")
            assert await page.locator("[data-dirty]").is_visible()
            await page.click('[data-md-tabs="md-body"] [data-md-tab="preview"]')
            await page.wait_for_selector("#md-body .sk-preview h1")
            assert "Steps" in await page.inner_text("#md-body .sk-preview")
            await shot(page, "skill-preview")
            await page.click('[data-md-tabs="md-body"] [data-md-tab="write"]')
            await page.click(".sk-savebar button.primary")
            await page.wait_for_url("**m=skill_saved")
            await page.goto(base + "/panel/skills/weekly-review?file=references/checklist.md")
            await shot(page, "skill-file")
            await page.goto(base + "/panel/skills/weekly-review?tab=history")
            await shot(page, "skill-history")
            await page.goto(base + "/panel/skills/Old_Skill")
            await shot(page, "skill-broken")
            await page.goto(base + "/panel/skills/+import")
            await shot(page, "skills-import")
            await page.goto(base + "/panel/skills/+new")
            await shot(page, "skills-new")
            await page.goto(base + "/panel/skills/bug-triage/delete")
            await shot(page, "skill-delete")
            await page.click("form button.danger")
            await page.wait_for_url("**m=skill_deleted")
            await shot(page, "skills-list-deleted")
            assert not problems, problems

            dark = await browser.new_context(viewport={"width": 1280, "height": 860},
                                             color_scheme="dark",
                                             storage_state=await ctx.storage_state())
            dpage = await dark.new_page()
            await dpage.goto(base + "/panel/skills")
            await shot(dpage, "skills-list-dark")
            await dpage.goto(base + "/panel/skills/weekly-review")
            await shot(dpage, "skill-edit-dark")

            phone = await browser.new_context(viewport={"width": 390, "height": 844},
                                              device_scale_factor=2, is_mobile=True,
                                              storage_state=await ctx.storage_state())
            ppage = await phone.new_page()
            await ppage.goto(base + "/panel/skills")
            await shot(ppage, "skills-list-phone")
            await ppage.goto(base + "/panel/skills/weekly-review")
            await shot(ppage, "skill-edit-phone")
            width = await ppage.evaluate("document.documentElement.scrollWidth")
            assert width <= 390, width
        finally:
            await browser.close()
