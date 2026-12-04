"""Daemon settings from the environment (no pydantic: the container is small)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from selfmcp_core.contracts.vault import ROLES, SOCKET_PATH
from selfmcp_vaultd.crypto import MIN_KDF_MEMORY_KIB, KdfParams
from selfmcp_vaultd.factors import RelyingParty


class SettingsError(Exception):
    pass


def parse_peers(text: str) -> dict[int, str]:
    """``app=10001,worker=10002,orchestrator=0`` -> uid -> role. One uid, one role: two
    roles behind the same uid would make the role check meaningless."""
    out: dict[int, str] = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        role, _, uid = part.partition("=")
        if role not in ROLES or not uid.isdigit():
            raise SettingsError(f"bad peer entry {part!r} (want role=uid)")
        if int(uid) in out and out[int(uid)] != role:
            raise SettingsError(f"uid {uid} is mapped to two roles")
        out[int(uid)] = role
    return out


def relying_party(public_url: str, extra_origins: str = "") -> RelyingParty:
    u = urlsplit(public_url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise SettingsError("SELFMCP_PUBLIC_URL must be an http(s) URL")
    origins = [f"{u.scheme}://{u.netloc}"]
    origins += [o.strip().rstrip("/") for o in extra_origins.split(",") if o.strip()]
    return RelyingParty(u.hostname, tuple(dict.fromkeys(origins)))


@dataclass(frozen=True)
class Settings:
    socket_path: str = SOCKET_PATH
    socket_mode: int = 0o660
    database_url: str = ""
    schema: str | None = None
    server_key_file: str = "/var/lib/selfmcp-vault/server.key"
    peers: Mapping[int, str] = field(default_factory=dict)
    rp: RelyingParty = field(default_factory=RelyingParty)
    kdf: KdfParams = field(default_factory=KdfParams)
    tick_s: float = 30.0
    # The database administrator role (migrations, role setup only; ADR 0070): reported
    # apart, not counted against vault-table exclusivity.
    admin_roles: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        kdf = KdfParams(int(e.get("SELFMCP_VAULTD_KDF_MEMORY_KIB", 256 * 1024)),
                        int(e.get("SELFMCP_VAULTD_KDF_TIME", 3)))
        if e.get("SELFMCP_ENV") != "test" and (kdf.memory_kib < MIN_KDF_MEMORY_KIB
                                               or kdf.time_cost < 2):
            raise SettingsError("KDF cost below the allowed minimum")
        db = e.get("SELFMCP_VAULTD_DATABASE_URL") or e.get("SELFMCP_DATABASE_URL") or ""
        if not db:
            raise SettingsError("SELFMCP_VAULTD_DATABASE_URL is not set")
        peers = parse_peers(e.get("SELFMCP_VAULTD_PEERS", ""))
        if not peers:
            raise SettingsError("SELFMCP_VAULTD_PEERS is not set (role=uid,...)")
        return cls(
            socket_path=e.get("SELFMCP_VAULTD_SOCKET", SOCKET_PATH),
            socket_mode=int(e.get("SELFMCP_VAULTD_SOCKET_MODE", "660"), 8),
            database_url=db.replace("postgresql+asyncpg://", "postgresql://"),
            schema=e.get("SELFMCP_VAULTD_SCHEMA") or None,
            server_key_file=e.get("SELFMCP_VAULTD_SERVER_KEY_FILE", cls.server_key_file),
            peers=peers,
            rp=relying_party(e.get("SELFMCP_PUBLIC_URL", "http://localhost"),
                             e.get("SELFMCP_VAULTD_ORIGINS", "")),
            kdf=kdf, tick_s=float(e.get("SELFMCP_VAULTD_TICK_S", "30")),
            admin_roles=tuple(r.strip() for r in e.get("SELFMCP_VAULTD_ADMIN_ROLES",
                                                         "").split(",") if r.strip()))


def load_server_key(path: str) -> bytes:
    """``server.key``: 32 random bytes, 0600, created on first start and never rewritten."""
    try:
        with open(path, "rb") as f:
            key = f.read()
    except FileNotFoundError:
        key = os.urandom(32)
        os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        return key
    if len(key) != 32:
        raise SettingsError("server.key is not 32 bytes")
    return key


def store_server_key(path: str, key: bytes) -> str | None:
    """Install a ``server.key`` restored from a backup (ADR 0078). The current file is
    renamed to ``server.key.replaced-<unix time>`` (never deleted: it may still open a
    vault restored from elsewhere); the new one is written 0600 and renamed into place.
    Returns the name the old file was moved to."""
    import time

    if len(key) != 32:
        raise SettingsError("server.key is not 32 bytes")
    aside = None
    if os.path.exists(path):
        aside = f"{path}.replaced-{int(time.time())}"
        n = 0
        while os.path.exists(aside):
            n += 1
            aside = f"{path}.replaced-{int(time.time())}-{n}"
        os.rename(path, aside)
    tmp = f"{path}.new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, path)
    return aside
