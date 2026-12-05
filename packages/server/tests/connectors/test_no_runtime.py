"""ADR 0095: a server without the connector runtime (no orchestrator) refuses package
sources up front, and an installed package instance is never "already connected"."""

from __future__ import annotations

from pathlib import Path

import pytest
from selfmcp_connectors_test_support import PASTE, FakeOrchestrator, make_module, manifest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.testing.fakes import principal
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.front import ConnectorFront
from selfmcp_server.connectors.module import real_infer, real_parse_manifest
from selfmcp_server.connectors.registry import NO_RUNTIME_TEXT, NoRuntime

pytestmark = pytest.mark.m2a

NPX = "npx -y @example/weather-mcp"
REMOTE = "https://mcp.example.com/mcp"


def _front(tmp_path: Path, key: ServerKey, clock: FrozenClock,
           orch: FakeOrchestrator | None, *, required: bool) -> ConnectorFront:
    return ConnectorFront(make_module(tmp_path, key, clock, orch, infer=real_infer(),
                                      parse_manifest=real_parse_manifest(),
                                      runtime_required=required))


async def test_package_paste_is_refused_without_a_runtime(tmp_path: Path, key: ServerKey,
                                                          clock: FrozenClock) -> None:
    front = _front(tmp_path, key, clock, None, required=True)
    out = await front.connect(NPX, principal=principal(), reason=None, channel="model")
    assert out.kind == "unsupported" and out.message == NO_RUNTIME_TEXT
    assert "remote URL MCPs still work" in out.message
    review = front.mod.review
    assert review is not None
    (d,) = await review.drafts.all()
    assert d.outcome == "no_runtime"  # never an approvable draft
    with pytest.raises(NoRuntime):
        await review.approve(d.id)
    # owner channel (panel paste) gets the same outcome
    (owner_d,) = await review.paste(NPX, channel="owner")
    assert owner_d.outcome == "no_runtime"
    # the registry itself refuses too (CLI installs, add_instance)
    with pytest.raises(NoRuntime):
        await front.mod.registry.install(manifest("pkg", source={"kind": "npm"}),
                                         origin=PASTE)
    assert await front.mod.registry.instances() == []


async def test_remote_url_still_works_without_a_runtime(tmp_path: Path, key: ServerKey,
                                                        clock: FrozenClock) -> None:
    front = _front(tmp_path, key, clock, None, required=True)
    out = await front.connect(REMOTE, principal=principal(), reason=None, channel="model")
    assert out.kind == "review" and out.detected == "remote"
    review = front.mod.review
    assert review is not None
    (d,) = await review.drafts.all()
    inst = await review.approve(d.id)
    assert inst.state in ("ready", "needs_config")


async def test_with_a_runtime_packages_are_drafts(tmp_path: Path, key: ServerKey,
                                                  clock: FrozenClock,
                                                  orch: FakeOrchestrator) -> None:
    front = _front(tmp_path, key, clock, orch, required=True)
    out = await front.connect(NPX, principal=principal(), reason=None, channel="model")
    assert out.kind == "review"
    (d,) = await front.mod.review.drafts.all()  # type: ignore[union-attr]
    # where the owner approves it: the panel's review screen
    assert out.link == f"https://hub.example.test/panel/connect/review/{d.id}"


async def test_installed_package_without_runtime_is_not_connected(
        tmp_path: Path, key: ServerKey, clock: FrozenClock) -> None:
    """The live bug: u_hetzner (npm, state ready, no orchestrator) answered "already
    connected" and status said "No service"."""
    front = _front(tmp_path, key, clock, None, required=False)  # installed before the fix
    inst = await front.mod.registry.install(manifest("hetzner", source={"kind": "npm"}),
                                            origin=PASTE)
    assert inst.state == "ready"
    for name in (inst.ns, inst.id, "hetzner"):
        out = await front.connect(name, principal=principal(), reason=None, channel="model")
        assert out.kind == "unsupported", out
        assert "installed but not running" in out.message
        assert NO_RUNTIME_TEXT in out.message and out.service == inst.ns
    (h,) = await front.instance_health(set())
    assert (h.upstream_id, h.namespace, h.state) == (inst.id, inst.ns, "down")
    assert h.last_error and "installed, ready" in h.last_error
    assert "turned off on this server" in h.last_error
    assert await front.instance_health({inst.id}) == []  # the gateway lists it already


async def test_instance_health_needs_setup_and_serving(tmp_path: Path, key: ServerKey,
                                                       clock: FrozenClock,
                                                       orch: FakeOrchestrator) -> None:
    front = _front(tmp_path, key, clock, orch, required=True)
    reg = front.mod.registry
    cfg = await reg.install(manifest("needs", source={"kind": "npm"}, secrets=[
        {"name": "token", "label": "API token", "required": True}]), origin=PASTE)
    ok = await reg.install(manifest("fine", source={"kind": "npm"}), origin=PASTE)
    assert cfg.state == "needs_config" and ok.state == "ready"
    health = {h.upstream_id: h for h in await front.instance_health(set())}
    assert health[cfg.id].state == "disabled"
    assert "needs setup by the owner" in (health[cfg.id].last_error or "")
    assert health[ok.id].state == "ok" and health[ok.id].last_error is None
    out = await front.connect(cfg.ns, principal=principal(), reason=None, channel="model")
    assert out.kind == "setup" and out.link and out.link.endswith(f"/c/{cfg.id}/setup")
    assert "installed but not running" in out.message
    out = await front.connect(ok.ns, principal=principal(), reason=None, channel="model")
    assert out.kind == "connected"


async def test_gateway_health_follows_the_instance_state(tmp_path: Path, key: ServerKey,
                                                         clock: FrozenClock,
                                                         orch: FakeOrchestrator) -> None:
    from selfmcp_server.connectors.provider import ConnectorInstanceProvider

    front = _front(tmp_path, key, clock, orch, required=True)
    reg = front.mod.registry
    inst = await reg.install(manifest("probe", source={"kind": "npm"}), origin=PASTE)
    conn = await reg.connector(inst.connector_id)
    assert conn is not None
    p = ConnectorInstanceProvider(reg, inst, conn, inner=None,  # type: ignore[arg-type]
                                  base_url="https://hub.example.test")
    assert await p.health() == ("ok", None)
    await reg.set_state(inst.id, "error", reason="start failed: boom")
    state, why = await p.health()
    assert state == "down" and why and "start failed: boom" in why
    p.sync_error = "RunnerError: bridge: connection refused"  # the hub's failed listing
    await reg.retry_install(inst.id)
    state, why = await p.health()
    assert state == "down" and why and "listing its tools failed" in why


async def test_added_while_packages_were_off_then_runtime_turned_on(
        tmp_path: Path, key: ServerKey, clock: FrozenClock, orch: FakeOrchestrator) -> None:
    """The live case after the full-profile install: u_hetzner was added with no runtime
    (never installed, no artifact pin). With the orchestrator on, connect and health say
    so and point at the setup page; "Install now" (retry_install) installs it."""
    from selfmcp_server.connectors.registry import NEVER_INSTALLED_TEXT

    front = _front(tmp_path, key, clock, None, required=False)
    reg = front.mod.registry
    inst = await reg.install(manifest("hetzner", source={"kind": "npm"}), origin=PASTE)
    reg.orchestrator = orch  # the server was upgraded to the full profile
    conn = await reg.connector(inst.connector_id)
    assert conn is not None and conn.artifact_digest is None and reg.never_installed(conn)
    out = await front.connect("hetzner", principal=principal(), reason=None,
                              channel="model")
    assert out.kind == "unsupported" and "never installed" in out.message
    assert out.link and out.link.endswith(f"/c/{inst.id}/setup")
    (h,) = await front.instance_health(set())
    assert h.state == "down" and NEVER_INSTALLED_TEXT.split(".")[0] in (h.last_error or "")
    done = await reg.retry_install(inst.id)
    conn = await reg.connector(inst.connector_id)
    assert done.state == "ready" and conn is not None and conn.artifact_digest == orch.digest
    assert not reg.never_installed(conn)
    out = await front.connect("hetzner", principal=principal(), reason=None,
                              channel="model")
    assert out.kind == "connected"
