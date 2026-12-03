"""``SELFMCP_TIERING_*`` knobs (ARCH §3.5, §3.6)."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Built-in tools only. Connector tools join through manifest ``cold_start_pin`` hints
# (tiering/coldstart.py); core never names a connector tool (fix F6, ADR 0020 #1).
COLD_START = ("notes_search", "notes_read", "notes_write")


class TieringSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_TIERING_", extra="ignore", frozen=True)

    pin_k: int = 15  # pinned set size (manual + auto)
    pin_max: int = 25  # hard cap, also for manual pins in compact lists
    full_cap: int = 80  # tools listed directly in full mode (plus the service tools)
    window_days: int = 14
    half_life_days: float = 3.0
    recent_bonus: float = 2.0  # one call in the last 24 h
    threshold: float = 1.0
    demote_days: int = 7
    publish_interval_h: float = 24.0  # pin set changes reach clients at most this often
    # Slack under the interval so a nightly job that starts a few seconds (or minutes) earlier
    # than the night before is not throttled to every other night.
    publish_slack_min: float = 60.0
    cold_start: list[str] = Field(default_factory=lambda: list(COLD_START))
    schedule: bool = True  # nightly recompute as a procrastinate periodic task
    cron: str = "0 4 * * *"
    view_ttl_s: float = 5.0  # per (mode, family, version, visibility) view cache
