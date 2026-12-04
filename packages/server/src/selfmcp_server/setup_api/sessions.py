"""Installer owner sessions (ADR 0071, 0072).

``POST /setup/api/session`` checks the owner password **and** a fresh authenticator code
(the same bar as the panel sign-in, ARCH §5.4) and returns a random bearer value; only
its SHA-256 is kept, in this process (the app runs one web worker, ADR 0014). A restart
forgets every session: the installer then signs in again. A session lives at most
``SESSION_TTL``; ``DELETE /setup/api/session`` ends it early (the installer signs out
when the install is done).

Owner approval (ADR 0004 #3, ADR 0072) is per act, not a time window: each sign-in
carries one approval for each act the installer needs in one run (register one computer;
one helper token, one check token, one token per AI client). An act spends its approval
when it succeeds; a second act of the same kind needs a new sign-in with a new code.
Approvals also lapse ``APPROVAL_TTL`` after the sign-in, and are not honoured from
another client address than the one that signed in.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from selfmcp_core.clock import Clock, system_clock

SESSION_TTL = timedelta(hours=8)
APPROVAL_TTL = timedelta(hours=1)
MAX_SESSIONS = 16
PREFIX = "smcp_inst_"
Factor = Literal["totp", "passkey"]


@dataclass
class InstallerSession:
    id: str  # public id (not the bearer value)
    owner_id: UUID
    factor: Factor
    authenticated_at: datetime
    expires_at: datetime
    ip: str | None = field(default=None, repr=False)
    spent: set[str] = field(default_factory=set, repr=False)  # approvals already used
    pending: set[str] = field(default_factory=set, repr=False)  # approvals being used

    def live(self, now: datetime) -> bool:
        return now < self.expires_at

    def may_approve(self, now: datetime) -> bool:
        return self.live(now) and now - self.authenticated_at < APPROVAL_TTL

    def reserve(self, act: str) -> bool:
        """Take the approval for ``act`` (False when it is used or in use)."""
        if act in self.spent or act in self.pending:
            return False
        self.pending.add(act)
        return True

    def settle(self, act: str, *, done: bool) -> None:
        """``done``: the act happened, its approval is gone; else it is given back."""
        self.pending.discard(act)
        if done:
            self.spent.add(act)


def _h(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class InstallerSessions:
    def __init__(self, clock: Clock = system_clock) -> None:
        self.clock = clock
        self._rows: dict[str, InstallerSession] = {}

    def create(self, owner_id: UUID, factor: Factor, *,
               ip: str | None = None) -> tuple[str, InstallerSession]:
        now = self.clock.now()
        self._rows = {k: s for k, s in self._rows.items() if s.live(now)}
        while len(self._rows) >= MAX_SESSIONS:  # oldest first
            del self._rows[min(self._rows, key=lambda k: self._rows[k].authenticated_at)]
        raw = PREFIX + secrets.token_urlsafe(32)
        s = InstallerSession(id=secrets.token_hex(8), owner_id=owner_id, factor=factor,
                             authenticated_at=now, expires_at=now + SESSION_TTL, ip=ip)
        self._rows[_h(raw)] = s
        return raw, s

    def get(self, raw: str | None) -> InstallerSession | None:
        if not raw or not raw.startswith(PREFIX):
            return None
        s = self._rows.get(_h(raw))
        return s if s is not None and s.live(self.clock.now()) else None

    def revoke(self, raw: str | None) -> bool:
        if not raw or not raw.startswith(PREFIX):
            return False
        return self._rows.pop(_h(raw), None) is not None
