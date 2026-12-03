"""ORM models. Import this package to populate ``Base.metadata`` with every table."""

from selfmcp_core.db.models.auth import (
    AuthCode,
    AuthEvent,
    ClientConnection,
    OAuthClient,
    Owner,
    Token,
)
from selfmcp_core.db.models.base import Base
from selfmcp_core.db.models.calllog import ToolCall
from selfmcp_core.db.models.catalog import CatalogState, ToolCatalog, Upstream
from selfmcp_core.db.models.connectors import (
    Connector,
    ConnectorAudit,
    ConnectorEventRow,
    ConnectorSource,
    ConnectorUpdate,
    NotificationRuleRow,
)
from selfmcp_core.db.models.devices import Device, DeviceFactRow
from selfmcp_core.db.models.gateway import Job, OutboxDraft
from selfmcp_core.db.models.notes import NoteChunk
from selfmcp_core.db.models.panel import (
    ApprovalRow,
    ConnectionNetwork,
    InboxItemRow,
    PanelSessionRow,
    PushSubscription,
    UpstreamOAuthState,
)
from selfmcp_core.db.models.settings import SettingRow
from selfmcp_core.db.models.vault import Passkey, VaultBlob, VaultItem, VaultMeta, VaultSlot

__all__ = [
    "ApprovalRow", "AuthCode", "AuthEvent", "Base", "CatalogState", "ClientConnection",
    "ConnectionNetwork", "Connector", "ConnectorAudit", "ConnectorEventRow", "ConnectorSource",
    "ConnectorUpdate", "Device", "DeviceFactRow", "InboxItemRow", "Job", "NoteChunk",
    "NotificationRuleRow", "OAuthClient", "OutboxDraft", "Owner", "PanelSessionRow", "Passkey",
    "PushSubscription", "SettingRow", "Token", "ToolCall", "ToolCatalog", "Upstream",
    "UpstreamOAuthState", "VaultBlob", "VaultItem", "VaultMeta", "VaultSlot",
]
