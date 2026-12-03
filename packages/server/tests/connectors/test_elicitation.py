"""URL elicitation through ``InputRequiredResult`` with the ``mcp`` SDK client (SDK spike,
PLAN M2a WS-C3) and signed ``requestState`` binding (IMP-7, ARCH §4.6)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import mcp_types as types
import pytest
from mcp import Client
from mcp.server.mcpserver import Context, MCPServer
from selfmcp_connectors_test_support import PASTE, manifest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.testing.fakes import guest, principal
from selfmcp_server.connectors.elicitation import (
    INPUT_KEY,
    RequestStateRejected,
    client_supports_url_elicitation,
    gate_call,
)
from selfmcp_server.connectors.module import ConnectorModule

pytestmark = pytest.mark.m2a

OWNER = principal(connection_id=uuid.uuid4())


async def _needs_setup(mod: ConnectorModule) -> Any:
    return await mod.registry.install(manifest("mail", secrets=[{"name": "app_password"}]),
                                      origin=PASTE)


async def test_sdk_client_url_elicitation_round_trip(mod: ConnectorModule) -> None:
    """The SDK client sees a URL-mode elicitation for the setup page; on retry the signed
    ``requestState`` verifies for the same principal and the call goes through."""
    inst = await _needs_setup(mod)
    srv = MCPServer("front-spike")
    seen_states: list[str | None] = []

    @srv.tool()
    async def mail_search(query: str, ctx: Context) -> Any:
        caps = ctx.client_capabilities
        state = ctx.request_state
        seen_states.append(state)
        cur = await mod.registry.instance(inst.id)
        gate = gate_call(cur, principal=OWNER, call_id="c1", base_url=mod.base_url,
                         codec=mod.codec,
                         client_capabilities=caps.model_dump(exclude_none=True) if caps else None,
                         request_state=state)
        if isinstance(gate, types.InputRequiredResult):
            return gate
        if gate is not None:
            return gate.content[0]["text"]
        return f"results for {query}"

    urls: list[str] = []

    async def on_elicit(context: Any, params: Any) -> types.ElicitResult:
        assert params.mode == "url"
        urls.append(params.url)
        await mod.secrets.bind_input(inst.id, "app_password", "app-pass-123456")
        await mod.registry.mark_configured(inst.id)  # owner finished setup on the page
        return types.ElicitResult(action="accept")

    async with Client(srv, elicitation_callback=on_elicit) as c:
        r = await c.call_tool("mail_search", {"query": "invoices"})
    assert urls == [f"https://hub.example.test/c/{inst.id}/setup"]
    assert r.content[0].text == "results for invoices"  # type: ignore[union-attr]
    assert seen_states[0] is None and seen_states[1] is not None


async def test_client_without_url_elicitation_gets_link(mod: ConnectorModule) -> None:
    inst = await _needs_setup(mod)
    g = gate_call(inst, principal=OWNER, call_id="c1", base_url=mod.base_url,
                  codec=mod.codec, client_capabilities={"elicitation": {"form": {}}})
    assert g is not None and not isinstance(g, types.InputRequiredResult)
    assert not g.is_error and g.structured["setup_url"].endswith("/setup")  # type: ignore[index]
    assert not client_supports_url_elicitation(None)


async def test_url_elicitation_shape(mod: ConnectorModule) -> None:
    inst = await _needs_setup(mod)
    g = gate_call(inst, principal=OWNER, call_id="c1", base_url=mod.base_url,
                  codec=mod.codec, client_capabilities={"elicitation": {"url": {}}})
    assert isinstance(g, types.InputRequiredResult) and g.request_state
    req = g.input_requests[INPUT_KEY]  # type: ignore[index]
    assert req.params.mode == "url"  # type: ignore[union-attr]


async def test_request_state_from_other_principal_rejected(mod: ConnectorModule) -> None:
    """IMP-7: a ``requestState`` minted for one principal/connection is refused for any
    other, including a guest and the owner on another connection."""
    inst = await _needs_setup(mod)
    state = mod.codec.mint(call_id="c1", principal=OWNER, instance_id=inst.id)
    mod.codec.check(state, principal=OWNER, instance_id=inst.id)
    others = [principal(connection_id=uuid.uuid4()),
              guest(connection_id=OWNER.connection_id)]
    for other in others:
        with pytest.raises(RequestStateRejected):
            mod.codec.check(state, principal=other, instance_id=inst.id)
        g = gate_call(inst, principal=other, call_id="c2", base_url=mod.base_url,
                      codec=mod.codec, client_capabilities=None, request_state=state)
        assert g is not None and g.is_error  # type: ignore[union-attr]
    with pytest.raises(RequestStateRejected):
        mod.codec.check(state, principal=OWNER, instance_id="u_other")
    with pytest.raises(RequestStateRejected):
        mod.codec.check(state + "x", principal=OWNER, instance_id=inst.id)


async def test_request_state_expires(mod: ConnectorModule, clock: FrozenClock) -> None:
    inst = await _needs_setup(mod)
    state = mod.codec.mint(call_id="c1", principal=OWNER, instance_id=inst.id)
    clock.advance(timedelta(minutes=16))
    with pytest.raises(RequestStateRejected, match="expired"):
        mod.codec.check(state, principal=OWNER, instance_id=inst.id)


async def test_guest_gets_unavailable_never_a_url(mod: ConnectorModule) -> None:
    inst = await _needs_setup(mod)
    g = gate_call(inst, principal=guest(), call_id="c1", base_url=mod.base_url,
                  codec=mod.codec, client_capabilities={"elicitation": {"url": {}}})
    assert g is not None and not isinstance(g, types.InputRequiredResult)
    assert g.is_error and "setup" not in str(g.structured) and "http" not in str(g.content)
