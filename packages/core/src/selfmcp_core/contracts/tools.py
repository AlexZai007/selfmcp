"""What a tool provider reports and returns (PLAN M1 Interfaces)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from selfmcp_core.contracts.types import AnyProviderKind, Effect, SourceKind, Trust

if TYPE_CHECKING:
    from selfmcp_core.contracts.dispatch import CallContext


@dataclass(frozen=True)
class ToolDef:
    name: str  # upstream-native
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any] | None = None
    effect: Effect | None = None  # declared by builtins / catalog YAML; None = unclassified
    secret_slots: tuple[str, ...] = ()  # JSON pointer paths
    long_running: bool = False


@dataclass
class ToolResult:
    content: list[dict[str, Any]]  # MCP content blocks
    structured: dict[str, Any] | None = None
    is_error: bool = False

    @classmethod
    def text(cls, text: str, *, structured: dict[str, Any] | None = None,
             is_error: bool = False) -> ToolResult:
        return cls(content=[{"type": "text", "text": text}], structured=structured,
                   is_error=is_error)


ToolsChangedCallback = Callable[[], Awaitable[None]]


@runtime_checkable
class ToolProvider(Protocol):
    """A source of tools. ``id`` is the upstream (= instance) id.

    v3 (fix F7): ``kind`` is ``builtin`` or ``connector``; the M1 values ``remote``/``runner``
    are still accepted until WS-C6 moves the gateway over. Read-only members, so an
    implementation may declare a narrower literal.
    """

    @property
    def id(self) -> str: ...
    @property
    def namespace(self) -> str: ...
    @property
    def kind(self) -> AnyProviderKind: ...

    async def list_tools(self) -> list[ToolDef]: ...
    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult: ...
    def on_tools_changed(self, cb: ToolsChangedCallback) -> None: ...


@runtime_checkable
class ConnectorToolProvider(ToolProvider, Protocol):
    """A provider backed by a connector instance (ARCH §4.2a)."""

    @property
    def kind(self) -> Literal["connector"]: ...
    @property
    def source_kind(self) -> SourceKind: ...
    @property
    def connector_id(self) -> str: ...
    @property
    def trust(self) -> Trust: ...
    @property
    def title(self) -> str: ...  # instance title, shown on search hits and drafts


@dataclass(frozen=True)
class ToolCallError:
    """Structured error code carried in ``ToolResult.structured["error"]``."""

    code: str  # e.g. secret_not_allowed, vault_locked, insufficient_scope, not_found
    message: str
    extra: dict[str, Any] = field(default_factory=dict)
