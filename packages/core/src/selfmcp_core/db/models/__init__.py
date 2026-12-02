"""ORM models. Import this package to populate ``Base.metadata`` with every M1 table."""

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
from selfmcp_core.db.models.gateway import Job, OutboxDraft
from selfmcp_core.db.models.notes import NoteChunk
from selfmcp_core.db.models.settings import SettingRow

__all__ = [
    "AuthCode", "AuthEvent", "Base", "CatalogState", "ClientConnection", "Job", "NoteChunk",
    "OAuthClient", "OutboxDraft", "Owner", "SettingRow", "Token", "ToolCall", "ToolCatalog",
    "Upstream",
]
