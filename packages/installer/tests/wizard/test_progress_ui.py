"""The wizard engine after the first real install (2026-12-06): the page stays live while
the install loop is busy, a stepper says where the install is, a live meter shows the
upload, the log is plain sentences under "Details", a paused step offers Retry and Skip,
and the last screen lists what did not work."""

from __future__ import annotations

import asyncio
import re
import threading
import time

import httpx
import pytest

from selfmcp_installer.contracts import PHASE_ORDER
from selfmcp_installer.progress import Meter, Problem
from selfmcp_installer.testing import new_state
from selfmcp_installer.wizard.render import short_name
from selfmcp_installer.wizard.server import COOKIE, WebWizard
from selfmcp_installer.wizard.stages import STAGES, stages

pytestmark = pytest.mark.m5
PORT = 48124
ORIGIN = f"http://127.0.0.1:{PORT}"


def client(w: WebWizard) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),
                             base_url=ORIGIN, follow_redirects=False)


async def signed_in(w: WebWizard) -> httpx.AsyncClient:
    c = client(w)
    r = await c.get(w.mint_url().removeprefix(ORIGIN))
    assert r.status_code == 303 and COOKIE in r.cookies
    return c


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m
    return m.group(1)


def state_at(phase: str):  # type: ignore[no-untyped-def]
    st = new_state()
    for p in PHASE_ORDER[:PHASE_ORDER.index(phase)]:
        st = st.with_phase(p, status="done")
    return st


def test_stages_cover_every_phase_in_order_and_hide_mode_skips() -> None:
    assert len(STAGES) == 9
    views = stages(state_at("upload"))
    assert [v.status for v in views][:6] == ["done"] * 5 + ["current"]
    assert views[5].name == "Upload your notes" and views[5].number == 6
    on_server = new_state().model_copy(update={"target": new_state().target.model_copy(
        update={"on_server": True, "public_ip": "203.0.113.10"})})
    names = [v.name for v in stages(on_server)]
    assert "Upload your notes" not in names and "Scan this computer" not in names


async def test_work_page_has_stepper_live_meter_and_collapsed_details() -> None:
    st = state_at("upload")
    w = WebWizard(port=PORT, state=lambda: st, status=lambda: "RUNNING: upload (8/13)")
    c = await signed_in(w)
    for i in range(20):
        w.progress(f"line {i}")
    clock = [100.0]
    m = Meter("Uploading your notes, skills and instructions", total=868,
              total_bytes=50 * 1024 * 1024, clock=lambda: clock[0])
    w.show_meter(m)
    for _ in range(434):
        m.step(60 * 1024)
    m.step(0, ok=False)
    m.begin("vaults/Main/" + "Very long folder name/" * 5 + "A note with a long name.md")
    clock[0] += 120
    page = (await c.get("/")).text
    assert "Step 6 of 9: Upload your notes" in page
    assert 'class="current" aria-current="step">Upload your notes' in page
    assert "✓ Owner account" in page
    assert '<progress max="100" value="51"' in page
    assert "435 of 868 files" in page and "25.4 MB of 50.0 MB" in page
    assert "A note with a long name.md" in page and "…/" in page
    assert "Not done" in page and "about 2 minutes" in page
    assert 'http-equiv="refresh"' in page and "RUNNING:" not in page
    assert "Show details" in page and "line 19" not in page  # collapsed by default
    opened = (await c.get("/?details=1")).text
    assert "Hide details" in opened and "line 19" in opened
    assert "style=" not in page  # the CSP allows no inline style attributes


async def test_paused_step_offers_retry_and_skip_and_skip_calls_back() -> None:
    st = state_at("upload").with_phase("upload", status="failed",
                                       message="your server did not answer")
    hits: list[str] = []
    skippable = [True]
    w = WebWizard(port=PORT, state=lambda: st, on_retry=lambda: hits.append("retry"),
                  on_skip=lambda: hits.append("skip"), can_skip=lambda: skippable[0],
                  status=lambda: "FAILED: upload: your server did not answer")
    c = await signed_in(w)
    page = (await c.get("/")).text
    assert "Paused: Upload your notes" in page and "Your server did not answer" in page
    assert 'action="/retry"' in page and 'action="/skip"' in page
    assert "upload: your server" not in page  # the phase id is not shown
    r = await c.post("/skip", data={"csrf": csrf_of(page)}, headers={"Origin": ORIGIN})
    assert r.status_code == 303 and hits == ["skip"]
    skippable[0] = False
    page = (await c.get("/")).text
    assert 'action="/skip"' not in page and "cannot be skipped" in page
    await c.post("/skip", data={"csrf": csrf_of(page)}, headers={"Origin": ORIGIN})
    assert hits == ["skip"]  # a step that cannot be skipped is never skipped


async def test_done_page_lists_what_did_not_work() -> None:
    probs = [Problem("vaults/Main/a.md", "not uploaded (server refused (HTTP 500))",
                     "It stays on this computer. Run: `selfmcp-install resume "
                     "--retry-problems`"),
             Problem("OpenCode: sign in later", "the sign-in did not finish in time",
                     "In a terminal run: opencode mcp auth self")]
    w = WebWizard(port=PORT, problems=lambda: probs)
    c = await signed_in(w)
    w.show_summary(["# SelfMCP install summary", "", "## Next steps", "", "- open it"])
    page = (await c.get("/")).text
    assert "SelfMCP is ready" in page and "What did not work (2)" in page
    assert "<code>selfmcp-install resume --retry-problems</code>" in page
    assert "opencode mcp auth self" in page


async def test_the_page_answers_while_the_install_loop_is_blocked() -> None:
    """The first real install froze the window during uploads and the OpenCode sign-in:
    the web server shared the install loop. Now it has its own thread."""
    w = WebWizard()
    await w.start()
    try:
        url = w.mint_url()
        got: dict[str, float] = {}

        def browser() -> None:
            with httpx.Client() as c:
                r = c.get(url, follow_redirects=True, timeout=5)
                got["status"] = r.status_code
                got["at"] = time.monotonic()

        t = threading.Thread(target=browser)
        t0 = time.monotonic()
        t.start()
        time.sleep(1.0)  # noqa: ASYNC251 - a phase blocking the install loop
        blocked_until = time.monotonic()
        t.join(5)
        assert got["status"] == 200
        assert got["at"] - t0 < blocked_until - t0  # answered during the block
    finally:
        await w.finish()


async def test_answers_cross_from_the_web_thread_to_the_install_loop() -> None:
    from selfmcp_installer.contracts import Form, FormField

    form = Form(id="x.ok", phase="scan", title="OK?",
                fields=(FormField(name="ok", kind="confirm", label="ok"),))
    w = WebWizard()
    await w.start()
    try:
        task = asyncio.create_task(w.ask(form))
        url = w.mint_url()

        def browser() -> None:
            with httpx.Client(follow_redirects=True) as c:
                page = c.get(url, timeout=5).text
                c.post(f"{w.base}/form/x.ok", data={"csrf": csrf_of(page), "ok": "on"},
                       headers={"Origin": w.base}, timeout=5)

        await asyncio.to_thread(browser)
        ans = await asyncio.wait_for(task, 5)
        assert ans.flag("ok")
    finally:
        await w.finish()


def test_short_name_keeps_the_file_name() -> None:
    long = "vaults/Main/" + "x" * 200 + "/Final note.md"
    s = short_name(long)
    assert len(s) <= 62 and s.endswith("/Final note.md") and s.startswith("vaults/Main")
    assert short_name("a.md") == "a.md"
