"""``TieringEngine``: the per-principal tool view and the nightly pin recompute."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import (
    CallLog,
    ClientFamily,
    PinChange,
    Principal,
    ProfileSource,
    SecretResolver,
    ToolView,
)
from selfmcp_server.catalog.core import CatalogBase
from selfmcp_server.mcp_front.instructions import render_instructions
from selfmcp_server.mcp_front.service_tools import service_tool_defs
from selfmcp_server.tiering import modes, pins
from selfmcp_server.tiering.settings import TieringSettings

log = logging.getLogger(__name__)

Getter = Callable[[], Any]
PROFILE_IN_INSTRUCTIONS = 2000


def vault_state(resolver: SecretResolver | None) -> str:
    return "locked" if getattr(resolver, "locked", False) else "unlocked"


class Tiering:
    def __init__(self, catalog: CatalogBase, *, settings: TieringSettings | None = None,
                 calllog: Getter | None = None, profile: Getter | None = None,
                 secrets: Getter | None = None, canary: str | None = None,
                 clock: Clock = system_clock) -> None:
        self.catalog = catalog
        self.settings = settings or TieringSettings()
        self._calllog = calllog or (lambda: None)
        self._profile = profile or (lambda: None)
        self._secrets = secrets or (lambda: None)
        self.canary = canary
        self.clock = clock
        self._cache: dict[tuple[str, str, int], tuple[float, ToolView, set[str]]] = {}
        catalog.direct_names = self.direct_names

    # ---- view
    async def _build(self, mode: str, family: ClientFamily) -> tuple[ToolView, set[str]]:
        snap = await self.catalog.snapshot()
        chosen = modes.select("full" if mode == "full" else "compact", snap.active(),
                              snap.scores, self.settings)
        tools = service_tool_defs(snap.capability_map)
        tools += [modes.render(e, "full" if mode == "full" else "compact") for e in chosen]
        instructions = await self.instructions(family, snap.capability_map,
                                               len({e.namespace for e in snap.active()}))
        return (ToolView(tools=tools, instructions=instructions, version=snap.version),
                {e.exposed_name for e in chosen})

    async def _cached(self, principal: Principal,
                      family: ClientFamily | None = None) -> tuple[ToolView, set[str]]:
        fam: ClientFamily = family or principal.client_family
        version = (await self.catalog.snapshot()).version
        key = (principal.mode, fam, version)
        hit = self._cache.get(key)
        now = time.monotonic()
        if hit is not None and now - hit[0] < self.settings.view_ttl_s:
            return hit[1], hit[2]
        view, direct = await self._build(principal.mode, fam)
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[key] = (now, view, direct)
        return view, direct

    async def view(self, principal: Principal) -> ToolView:
        return (await self._cached(principal))[0]

    async def view_for(self, principal: Principal, family: ClientFamily) -> ToolView:
        """Same as ``view`` with the instruction budget of ``family`` (client detection)."""
        return (await self._cached(principal, family))[0]

    async def direct_names(self, principal: Principal) -> set[str]:
        return set((await self._cached(principal))[1])

    async def instructions(self, family: ClientFamily, capability_map: str,
                           n_services: int) -> str:
        profile: ProfileSource | None = self._profile()
        summary, skills = "", []
        if profile is not None:
            try:
                summary = await profile.summary(PROFILE_IN_INSTRUCTIONS)
                skills = await profile.skills()
            except Exception:  # profile is optional context; never break tools/list
                log.exception("profile source failed")
        return render_instructions(
            family=family, capability_map=capability_map, n_services=n_services,
            profile_summary=summary, skills=skills, vault=vault_state(self._secrets()),
            canary=self.canary)

    # ---- pins
    async def recompute_pins(self, now: datetime) -> PinChange:
        s = self.settings
        calllog: CallLog | None = self._calllog()
        usage = await calllog.usage(now - timedelta(days=s.window_days)) if calllog else {}
        snap = await self.catalog.snapshot()
        active = snap.active()
        scores = pins.compute_scores(usage, now, s)
        new_auto = pins.choose_auto_pins(active, scores, usage, now, s)
        current = {e.exposed_name for e in active if e.pinned_auto and not e.pinned_manual}
        change = PinChange(pinned=sorted(new_auto - current),
                           unpinned=sorted(current - new_auto), version=snap.version)
        published_at = snap.pins_published_at
        min_gap = timedelta(hours=s.publish_interval_h) - timedelta(minutes=s.publish_slack_min)
        throttled = published_at is not None and now - published_at < min_gap
        if new_auto == current or throttled:
            change.version = await self.catalog.apply_pins(None, scores, now)
            return change
        change.version = await self.catalog.apply_pins(new_auto, scores, now)
        change.published = True
        self._cache.clear()
        log.info("pins published", extra={"fields": {"count": len(new_auto),
                                                     "version": change.version}})
        return change

    async def recompute_now(self) -> PinChange:
        return await self.recompute_pins(self.clock.now())
