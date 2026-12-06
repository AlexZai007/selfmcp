"""Phase 2 "wizard" and the owner-API wiring of ``wizard_phases``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from wizard_fakes import FakeOwnerApi, FakeRunner, mac_host, windows_host

from selfmcp_installer.contracts.phase import PhaseFailed, step
from selfmcp_installer.daemon import FlowContext, SelfmcpHome
from selfmcp_installer.testing import FakeWizard, new_state
from selfmcp_installer.wizard.owner_api import HttpOwnerSetup
from selfmcp_installer.wizard.phases import WizardUpPhase, owner_api_for, wizard_phases

pytestmark = pytest.mark.m5


def ctx(tmp_path: Path, host: Any = None, **kw: Any) -> FlowContext:
    host = host or mac_host(tmp_path)
    return FlowContext(host=host, home=SelfmcpHome.of(host), installer_version="0", **kw)


@pytest.mark.parametrize("make", [mac_host, windows_host])
async def test_opens_link_and_waits_for_the_browser(tmp_path: Path, make: Any) -> None:
    r = FakeRunner()
    sessions = [0]
    c = ctx(tmp_path, make(tmp_path, r), wizard_url=lambda: "http://127.0.0.1:9/tok",
            wizard_sessions=lambda: sessions[0])

    class Wiz(FakeWizard):
        async def needs_user(self, msg: str) -> None:
            self.needs.append(msg)
            sessions[0] = 1  # the owner ran resume and the window loaded

    wiz = Wiz()
    st = await step(WizardUpPhase(c, wait=0.05, poll=0.01), new_state(), wiz)
    assert st.phases["wizard"].status == "done"
    opened = [a for a, _ in r.calls]
    assert len(opened) == 2 and opened[0][-1] == "http://127.0.0.1:9/tok"
    assert wiz.needs and "selfmcp-install resume" in wiz.needs[0]


async def test_on_server_saves_the_link_instead_of_a_browser(tmp_path: Path) -> None:
    """ADR 0107: the server has no browser; the link goes to an owner-only file that
    start/resume print with the SSH tunnel command."""
    from selfmcp_installer.wizard.phases import LINK_FILE

    r = FakeRunner()
    sessions = [0]
    c = ctx(tmp_path, mac_host(tmp_path, r), wizard_url=lambda: "http://127.0.0.1:9/tok",
            wizard_sessions=lambda: sessions[0])
    c.home.root.mkdir(parents=True, exist_ok=True)
    state = new_state(host="127.0.0.1")
    state = state.touch(target=state.target.model_copy(update={
        "on_server": True, "public_ip": "203.0.113.10"}))

    class Wiz(FakeWizard):
        async def needs_user(self, msg: str) -> None:
            self.needs.append(msg)
            sessions[0] = 1

    wiz = Wiz()
    st = await step(WizardUpPhase(c, wait=9, server_wait=0.05, poll=0.01), state, wiz)
    assert st.phases["wizard"].status == "done"
    assert r.calls == []  # no browser was started
    link = c.home.root / LINK_FILE
    assert link.read_text().strip() == "http://127.0.0.1:9/tok"
    if os.name != "nt":  # on-server mode runs on the Linux VPS; Windows has no mode bits
        assert link.stat().st_mode & 0o777 == 0o600
    assert "SSH tunnel" in wiz.needs[0] and "from your own computer" in wiz.needs[0]


async def test_no_web_wizard_means_nothing_to_open(tmp_path: Path) -> None:
    assert WizardUpPhase(ctx(tmp_path)).check(new_state())


async def test_owner_api_from_context(tmp_path: Path) -> None:
    fake = FakeOwnerApi()
    c = ctx(tmp_path, extra={"owner_api": fake})
    assert owner_api_for(c)(new_state()) is fake
    c2 = ctx(tmp_path)
    with pytest.raises(PhaseFailed, match="not known"):
        owner_api_for(c2)(new_state())
    st = new_state().touch(target=new_state().target.model_copy(
        update={"canonical_url": "https://hub.example.test/mcp"}))
    with pytest.raises(PhaseFailed, match="setup token"):
        owner_api_for(c2)(st)

    async def tok() -> Any:
        raise AssertionError("not called before the first request")

    c2.setup_token = tok
    api = owner_api_for(c2)(st)
    assert isinstance(api, HttpOwnerSetup) and api.origin == "https://hub.example.test"
    assert owner_api_for(c2)(st) is api


def test_wizard_phases_ids(tmp_path: Path) -> None:
    assert [p.id for p in wizard_phases(ctx(tmp_path))] == ["wizard", "owner", "recovery_kit"]
