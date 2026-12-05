"""Public read-only links to one note or one folder (ADR 0097).

Off by default: a link exists only after the owner made it in the panel. Only the
SHA-256 of the token is stored (``<data>/notes-public/links.json``, mode 0600), like guest
share links; the token appears once, on the page that made it. A link may expire and is
revoked by the owner. ``/p/<token>`` is redacted from every log line like ``/s/<token>``.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from selfmcp_core.contracts.spaces import is_link_token, new_link_token, token_hash

PUBLIC_PREFIX = "/p/"
MAX_DAYS = 365
MAX_LINKS = 500

State = Literal["active", "expired", "revoked"]


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class PublicLink:
    id: str
    path: str  # a note path, or a folder ending in "/"
    token_hash: str  # hex SHA-256 of the token; the token itself is never stored
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    @property
    def is_folder(self) -> bool:
        return self.path.endswith("/")

    def state(self, now: datetime) -> State:
        if self.revoked_at is not None:
            return "revoked"
        if self.expires_at is not None and now >= self.expires_at:
            return "expired"
        return "active"


def _dump(link: PublicLink) -> dict[str, str | None]:
    d = asdict(link)
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in d.items()}


def _load(d: dict[str, str | None]) -> PublicLink:
    def ts(v: str | None) -> datetime | None:
        return datetime.fromisoformat(v) if v else None

    created = ts(d["created_at"])
    assert created is not None
    return PublicLink(id=str(d["id"]), path=str(d["path"]), token_hash=str(d["token_hash"]),
                      created_at=created, expires_at=ts(d.get("expires_at")),
                      revoked_at=ts(d.get("revoked_at")))


class PublicLinks:
    def __init__(self, path: Path, clock: Callable[[], datetime] = _now) -> None:
        self.path = path
        self.clock = clock
        self._lock = threading.Lock()

    def _read(self) -> list[PublicLink]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            return []  # unreadable store: no link works (fails closed)
        out = []
        for d in raw.get("links", []) if isinstance(raw, dict) else []:
            try:
                out.append(_load(d))
            except (KeyError, TypeError, ValueError, AssertionError):
                continue
        return out

    def _write(self, links: list[PublicLink]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "links": [_dump(x) for x in links]}, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def all(self) -> list[PublicLink]:
        with self._lock:
            return sorted(self._read(), key=lambda x: x.created_at, reverse=True)

    def create(self, path: str, *, days: int | None) -> tuple[PublicLink, str]:
        """A new link and its token (shown once). ``days`` None = no expiry."""
        if days is not None and not 1 <= days <= MAX_DAYS:
            raise ValueError("days")
        token = new_link_token()
        now = self.clock()
        link = PublicLink(id=str(uuid.uuid4()), path=path,
                          token_hash=token_hash(token).hex(), created_at=now,
                          expires_at=now + timedelta(days=days) if days else None)
        with self._lock:
            links = self._read()
            if sum(1 for x in links if x.state(now) == "active") >= MAX_LINKS:
                raise ValueError("too_many")
            self._write([*links, link])
        return link, token

    def resolve(self, token: str) -> PublicLink | None:
        """The active link of ``token``, or None (unknown, expired and revoked alike)."""
        if not is_link_token(token):
            return None
        want = token_hash(token).hex()
        with self._lock:
            links = self._read()
        now = self.clock()
        for link in links:
            if link.token_hash == want and link.state(now) == "active":
                return link
        return None

    def revoke(self, link_id: str) -> bool:
        with self._lock:
            links = self._read()
            hit = False
            out = []
            for x in links:
                if x.id == link_id and x.revoked_at is None:
                    x, hit = replace(x, revoked_at=self.clock()), True
                out.append(x)
            if hit:
                self._write(out)
        return hit

    def covering(self, path: str) -> list[PublicLink]:
        """Active links that expose ``path`` (the note itself or a folder above it)."""
        now = self.clock()
        out = []
        for x in self.all():
            if x.state(now) != "active":
                continue
            if x.path == path or (x.is_folder and (path + "/").startswith(x.path)):
                out.append(x)
        return out
