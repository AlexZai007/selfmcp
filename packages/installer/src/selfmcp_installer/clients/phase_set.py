"""Phase 10 "clients" for the daemon (ADR 0067): ``ClientsPhase`` with a context built
from the run's migration plan, ledger and server connection (``upload.runtime``).

The owner session is awaited before the context is built, so ``ClientsPhase`` never sees
a placeholder; ``check`` needs only the plan."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from selfmcp_installer.clients.phase import ClientsPhase
from selfmcp_installer.clients.rewrite import ClientsContext, complete
from selfmcp_installer.contracts.phase import Phase, PhaseFailed
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import WizardBridge
from selfmcp_installer.upload.runtime import Runtime

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext


def uv_path(ctx: FlowContext) -> Path | None:
    """Absolute ``uv`` for the helper hook (ARCH §13.1 install location, then PATH)."""
    given = ctx.extra.get("uv_path", ...)
    if given is not ...:
        return given if given is None else Path(given)
    try:
        home = ctx.host.home()
    except Exception:
        return None
    exe = "uv.exe" if ctx.host.kind == "windows" else "uv"
    p = home / ".local" / "bin" / exe
    if p.is_file():
        return p
    found = ctx.host.which("uv")
    return Path(found) if found else None


@dataclass
class DaemonClientsPhase:
    ctx: FlowContext
    id: PhaseId = "clients"

    def check(self, state: InstallState) -> bool:
        return bool(state.clients) and complete(state, Runtime.of(self.ctx).plan(state.os))

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        rt = Runtime.of(self.ctx)
        api, owner = await rt.server()
        up = state.upload
        if up is None or up.device_id is None or not state.target.canonical_url:
            raise PhaseFailed("this computer is not registered yet (phase 8); run: "
                              "selfmcp-install resume")
        device_id, device_name = up.device_id, up.device_name or "this computer"
        url = state.target.canonical_url

        def make(st: InstallState) -> ClientsContext:
            return ClientsContext(
                hub=api, owner=owner, device_id=device_id, device_name=device_name,
                server_url=url, os_name=st.os, env=rt.env, plan=rt.plan(st.os),
                ledger=rt.ledger(st), selfmcp_dir=rt.selfmcp_dir, runner=rt.runner,
                probe=rt.probe, mode=st.target.mode,
                **rt.opt("clients_options", {}))

        home = Path(rt.env.get("USERPROFILE" if state.os == "windows" else "HOME", ""))
        inner = ClientsPhase(make, home, uv_path(self.ctx))
        return await inner.run(state, ui)


def phases(ctx: FlowContext) -> list[Phase]:
    return [DaemonClientsPhase(ctx)]
