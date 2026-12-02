"""``SELFMCP_FRONT_*`` knobs for the MCP endpoint."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts import Mode


class FrontSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_FRONT_", extra="ignore", frozen=True)

    path: str = "/mcp"
    # Extra Host / Origin values accepted besides public_url and loopback.
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)
    dns_rebinding_protection: bool = True
    # Ask the SDK to compare the token's RFC 8707 resource with public_url + /mcp. WS2's
    # verifier already enforces the audience; enable for defence in depth once it sets it.
    check_token_resource: bool = False
    session_idle_timeout_s: float = 30 * 60
    # Dev only (refused when SELFMCP_ENV=prod): serve without any token verifier.
    allow_anonymous: bool = False
    anonymous_mode: Mode = "compact"
