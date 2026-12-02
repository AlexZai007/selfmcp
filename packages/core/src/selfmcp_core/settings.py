"""Process settings (pydantic-settings, env prefix ``SELFMCP_``).

Only cross-cutting settings live here. A module that needs its own knobs defines
its own ``BaseSettings`` subclass in its package with ``env_prefix="SELFMCP_<MODULE>_"``
so it never has to edit this shared file.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Env = Literal["dev", "test", "prod", "fakevps"]
DeployMode = Literal["cloud", "local"]

DEFAULT_DATABASE_URL = "postgresql+asyncpg://selfmcp:selfmcp@127.0.0.1:55432/selfmcp"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SELFMCP_", env_file=None, extra="ignore", frozen=True
    )

    env: Env = "dev"
    mode: DeployMode = "local"
    # Canonical public base URL; the MCP resource URI is ``public_url + "/mcp"``.
    public_url: str = "http://127.0.0.1:8000"
    host: str = "127.0.0.1"
    port: int = 8000

    database_url: SecretStr = SecretStr(DEFAULT_DATABASE_URL)
    db_pool_size: int = 5
    db_max_overflow: int = 5

    data_dir: Path = Path("/data")
    log_level: str = "INFO"
    log_json: bool = True

    # Fill unprovided service slots with in-memory fakes. Never allowed in prod.
    use_fakes: bool = False
    # Optional instruction canary text (WS-V); shown only in MCP instructions.
    canary: str | None = None
    telemetry: bool = True

    # Module import paths, in registration order; empty = built-in default list.
    modules: list[str] = Field(default_factory=list)

    @property
    def resource_uri(self) -> str:
        return self.public_url.rstrip("/") + "/mcp"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    @property
    def notes_dir(self) -> Path:
        return self.data_dir / "notes"

    def async_database_url(self) -> str:
        """URL for the app engine (asyncpg)."""
        return _with_driver(self.database_url.get_secret_value(), "asyncpg")

    def sync_database_url(self) -> str:
        """URL for Alembic (psycopg 3, sync; supports multi-statement SQL)."""
        return _with_driver(self.database_url.get_secret_value(), "psycopg")

    def libpq_conninfo(self) -> str:
        """Plain ``postgresql://`` URL for psycopg / procrastinate / asyncpg directly."""
        return _with_driver(self.database_url.get_secret_value(), None)


def _with_driver(url: str, driver: str | None) -> str:
    scheme, sep, rest = url.partition("://")
    if not sep:
        raise ValueError("database_url must be a URL")
    base = scheme.split("+", 1)[0]
    if base in ("postgres", "postgresql"):
        base = "postgresql"
    return f"{base}+{driver}://{rest}" if driver else f"{base}://{rest}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
