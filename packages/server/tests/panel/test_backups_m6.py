"""The Backups screen (ARCH §14.2, ADR 0078/0082): target kind, last successful backup,
weekly check, recent runs, warnings; never the sealed credentials."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from selfmcp_server.ops.backup.panel import BackupsSource, view

pytestmark = [pytest.mark.panel, pytest.mark.m6]

NOW = datetime.now(UTC)


def run(kind: str, state: str, ago: timedelta, error: str | None = None) -> dict[str, Any]:
    return {"id": f"bk_{kind}_{state}_{int(ago.total_seconds())}", "kind": kind,
            "state": state, "started_at": NOW - ago, "finished_at": NOW - ago,
            "error_scrubbed": error}


def source(target: dict[str, Any], runs: list[dict[str, Any]]) -> BackupsSource:
    async def hist() -> list[dict[str, Any]]:
        return runs
    return BackupsSource(target_fn=lambda: target, history_fn=hist)


async def test_screen_shows_target_runs_and_hides_credentials(owner):
    runs = [run("backup", "failed", timedelta(hours=2), "QzBucket unreachable"),
            run("check", "ok", timedelta(days=1)),
            run("backup", "ok", timedelta(hours=26))]
    owner.deps.backups = source({"kind": "s3", "secret_access_key_sealed": "QzSEALED",
                                 "verified_at": (NOW - timedelta(hours=26)).isoformat()},
                                runs)
    page = (await owner.get("/panel/backups")).text
    assert "S3-compatible storage" in page and "The last backup failed." in page
    assert "QzBucket unreachable" in page and "QzSEALED" not in page
    assert 'href="/panel/backups" aria-current="page"' in page
    assert "selfmcp-install restore" in page


def test_view_warnings() -> None:
    assert view({"kind": None}, [])["problem"] == "no_target"
    assert view({"kind": "none"}, [])["problem"] == "off"
    assert view({"kind": "b2"}, [])["problem"] == "never"
    old = [run("backup", "ok", timedelta(days=3))]
    assert view({"kind": "b2"}, old, NOW)["problem"] == "stale"
    fresh = [run("backup", "ok", timedelta(hours=3))]
    assert view({"kind": "b2"}, fresh, NOW)["problem"] is None
    # verified_at alone (no rows yet, e.g. right after a restore) counts as a success
    assert view({"kind": "r2", "verified_at": NOW - timedelta(hours=1)}, [],
                NOW)["problem"] is None


async def test_screen_without_a_source_and_with_broken_history(owner):
    owner.deps.backups = None
    assert "not available in this configuration" in (
        await owner.get("/panel/backups")).text

    async def boom() -> list[dict[str, Any]]:
        raise RuntimeError("db down")
    owner.deps.backups = BackupsSource(target_fn=lambda: {"kind": "sftp"}, history_fn=boom)
    page = (await owner.get("/panel/backups")).text
    assert "No backup has succeeded yet." in page and "No backup has run yet." in page


async def test_backups_need_a_session(env):
    r = await env.client.get("/panel/backups")
    assert r.status_code in (302, 303) and "/panel/login" in r.headers["location"]
