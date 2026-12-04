"""The owner-setup token (``selfmcp admin setup-token``, ADR 0071).

Whoever can run a command inside the app container (root on the server, or the owner's own
Docker in Local mode) may set the owner up: the token is how that fact reaches the setup
API over HTTPS. Only its SHA-256 is stored, in ``<secrets>/setup-token.json`` (mode 0600).
Issuing a new token replaces the old one; it expires after ``TTL``, and it is used up
(``spend``) the moment the owner setup is finished, so it opens that setup once. A token
issued later answers only ``status`` and the calls that also need the owner password
(ADR 0072). It never authorizes device registration, token issuing or any vault access:
those need an owner session (password + authenticator code, ``sessions.py``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

from selfmcp_core.clock import Clock, system_clock

TTL = timedelta(hours=2)
PREFIX = "smcp_setup_"
FILE = "setup-token.json"


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def write_private(path: Path, data: str) -> None:
    """Atomic write, mode 0600 before the first byte."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(data)
    os.replace(tmp, path)


class SetupTokens:
    def __init__(self, secrets_dir: Path, *, clock: Clock = system_clock,
                 ttl: timedelta = TTL) -> None:
        self.path = secrets_dir / FILE
        self.clock, self.ttl = clock, ttl

    def issue(self) -> str:
        raw = PREFIX + secrets.token_urlsafe(32)
        exp = self.clock.now() + self.ttl
        write_private(self.path, json.dumps({"sha256": _digest(raw),
                                             "expires_at": exp.isoformat()}))
        return raw

    def spend(self) -> None:
        """Use the current token up (the owner setup it opened is finished)."""
        if self.path.exists():
            write_private(self.path, json.dumps(
                {"spent_at": self.clock.now().isoformat()}))

    def check(self, raw: str | None) -> bool:
        if not raw or not raw.startswith(PREFIX):
            return False
        try:
            rec = json.loads(self.path.read_text(encoding="utf-8"))
            exp = datetime.fromisoformat(str(rec["expires_at"]))
            want = str(rec["sha256"])
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if self.clock.now() >= exp:
            return False
        return hmac.compare_digest(want, _digest(raw))
