"""``register(ctx)``: the panel inside the real app factory, with the real auth service
behind the sign-in page and whatever else the context offers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from selfmcp_core.testing.m3_fakes import FakeApprovals, FakePanelSessions

from .conftest import csrf_of, flash_of

pytestmark = [pytest.mark.m3, pytest.mark.panel]
BASE = "http://localhost:8000"
ORIGIN_HEADERS = {"Origin": BASE, "Sec-Fetch-Site": "same-origin"}
WORDS = " ".join(["correct", "horse", "battery", "staple"])


class WallClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def make_app(tmp_path: Path, **panel_kw):
    from selfmcp_core.settings import Settings
    from selfmcp_server.app import create_app
    from selfmcp_server.auth import AuthConfig
    from selfmcp_server.auth import make_register as auth_register
    from selfmcp_server.auth.store import MemoryAuthStore
    from selfmcp_server.panel import PanelDeps, PanelSettings, make_register

    settings = Settings(env="test", use_fakes=True, log_json=False,
                        data_dir=tmp_path / "data", public_url=BASE)
    deps = PanelDeps(public_url=BASE, settings=PanelSettings(**panel_kw),
                     sessions=FakePanelSessions(), approvals=FakeApprovals())
    app = create_app(settings, modules=[
        auth_register(config=AuthConfig(argon2_memory_kib=1024, argon2_time_cost=1,
                                        store="memory"), store=MemoryAuthStore(),
                      clock=WallClock()),
        "selfmcp_server.modules.permissions", "selfmcp_server.devices",
        "selfmcp_server.connectors", make_register(deps=deps)])
    return app, deps


async def test_panel_in_the_app_with_real_owner_login(tmp_path: Path) -> None:
    app, deps = make_app(tmp_path)
    async with app.router.lifespan_context(app):  # startup fills late dependencies
        await _owner_flow(app, deps)
    # the VAPID key was created once, sealed, under the data dir
    assert (tmp_path / "data" / "panel" / "vapid.bin").is_file()


async def _owner_flow(app, deps) -> None:
    import pyotp

    from selfmcp_server.auth import get_service
    from selfmcp_server.panel import get_panel

    ctx = app.state.ctx
    assert get_panel(ctx).d is deps
    assert deps.login is not None and deps.connections is not None
    assert deps.connectors is not None and deps.devices is not None
    assert deps.activity is not None and deps.push is not None
    auth = get_service(ctx)
    _owner, uri = await auth.owner.bootstrap("owner", WORDS)
    code = pyotp.parse_uri(uri).now()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url=BASE) as c:
        assert (await c.get("/panel/")).headers["location"] == "/panel/login"
        r = await c.post("/panel/login", data={"password": "wrong", "totp": code},
                         headers=ORIGIN_HEADERS)
        assert r.status_code == 403
        r = await c.post("/panel/login", data={"password": WORDS, "totp": "000000"},
                         headers=ORIGIN_HEADERS)
        assert r.status_code == 403
        r = await c.post("/panel/login", data={"password": WORDS, "totp": code},
                         headers=ORIGIN_HEADERS)
        assert r.status_code == 303 and "selfmcp_panel=" in r.headers["set-cookie"]
        assert [e["ok"] for e in auth.store.events if e["kind"] == "login"] \
            == [False, False, True]
        home = await c.get("/panel/")
        assert home.status_code == 200
        token = csrf_of(home.text)
        for path in ("/panel/inbox", "/panel/mcp", "/panel/mcp/add", "/panel/vault",
                     "/panel/permissions", "/panel/activity",
                     "/panel/devices", "/panel/advanced/connections",
                     "/panel/advanced/analytics", "/panel/advanced/settings"):
            assert (await c.get(path)).status_code == 200, path
        # the same code cannot sign in twice (the step is spent)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=BASE) as other:
            r = await other.post("/panel/login", data={"password": WORDS, "totp": code},
                                 headers=ORIGIN_HEADERS)
            assert r.status_code == 403
        # a paste goes through the real connectors module
        r = await c.post("/panel/connect/paste", data={
            "csrf": token, "text": "npx -y @qzacme/notes-mcp"}, headers=ORIGIN_HEADERS)
        assert r.status_code == 303 and "/panel/connect/review/d_" in r.headers["location"]
        r = await c.post("/panel/advanced/connections/00000000-0000-0000-0000-000000000001"
                         "/revoke", data={"csrf": token}, headers=ORIGIN_HEADERS)
        assert flash_of(r) == "connection_gone"


async def test_panel_can_be_switched_off(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path, enabled=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url=BASE) as c:
        assert (await c.get("/panel/login")).status_code == 404


async def test_push_can_be_switched_off(tmp_path: Path) -> None:
    _, deps = make_app(tmp_path, push=False)
    assert deps.push is None and not (tmp_path / "data" / "panel").exists()


def test_passkeys_come_from_the_approvals_module_even_with_sessions_set(monkeypatch) -> None:
    """ADR 0095: deps with approvals and sessions already filled still get the passkeys
    (the Security screen said "not available" on a real server)."""
    from types import SimpleNamespace

    import selfmcp_server.modules.approvals as approvals
    from selfmcp_server.panel import PanelDeps, _from_modules

    pk = object()
    monkeypatch.setattr(approvals, "get_module", lambda ctx: SimpleNamespace(
        service=FakeApprovals(), sessions=FakePanelSessions(), passkeys=pk))
    d = PanelDeps(public_url=BASE, sessions=FakePanelSessions(), approvals=FakeApprovals())
    d.vault, d.taint = object(), object()  # only the approvals part runs
    _from_modules(SimpleNamespace(), d)  # type: ignore[arg-type]
    assert d.passkeys is pk
