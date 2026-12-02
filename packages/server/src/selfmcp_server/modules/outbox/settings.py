"""Outbox settings (env prefix ``SELFMCP_OUTBOX_``)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class OutboxSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_OUTBOX_", extra="ignore", frozen=True)

    # auto: postgres, or defer to the fakes when SELFMCP_USE_FAKES=1.
    store: Literal["auto", "memory", "postgres"] = "auto"
    ttl_s: int = 24 * 3600
    # Key for args/preview encryption at rest; default <data_dir>/secrets/outbox.key.
    key: SecretStr | None = None
    key_file: Path | None = None
    preview_chars: int = 600
