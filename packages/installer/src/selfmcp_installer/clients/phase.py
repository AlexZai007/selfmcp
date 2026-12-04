"""Phase 10 as a ``Phase`` (ADR 0061 #4): rewrite every client, then offer the device helper.

WS-Flow builds the ``ClientsContext`` (hub client, owner session, plan, ledger) and passes a
factory; the phase itself holds no secret. The helper is optional and offered once, only
when Claude Code is present (the only client with a ``SessionStart`` hook today).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from selfmcp_installer.clients.rewrite import ClientsContext, complete, rewrite_all
from selfmcp_installer.contracts.phase import PhaseFailed
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.device.helper_install import HelperError, hook_installed, install_helper
from selfmcp_installer.device.hub import HubError

HELPER_FORM = Form(
    id="clients.helper", phase="clients", title="Keep device facts up to date",
    intro="Optional: a small script runs when Claude Code starts and tells your server which "
          "apps and local tools this computer has (names only). It can do nothing else: its "
          "key only allows reporting facts for this computer.",
    fields=(FormField(name="helper", kind="choice", label="Install the device helper?",
                      default="no", choices=(Choice(value="yes", label="Install it"),
                                             Choice(value="no", label="Not now"))),))


@dataclass
class ClientsPhase:
    make_context: Callable[[InstallState], ClientsContext]
    home: Path
    uv_path: Path | None = None  # absolute uv (preflight); None = helper not offered
    id: PhaseId = "clients"

    def check(self, state: InstallState) -> bool:
        return complete(state, self.make_context(state).plan)

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        ctx = self.make_context(state)
        state = await rewrite_all(state, ui, ctx)
        cc = next((c for c in state.clients if c.client == "claude_code"), None)
        if cc is None or self.uv_path is None or cc.helper_hook:
            return state
        if hook_installed(self.home):
            return state.touch(clients=tuple(
                c.model_copy(update={"helper_hook": True}) if c.client == "claude_code"
                else c for c in state.clients))
        if (await ui.ask(HELPER_FORM)).text("helper") != "yes":
            return state
        try:
            inst = await install_helper(
                hub=ctx.hub, owner=ctx.owner, device_id=ctx.device_id, home=self.home,
                selfmcp_dir=ctx.selfmcp_dir, os_name=ctx.os_name,
                server_url=ctx.server_url, local_mcps=ctx.plan.local_mcps,
                uv_path=self.uv_path, runner=ctx.runner)
        except (HubError, HelperError) as e:
            raise PhaseFailed(f"installing the device helper failed: {e}") from None
        ctx.ledger.helper_connection = str(inst.connection_id)
        ctx.ledger.save(ctx.os_name, ctx.runner)
        ui.progress("device helper installed (Claude Code SessionStart hook)")
        return state.touch(clients=tuple(
            c.model_copy(update={"helper_hook": True}) if c.client == "claude_code" else c
            for c in state.clients))
