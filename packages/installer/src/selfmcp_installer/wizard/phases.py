"""The wizard's phases: 2 "wizard" (window up), 5 "owner", 13 "recovery_kit"."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from selfmcp_installer.contracts.phase import Phase, PhaseFailed
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import WizardBridge
from selfmcp_installer.wizard.owner import OwnerPhase
from selfmcp_installer.wizard.owner_api import HttpOwnerSetup, OwnerSetupApi
from selfmcp_installer.wizard.recovery_kit import RecoveryKitPhase

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext

OPEN_WAIT = 120.0
OPEN_HINT = ("open the SelfMCP installer window: run selfmcp-install resume and it opens "
             "in your browser")
# On the server itself (ADR 0107) there is no browser: the link goes to an owner-only file
# that `start`/`resume` print with the SSH tunnel command.
LINK_FILE = "wizard-link.txt"
ON_SERVER_WAIT = 15 * 60.0  # the link's lifetime (wizard.server.TOKEN_TTL)
ON_SERVER_HINT = ("open the SelfMCP installer window from your own computer: on the "
                  "server run selfmcp-install resume; it prints an SSH tunnel command and "
                  "a link to open in your computer's browser")


def show_link(ctx: FlowContext, url: str, on_server: bool) -> bool:
    """Open ``url`` in this computer's browser, or (on the server itself) save it for
    ``start``/``resume`` to print. True when a browser was opened."""
    if on_server:
        ctx.host.write_private(ctx.home.root / LINK_FILE, (url + "\n").encode("utf-8"))
        return False
    return ctx.host.open_url(url)


class WizardUpPhase:
    """Open the one-time link in the browser and wait until it was loaded."""

    id: PhaseId = "wizard"

    def __init__(self, ctx: FlowContext, *, wait: float = OPEN_WAIT,
                 poll: float = 0.5, server_wait: float = ON_SERVER_WAIT) -> None:
        self.ctx, self.wait, self.poll = ctx, wait, poll
        self.server_wait = server_wait

    def check(self, state: InstallState) -> bool:
        return self.ctx.wizard_url is None  # no web wizard (e2e driver): nothing to open

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        mint, sessions = self.ctx.wizard_url, self.ctx.wizard_sessions
        assert mint is not None
        here = state.target.on_server
        while True:
            opened = show_link(self.ctx, mint(), here)
            ui.progress("installer window link ready (selfmcp-install resume prints it)"
                        if here else "installer window opened in your browser" if opened
                        else "could not open the browser by itself")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + (self.server_wait if here else self.wait)
            while loop.time() < deadline:
                if sessions is None or sessions() > 0:
                    return state
                await asyncio.sleep(self.poll)
            await ui.needs_user(ON_SERVER_HINT if here else OPEN_HINT)


def owner_api_for(ctx: FlowContext) -> Callable[[InstallState], OwnerSetupApi]:
    """The setup API of this install's server: ``ctx.extra["owner_api"]`` (tests, the
    e2e driver) or HTTP to the canonical URL with the in-memory setup token."""

    def make(state: InstallState) -> OwnerSetupApi:
        given = ctx.extra.get("owner_api")
        if given is not None:
            return given  # type: ignore[no-any-return]
        url = state.target.canonical_url
        if not url:
            raise PhaseFailed("the server address is not known yet (provisioning did not "
                              "record it)")
        if ctx.setup_token is None:
            raise PhaseFailed("no way to get the owner setup token from the server")
        cached = ctx.extra.get("_owner_api")
        factory = ctx.extra.get("http_client")  # test seam (the e2e's TLS + address map)
        if cached is None or cached.origin != HttpOwnerSetup(url, ctx.setup_token).origin:
            cached = HttpOwnerSetup(url, ctx.setup_token,
                                    client=factory() if callable(factory) else None)
            ctx.extra["_owner_api"] = cached
        return cached  # type: ignore[no-any-return]

    return make


def wizard_phases(ctx: FlowContext) -> list[Phase]:
    api = owner_api_for(ctx)
    return [
        WizardUpPhase(ctx),
        OwnerPhase(api, ctx.kit, checkpoint=lambda s: (
            ctx.checkpoint(s) if ctx.checkpoint is not None else None)),
        RecoveryKitPhase(api, ctx.kit, lambda: ctx.downloads,
                         ssh_key_path=lambda: ctx.ssh_key_path or default_key_path(ctx)),
    ]


def default_key_path(ctx: FlowContext) -> Path | None:
    try:
        return ctx.host.home() / ".ssh" / "selfmcp_ed25519"
    except Exception:
        return None
