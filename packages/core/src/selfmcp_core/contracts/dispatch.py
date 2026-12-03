"""Dispatching calls to upstreams (PLAN M1 Interfaces)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import UUID

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.devices import DeviceView
from selfmcp_core.contracts.tools import InputResponse, ToolProvider, ToolResult
from selfmcp_core.contracts.types import AnyProviderKind, CallStatus

Via = Literal["direct", "call_tool", "direct_unlisted"]
Tier = Literal["pinned", "catalog", "service", "full"]


@dataclass
class CallContext:
    principal: Principal
    call_id: str
    protocol_version: str
    via: Via
    tier: Tier
    # Auto-fixes applied by the front's normalizer (WS1); the dispatcher logs them.
    normalize_fixes: list[str] = field(default_factory=list)
    # v3 (ARCH §5.5): snapshot of the credential's device record + facts for this call.
    # Hints only (IMP-3); None for legacy tokens ("device unknown").
    device: DeviceView | None = None
    # M3 (ADR 0040 #7): the client can be asked (declared elicitation), and the answer to a
    # previous ``ToolResult.input_required`` when this call is the retry.
    can_elicit: bool = False
    input_response: InputResponse | None = None

    # ADR 0004: who + which device + which client, each as its own field.
    @property
    def principal_id(self) -> str:
        return self.principal.principal_id

    @property
    def device_id(self) -> UUID | None:
        return self.principal.device_id

    @property
    def client_family(self) -> str:
        return self.principal.client_family


@dataclass
class CallOutcome:
    result: ToolResult
    status: CallStatus
    exposed_name: str
    upstream_id: str | None
    draft_id: str | None = None
    job_id: str | None = None
    note_commit: str | None = None
    normalize_fixes: list[str] = field(default_factory=list)
    # M3: the call left the connection tainted (untrusted / sensitive output was read).
    tainted: bool = False


class Dispatcher(Protocol):
    async def dispatch(self, exposed_name: str, args: dict[str, Any],
                       ctx: CallContext) -> CallOutcome: ...
    async def job_status(self, job_id: str, principal: Principal) -> CallOutcome: ...
    async def draft_status(self, draft_id: str, principal: Principal) -> CallOutcome: ...


@dataclass
class UpstreamHealth:
    upstream_id: str
    namespace: str
    kind: AnyProviderKind  # "remote"/"runner" until WS-C6 lands F7
    state: Literal["ok", "degraded", "down", "disabled"]
    tools: int = 0
    last_error: str | None = None  # always scrubbed


class UpstreamRegistry(Protocol):
    """M1 registry of live providers. From M2a, installs go through
    ``contracts.connectors.ConnectorRegistry.install``; ``add_remote`` stays as an alias that
    builds a remote manifest (fix F7)."""

    async def add_remote(self, namespace: str, url: str,
                         headers_secret_refs: dict[str, str]) -> str: ...
    def providers(self) -> list[ToolProvider]: ...
    async def health(self) -> list[UpstreamHealth]: ...
