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
    CatalogEntry,
    ClientFamily,
    Mode,
    PinChange,
    Principal,
    ProfileSource,
    SecretResolver,
    ToolView,
)
from selfmcp_core.contracts.devices import DeviceView
from selfmcp_server.catalog.core import CatalogBase, Snapshot
from selfmcp_server.mcp_front.instructions import render_instructions
from selfmcp_server.mcp_front.service_tools import service_tool_defs
from selfmcp_server.tiering import modes, pins
from selfmcp_server.tiering.coldstart import ColdStartHint, cold_start_names
from selfmcp_server.tiering.settings import TieringSettings
from selfmcp_server.tiering.visibility import view_key, visible

log = logging.getLogger(__name__)

Getter = Callable[[], Any]
PROFILE_IN_INSTRUCTIONS = 2000


def vault_state(resolver: SecretResolver | None) -> str:
    return "locked" if getattr(resolver, "locked", False) else "unlocked"


def _may_read_profile(principal: Principal) -> bool:
    from selfmcp_server.modules.skills.front import allowed  # M4 (ADR 0053 #7)

    return allowed(principal)


def _device_key(device: DeviceView | None) -> str:
    if device is None:
        return ""
    last = device.last_reported
    return f":{device.id}:{device.os}:{len(device.facts)}:{last.observed_at if last else ''}"


class Tiering:
    def __init__(self, catalog: CatalogBase, *, settings: TieringSettings | None = None,
                 calllog: Getter | None = None, profile: Getter | None = None,
                 secrets: Getter | None = None, canary: str | None = None,
                 clock: Clock = system_clock, hints: Getter | None = None,
                 devices: Getter | None = None) -> None:
        self.catalog = catalog
        self.settings = settings or TieringSettings()
        self._calllog = calllog or (lambda: None)
        self._profile = profile or (lambda: None)
        self._secrets = secrets or (lambda: None)
        self._hints = hints or (lambda: None)  # ColdStartHintSource (connector registry)
        self._devices = devices or (lambda: None)  # device registry (skills applicability)
        self.canary = canary
        self.clock = clock
        # key: (mode, family, catalog version, visibility key) -> (t, view, direct, map)
        self._cache: dict[tuple[str, str, int, str],
                          tuple[float, ToolView, set[str], str]] = {}
        self._maps: dict[tuple[int, str], str] = {}
        catalog.direct_names = self.direct_names

    # ---- view (fix F1: every view is filtered by what the principal may call)
    def _visible_map(self, snap: Snapshot, principal: Principal,
                     entries: list[CatalogEntry]) -> str:
        if len(entries) == len(snap.active()):
            return snap.capability_map
        key = (snap.version, view_key(principal))
        cached = self._maps.get(key)
        if cached is None:
            if len(self._maps) > 64:
                self._maps.clear()
            cached = self._maps[key] = self.catalog.render_capability_map(entries)
        return cached

    async def _request_device(self, principal: Principal) -> DeviceView | None:
        """Device for the skill list in instructions, read like the front's
        ``skill_device``: the registry record (never another principal's or a revoked
        one), else the snapshot the verifier put on this request's token."""
        if principal.device_id is None:
            return None
        registry = self._devices()
        view: DeviceView | None = None
        if registry is not None:
            try:
                view = await registry.get(principal.device_id)
            except Exception:
                log.exception("device lookup failed")
            if view is not None and (view.principal_id != principal.principal_id
                                     or view.revoked):
                return None
        if view is None:
            from selfmcp_server.devices.identity import device_from_token

            got = device_from_token()
            view = got if got is not None and got.id == principal.device_id else None
        return view

    async def _build(self, principal: Principal, family: ClientFamily,
                     device: DeviceView | None = None) -> tuple[ToolView, set[str], str]:
        snap = await self.catalog.snapshot()
        mode: Mode = "full" if principal.mode == "full" else "compact"
        entries = visible(principal, snap.active())
        cap_map = self._visible_map(snap, principal, entries)
        chosen = modes.select(mode, entries, snap.scores, self.settings)
        tools = service_tool_defs(cap_map)
        tools += [modes.render(e, mode) for e in chosen]
        instructions = await self.instructions(family, cap_map,
                                               len({e.namespace for e in entries}),
                                               principal=principal, device=device)
        return (ToolView(tools=tools, instructions=instructions, version=snap.version),
                {e.exposed_name for e in chosen}, cap_map)

    async def _cached(self, principal: Principal, family: ClientFamily | None = None,
                      ) -> tuple[ToolView, set[str], str]:
        fam: ClientFamily = family or principal.client_family
        version = (await self.catalog.snapshot()).version
        device = await self._request_device(principal)
        key = (principal.mode, fam, version,
               view_key(principal) + _device_key(device))
        hit = self._cache.get(key)
        now = time.monotonic()
        if hit is not None and now - hit[0] < self.settings.view_ttl_s:
            return hit[1], hit[2], hit[3]
        view, direct, cap_map = await self._build(principal, fam, device)
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[key] = (now, view, direct, cap_map)
        return view, direct, cap_map

    async def view(self, principal: Principal) -> ToolView:
        return (await self._cached(principal))[0]

    async def view_for(self, principal: Principal, family: ClientFamily) -> ToolView:
        """Same as ``view`` with the instruction budget of ``family`` (client detection)."""
        return (await self._cached(principal, family))[0]

    async def direct_names(self, principal: Principal) -> set[str]:
        return set((await self._cached(principal))[1])

    async def capability_map_for(self, principal: Principal) -> str:
        """Capability map over the tools this principal may call (overview, F1)."""
        return (await self._cached(principal))[2]

    async def visible_entries(self, principal: Principal) -> list[CatalogEntry]:
        return visible(principal, (await self.catalog.snapshot()).active())

    async def instructions(self, family: ClientFamily, capability_map: str,
                           n_services: int, *, principal: Principal | None = None,
                           device: DeviceView | None = None) -> str:
        """``principal`` None = no principal check (direct callers, tests). With a principal,
        profile and skills need an owner holding an MCP scope (ADR 0053 #7), and a profile
        source with ``skills_for(device)`` hides skills that do not apply (ADR 0004 #4)."""
        profile: ProfileSource | None = self._profile()
        summary = ""
        skills: list[tuple[str, str]] = []
        if principal is not None and not _may_read_profile(principal):
            profile = None
        if profile is not None:
            try:
                summary = await profile.summary(PROFILE_IN_INSTRUCTIONS)
                skills_for = getattr(profile, "skills_for", None)
                skills = (list(await skills_for(device)) if skills_for is not None
                          else await profile.skills())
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
        cold = cold_start_names(s.cold_start, await self._cold_start_hints(), active)
        new_auto = pins.choose_auto_pins(active, scores, usage, now, s, cold_start=cold)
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
        self._maps.clear()
        log.info("pins published", extra={"fields": {"count": len(new_auto),
                                                     "version": change.version}})
        return change

    async def _cold_start_hints(self) -> list[ColdStartHint]:
        source = self._hints()
        fn = getattr(source, "cold_start_hints", None)
        if fn is None:
            return []
        try:
            return list(await fn())
        except Exception:  # hints only add pins; a broken source never blocks recompute
            log.exception("cold start hints failed")
            return []

    async def recompute_now(self) -> PinChange:
        return await self.recompute_pins(self.clock.now())
