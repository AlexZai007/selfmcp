"""Dispatching calls to upstreams (PLAN M1 Interfaces)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import UUID

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.tools import ToolProvider, ToolResult
from selfmcp_core.contracts.types import CallStatus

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

    # ADR 0004: who + which device + which client, each as its own field.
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


class Dispatcher(Protocol):
    async def dispatch(self, exposed_name: str, args: dict[str, Any],
                       ctx: CallContext) -> CallOutcome: ...
    async def job_status(self, job_id: str, principal: Principal) -> CallOutcome: ...
    async def draft_status(self, draft_id: str, principal: Principal) -> CallOutcome: ...


@dataclass
class UpstreamHealth:
    upstream_id: str
    namespace: str
    kind: Literal["builtin", "remote", "runner"]
    state: Literal["ok", "degraded", "down", "disabled"]
    tools: int = 0
    last_error: str | None = None  # always scrubbed


class UpstreamRegistry(Protocol):
    async def add_remote(self, namespace: str, url: str,
                         headers_secret_refs: dict[str, str]) -> str: ...
    def providers(self) -> list[ToolProvider]: ...
    async def health(self) -> list[UpstreamHealth]: ...
