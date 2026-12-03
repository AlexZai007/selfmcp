"""Gateway settings (env prefix ``SELFMCP_GATEWAY_``)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class RemoteSpec(BaseModel):
    """A remote upstream declared in settings (same fields as ``upstream add-remote``)."""

    ns: str
    url: str
    # header name -> vault ref (resolved per request through the SecretResolver)
    header_refs: dict[str, str] = Field(default_factory=dict)
    # owner-declared effects: {"read": ["get_*"], "write": [...], "send": [...]}
    effects: dict[str, list[str]] = Field(default_factory=dict)
    # tool -> JSON pointers that may carry {"$secret": ...}
    secret_slots: dict[str, list[str]] = Field(default_factory=dict)
    long_running: list[str] = Field(default_factory=list)


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_GATEWAY_", extra="ignore",
                                      frozen=True)

    # auto: postgres, or defer to the fakes when SELFMCP_USE_FAKES=1.
    store: Literal["auto", "memory", "postgres"] = "auto"
    soft_deadline_s: float = 25.0  # ARCH §4.6: then the call becomes a job
    hard_timeout_s: float = 15 * 60.0
    job_ttl_s: int = 24 * 3600
    max_result_bytes: int = 200_000  # larger -> {too_large} stub until the files store (M4)
    relist_interval_s: float = 3600.0
    breaker_failures: int = 5
    breaker_open_s: float = 60.0
    header_cache_ttl_s: float = 600.0
    connect_timeout_s: float = 10.0
    watch_list_changed: bool = True
    # M1 secrets stub: KEY=VALUE lines; default <data_dir>/secrets/dev.env.
    secrets_file: Path | None = None
    # ref -> upstream ids allowed to receive it. Deny by default: an unlisted ref goes only
    # to the upstream it is named after ("<ns>/..." or "u_<ns>/...").
    secret_bindings: dict[str, list[str]] = Field(default_factory=dict)
    remotes: list[RemoteSpec] = Field(default_factory=list)
    # Session taint (ARCH §4.10): how long a connection stays tainted after a sensitive
    # read. ``taint=false`` turns tracking off (tests of other things only).
    taint: bool = True
    taint_ttl_s: int = 600
