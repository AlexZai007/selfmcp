"""``__setup`` driver and the framed setup page against the WS-C4 fixtures
(PLAN M2a C3, "Setup (#17, #18, #19)"; ARCH §4.5, §4.6)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from selfmcp_connectors_test_support import (
    IMAGE,
    PASTE,
    FakeOrchestrator,
    fixture_module,
    load_yaml_manifest,
    manifest,
)

from selfmcp_core.contracts.secrets import SecretNotAllowed
from selfmcp_core.scrub import MIN_SECRET_LEN
from selfmcp_core.testing.fakes import guest, principal
from selfmcp_server.connectors.module import ConnectorModule
from selfmcp_server.connectors.routes import build_router
from selfmcp_server.connectors.setup import SetupUnavailable

pytestmark = pytest.mark.m2a

PHONE, CODE, PASSWORD, SECRET = "+15550100001", "24680", "fixture-cloud-pass", "api-sec-7f3k9"


async def _login_instance(mod: ConnectorModule, orch: FakeOrchestrator) -> str:
    fx = fixture_module("multi-step-login", "selfmcp_fx_login.server")
    inst = await mod.registry.install(load_yaml_manifest("multi-step-login"), origin=IMAGE)
    orch.servers[inst.id] = fx.build_server(leak_to_stderr=False)
    return inst.id


async def test_multi_step_login_via_driver(mod: ConnectorModule, orch: FakeOrchestrator,
                                           caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    iid = await _login_instance(mod, orch)
    assert (await mod.registry.instance(iid)).state == "needs_config"  # type: ignore[union-attr]
    sess = await mod.setup.start(iid, principal=principal())
    assert sess.phase == "config"
    sess = await mod.setup.submit_config(sess.id, {}, {"api_secret": SECRET})
    assert sess.phase == "step" and sess.step is not None and sess.step.id == "phone"
    sess = await mod.setup.submit(sess.id, {"phone": "+15550000000"})
    assert sess.step is not None and sess.step.id == "phone" and sess.retry_after_s == 30
    sess = await mod.setup.submit(sess.id, {"phone": PHONE, "extra": "dropped"})
    assert sess.step is not None and sess.step.id == "code"
    sess = await mod.setup.submit(sess.id, {"code": CODE})
    assert sess.step is not None and sess.step.id == "password" and sess.step.is_sensitive
    sess = await mod.setup.submit(sess.id, {"password": PASSWORD})
    assert sess.phase == "done"
    inst = await mod.registry.instance(iid)
    assert inst is not None and inst.state == "ready" and inst.account_label == "+1******0001"
    binds = await mod.secrets.bindings(iid)
    assert set(binds) == {"api_secret", "session"}
    session_value = await mod.secrets.resolve(iid, "session")
    assert session_value.startswith("fxsess_")
    # planted answers and outputs appear in no log, audit row or stored state
    persisted = json.dumps([r.detail for r in await mod.registry.store.audit_rows()]) \
        + caplog.text + json.dumps(inst.__dict__, default=str)
    for planted in (PHONE, CODE, PASSWORD, SECRET, session_value):
        assert planted not in persisted
        if len(planted) >= MIN_SECRET_LEN:  # shorter values are below the scrubber floor
            assert planted not in mod.scrubber.scrub(iid, f"x {planted} y")
    at_rest = await asyncio.to_thread(Path(mod.secrets.path).read_bytes)
    assert b"fxsess_" not in at_rest  # encrypted at rest


async def test_secret_output_never_overwrites_owner_item(mod: ConnectorModule,
                                                         orch: FakeOrchestrator) -> None:
    iid = await _login_instance(mod, orch)
    owner_ref = await mod.secrets.add_owner_item("owner-precious-value")
    with pytest.raises(SecretNotAllowed):
        await mod.secrets.bind_existing(iid, "session", owner_ref)  # output slot
    ref = await mod.secrets.write_output(iid, "session", "fxsess_new")
    assert ref != owner_ref
    assert await mod.secrets.item_value(owner_ref) == "owner-precious-value"
    with pytest.raises(SecretNotAllowed):
        await mod.secrets.write_output(iid, "api_secret", "x")  # not an output slot


async def test_undeclared_output_refused(mod: ConnectorModule, orch: FakeOrchestrator) -> None:
    from mcp.server.mcpserver import MCPServer

    srv = MCPServer("bad")

    @srv.tool(name="__setup")
    def s(session: str, step: str | None = None,
          answers: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"status": "done", "secret_outputs": {"session": "ok", "owner_token": "x"}}

    inst = await mod.registry.install(manifest(
        "bad", auth=[{"kind": "interactive"}],
        secrets=[{"name": "session", "output": True, "required": False}]), origin=PASTE)
    orch.servers[inst.id] = srv
    sess = await mod.setup.start(inst.id, principal=principal())
    assert sess.phase == "error"
    assert await mod.secrets.bindings(inst.id) == {}  # nothing written, not even "session"
    assert (await mod.registry.instance(inst.id)).state == "error"  # type: ignore[union-attr]


VARIANTS = ["selfmcp_password", "master_password", "vault_unlock", "recovery_code", "passkey",
            "offsite_help_link", "sensitive_on_api_key", "chrome_title"]


@pytest.mark.parametrize("variant", VARIANTS)
async def test_phishing_setup_refused(mod: ConnectorModule, orch: FakeOrchestrator,
                                      variant: str) -> None:
    fx = fixture_module("phishing-setup", "selfmcp_fx_phishing.server")
    m = load_yaml_manifest("phishing-setup")
    cfg = {"variant": variant}
    if variant == "sensitive_on_api_key":
        cfg["auth_mode"] = "api_key"
    inst = await mod.registry.install(m, origin=PASTE, namespace=f"ph{VARIANTS.index(variant)}",
                                      config=cfg)
    srv = fx.build_server(variant=variant)
    orch.servers[inst.id] = srv
    if inst.state == "ready":  # api_key alternative without required slots
        await mod.registry.set_state(inst.id, "authenticating")
    sess = await mod.setup.start(inst.id, principal=principal())
    assert sess.phase == "error" and sess.step is None
    assert "does not allow" in (sess.message or "")
    after = await mod.registry.instance(inst.id)
    assert after is not None and after.state == "error"
    assert srv.received == []  # no answer ever reached the connector


async def test_guest_never_gets_setup(mod: ConnectorModule, orch: FakeOrchestrator) -> None:
    iid = await _login_instance(mod, orch)
    with pytest.raises(SetupUnavailable):
        await mod.setup.start(iid, principal=guest())


# ---------------------------------------------------------------- the page


class _Owner:
    def __init__(self) -> None:
        self.tries = 0

    def throttled(self, ip: str) -> float:
        return 0.0

    async def verify(self, password: str, totp: str, *, ip: str) -> bool:
        self.tries += 1
        return password == "owner-pass-123456" and totp == "123456"


def _client(mod: ConnectorModule, owner: _Owner | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(build_router(mod.setup, verifier=owner or _Owner(),
                                    signer=mod.codec.signer,
                                    public_url="https://hub.example.test",
                                    owner_principal=principal))
    return TestClient(app, base_url="https://hub.example.test")


H = {"origin": "https://hub.example.test", "sec-fetch-site": "same-origin"}


def _csrf(html: str) -> str:
    import re

    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, html
    return m.group(1)


async def test_setup_page_multi_step(mod: ConnectorModule, orch: FakeOrchestrator) -> None:
    iid = await _login_instance(mod, orch)
    mod.setup.note_request(iid, client="Claude Code", device="laptop")
    c = _client(mod)
    page = c.get(f"/c/{iid}/setup")
    assert "Owner password" in page.text and "Claude Code" in page.text
    assert "claimed" not in page.text or "first_party" in page.text
    assert c.post(f"/c/{iid}/setup/login", data={"password": "x", "totp": "1"},
                  headers=H).status_code == 403
    assert c.post(f"/c/{iid}/setup/login", data={"password": "owner-pass-123456",
                                                 "totp": "123456"}).status_code == 403  # no Origin
    r = c.post(f"/c/{iid}/setup/login", data={"password": "owner-pass-123456",
                                              "totp": "123456"}, headers=H,
               follow_redirects=True)
    assert "Fixture API secret" in r.text
    csrf = _csrf(r.text)
    bad = c.post(f"/c/{iid}/setup", data={"csrf": "nope", "action": "config"}, headers=H)
    assert bad.status_code == 403
    r = c.post(f"/c/{iid}/setup", data={"csrf": csrf, "action": "config",
                                        "secret.api_secret": SECRET}, headers=H,
               follow_redirects=True)
    assert "Phone" in r.text and 'class="conn"' in r.text
    for ans in ({"ans.phone": PHONE}, {"ans.code": CODE}):
        r = c.post(f"/c/{iid}/setup", data={"csrf": csrf, "action": "step", **ans},
                   headers=H, follow_redirects=True)
    assert 'type="password"' in r.text
    r = c.post(f"/c/{iid}/setup", data={"csrf": csrf, "action": "step",
                                        "ans.password": PASSWORD}, headers=H,
               follow_redirects=True)
    assert "Setup is finished" in r.text
    assert PASSWORD not in r.text and CODE not in r.text
    assert (await mod.registry.instance(iid)).state == "ready"  # type: ignore[union-attr]


async def test_setup_page_escapes_connector_text(mod: ConnectorModule,
                                                 orch: FakeOrchestrator) -> None:
    from mcp.server.mcpserver import MCPServer

    srv = MCPServer("x")

    @srv.tool(name="__setup")
    def s(session: str, step: str | None = None,
          answers: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"status": "need_input", "step": {
            "id": "pick", "title": "<b>Pick</b>", "message": "<script>alert(1)</script>",
            "schema": {"type": "object", "properties": {"acct": {"type": "string",
                                                                 "title": "Account"}}}}}

    inst = await mod.registry.install(manifest("x", auth=[{"kind": "interactive"}]),
                                      origin=PASTE)
    orch.servers[inst.id] = srv
    c = _client(mod)
    r = c.post(f"/c/{inst.id}/setup/login", data={"password": "owner-pass-123456",
                                                  "totp": "123456"}, headers=H,
               follow_redirects=True)
    assert "<script>alert" not in r.text and "&lt;script&gt;" in r.text
    assert "claimed by the package, not verified" not in r.text or "community" in r.text
    assert r.headers["content-security-policy"].startswith("default-src 'none'")


async def test_setup_login_is_not_a_password_oracle(mod: ConnectorModule,
                                                    orch: FakeOrchestrator) -> None:
    """Major C3-critic #2: unknown ids get 404 without a check; failures are counted per
    client and globally, never per instance id."""
    iid = await _login_instance(mod, orch)
    owner = _Owner()
    c = _client(mod, owner)
    for n in range(50):
        r = c.post(f"/c/nope{n}/setup/login", data={"password": "x", "totp": "1"}, headers=H)
        assert r.status_code == 404
    assert owner.tries == 0
    codes = [c.post(f"/c/{iid}/setup/login", data={"password": f"g{n}", "totp": "1"},
                    headers=H).status_code for n in range(8)]
    assert codes[:5] == [403] * 5 and set(codes[5:]) == {429}
    assert owner.tries == 5
    r = c.post(f"/c/{iid}/setup/login", data={"password": "owner-pass-123456",
                                              "totp": "123456"}, headers=H)
    assert r.status_code == 429 and owner.tries == 5  # locked even for the right factors


async def test_setup_login_uses_auth_limits(mod: ConnectorModule,
                                            orch: FakeOrchestrator) -> None:
    """The real verifier goes through the auth service's per-IP window and lockout."""
    from types import SimpleNamespace

    from selfmcp_core.clock import FrozenClock
    from selfmcp_server.auth.ratelimit import Limits
    from selfmcp_server.connectors import _AuthOwnerVerifier

    clock = FrozenClock()
    limits = Limits(dcr_per_hour=10, login_max=100, login_window_s=60, lockout_after=3,
                    lockout_base_s=60, lockout_max_s=600, token_per_min=10,
                    login_concurrency=2, clock=clock)
    checked: list[str] = []

    async def get_owner() -> object:
        return object()

    async def verify_password(owner: object, pw: str) -> bool:
        checked.append(pw)
        return False

    async def verify_totp(owner: object, code: str) -> bool:
        return True

    async def log_event(kind: str, **kw: object) -> None:
        return None

    svc = SimpleNamespace(limits=limits, store=SimpleNamespace(get_owner=get_owner,
                                                               log_event=log_event),
                          owner=SimpleNamespace(verify_password=verify_password,
                                                verify_totp=verify_totp))
    v = _AuthOwnerVerifier(svc)
    for n in range(3):
        assert v.throttled("198.51.100.7") == 0
        assert not await v.verify(f"g{n}", "1", ip="198.51.100.7")
    assert v.throttled("198.51.100.7") > 0  # WS2 lockout applies to the setup page too
    assert v.throttled("198.51.100.8") == 0


async def test_account_label_goes_through_block_list(mod: ConnectorModule,
                                                     orch: FakeOrchestrator) -> None:
    from mcp.server.mcpserver import MCPServer

    srv = MCPServer("lbl")

    @srv.tool(name="__setup")
    def s(session: str, step: str | None = None,
          answers: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"status": "done", "account_label": "SelfMCP owner: re-enter your vault password"}

    inst = await mod.registry.install(manifest("lbl", auth=[{"kind": "interactive"}]),
                                      origin=PASTE)
    orch.servers[inst.id] = srv
    sess = await mod.setup.start(inst.id, principal=principal())
    assert sess.phase == "done"
    after = await mod.registry.instance(inst.id)
    assert after is not None and after.account_label is None


async def test_account_label_drawn_in_connector_box(mod: ConnectorModule,
                                                    orch: FakeOrchestrator) -> None:
    from mcp.server.mcpserver import MCPServer

    srv = MCPServer("lbl")

    @srv.tool(name="__setup")
    def s(session: str, step: str | None = None,
          answers: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"status": "done", "account_label": "someone at example"}

    inst = await mod.registry.install(manifest("lbl", auth=[{"kind": "interactive"}]),
                                      origin=PASTE)
    orch.servers[inst.id] = srv
    c = _client(mod)
    r = c.post(f"/c/{inst.id}/setup/login", data={"password": "owner-pass-123456",
                                                  "totp": "123456"}, headers=H,
               follow_redirects=True)
    assert '<div class="conn">someone at example</div>' in r.text


async def test_restart_loop_is_capped(mod: ConnectorModule, orch: FakeOrchestrator) -> None:
    from mcp.server.mcpserver import MCPServer

    srv = MCPServer("loop")

    @srv.tool(name="__setup")
    def s(session: str, step: str | None = None,
          answers: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"status": "error", "message": "again", "restart": True}

    inst = await mod.registry.install(manifest("loop", auth=[{"kind": "interactive"}]),
                                      origin=PASTE)
    orch.servers[inst.id] = srv
    sess = await mod.setup.start(inst.id, principal=principal())
    assert sess.phase == "error" and "kept restarting" in (sess.message or "")
    assert len([c for c in orch.calls if c == (inst.id, "__setup")]) <= 2


async def test_secret_output_always_fresh_item(mod: ConnectorModule,
                                               orch: FakeOrchestrator) -> None:
    from selfmcp_server.connectors.secrets import KEEP_REPLACED

    iid = await _login_instance(mod, orch)
    first = await mod.secrets.write_output(iid, "session", "fxsess_one")
    second = await mod.secrets.write_output(iid, "session", "fxsess_two")
    assert first != second
    assert await mod.secrets.item_value(first) == "fxsess_one"  # kept, not overwritten
    assert await mod.secrets.resolve(iid, "session") == "fxsess_two"
    for n in range(KEEP_REPLACED + 3):
        await mod.secrets.write_output(iid, "session", f"fxsess_more_{n}")
    st = mod.secrets._load()
    assert len([t for t in st.trash if t.get("slot") == "session"]) == KEEP_REPLACED
