"""The app side of the updater's health gate over real HTTP (ADR 0076): grants made by
one app instance ("old version") pass every check against another instance sharing the
store ("new version"), the refresh token rotates, and cleanup revokes both grants."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from selfmcp_core.contracts.updater import HEALTH_CHECKS
from selfmcp_core.settings import Settings
from selfmcp_server.app import create_app
from selfmcp_server.auth import AuthConfig, get_service, make_register
from selfmcp_server.auth.store import MemoryAuthStore
from selfmcp_server.mcp_front.testing import free_port
from selfmcp_server.ops.update import health

pytestmark = pytest.mark.m6

PASSWORD = "correct horse battery staple"


@asynccontextmanager
async def running(tmp_path: Path, store: MemoryAuthStore, port: int | None = None,
                  ) -> AsyncIterator[tuple[str, Any]]:
    port = port or free_port()  # one public URL for both versions, as on a server
    base = f"http://127.0.0.1:{port}"
    settings = Settings(env="test", use_fakes=True, data_dir=tmp_path / "data",
                        log_json=False, public_url=base)  # type: ignore[arg-type]
    cfg = AuthConfig(argon2_memory_kib=1024, argon2_time_cost=1, store="memory")
    app = create_app(settings, modules=[make_register(config=cfg, store=store),
                                        "selfmcp_server.tiering", "selfmcp_server.mcp_front"])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="on",
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(400):
            if server.started:
                break
            await asyncio.sleep(0.025)
        yield base, get_service(app.state.ctx)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


async def test_old_grants_pass_every_check_on_the_new_version(tmp_path: Path) -> None:
    store = MemoryAuthStore()  # the database both versions share
    port = free_port()
    async with running(tmp_path / "old", store, port) as (_, old):
        await old.owner.bootstrap("owner", PASSWORD)
        probe = await health.prepare(old, None)
    assert probe["static_token"] and probe["oauth"] and len(probe["connections"]) == 2
    assert probe["services"] == []

    async def status(iid: str) -> str:
        return "running"

    async with running(tmp_path / "new", store, port) as (base, new):
        probe["services"] = ["u_burst"]
        out = await health.run(probe, base=base, status=status)
        assert out["ok"], out
        assert [r["name"] for r in out["results"]] == list(HEALTH_CHECKS)
        first_rt = probe["oauth"]["refresh_token"]
        assert out["refresh_token"] and out["refresh_token"] != first_rt
        # the gate is re-run with the rotated token (a rollback's second gate)
        probe["oauth"] = {**probe["oauth"], "refresh_token": out["refresh_token"]}
        assert (await health.run(probe, base=base, status=status))["ok"]

        async def down(iid: str) -> str:
            return "needs_start"

        bad = await health.run(probe | {"oauth": None}, base=base, status=down)
        svc = {r["name"]: r for r in bad["results"]}["service_connectors"]
        assert not bad["ok"] and not svc["ok"] and "u_burst" in svc["detail"]
        revoked = await health.cleanup(new, probe["connections"])
        assert sorted(revoked) == sorted(probe["connections"])
        after = await health.run(probe, base=base, status=status)
        failed = {r["name"] for r in after["results"] if not r["ok"]}
        assert {"tools_list", "oauth_refresh"} <= failed


async def test_without_an_owner_only_the_static_token_is_made(tmp_path: Path) -> None:
    store = MemoryAuthStore()
    async with running(tmp_path, store) as (base, svc):
        probe = await health.prepare(svc, None)
        assert probe["oauth"] is None and len(probe["connections"]) == 1
        out = await health.run(probe, base=base, status=None)
        assert out["ok"], out


async def test_unreachable_server_fails_closed(tmp_path: Path) -> None:
    out = await health.run({"static_token": "x"}, base=f"http://127.0.0.1:{free_port()}",
                           status=None)
    assert not out["ok"]
    assert {r["name"] for r in out["results"] if not r["ok"]} >= {"healthz", "discover",
                                                                  "tools_list"}


class _Vault:
    def __init__(self, *, up: bool = True, ready: bool = True) -> None:
        self.up, self.ready = up, ready

    async def status(self) -> Any:
        from selfmcp_core.contracts.vault import VaultStatus

        if not self.up:
            raise ConnectionError("no socket")
        return VaultStatus(state="locked", service_ready=self.ready)


async def test_vaultd_check_compares_with_the_old_version(tmp_path: Path) -> None:
    assert await health.vault_probe(None) is None
    before = await health.vault_probe(_Vault())
    assert before == {"reachable": True, "service_ready": True}
    base = f"http://127.0.0.1:{free_port()}"

    async def vaultd(probe_vault: Any, vault: Any) -> dict[str, Any]:
        out = await health.run({"vault": probe_vault}, base=base, status=None, vault=vault)
        return {r["name"]: r for r in out["results"]}["vaultd"]

    assert (await vaultd(before, _Vault()))["ok"]  # locked after a recreate is fine
    assert not (await vaultd(before, _Vault(up=False)))["ok"]
    assert not (await vaultd(before, _Vault(ready=False)))["ok"]
    assert not (await vaultd(before, None))["ok"]  # vault wiring lost in the new version
    assert (await vaultd(None, None))["ok"]  # vault was off before
    assert (await vaultd({"reachable": False}, None))["ok"]
