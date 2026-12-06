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


@posix_only
def test_cli_init_running_adopts_what_runs_as_seq_zero(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from selfmcp_updater import cli

    monkeypatch.setenv("SELFMCP_UPDATER_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("SELFMCP_STACK_DIR", str(tmp_path))
    (tmp_path / ".env").write_text("SELFMCP_APP_IMAGE=selfmcp-app:built\n"
                                   "SELFMCP_RUNNER_PYTHON_IMAGE=selfmcp-runner-python:dev\n")
    k = new_test_key()
    (tmp_path / "k.pub").write_text(k.public.to_text())

    async def head(stack: Any) -> str:
        return "0012_vault_reveal_open"

    monkeypatch.setattr(cli, "stack_head", head)
    args = ["init", "--running", "--key", str(tmp_path / "k.pub"), "--channel", "alpha"]
    assert cli.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    inst = out["installed"]
    assert inst["seq"] == 0 and inst["migration_head"] == "0012_vault_reveal_open"
    assert inst["images"]["app"] == inst["images"]["orchestrator"] == "selfmcp-app:built"
    assert inst["images"]["runner-python"] == "selfmcp-runner-python:dev"
    assert out["channel"] == "alpha"
    assert cli.main(args) == 1  # never over an existing state


def test_fake_store_matches_file_store_format(tmp_path: Path) -> None:
    k = new_test_key()
    fake, real = FakeUpdaterStore(), FileUpdaterStore(tmp_path)
    fake.save(_state(k.public.to_text()))
    real.save(_state(k.public.to_text()))
    assert fake.text == real.path.read_text()


def _tar(name: str, data: bytes) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_oci_feed_pulls_copies_and_cleans_up() -> None:
    from selfmcp_updater.compose import Result
    from selfmcp_updater.feed import OciReleaseFeed

    calls: list[tuple[str, ...]] = []
    ids = iter(["sha256:old", "sha256:new"])

    async def docker(*args: str, check: bool = True, limit_s: float = 0) -> Result:
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return Result(0, next(ids).encode(), "")
        if args[0] == "create":
            return Result(0, b"cid1\n", "")
        if args[0] == "cp":
            name = args[1].split(":/", 1)[1]
            return Result(0, _tar(name, b"{}" if name == "release.json" else b"sig"), "")
        return Result(0, b"", "")

    feed = feed_from_url("oci://registry.example.invalid/owner/selfmcp-feed", docker)
    assert isinstance(feed, OciReleaseFeed)
    assert await feed.fetch("alpha") == (b"{}", "sig")
    assert ("pull", "-q", "registry.example.invalid/owner/selfmcp-feed:alpha") in calls
    assert ("image", "rm", "sha256:old") in calls  # the replaced feed image
    assert calls[-1] == ("rm", "-f", "cid1")
    with pytest.raises(ValueError):
        feed_from_url("oci://registry.example.invalid/owner/feed:tag", docker)
    with pytest.raises(ValueError):
        feed_from_url("oci://registry.example.invalid/owner/feed")  # needs docker


async def test_oci_feed_failures_are_feed_errors() -> None:
    from selfmcp_updater.compose import Result
    from selfmcp_updater.feed import read_single_member

    async def no_pull(*args: str, check: bool = True, limit_s: float = 0) -> Result:
        return Result(1 if args[0] == "pull" else 0, b"", "denied")

    with pytest.raises(FeedError, match="unreachable"):
        await feed_from_url("oci://r.example.invalid/o/f", no_pull).fetch("stable")
    with pytest.raises(FeedError, match="too large"):
        read_single_member(_tar("release.json", b"x" * 20), "release.json", 10)
    with pytest.raises(FeedError, match="not a regular file"):
        read_single_member(_tar("other", b"x"), "release.json", 10)
    with pytest.raises(FeedError):
        read_single_member(b"not a tar", "release.json", 10)
