"""Profile module (WS-Skills, PLAN M4; ARCH §9; ADR 0050 #8, ADR 0053).

``register(ctx)`` fills slot ``profile`` with ``DiskProfileStore`` over
``<data>/profile/PROFILE.md`` (summary for instructions/overview, full text for
``self://profile`` and ``/self:profile``). Register after ``modules.skills``.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts.skills import PROFILE_PATH
from selfmcp_server.modules.profile.store import DiskProfileStore, ProfileTooLarge

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["DiskProfileStore", "ProfileSettings", "ProfileTooLarge", "build_store",
           "register"]


class ProfileSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_PROFILE_", extra="ignore",
                                      frozen=True)

    path: Path | None = None  # default <SELFMCP_DATA_DIR>/profile/PROFILE.md


def build_store(ctx: AppContext, settings: ProfileSettings | None = None) -> DiskProfileStore:
    from selfmcp_server.modules.skills import get_store

    s = settings or ProfileSettings()

    async def publish() -> None:
        bus = ctx.services.events
        if bus is not None:
            await bus.publish("prompts_changed", time.time_ns() // 1_000_000)

    return DiskProfileStore(s.path or ctx.settings.data_dir / PROFILE_PATH,
                            skills=get_store(ctx), publish=publish)


def register(ctx: AppContext) -> None:
    settings = ProfileSettings()
    if ctx.services.profile is None:  # a test override keeps its own
        ctx.provide("profile", build_store(ctx, settings))

    from selfmcp_server.modules.profile.cli import build_cli

    ctx.add_cli(build_cli(lambda: build_store(ctx, settings)), "profile")
