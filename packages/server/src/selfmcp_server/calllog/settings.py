"""Call log settings (env prefix ``SELFMCP_CALLLOG_``)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.settings import Settings

StoreMode = Literal["auto", "memory", "postgres"]


class CallLogSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_CALLLOG_", extra="ignore",
                                      frozen=True)

    # auto: postgres, or defer to the fakes when SELFMCP_USE_FAKES=1.
    store: StoreMode = "auto"
    flush_interval_s: float = 1.0
    batch_size: int = 200
    # Rows kept in memory while the DB is unreachable; beyond this the oldest are dropped
    # (and counted) so a dead DB can never exhaust memory.
    max_buffer: int = 200_000
    # HMAC key for args_hash; default: <data_dir>/secrets/calllog.key, created on first use.
    hmac_key: SecretStr | None = None
    key_file: Path | None = None
    partition_months_ahead: int = 3
    maintenance_interval_s: float = 24 * 3600


def resolve_store(core: Settings, mine: CallLogSettings) -> Literal["fakes", "memory", "postgres"]:
    if mine.store == "auto":
        return "fakes" if core.use_fakes else "postgres"
    return mine.store
