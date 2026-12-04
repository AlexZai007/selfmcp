"""Notes module settings (env prefix ``SELFMCP_NOTES_``)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class NotesSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_NOTES_", extra="ignore", frozen=True)

    # Notes repository; default ``<SELFMCP_DATA_DIR>/notes``.
    dir: Path | None = None
    # auto = Postgres unless SELFMCP_USE_FAKES=1 (then in-memory).
    index: Literal["auto", "postgres", "memory"] = "auto"
    git_bin: str = "git"
    max_write_bytes: int = 1_000_000
    # Owner import (installer upload, ADR 0071): notes and their images, one file.
    import_max_bytes: int = 50_000_000
    max_read_chars: int = 60_000
    search_limit_max: int = 25
