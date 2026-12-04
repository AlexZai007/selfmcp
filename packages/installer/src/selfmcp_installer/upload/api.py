"""What phases 8, 9 and 12 need from the server beyond ``device.hub.HubApi`` (ADR 0067).

``InstallerApi`` is the whole installer-facing server surface: ``HubApi`` (devices,
tokens, vault, drafts, connections) plus content upload, the server manifest and the
backup check. Every call takes the ``OwnerSession`` from phase 5. The HTTP client and the
server routes do not exist yet (PLAN M5 Status, WS-SetupAPI): until they do, a real run
stops at phase 8 with a plain message, and the e2e drives these phases with
``selfmcp_installer.testing.FakeInstallerHub``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from selfmcp_installer.device.hub import HubApi, OwnerSession


@dataclass(frozen=True)
class BackupStatus:
    target: str | None  # "none", "s3", ... as chosen in phase 5; None = not configured
    verified_at: datetime | None  # last restic snapshot restored-and-checked off-box

    @property
    def verified(self) -> bool:
        return self.target not in (None, "none") and self.verified_at is not None


class ContentApi(Protocol):
    async def put_file(self, owner: OwnerSession, *, server_path: str,
                       data: bytes) -> str:
        """Store one note / skill / memory file (already redacted); return the SHA-256
        the server computed over what it stored."""
        ...

    async def put_document(self, owner: OwnerSession, *, title: str, filename: str,
                           data: bytes) -> str:
        """An identity-document image as a vault ``document`` item; return its ref."""
        ...

    async def manifest(self, owner: OwnerSession) -> Mapping[str, str]:
        """``server_path -> SHA-256`` of every file this install uploaded (phase 9)."""
        ...

    async def backup_status(self, owner: OwnerSession) -> BackupStatus:
        ...


class InstallerApi(HubApi, ContentApi, Protocol):
    """The full installer-facing API (one HTTP client will implement it)."""


OwnerSessionSource = Callable[[], Awaitable[OwnerSession]]
