"""Vault module settings (env prefix ``SELFMCP_VAULT_``)."""

from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts.vault import SOCKET_PATH


class VaultSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_VAULT_", extra="ignore", frozen=True)

    # auto: on when the socket exists (or with SELFMCP_USE_FAKES=1, over the fake vault).
    enabled: Literal["auto", "on", "off"] = "auto"
    socket: str = SOCKET_PATH
    # What this process expects to be; vaultd decides from the peer uid, not from this.
    role: Literal["app", "worker", "orchestrator"] = "app"
    timeout_s: float = 30.0
    request_ttl_s: int = 300  # a reveal request waits this long for the owner
    pickup_ttl_s: int = 120  # an approved value waits this long for the assistant
    max_pending: int = 20
    max_image_bytes: int = 4 * 1024 * 1024
