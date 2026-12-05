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
    # M3: the result may carry message-like or personal content (manifest hint, raise-only).
    # Needs ``msg:read`` and taints the session (ARCH §4.10, §5.3).
    sensitive_output: bool = False


@dataclass(frozen=True)
class InputRequest:
    """A question for the human at the calling client (M3, carried from ADR 0039).

    A provider returns it in ``ToolResult.input_required`` instead of content; the front
    turns it into the era's elicitation (``InputRequiredResult`` / ``elicitation/create``)
    only when the relay policy allows (``first_party``/``curated`` + owner toggle), else the
    question stays in the Inbox. The retried call carries the answer in
    ``CallContext.input_response`` with the same ``request_state``.
    """

    mode: Literal["form", "url"]
    message: str  # scrubbed; framed by core with the instance title
    request_state: str  # signed by core, binds the question to call + principal
    schema: dict[str, Any] | None = None  # form mode
    url: str | None = None  # URL mode (core page only)
    inbox_item: str | None = None  # the Inbox item this question is also filed as


@dataclass(frozen=True)
class InputResponse:
    request_state: str
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, Any] | None = field(default=None, repr=False)


@dataclass
class ToolResult:
    content: list[dict[str, Any]]  # MCP content blocks
    structured: dict[str, Any] | None = None
    is_error: bool = False
    # M3: set instead of a final result when the call waits for the human (see InputRequest).
    input_required: InputRequest | None = None
    # ADR 0096: a vault value the owner let their AI see (vault builtin only). The
    # dispatcher returns its content unscrubbed; the call log never stores content.
    revealed: bool = field(default=False, repr=False)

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
    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        """M3: may return ``ToolResult(input_required=...)``; the answer comes back on the
        retried call as ``ctx.input_response`` (ADR 0040 #7)."""
        ...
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
