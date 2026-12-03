"""The ``connectors`` service slot: what the MCP front and tiering consume (F6, F12).

``ConnectorFront`` implements ``contracts.connectors.ConnectService`` (``connect``) and
``ColdStartHintSource`` (``cold_start_hints``) on top of one ``ConnectorModule``:

* ``connect(text)`` from a model: a name of an existing instance -> "connected" or its
  setup link; anything else -> offline inference on the **model channel** (secrets in the
  text are dropped, zero outbound requests) -> a review draft. Nothing is installed. The
  reply is core-templated and never repeats the pasted text.
* ``cold_start_hints()``: ``tool_hints.<tool>.cold_start_pin`` of every serving instance,
  with the connector's derived trust (tiering honours first_party/curated only).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.connectors import (
    ColdStartHint,
    ConnectorError,
    ConnectOutcome,
    QuotaExceeded,
    is_reserved_tool,
)
from selfmcp_core.contracts.types import InputChannel
from selfmcp_server.connectors.elicitation import setup_url
from selfmcp_server.connectors.states import NEEDS_OWNER, SERVING

if TYPE_CHECKING:
    from selfmcp_server.connectors.module import ConnectorModule

_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")

_OUTCOME_TEXT = {
    "device_capability": ("unsupported", "This is a program that runs on the owner's "
                          "computer, not on the server. It is added from that device."),
    "superseded": ("unsupported", "A built-in connector already covers this. Ask the owner "
                   "to connect that one instead."),
    "unsupported": ("unsupported", "SelfMCP cannot install this source yet. The owner can "
                    "add it by hand."),
    "rejected": ("refused", "This input was refused (for example a shell command or a "
                 "privileged container option)."),
}


# Detected kinds with their own wording, whatever the outcome (F-review #7: a DSN read as
# "a program on the owner's computer").
_DETECTED_TEXT = {
    "connection_string": ("unsupported", "This is the address of a database or service (a "
                          "connection string), not a connector, and nothing of it was kept. "
                          "The owner connects a connector for that service and enters the "
                          "address on its setup page."),
}


class ConnectorFront:
    def __init__(self, mod: ConnectorModule) -> None:
        self.mod = mod

    # ---- ConnectService
    async def connect(self, text: str, *, principal: Principal, reason: str | None,
                      channel: InputChannel) -> ConnectOutcome:
        if not principal.is_owner:
            return ConnectOutcome("refused", "connect is not available on this connection.")
        existing = await self._existing(text.strip())
        if existing is not None:
            return existing
        review = self.mod.review
        if review is None:
            return ConnectOutcome("unsupported", "Connecting new services is not enabled on "
                                  "this server.")
        try:
            drafts = await review.paste(text, channel=channel, principal=principal)
        except QuotaExceeded as exc:
            return ConnectOutcome("refused", str(exc))
        except ConnectorError:
            return ConnectOutcome("refused", "This input could not be turned into a draft.")
        made = [d for d in drafts if d.outcome == "draft"]
        if made:
            d = made[0]
            detected = _str(d.inference.get("detected_as"))
            more = f" ({len(made)} drafts)" if len(made) > 1 else ""
            return ConnectOutcome(
                "review", f"A connector draft{more} is waiting for the owner's review "
                f"(draft {d.id}). The owner reviews it with `selfmcp connector review "
                f"{d.id}`.", link=None, detected=detected)
        first = drafts[0] if drafts else None
        detected_as = _str(first.inference.get("detected_as")) if first else None
        kind, msg = _DETECTED_TEXT.get(detected_as or "") or _OUTCOME_TEXT.get(
            first.outcome if first else "unsupported", _OUTCOME_TEXT["unsupported"])
        return ConnectOutcome(kind, msg, detected=detected_as)  # type: ignore[arg-type]

    async def _existing(self, text: str) -> ConnectOutcome | None:
        if not _NAME.match(text):
            return None
        for inst in await self.mod.registry.instances():
            if inst.state == "removed" or text not in (inst.ns, inst.connector_id, inst.id):
                continue
            if inst.state in SERVING:
                return ConnectOutcome("connected", f"'{inst.ns}' is already connected. Use "
                                      f"search_tools(query=..., upstream=\"{inst.ns}\") to "
                                      "find its tools.", service=inst.ns)
            if inst.state in NEEDS_OWNER:
                return ConnectOutcome("setup", f"'{inst.ns}' needs setup by the owner.",
                                      link=setup_url(self.mod.base_url, inst.id),
                                      service=inst.ns)
            return ConnectOutcome("connected", f"'{inst.ns}' is installed but not available "
                                  f"right now ({inst.state}).", service=inst.ns)
        return None

    # ---- ColdStartHintSource
    async def cold_start_hints(self) -> Sequence[ColdStartHint]:
        out: list[ColdStartHint] = []
        reg = self.mod.registry
        for inst in await reg.instances():
            if inst.state not in SERVING:
                continue
            conn = await reg.connector(inst.connector_id)
            if conn is None:
                continue
            hints = conn.manifest_json.get("tool_hints") or {}
            if not isinstance(hints, dict):
                continue
            for tool, h in hints.items():
                if (isinstance(h, dict) and h.get("cold_start_pin") is True
                        and isinstance(tool, str) and not is_reserved_tool(tool)):
                    out.append(ColdStartHint(inst.id, tool, conn.trust))
        return out


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) and len(v) <= 40 else None


if TYPE_CHECKING:  # static conformance
    from typing import cast

    from selfmcp_core.contracts.connectors import ColdStartHintSource, ConnectService

    _c: ConnectService = cast(ConnectorFront, None)
    _h: ColdStartHintSource = cast(ConnectorFront, None)
