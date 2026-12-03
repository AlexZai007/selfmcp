"""Owner panel sessions (ARCH §5.4, S15; ADR 0040).

A panel session is the ``__Host-`` cookie login of the owner; it carries the ``admin``
scope and nothing an MCP token can obtain. Dangerous actions need ``fresh_until`` in the
future (a passkey assertion made moments ago) or an ``ApprovalToken``. CSRF: every
state-changing request must carry a token derived from ``csrf_secret`` and pass the
``Origin`` + ``Sec-Fetch-Site`` check; the cookie alone never suffices.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID

SESSION_TTL = timedelta(hours=12)
FRESH_TTL = timedelta(minutes=5)
SESSION_COOKIE = "__Host-selfmcp"
LoginMethod = Literal["passkey", "password+totp", "password", "recovery"]


@dataclass(frozen=True)
class PanelSession:
    id_hash: bytes = field(repr=False)  # SHA-256 of the cookie value; the value is not stored
    owner_id: UUID
    method: LoginMethod
    created_at: datetime
    expires_at: datetime
    csrf_secret: bytes = field(repr=False)
    fresh_until: datetime | None = None
    last_seen_at: datetime | None = None
    ip: str | None = None
    user_agent: str | None = None
    revoked_at: datetime | None = None

    def live(self, now: datetime) -> bool:
        return self.revoked_at is None and now < self.expires_at

    def fresh(self, now: datetime) -> bool:
        return self.live(now) and self.fresh_until is not None and now < self.fresh_until

    @property
    def strong(self) -> bool:
        """Passkey login: the condition for the Full-assistant consent default (ADR 0021)."""
        return self.method == "passkey"


class PanelSessions(Protocol):
    async def create(self, owner_id: UUID, method: LoginMethod, *, ip: str | None = None,
                     user_agent: str | None = None) -> tuple[str, PanelSession]: ...
    async def get(self, cookie_value: str) -> PanelSession | None: ...  # None if not live
    async def mark_fresh(self, cookie_value: str) -> PanelSession | None: ...
    async def revoke(self, cookie_value: str) -> None: ...
    async def revoke_all(self, owner_id: UUID) -> int: ...  # "lost device"
