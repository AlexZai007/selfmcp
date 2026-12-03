"""Leading the owner to setup from an AI client (ARCH §4.6 "From an AI client").

* Every client: an ``isError: false`` result with the setup link (``structuredContent.setup_url``).
* Clients that declared ``elicitation.url``: an ``InputRequiredResult`` with a URL-mode
  ``elicitation/create`` for the same page and a signed ``requestState`` (HMAC over call id,
  principal id, connection id, instance id, expiry 15 min). On retry the state must verify
  and belong to the same principal and connection (IMP-7); otherwise it is rejected.
* Guests never get a setup URL: they get "unavailable" (ADR 0020 #21).

The SDK spike (``tests/connectors/test_elicitation.py``) proves the round trip with the
``mcp`` 2.x client. Wiring this into ``mcp_front`` is WS-C6/WS1 work (see the README).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

import mcp_types as types

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.connectors import InstanceRecord
from selfmcp_core.contracts.tools import ToolResult
from selfmcp_server.connectors.states import NEEDS_OWNER, SERVING

STATE_TTL = timedelta(minutes=15)
INPUT_KEY = "selfmcp_setup"


class Signer(Protocol):
    """``auth.crypto.ServerKey`` satisfies it (HMAC-signed, not encrypted)."""

    def sign(self, payload: dict[str, Any]) -> str: ...
    def unsign(self, blob: str) -> dict[str, Any] | None: ...


class RequestStateRejected(ValueError):
    code = "request_state_rejected"


def setup_url(base_url: str, instance_id: str) -> str:
    return f"{base_url.rstrip('/')}/c/{instance_id}/setup"


def client_supports_url_elicitation(capabilities: Mapping[str, Any] | None) -> bool:
    el = (capabilities or {}).get("elicitation")
    return isinstance(el, Mapping) and "url" in el


@dataclass(frozen=True)
class RequestStateCodec:
    signer: Signer
    clock: Clock = system_clock

    def mint(self, *, call_id: str, principal: Principal, instance_id: str) -> str:
        exp = int((self.clock.now() + STATE_TTL).timestamp())
        return self.signer.sign({"k": "connector_setup", "call": call_id,
                                 "pid": principal.principal_id,
                                 "conn": str(principal.connection_id),
                                 "inst": instance_id, "exp": exp})

    def check(self, state: str, *, principal: Principal, instance_id: str) -> dict[str, Any]:
        data = self.signer.unsign(state) if state else None
        if not data or data.get("k") != "connector_setup":
            raise RequestStateRejected("requestState is not ours")
        if int(data.get("exp", 0)) < int(self.clock.now().timestamp()):
            raise RequestStateRejected("requestState expired")
        if data.get("pid") != principal.principal_id \
                or data.get("conn") != str(principal.connection_id):
            raise RequestStateRejected("requestState belongs to another principal")
        if data.get("inst") != instance_id:
            raise RequestStateRejected("requestState is for another connector")
        return data


def unavailable_result(inst: InstanceRecord) -> ToolResult:
    return ToolResult.text(f"{inst.title} is unavailable right now.", structured={
        "status": "unavailable", "instance": inst.id}, is_error=True)


def held_result(inst: InstanceRecord) -> ToolResult:
    """Owner view of an instance whose installed artifact waits for update approval."""
    return ToolResult.text(f"{inst.title} is unavailable: an update waits for the owner's "
                           "approval.", structured={"status": "update_pending",
                                                    "instance": inst.id}, is_error=True)


def setup_link_result(inst: InstanceRecord, base_url: str) -> ToolResult:
    url = setup_url(base_url, inst.id)
    return ToolResult.text(
        f"{inst.title} needs setup by the owner. Ask the owner to finish setup at {url} "
        "and then try again.",
        structured={"status": "needs_setup", "instance": inst.id, "setup_url": url})


def input_required(inst: InstanceRecord, *, base_url: str, call_id: str,
                   principal: Principal, codec: RequestStateCodec) -> types.InputRequiredResult:
    url = setup_url(base_url, inst.id)
    req = types.ElicitRequest(params=types.ElicitRequestURLParams(
        message=f"{inst.title} needs setup by the owner. Open the page to finish it.",
        url=url))
    return types.InputRequiredResult(
        input_requests={INPUT_KEY: req},
        request_state=codec.mint(call_id=call_id, principal=principal, instance_id=inst.id))


Gate = ToolResult | types.InputRequiredResult | None


def gate_call(inst: InstanceRecord, *, principal: Principal, call_id: str, base_url: str,
              codec: RequestStateCodec, client_capabilities: Mapping[str, Any] | None,
              request_state: str | None = None, held: bool = False) -> Gate:
    """What the front returns for a call to ``inst``: None = go ahead and call the tool.

    A retry carrying a ``requestState`` must verify for this principal + connection even
    when setup is already finished (a foreign state is always an error, IMP-7).
    ``held`` = ``await registry.hold(inst.id) is not None``: an instance holding an
    unapproved artifact never gets a setup link (ARCH §4.4).
    """
    if request_state is not None:
        try:
            codec.check(request_state, principal=principal, instance_id=inst.id)
        except RequestStateRejected as exc:
            return ToolResult.text(f"Rejected: {exc}.", structured={
                "error": {"code": RequestStateRejected.code, "message": str(exc)}},
                is_error=True)
    if inst.state in SERVING:
        return None
    if not principal.is_owner:
        return unavailable_result(inst)
    if held:
        return held_result(inst)
    if inst.state not in NEEDS_OWNER and inst.state != "error":
        return unavailable_result(inst)
    if request_state is None and client_supports_url_elicitation(client_capabilities):
        return input_required(inst, base_url=base_url, call_id=call_id, principal=principal,
                              codec=codec)
    return setup_link_result(inst, base_url)
