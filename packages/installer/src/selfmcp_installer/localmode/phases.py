"""Local mode phases: 1 "preflight" (Docker Desktop) and 4 "provision" (compose ``local``
profile + the vaultd overlays up, health check, vaultd's own database role, canonical URL
``http://127.0.0.1:<port>/mcp``). Phase 3 "ssh"
is skipped by the contract (``LOCAL_SKIPS``)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from pydantic import SecretStr

from selfmcp_installer.contracts.phase import NeedsUser, Phase, PhaseFailed
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import WizardBridge
from selfmcp_installer.localmode.docker import DockerFacts, docker_preflight
from selfmcp_installer.localmode.stack import (
    DEFAULT_PORT,
    PROJECT,
    HttpGet,
    LocalStack,
    http_status,
    pick_port,
    port_free,
    repo_bundle,
    vault_overlay_dir,
)
from selfmcp_installer.localmode.stack import app_image as resolve_image
from selfmcp_installer.localmode.stack import vaultd_image as resolve_vaultd_image

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext

HEALTH_WAIT = 300.0


def _kept(ctx: FlowContext, key: str) -> str | None:
    env = ctx.home.root / "local" / "local.env"
    if env.is_file():
        from selfmcp_installer.provision.render import parse_env

        return parse_env(env.read_text("utf-8")).get(key) or None
    return None


def _image(ctx: FlowContext) -> str:
    """``--app-image``, else the one this install already wrote to ``local.env`` (a
    resumed daemon), else the release pin."""
    return ctx.app_image or _kept(ctx, "SELFMCP_APP_IMAGE") or resolve_image(None)


def _vaultd_image(ctx: FlowContext) -> str:
    """``--vaultd-image``, else the one in ``local.env``, else the release pin."""
    return (ctx.vaultd_image or _kept(ctx, "SELFMCP_VAULTD_IMAGE")
            or resolve_vaultd_image(None))


def _stack(ctx: FlowContext, state: InstallState, docker: str = "docker") -> LocalStack:
    bundle = ctx.bundle_dir or repo_bundle()
    if bundle is None or not (bundle / "compose.yaml").is_file():
        raise PhaseFailed("the SelfMCP compose files are missing from this installer")
    vault_dir = vault_overlay_dir(bundle)
    if vault_dir is None:
        raise PhaseFailed("the vault service compose files are missing from this installer")
    port = state.target.local_port or DEFAULT_PORT
    return LocalStack(host=ctx.host, state_dir=ctx.home.root / "local", bundle_dir=bundle,
                      port=port, app_image=_image(ctx), vaultd_image=_vaultd_image(ctx),
                      vault_dir=vault_dir, docker=docker,
                      project=ctx.extra.get("compose_project", PROJECT))


class LocalPreflightPhase:
    id: PhaseId = "preflight"

    def __init__(self, ctx: FlowContext) -> None:
        self.ctx = ctx

    def check(self, state: InstallState) -> bool:
        return False  # cheap, and Docker Desktop may have stopped since

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        facts: DockerFacts = await asyncio.to_thread(docker_preflight, self.ctx.host,
                                                     self.ctx.home.root)
        self.ctx.extra["docker"] = facts.docker
        for w in facts.warnings:
            ui.progress(w)
        ui.progress(f"Docker {facts.server_version}, Compose {facts.compose_version}")
        port = state.target.local_port
        free = self.ctx.extra.get("port_free", port_free)
        if port is None or (not free(port) and state.target.canonical_url is None):
            port = pick_port(port or DEFAULT_PORT, free=free)
        target = state.target.model_copy(update={"local_port": port})
        return state.touch(target=target).with_phase(
            "preflight", detail={"docker_desktop": facts.desktop, "local_port": port})


class LocalProvisionPhase:
    id: PhaseId = "provision"

    def __init__(self, ctx: FlowContext, *, wait: float = HEALTH_WAIT,
                 poll: float = 2.0) -> None:
        self.ctx, self.wait, self.poll = ctx, wait, poll

    @property
    def _get(self) -> HttpGet:
        return self.ctx.extra.get("http_get", http_status)  # type: ignore[no-any-return]

    def check(self, state: InstallState) -> bool:
        return False  # compose up is idempotent; re-running it repairs a stopped stack

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        stack = _stack(self.ctx, state, self.ctx.extra.get("docker", "docker"))
        await asyncio.to_thread(stack.write_env)
        ui.progress(f"starting SelfMCP in Docker on {stack.url}")
        got = await asyncio.to_thread(stack.up)
        if got.returncode != 0:
            last = (got.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
            raise NeedsUser(f"Docker could not start SelfMCP ({last[:300]}). Check that "
                            "Docker Desktop is running and has free disk space, then press "
                            "Retry")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait
        while True:
            if await self._get(f"{stack.url}/healthz") == 200:
                break
            if loop.time() >= deadline:
                raise NeedsUser(f"SelfMCP did not become ready (checked {stack.url}/healthz); "
                                "open Docker Desktop, check the selfmcp containers, then "
                                "press Retry")
            await asyncio.sleep(self.poll)
        if await asyncio.to_thread(stack.ensure_vault_role):
            ui.progress("the vault service now uses its own database role")
        ui.progress("SelfMCP is running on this computer")
        target = state.target.model_copy(update={"canonical_url": f"{stack.url}/mcp"})
        return state.touch(target=target)


class LocalSetupToken:
    """``SetupTokenSource`` for Local mode: ask the app container."""

    def __init__(self, ctx: FlowContext) -> None:
        self.ctx = ctx

    async def __call__(self) -> SecretStr:
        state = self.ctx.home.load()
        if state is None:
            raise PhaseFailed("no install state")
        stack = _stack(self.ctx, state, self.ctx.extra.get("docker", "docker"))
        return await asyncio.to_thread(stack.setup_token)


def local_phases(ctx: FlowContext) -> list[Phase]:
    if ctx.setup_token is None:
        ctx.setup_token = LocalSetupToken(ctx)
    return [LocalPreflightPhase(ctx), LocalProvisionPhase(ctx)]
