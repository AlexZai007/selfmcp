"""The owner console's sign-in: password (Argon2id) + authenticator code, a server-side
session and a CSRF token per session (ADR 0104). The first owner is made with a one-time
setup link printed by ``selfmcp-cloud admin-setup`` on the host."""

from __future__ import annotations

import secrets
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error

from selfmcp_cloud.store import Store, sha

MIN_PASSWORD = 12
SESSION_S = 12 * 3600
SETUP_S = 2 * 3600
_ph = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)


class RateLimiter:
    """Sliding window per (bucket, key), in memory."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self.clock = clock

    def allow(self, bucket: str, key: str, limit: int, window_s: float) -> bool:
        now = self.clock()
        q = self.hits[(bucket, key)]
        while q and q[0] <= now - window_s:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        if len(self.hits) > 20000:  # bounded memory under a flood
            self.hits.clear()
        return True


@dataclass
class Session:
    csrf: str
    expires_at: float


class AdminAuth:
    def __init__(self, store: Store, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.clock = clock

    # ---- first owner
    def exists(self) -> bool:
        return self.store._x("SELECT 1 FROM admin WHERE id=1").fetchone() is not None

    def issue_setup(self) -> str:
        token = secrets.token_urlsafe(32)
        self.store._x("INSERT INTO admin_setup (id, token_hash, expires_at) VALUES (1,?,?) "
                      "ON CONFLICT(id) DO UPDATE SET token_hash=excluded.token_hash, "
                      "expires_at=excluded.expires_at, password_hash='', totp_secret=''",
                      (sha(token), self.clock() + SETUP_S))
        return token

    def setup_valid(self, token: str) -> bool:
        r = self.store._x("SELECT token_hash, expires_at FROM admin_setup WHERE id=1"
                          ).fetchone()
        return bool(r and token and secrets.compare_digest(r[0], sha(token))
                    and r[1] > self.clock())

    def setup_password(self, token: str, password: str) -> str:
        """Step 1: keep the password hash with the setup; returns the new TOTP secret."""
        if not self.setup_valid(token):
            raise ValueError("This setup link is wrong or expired. Run admin-setup again.")
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"Use at least {MIN_PASSWORD} characters.")
        secret = pyotp.random_base32()
        self.store._x("UPDATE admin_setup SET password_hash=?, totp_secret=? WHERE id=1",
                      (_ph.hash(password), secret))
        return secret

    def setup_secret(self, token: str) -> str:
        if not self.setup_valid(token):
            return ""
        r = self.store._x("SELECT totp_secret FROM admin_setup WHERE id=1").fetchone()
        return str(r[0]) if r else ""

    def setup_confirm(self, token: str, code: str) -> bool:
        if not self.setup_valid(token):
            raise ValueError("This setup link is wrong or expired. Run admin-setup again.")
        r = self.store._x("SELECT password_hash, totp_secret FROM admin_setup WHERE id=1"
                          ).fetchone()
        if not r or not r[0] or not r[1]:
            raise ValueError("Set the password first.")
        if not pyotp.TOTP(r[1]).verify(code.strip().replace(" ", ""), valid_window=1):
            return False
        with self.store.lock:
            self.store._x("INSERT INTO admin (id, password_hash, totp_secret, created_at) "
                          "VALUES (1,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                          "password_hash=excluded.password_hash, "
                          "totp_secret=excluded.totp_secret", (r[0], r[1], self.clock()))
            self.store._x("DELETE FROM admin_setup")
            self.store._x("DELETE FROM session")
        self.store.audit("owner", "console.setup")
        return True

    # ---- sign-in
    def check(self, password: str, code: str) -> bool:
        r = self.store._x("SELECT password_hash, totp_secret FROM admin WHERE id=1").fetchone()
        if not r:
            return False
        try:
            _ph.verify(r[0], password)
        except Argon2Error:
            return False
        return pyotp.TOTP(r[1]).verify(code.strip().replace(" ", ""), valid_window=1)

    def new_session(self) -> str:
        sid = secrets.token_urlsafe(32)
        now = self.clock()
        self.store._x("DELETE FROM session WHERE expires_at < ?", (now,))
        self.store._x("INSERT INTO session (id_hash, created_at, expires_at, csrf) "
                      "VALUES (?,?,?,?)", (sha(sid), now, now + SESSION_S,
                                           secrets.token_urlsafe(24)))
        return sid

    def session(self, sid: str | None) -> Session | None:
        if not sid:
            return None
        r = self.store._x("SELECT csrf, expires_at FROM session WHERE id_hash=?",
                          (sha(sid),)).fetchone()
        if not r or r[1] < self.clock():
            return None
        return Session(csrf=r[0], expires_at=r[1])

    def end(self, sid: str | None) -> None:
        if sid:
            self.store._x("DELETE FROM session WHERE id_hash=?", (sha(sid),))
