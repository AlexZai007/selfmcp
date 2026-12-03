"""Skills module (WS-Skills, PLAN M4; ARCH §9; ADR 0004, ADR 0050 #8, ADR 0053).

``register(ctx)`` builds the ``DiskSkillStore`` over ``<data>/skills``, puts it in slot
``skills`` and starts the rescan poll. The MCP front reads it for ``get_skill``, prompts,
the Skills extension and ``overview`` (``surfaces.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import weakref
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts.skills import SKILLS_ROOT
from selfmcp_server.modules.skills.store import DiskSkillStore, LoadedSkill, SkillFile

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["DiskSkillStore", "LoadedSkill", "SkillFile", "SkillsSettings", "build_store",
           "get_store", "provide_slot", "register"]

log = logging.getLogger(__name__)
_STORES: weakref.WeakKeyDictionary[AppContext, DiskSkillStore] = weakref.WeakKeyDictionary()


class SkillsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_SKILLS_", extra="ignore",
                                      frozen=True)

    dir: Path | None = None  # default <SELFMCP_DATA_DIR>/skills
    poll_s: float = 30.0  # 0 = no background rescan (lists still rescan on access)


def provide_slot(ctx: AppContext, name: str, impl: Any) -> None:
    """``ctx.provide`` when the slot exists; until the integrator adds the M4 slots to
    ``app.Services`` the object is attached under the same name (ADR 0053 #1)."""
    from selfmcp_server.app import SERVICE_NAMES

    if name in SERVICE_NAMES:
        if getattr(ctx.services, name) is None:
            ctx.provide(name, impl)
        return
    if getattr(ctx.services, name, None) is None:
        setattr(ctx.services, name, impl)


def get_store(ctx: AppContext) -> DiskSkillStore | None:
    return _STORES.get(ctx)


def build_store(ctx: AppContext, settings: SkillsSettings | None = None) -> DiskSkillStore:
    from selfmcp_server.devices.applies import Applicability

    s = settings or SkillsSettings()

    async def publish() -> None:
        bus = ctx.services.events
        if bus is not None:
            await bus.publish("prompts_changed", time.time_ns() // 1_000_000)

    async def device_ids() -> Mapping[str, str]:
        registry = ctx.services.devices
        if registry is None:
            return {}
        return {d.name: str(d.id) for d in await registry.list("owner")}

    return DiskSkillStore(s.dir or ctx.settings.data_dir / SKILLS_ROOT, Applicability(),
                          device_ids=device_ids, publish=publish)


def register(ctx: AppContext) -> None:
    settings = SkillsSettings()
    store = build_store(ctx, settings)
    _STORES[ctx] = store
    provide_slot(ctx, "skills", store)
    task: asyncio.Task[None] | None = None

    async def start() -> None:
        nonlocal task
        try:
            await store.refresh(force=True)
        except Exception:
            log.exception("skills scan at startup failed")
        if settings.poll_s > 0 and ctx.process == "app":
            task = asyncio.create_task(store.poll(settings.poll_s))

    async def stop() -> None:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    ctx.on_startup(start)
    ctx.on_shutdown(stop)

    from selfmcp_server.modules.skills.cli import build_cli

    ctx.add_cli(build_cli(lambda: build_store(ctx, settings)), "skills")
