"""``ConnectorToolProvider`` for one instance (ARCH §4.2a, §4.6, §4.10; ADR 0020 #3/#21/#40).

Wraps the transport provider of an instance (WS-C2 runner client or a remote MCP client)
and adds what the lifecycle owns:

* reserved ``__*`` tools are never listed and never callable by a client;
* effects come from the approved manifest only when trust or the owner allows it
  (everything else stays ``send``); hints (``long_running``, ``secret_args``) likewise;
* a call to an instance that is not serving returns the setup link to the owner and
  "unavailable" to anyone else (guests never get a setup URL).
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal, cast

from selfmcp_core.contracts.connectors import ConnectorRecord, InstanceRecord, is_reserved_tool
from selfmcp_core.contracts.dispatch import CallContext
from selfmcp_core.contracts.tools import (
    ToolDef,
    ToolProvider,
    ToolResult,
    ToolsChangedCallback,
)
from selfmcp_core.contracts.types import Effect, SourceKind, Trust
from selfmcp_server.connectors.elicitation import (
    held_result,
    setup_link_result,
    unavailable_result,
)
from selfmcp_server.connectors.registry import ConnectorService
from selfmcp_server.connectors.states import SERVING


def effect_for(tool: str, effects: Mapping[str, list[str]]) -> Effect:
    """Most dangerous matching class wins; unlisted = ``send`` (ARCH §4.10)."""
    for eff in ("send", "write", "read"):
        if any(fnmatch.fnmatchcase(tool, g) for g in effects.get(eff, [])):
            return eff  # type: ignore[return-value]
    return "send"


class ConnectorInstanceProvider:
    """One instance as a ``ConnectorToolProvider``. ``refresh()`` re-reads the records
    after a state change or an approved update."""

    kind: Literal["connector"] = "connector"

    def __init__(self, registry: ConnectorService, inst: InstanceRecord,
                 conn: ConnectorRecord, inner: ToolProvider, *, base_url: str,
                 relay: Callable[[], Any] | None = None) -> None:
        self.registry = registry
        self.relay = relay  # -> gateway ``ElicitRelay`` or None (upstream questions)
        self.inner = inner
        self.base_url = base_url
        self._inst = inst
        self._conn = conn
        self.sync_error: str | None = None  # the hub's last failed tool listing

    # ---- ConnectorToolProvider members
    @property
    def id(self) -> str:
        return self._inst.id

    @property
    def namespace(self) -> str:
        return self._inst.ns

    @property
    def source_kind(self) -> SourceKind:
        return self._conn.source_kind

    @property
    def connector_id(self) -> str:
        return self._conn.id

    @property
    def trust(self) -> Trust:
        return self._conn.trust

    @property
    def title(self) -> str:
        return self._inst.title

    @property
    def egress(self) -> str:
        """Network access of the approved manifest (``none`` = no network); session taint
        holds calls to networked instances below ``curated``. Unknown reads as networked."""
        if self._conn.source_kind == "remote":
            return "remote"  # someone else's server: networked whatever the manifest says
        net = (self._conn.manifest_json or {}).get("network")
        mode = net.get("egress") if isinstance(net, Mapping) else None
        return mode if isinstance(mode, str) else ("none" if net is None else "unknown")

    async def health(self) -> tuple[str, str | None]:
        """(``UpstreamHealth.state``, reason) from the instance state (ADR 0095)."""
        from selfmcp_server.connectors.states import NEEDS_OWNER

        await self.refresh()
        st = self._inst.state
        if st in ("ready", "stopped", "running"):
            if self.sync_error:  # set by the hub: its tools could not be listed
                return "down", f"installed, {st}: listing its tools failed: {self.sync_error}"
            return "ok", None
        if st == "degraded":
            return "degraded", self._inst.last_error
        if st in NEEDS_OWNER:
            return "disabled", f"installed, {st}: needs setup by the owner."
        return "down", f"installed, {st}: {self._inst.last_error or 'not running'}"

    async def refresh(self) -> None:
        inst = await self.registry.instance(self._inst.id)
        conn = await self.registry.connector(self._conn.id)
        if inst is not None:
            self._inst = inst
        if conn is not None:
            self._conn = conn

    # ---- tools
    async def list_tools(self) -> list[ToolDef]:
        await self.refresh()  # setup may have finished since the last listing
        if self._inst.state not in SERVING:
            return []
        effects = await self.registry.effective_effects(self._conn.id)
        hints = await self.registry.effective_hints(self._conn.id)
        out: list[ToolDef] = []
        for t in await self.inner.list_tools():
            if is_reserved_tool(t.name):
                continue  # never catalogued (#40)
            h = hints.get(t.name, {})
            out.append(replace(
                t, effect=effect_for(t.name, effects),
                long_running=bool(h.get("long_running", False)),
                # raise-only hint, honoured at every trust level (ARCH §4.10): the tool
                # needs ``msg:read`` and its result taints the session
                sensitive_output=t.sensitive_output or h.get("sensitive_output") is True,
                secret_slots=tuple(str(p) for p in h.get("secret_args") or ())))
        return out

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        if is_reserved_tool(name):
            return ToolResult.text("unknown tool", structured={"error": {
                "code": "not_found", "message": "unknown tool"}}, is_error=True)
        await self.refresh()
        inst = self._inst
        if inst.state not in SERVING:
            if not ctx.principal.is_owner or inst.state == "removed":
                return unavailable_result(inst)
            if await self.registry.hold(inst.id) is not None:
                return held_result(inst)
            return setup_link_result(inst, self.base_url)
        relay = self.relay() if self.relay is not None else None
        if relay is None:
            return await self.inner.call(name, args, ctx)
        # Upstream-initiated questions go to the owner's Inbox, never to the model
        # (ARCH §4.6, ADR 0036). ``self`` is the instance view: id, title, derived trust.
        from selfmcp_server.gateway.elicit_relay import current_session

        if ctx.input_response is not None:
            # The retry of a question relayed to the calling client (ADR 0044): store the
            # owner's answer for this call; the session below hands it to the upstream.
            early = await self._accept_answer(relay, ctx)
            if early is not None:
                return early
        session = relay.session(self, name, args, ctx)
        token = current_session.set(session)
        try:
            result = await self.inner.call(name, args, ctx)
        except Exception:
            if not session.waiting:
                await session.settle()  # answers handed to a failed call wait for the retry
                raise
            # The upstream was told to wait for the owner and then failed (many treat
            # ``cancel`` as an error). The question is filed: the caller gets the Inbox
            # notice, not "the service failed" (ADR 0044).
            result = ToolResult.text("")
        except BaseException:
            await session.settle()
            raise
        finally:
            current_session.reset(token)
        return cast(ToolResult, await session.finish(result))

    async def _accept_answer(self, relay: Any, ctx: CallContext) -> ToolResult | None:
        """None = the answer is stored (or declined) and the upstream call goes ahead."""
        from selfmcp_server.gateway.elicit_relay import RelayError, waiting_notice

        resp = ctx.input_response
        assert resp is not None
        try:
            item = await relay.accept_response(resp, inst=self, principal=ctx.principal)
        except RelayError as exc:
            return ToolResult.text(f"Rejected: {exc}.", structured={"error": {
                "code": exc.code, "message": str(exc)}}, is_error=True)
        if resp.action == "cancel" and item.status == "pending":
            # No choice made at the client: the question keeps waiting in the Inbox and
            # the upstream is not called again just to hear the same question.
            return waiting_notice(self, [item.id])
        return None

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self.inner.on_tools_changed(cb)


if TYPE_CHECKING:  # static conformance (mypy)
    from selfmcp_core.contracts.tools import ConnectorToolProvider

    _p: ConnectorToolProvider = cast(ConnectorInstanceProvider, None)
