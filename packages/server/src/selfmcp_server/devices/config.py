"""Settings for devices and the consent defaults (env ``SELFMCP_CONSENT_*``).

ADR 0021 (amends ARCH §22 D9): "Full assistant" is pre-selected only for known official
apps (verified Claude Code, claude.ai, Codex) when the owner signs in with a strong factor;
everything else gets "Read-only". ``default_policy=read_only`` restores ADR 0020 #27.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ConsentPolicy = Literal["official_full", "read_only"]
# Owner login factors. M2a has password + TOTP only; passkeys arrive in M3.
LoginFactor = Literal["passkey", "password_totp", "password"]

# The consent page expires 10 minutes after it is opened (ADR 0020 #27), whatever the
# auth module's transaction lifetime says.
CONSENT_PAGE_MAX_TTL_S = 600
_STRONG: list[LoginFactor] = ["passkey", "password_totp"]


class ConsentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_CONSENT_", env_file=None,
                                      extra="ignore", frozen=True)

    default_policy: ConsentPolicy = "official_full"
    # Factors that count as "strong" for the Full-assistant pre-selection. Password alone
    # never does. Set to ["passkey"] to follow ADR 0021 literally once passkeys exist.
    full_factors: list[LoginFactor] = Field(default_factory=lambda: _STRONG.copy())
    # Families an official app can have. "other" is never official.
    official_families: list[str] = Field(
        default_factory=lambda: ["claude-code", "claude-web", "codex"])
