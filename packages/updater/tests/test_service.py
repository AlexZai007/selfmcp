"""State file, feeds, the API the panel uses, and `init` with a real signed release."""

from __future__ import annotations

import json
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from selfmcp_core.contracts.releases import MAX_RELEASE_BYTES, InstalledRelease
from selfmcp_core.contracts.updater import UpdaterState
from selfmcp_core.testing.m6_fakes import FakeUpdaterStore, release
from selfmcp_updater.feed import DirReleaseFeed, FeedError, HttpReleaseFeed, feed_from_url
from selfmcp_updater.store import Busy, FileUpdaterStore
from selfmcp_updater.testing import new_test_key

pytestmark = pytest.mark.m6

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the updater runs on Linux")


def _state(key: str) -> UpdaterState:
    return UpdaterState(installed=InstalledRelease("0.1.0", 1, "0009_x", {"app": "a"}),
                        trusted_key=key)


def test_file_store_round_trip_and_mode(tmp_path: Path) -> None:
    st = FileUpdaterStore(tmp_path)
    assert st.load() is None
    k = new_test_key()
    st.save(_state(k.public.to_text()))
    assert st.load() == _state(k.public.to_text())
    if sys.platform != "win32":
        assert st.path.stat().st_mode & 0o777 == 0o600


@posix_only
def test_file_store_lock_is_exclusive(tmp_path: Path) -> None:
    a, b = FileUpdaterStore(tmp_path), FileUpdaterStore(tmp_path)
    with a.lock(), pytest.raises(Busy), b.lock():
        pass
    with b.lock():
        pass


async def test_dir_feed(tmp_path: Path) -> None:
    feed = feed_from_url(f"file://{tmp_path}")
    assert isinstance(feed, DirReleaseFeed)
    with pytest.raises(FeedError):
        await feed.fetch("stable")
    (tmp_path / "stable").mkdir()
    (tmp_path / "stable" / "release.json").write_bytes(b"{}")
    (tmp_path / "stable" / "release.json.minisig").write_text("sig")
    assert await feed.fetch("stable") == (b"{}", "sig")


async def test_http_feed_caps_and_status() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/stable/release.json"):
            return httpx.Response(200, content=b"{}")
        if req.url.path.endswith("/stable/release.json.minisig"):
            return httpx.Response(200, content=b"sig")
        if req.url.path.endswith("/alpha/release.json"):
            return httpx.Response(200, content=b"x" * (MAX_RELEASE_BYTES + 1))
        return httpx.Response(404)

    feed = HttpReleaseFeed("https://releases.example.invalid/selfmcp",
                           transport=httpx.MockTransport(handler))
    assert await feed.fetch("stable") == (b"{}", "sig")
    with pytest.raises(FeedError, match="too much"):
        await feed.fetch("alpha")
    with pytest.raises(ValueError):
        HttpReleaseFeed("http://releases.example.invalid/")


def make_updater(tmp_path: Path) -> tuple[Any, FileUpdaterStore]:
    from selfmcp_core.testing.m6_fakes import (
        FakeDbSnapshots,
        FakeMigrator,
        FakeReleaseFeed,
        FakeStack,
        FakeVerifier,
        fake_key,
    )
    from selfmcp_updater.driver import Updater
    from selfmcp_updater.testing import FakeAppOps

    store = FileUpdaterStore(tmp_path)
    snaps = FakeDbSnapshots()
    up = Updater(store=store, feed=FakeReleaseFeed(), verifier=FakeVerifier(),
                 stack=FakeStack(), snapshots=snaps, migrator=FakeMigrator(db=snaps.db),
                 ops=FakeAppOps())
    up.initialise(InstalledRelease("0.1.0", 1, "0009_x", {"app": "a"}),
                  fake_key().to_text())
    return up, store


def test_api_needs_the_token_and_drives_hold(tmp_path: Path) -> None:
    from selfmcp_updater.service import Daemon, build_api
    up, store = make_updater(tmp_path)
    token = secrets.token_urlsafe(32)
    with TestClient(build_api(Daemon(up, store), token)) as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/v1/state").status_code == 401
        h = {"Authorization": f"Bearer {token}"}
        s = c.get("/v1/state", headers=h).json()
        assert s["installed"]["seq"] == 1 and s["busy"] is False
        assert c.post("/v1/hold", headers=h, json={"held": "yes"}).status_code == 400
        assert c.post("/v1/hold", headers=h, json={"held": True}).json() == {"held": True}
        assert c.get("/v1/state", headers=h).json()["held"] is True


def test_api_refuses_a_short_token(tmp_path: Path) -> None:
    from selfmcp_updater.service import Daemon, build_api
    up, store = make_updater(tmp_path)
    with pytest.raises(SystemExit):
        build_api(Daemon(up, store), "short")


def test_cli_init_verifies_before_trusting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    from selfmcp_updater.cli import main

    monkeypatch.setenv("SELFMCP_UPDATER_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("SELFMCP_STACK_DIR", str(tmp_path))
    k = new_test_key()
    raw, sig = k.sign_release(release(seq=4, published_at=datetime.now(UTC) - timedelta(days=1)))
    (tmp_path / "r.json").write_bytes(raw)
    (tmp_path / "r.sig").write_text(sig)
    (tmp_path / "k.pub").write_text(k.public.to_text())
    (tmp_path / "bad.sig").write_text(new_test_key().sign(raw))
    args = ["init", "--release", str(tmp_path / "r.json"), "--key", str(tmp_path / "k.pub")]
    assert main([*args, "--signature", str(tmp_path / "bad.sig")]) == 1
    assert not (tmp_path / "data" / "updater" / "state.json").exists()
    capsys.readouterr()
    assert main([*args, "--signature", str(tmp_path / "r.sig")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["installed"]["seq"] == 4 and out["trusted_key"] == k.public.to_text()
    assert main(["status"]) == 0
    assert main(["hold", "on"]) == 0
    assert FileUpdaterStore(tmp_path / "data").load().held is True  # type: ignore[union-attr]


def test_fake_store_matches_file_store_format(tmp_path: Path) -> None:
    k = new_test_key()
    fake, real = FakeUpdaterStore(), FileUpdaterStore(tmp_path)
    fake.save(_state(k.public.to_text()))
    real.save(_state(k.public.to_text()))
    assert fake.text == real.path.read_text()
