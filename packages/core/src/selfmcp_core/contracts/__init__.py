"""Protocols and dataclasses shared by modules: the parallel-build seam (PLAN M1 Interfaces).

Changing anything here is a WS0 change; request it in your PR description.
"""

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.calllog import CallLog, CallRecord
from selfmcp_core.contracts.catalog import (
    CatalogDiff,
    CatalogEntry,
    CatalogStore,
    EntryStatus,
    PinChange,
    Resolution,
    SearchHit,
    TieringEngine,
    ToolView,
)
from selfmcp_core.contracts.dispatch import (
    CallContext,
    CallOutcome,
    Dispatcher,
    Tier,
    UpstreamHealth,
    UpstreamRegistry,
    Via,
)
from selfmcp_core.contracts.events import EventBus
from selfmcp_core.contracts.outbox import Approval, Draft, DraftStatus, Outbox
from selfmcp_core.contracts.profile import ProfileSource
from selfmcp_core.contracts.secrets import (
    SecretError,
    SecretNotAllowed,
    SecretNotFound,
    SecretResolver,
    VaultLocked,
)
from selfmcp_core.contracts.tools import ToolCallError, ToolDef, ToolProvider, ToolResult
from selfmcp_core.contracts.types import CallStatus, ClientFamily, Effect, EventTopic, Mode

__all__ = [
    "Approval", "CallContext", "CallLog", "CallOutcome", "CallRecord", "CallStatus",
    "CatalogDiff", "CatalogEntry", "CatalogStore", "ClientFamily", "Dispatcher", "Draft",
    "DraftStatus", "Effect", "EntryStatus", "EventBus", "EventTopic", "Mode", "Outbox",
    "PinChange", "Principal", "ProfileSource", "Resolution", "SearchHit", "SecretError",
    "SecretNotAllowed", "SecretNotFound", "SecretResolver", "Tier", "TieringEngine",
    "ToolCallError", "ToolDef", "ToolProvider", "ToolResult", "ToolView", "UpstreamHealth",
    "UpstreamRegistry", "VaultLocked", "Via",
]
