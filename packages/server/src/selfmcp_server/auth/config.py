"""Auth module settings (env prefix ``SELFMCP_AUTH_``). Defaults follow ARCH §5."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Docker service names and other internal hosts a CIMD URL must never point at (S13).
DEFAULT_DENIED_HOSTS = ("localhost", "vaultd", "db", "postgres", "caddy", "app", "worker",
                        "orchestrator", "egress", "pebble", "host.docker.internal")

DEFAULT_TRUSTED_PROXIES = ("127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12",
                           "192.168.0.0/16", "fc00::/7")


class AuthConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_AUTH_", env_file=None,
                                      extra="ignore", frozen=True)

    # auto = memory when SELFMCP_USE_FAKES=1, else sql. memory is refused in prod.
    store: Literal["auto", "sql", "memory"] = "auto"

    access_ttl_s: int = 3600
    refresh_ttl_s: int = 30 * 86400          # sliding: every rotation restarts it
    code_ttl_s: int = 60
    txn_ttl_s: int = 600                     # consent page lifetime
    static_default_ttl: str = "90d"
    static_max_days: int = 365

    dcr_per_ip_per_hour: int = 10
    dcr_gc_after_s: int = 86400              # unused DCR/CIMD clients dropped after this
    login_window_s: int = 900
    login_per_ip_max: int = 20
    login_concurrency: int = 2               # global semaphore around password hashing (S11)
    lockout_after: int = 5                   # consecutive failures per IP before lockout
    lockout_base_s: float = 2.0
    lockout_max_s: float = 900.0
    token_per_ip_per_min: int = 300
    cimd_per_ip_per_hour: int = 30           # CIMD document fetches (cache misses) per IP
    cimd_concurrency: int = 4                # global cap on in-flight CIMD fetches

    # Peers allowed to report X-Forwarded-For (the reverse proxy). Default: loopback and
    # private ranges, i.e. Caddy on the compose network; the app port is never public.
    trusted_proxies: list[str] = Field(default_factory=lambda: list(DEFAULT_TRUSTED_PROXIES))

    # Owner login hash (Argon2id), ARCH §5.4 / ADR 0033: m = 64 MiB, t = 4, p = 1 (above
    # the OWASP floor of 46 MiB, t = 1). Two concurrent logins (login_concurrency) peak at
    # 128 MiB, which fits next to the app (~140 MiB) in its 350m limit; 256 MiB did not.
    # The vault KEK keeps m = 256 MiB inside vaultd (320 MB limit, M3).
    argon2_memory_kib: int = 65536
    argon2_time_cost: int = 4
    argon2_parallelism: int = 1

    cimd_timeout_s: float = 5.0
    cimd_max_bytes: int = 65536
    cimd_cache_s: int = 3600
    cimd_stale_ok_s: int = 86400             # serve a cached document if a refetch fails
    cimd_denied_hosts: list[str] = Field(default_factory=lambda: list(DEFAULT_DENIED_HOSTS))

    # Verified badge (ARCH §5.1). Hosts of client-id metadata documents we trust, and the
    # redirect URIs that identify claude.ai. Exact values are confirmed by WS-V item 4.
    verified_cimd_hosts: list[str] = Field(default_factory=lambda: [
        "claude.ai", "claude.com", "anthropic.com", "openai.com", "chatgpt.com"])
    claude_web_redirect_uris: list[str] = Field(default_factory=lambda: [
        "https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"])
    claude_code_hosts: list[str] = Field(default_factory=lambda: [
        "claude.ai", "claude.com", "anthropic.com"])
    codex_hosts: list[str] = Field(default_factory=lambda: ["openai.com", "chatgpt.com"])

    # Server key (encrypts TOTP secret, signs consent transactions). Default
    # <data_dir>/secrets/server.key, created 0600 on first use.
    server_key_file: Path | None = None
    touch_interval_s: int = 60               # last_used_at write throttle
