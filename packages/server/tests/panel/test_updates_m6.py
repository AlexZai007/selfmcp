"""The Updates screen (ARCH §14.1, ADR 0076) against the real updater API over the M6
fakes: what waits and why, the changelog as data, hold, update now, refusals, history."""

from __future__ import annotations

import asyncio
import random
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from selfmcp_core.contracts.releases import InstalledRelease
from selfmcp_core.testing.m6_fakes import (
    FakeDbSnapshots,
    FakeHealthGate,
    FakeMigrator,
    FakeReleaseFeed,
    FakeStack,
    FakeVerifier,
    fake_key,
    images_for,
    release,
)
from selfmcp_server.ops.update.client import UpdaterClient
from selfmcp_server.ops.update.panel import UpdatesSource

from .conftest import flash_of

pytestmark = [pytest.mark.panel, pytest.mark.m6]

KEY = fake_key("panel")
NOW = datetime.now(UTC)


def updater_bed(tmp_path: Path) -> tuple[Any, Any, FakeReleaseFeed]:
    from selfmcp_updater.driver import Updater
    from selfmcp_updater.service import Daemon, build_api
    from selfmcp_updater.store import FileUpdaterStore
    from selfmcp_updater.testing import FakeAppOps

    store = FileUpdaterStore(tmp_path / "updater")
    snaps = FakeDbSnapshots(db={"head": "0009_x"})
    feed = FakeReleaseFeed()
    up = Updater(store=store, feed=feed, verifier=FakeVerifier(), stack=FakeStack(),
                 snapshots=snaps, migrator=FakeMigrator(db=snaps.db),
                 ops=FakeAppOps(gate=FakeHealthGate()), rng=random.Random(3))
    up.initialise(InstalledRelease("0.1.0", 1, "0009_x", images_for("0.1.0")), KEY.to_text())
    token = secrets.token_urlsafe(32)
    d = Daemon(up, store)
    api = build_api(d, token)
    client = UpdaterClient("http://updater.internal", token,
                           transport=httpx.ASGITransport(app=api))
    return d, client, feed


async def test_screen_shows_the_waiting_release_and_drives_the_updater(owner, tmp_path):
    d, client, feed = updater_bed(tmp_path)
    history = [SimpleNamespace(started_at=NOW, from_version="0.0.9", to_version="0.1.0",
                               outcome="rolled_back", failed_phase="health",
                               error_scrubbed="health check failed: oauth_refresh")]

    async def hist() -> list[Any]:
        return history

    owner.deps.updates = UpdatesSource(client=client, history_fn=hist)
    feed.publish(release(seq=2, published_at=NOW - timedelta(days=4),
                         changelog="QzFix <b>notes</b> search"), KEY)
    r = await owner.post("/panel/updates/check")
    assert flash_of(r) == "update_check_started"
    assert d.task is not None
    await d.task
    page = (await owner.get("/panel/updates")).text
    assert "Version 0.2.0 is waiting." in page and "waits for the night window" in page
    assert "QzFix &lt;b&gt;notes&lt;/b&gt; search" in page  # escaped, inside data-v
    assert '<pre data-v>' in page
    assert "rolled back" in page and "health checks" in page
    assert "Hold updates" in page and 'href="/panel/updates" aria-current="page"' in page

    r = await owner.post("/panel/updates/hold", {"held": "on"})
    assert flash_of(r) == "update_held"
    assert "Release the hold" in (await owner.get("/panel/updates")).text
    r = await owner.post("/panel/updates/apply-now")
    assert flash_of(r) == "update_now_started"
    await d.task
    page = (await owner.get("/panel/updates")).text
    assert "No update is waiting." in page and "0.2.0" in page


async def test_screen_shows_a_refusal(owner, tmp_path):
    d, client, feed = updater_bed(tmp_path)
    owner.deps.updates = UpdatesSource(client=client)
    feed.publish(release(seq=1, version="0.0.5", published_at=NOW - timedelta(days=40),
                         valid_for=timedelta(days=30)), KEY)
    await owner.post("/panel/updates/check")
    await d.task
    page = (await owner.get("/panel/updates")).text
    assert "release information has expired" in page


async def test_screen_without_an_updater(owner):
    owner.deps.updates = UpdatesSource(client=None)
    page = (await owner.get("/panel/updates")).text
    assert "The updater is not running on this server" in page
    r = await owner.post("/panel/updates/apply-now")
    assert flash_of(r) == "updater_unavailable"
    r = await owner.post("/panel/updates/hold", {"held": "maybe"})
    assert flash_of(r) == "settings_bad"


async def test_unreachable_updater_and_busy(owner, tmp_path):
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    owner.deps.updates = UpdatesSource(client=UpdaterClient(
        "http://updater.internal", "t" * 40, transport=httpx.MockTransport(boom)))
    assert "The updater is not answering." in (await owner.get("/panel/updates")).text
    assert flash_of(await owner.post("/panel/updates/check")) == "updater_unavailable"

    d, client, _feed = updater_bed(tmp_path)
    owner.deps.updates = UpdatesSource(client=client)
    gate = asyncio.Event()

    async def slow() -> Any:
        await gate.wait()

    d.task = asyncio.get_running_loop().create_task(slow())
    assert flash_of(await owner.post("/panel/updates/apply-now")) == "updater_busy"
    gate.set()
    await d.task


async def test_updates_need_a_session_and_csrf(env):
    r = await env.client.get("/panel/updates")
    assert r.status_code in (302, 303) and "/panel/login" in r.headers["location"]
    await env.sign_in()
    r = await env.post("/panel/updates/apply-now", csrf="0" * 64)
    assert r.status_code == 403


async def test_screen_warns_when_updates_are_frozen_and_lists_bad_releases(owner, tmp_path):
    d, client, _feed = updater_bed(tmp_path)
    st = d.up.state
    d.up.initialise(st.installed, st.trusted_key, expires_at=NOW - timedelta(days=1))
    d.up._update(bad_seqs=frozenset({7}))
    owner.deps.updates = UpdatesSource(client=client, history_fn=None)
    page = (await owner.get("/panel/updates")).text
    assert "Updates are frozen" in page
    assert "selfmcp-updater unmark" in page and ": 7." in page
