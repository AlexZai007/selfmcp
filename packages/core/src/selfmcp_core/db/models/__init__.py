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
from selfmcp_core.db.models.catalog import (
    CatalogAnnotationRow,
    CatalogState,
    RegistryEntryRow,
    RegistrySnapshotRow,
    ToolCatalog,
    Upstream,
)
from selfmcp_core.db.models.connectors import (
    Connector,
    ConnectorAudit,
    ConnectorEventRow,
    ConnectorSource,
    ConnectorUpdate,
    NotificationRuleRow,
)
from selfmcp_core.db.models.content import (
    FileRow,
    OciRegistryAllow,
    ScaffoldProjectRow,
    ScaffoldTestRunRow,
)
from selfmcp_core.db.models.devices import Device, DeviceFactRow
from selfmcp_core.db.models.gateway import Job, OutboxDraft
from selfmcp_core.db.models.notes import NoteChunk
from selfmcp_core.db.models.ops import BackupRunRow, StatsReportRow, UpdateRunRow
from selfmcp_core.db.models.panel import (
    ApprovalRow,
    ConnectionNetwork,
    InboxItemRow,
    PanelSessionRow,
    PushSubscription,
    UpstreamOAuthState,
)
from selfmcp_core.db.models.settings import SettingRow
from selfmcp_core.db.models.spaces import (
    GuestLoginRow,
    GuestRow,
    GuestToken,
    NoteProvenanceRow,
    ShareLinkRow,
    SpaceItemRow,
    SpaceMessageRow,
    SpaceRow,
)
from selfmcp_core.db.models.vault import Passkey, VaultBlob, VaultItem, VaultMeta, VaultSlot

__all__ = [
    "ApprovalRow",
    "AuthCode",
    "AuthEvent",
    "BackupRunRow",
    "Base",
    "CatalogAnnotationRow",
    "CatalogState",
    "ClientConnection",
    "ConnectionNetwork",
    "Connector",
    "ConnectorAudit",
    "ConnectorEventRow",
    "ConnectorSource",
    "ConnectorUpdate",
    "Device",
    "DeviceFactRow",
    "FileRow",
    "GuestLoginRow",
    "GuestRow",
    "GuestToken",
    "InboxItemRow",
    "Job",
    "NoteChunk",
    "NoteProvenanceRow",
    "NotificationRuleRow",
    "OAuthClient",
    "OciRegistryAllow",
    "OutboxDraft",
    "Owner",
    "PanelSessionRow",
    "Passkey",
    "PushSubscription",
    "RegistryEntryRow",
    "RegistrySnapshotRow",
    "ScaffoldProjectRow",
    "ScaffoldTestRunRow",
    "SettingRow",
    "ShareLinkRow",
    "SpaceItemRow",
    "SpaceMessageRow",
    "SpaceRow",
    "StatsReportRow",
    "Token",
    "ToolCall",
    "ToolCatalog",
    "UpdateRunRow",
    "Upstream",
    "UpstreamOAuthState",
    "VaultBlob",
    "VaultItem",
    "VaultMeta",
    "VaultSlot",
]
