"""Protocol-independent MCP front: tool lists, instructions, service tools, call routing.

``sdk_adapter`` turns MCP requests into calls on ``FrontServer``; nothing here imports the
SDK. Services are read from the app context at call time (``ctx.services``).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from selfmcp_core.contracts import (
    CallContext,
    CallRecord,
    CallStatus,
    CatalogEntry,
    ClientFamily,
    DeviceView,
    Principal,
    ToolResult,
    ToolView,
)
from selfmcp_core.contracts.connectors import ConnectOutcome, ConnectService
from selfmcp_core.contracts.dispatch import Tier, Via
from selfmcp_core.contracts.tools import InputResponse
from selfmcp_core.ids import call_id as new_call_id
from selfmcp_server.catalog.capability_map import display_ns, services_without_summary
from selfmcp_server.devices.capabilities import (
    LocalCapability,
    local_capabilities,
    not_here_error,
)
from selfmcp_server.mcp_front import normalize
from selfmcp_server.mcp_front.client_detect import effective_family
from selfmcp_server.mcp_front.overview import OverviewInput, build_overview
from selfmcp_server.mcp_front.service_tools import SERVICE_TOOL_NAMES
from selfmcp_server.tiering.visibility import can_see, upstream_allowed, visible

log = logging.getLogger(__name__)

# What the adapter knows about asking the human at this client, for the one call running
# in this task: (the client declared form elicitation, the answer this retry carries).
# ``_run`` copies it into the ``CallContext``; service tools never see it (ADR 0044).
_ask: contextvars.ContextVar[tuple[bool, InputResponse | None]] = contextvars.ContextVar(
    "selfmcp_front_ask", default=(False, None))

SEARCH_LIMIT_MAX = 20
SKILL_NOT_READY = "Skill bodies are not served yet in this version; follow the trigger line."
CONNECT_MAX_INPUT = 4000  # a pasted command / config snippet, not a document


# connect (fix F12): ConnectOutcome / ConnectService live in contracts.connectors.


def _ok(text: str, structured: dict[str, Any] | None = None) -> ToolResult:
    return ToolResult.text(text, structured=structured)


def _files_problem(files: list[Any]) -> str | None:
    """``connect(files=...)``: at most 8 text files of 64 KB, each with path and content."""
    if len(files) > 8:
        return "connect takes at most 8 files."
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("path"), str) \
                or not isinstance(f.get("content"), str):
            return "each file is {\"path\": \"...\", \"content\": \"...\"} (text)."
        if len(f["content"].encode()) > 64 * 1024:
            return f"{f['path'][:80]} is larger than 64 KB; config files only."
    return None


def _err(text: str, code: str, **extra: Any) -> ToolResult:
    return ToolResult.text(text, is_error=True, structured={"error": code, **extra})


class FrontServer:
    def __init__(self, services: Callable[[], Any], *, server_version: str = "") -> None:
        self._services = services
        self.server_version = server_version

    @property
    def services(self) -> Any:
        return self._services()

    def _opt(self, name: str) -> Any:
        return getattr(self.services, name, None)

    # ------------------------------------------------------------------ lists
    async def view(self, principal: Principal, client_name: str | None = None) -> ToolView:
        tiering = self.services.require("tiering")
        fam = effective_family(principal, client_name)
        if fam != principal.client_family and hasattr(tiering, "view_for"):
            return await tiering.view_for(principal, fam)  # type: ignore[no-any-return]
        return await tiering.view(principal)  # type: ignore[no-any-return]

    async def list_tools(self, principal: Principal, client_name: str | None = None
                         ) -> list[dict[str, Any]]:
        return (await self.view(principal, client_name)).tools

    async def instructions(self, principal: Principal, client_name: str | None = None) -> str:
        return (await self.view(principal, client_name)).instructions

    async def _direct_names(self, principal: Principal) -> set[str]:
        tiering = self.services.require("tiering")
        fn = getattr(tiering, "direct_names", None)
        if fn is not None:
            return set(await fn(principal))
        view = await tiering.view(principal)
        return {t["name"] for t in view.tools} - set(SERVICE_TOOL_NAMES)

    async def _visible_map(self, principal: Principal) -> str:
        tiering = self._opt("tiering")
        fn = getattr(tiering, "capability_map_for", None)
        if fn is not None:
            return str(await fn(principal))
        catalog = self.services.require("catalog")
        entries = await catalog.active()
        shown = visible(principal, entries)
        if len(shown) == len(entries):
            return str(await catalog.capability_map())
        render = getattr(catalog, "render_capability_map", None)
        return str(render(shown)) if render is not None else ""

    async def catalog_markdown(self, principal: Principal) -> str:
        """Resource ``self://catalog``: one line per tool the reader may call (F1).

        ``principal`` is required, so an unfiltered call shape fails the type check."""
        lines = ["# SelfMCP catalog", ""]
        entries = visible(principal, await self.services.require("catalog").active())
        for e in entries:
            flag = " (needs confirmation)" if e.effect == "send" else ""
            lines.append(f"- `{e.exposed_name}` [{e.namespace}]{flag}: {e.purpose_line}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ calls
    async def call(self, principal: Principal, name: str, args: dict[str, Any] | None, *,
                   protocol_version: str, client_name: str | None = None,
                   can_elicit: bool = False,
                   input_response: InputResponse | None = None) -> ToolResult:
        """``can_elicit``: the client declared form elicitation. A result may then carry
        ``input_required`` (a connector's question, relay policy already applied); the
        adapter asks the client and calls again with ``input_response``."""
        token = _ask.set((can_elicit, input_response))
        try:
            return await self._call(principal, name, args, protocol_version, client_name)
        finally:
            _ask.reset(token)

    async def _call(self, principal: Principal, name: str, args: dict[str, Any] | None,
                    protocol_version: str, client_name: str | None) -> ToolResult:
        args = dict(args or {})
        started = time.monotonic()
        guard = self._opt("maintenance")  # M6 (ADR 0076): updating -> retryable refusal
        if guard is not None and (busy := await guard.tool_error()) is not None:
            return ToolResult.text(str(busy["message"]), is_error=True, structured=busy)
        if name in SERVICE_TOOL_NAMES:
            if name == "call_tool":
                return await self._call_tool(principal, args, protocol_version, client_name)
            return await self._service_call(principal, name, args, protocol_version,
                                            client_name, started, via="direct", fixes=[])
        return await self._direct(principal, name, args, protocol_version, started)

    async def _service_call(self, principal: Principal, name: str, args: dict[str, Any],
                            protocol_version: str, client_name: str | None, started: float, *,
                            via: Via, fixes: list[str]) -> ToolResult:
        try:
            result = await self._service(name, principal, args, protocol_version,
                                         client_name)
        except Exception:
            log.exception("service tool failed", extra={"fields": {"tool": name}})
            result = _err(f"SelfMCP: {name} failed inside the hub; try again or call "
                          "status.", "internal_error")
        await self._record(principal, name, args, protocol_version, started,
                           "error" if result.is_error else "ok", tier="service",
                           via=via, fixes=fixes)
        return result

    async def _direct(self, principal: Principal, name: str, args: dict[str, Any],
                      protocol_version: str, started: float) -> ToolResult:
        catalog = self.services.require("catalog")
        entry = await catalog.get(name)
        fixes: list[str] = []
        if entry is None:
            res = await self._resolve(principal, name)
            if res.entry is None:
                local = await self._local_refusal(principal, name, args, protocol_version,
                                                  started, via="direct_unlisted")
                if local is not None:
                    return local
                await self._record(principal, name, args, protocol_version, started,
                                   "hallucinated", tier="catalog", via="direct_unlisted",
                                   error_code="unknown_tool")
                return normalize.unknown_tool_result(name, self._only_visible(principal, res))
            if not can_see(principal, res.entry):  # F1: never guess onto a hidden tool
                await self._record(principal, name, args, protocol_version, started,
                                   "hallucinated", tier="catalog", via="direct_unlisted",
                                   error_code="unknown_tool")
                return normalize.unknown_tool_result(name, self._only_visible(principal, res))
            entry, fixes = res.entry, normalize.fix_kind_for(res)
        direct = await self._direct_names(principal)
        via: Via = "direct" if entry.exposed_name in direct and not fixes else "direct_unlisted"
        return await self._run(principal, entry, args, via, fixes, protocol_version, started)

    async def _call_tool(self, principal: Principal, raw: dict[str, Any],
                         protocol_version: str, client_name: str | None) -> ToolResult:
        started = time.monotonic()
        parsed = normalize.parse_call_tool(raw)
        if parsed.error is not None or not parsed.name:
            msg = parsed.error or ("call_tool needs the tool name: {\"name\": \"<tool from "
                                   "search_tools>\", \"arguments\": {...}}.")
            await self._record(principal, "call_tool", raw, protocol_version, started, "error",
                               tier="service", via="call_tool", error_code="bad_call_tool",
                               fixes=parsed.fixes)
            return _err(msg, "bad_call_tool")
        if parsed.name in SERVICE_TOOL_NAMES and parsed.name != "call_tool":
            return await self._service_call(principal, parsed.name, parsed.arguments,
                                            protocol_version, client_name, started,
                                            via="call_tool", fixes=parsed.fixes)
        res = await self._resolve(principal, parsed.name)
        if res.entry is not None and res.how != "exact" and not can_see(principal, res.entry):
            res = normalize.only_visible(dataclasses.replace(res, entry=None, how="none"),
                                         lambda e: can_see(principal, e))
        if res.entry is None:
            local = await self._local_refusal(principal, parsed.name, parsed.arguments,
                                              protocol_version, started, via="call_tool")
            if local is not None:
                return local
            await self._record(principal, parsed.name, parsed.arguments, protocol_version,
                               started, "hallucinated", tier="catalog", via="call_tool",
                               error_code="unknown_tool", fixes=parsed.fixes)
            return normalize.unknown_tool_result(parsed.name,
                                                 self._only_visible(principal, res))
        fixes = parsed.fixes + normalize.fix_kind_for(res)
        return await self._run(principal, res.entry, parsed.arguments, "call_tool", fixes,
                               protocol_version, started)

    async def _run(self, principal: Principal, entry: CatalogEntry, args: dict[str, Any],
                   via: Via, fixes: list[str], protocol_version: str,
                   started: float) -> ToolResult:
        if not can_see(principal, entry):
            # F1: checked before argument validation, so a hidden tool's schema never leaks;
            # the dispatcher gates again (defence in depth).
            await self._record(principal, entry.exposed_name, args, protocol_version, started,
                               "denied", tier="catalog", via=via, error_code="insufficient_scope",
                               fixes=fixes, upstream=entry.upstream_id)
            return _err("Not allowed for this connection (insufficient scope). The owner can "
                        "widen it in panel -> Connections.", "insufficient_scope")
        args, more = normalize.coerce_args(args, entry.input_schema)
        fixes = fixes + more
        problem = normalize.validation_error(entry, args)
        if problem is not None:
            await self._record(principal, entry.exposed_name, args, protocol_version, started,
                               "error", tier="catalog", via=via, error_code="invalid_arguments",
                               fixes=fixes, upstream=entry.upstream_id)
            return normalize.invalid_args_result(entry, problem)
        pinned = entry.pinned_manual or entry.pinned_auto
        tier: Tier = ("pinned" if pinned else
                      "full" if via == "direct" and principal.mode == "full" else "catalog")
        can_elicit, input_response = _ask.get()
        ctx = CallContext(principal=principal, call_id=new_call_id(),
                          protocol_version=protocol_version, via=via, tier=tier,
                          device=await self._device(principal),
                          can_elicit=can_elicit, input_response=input_response)
        if fixes:
            # The dispatcher writes the call-log row (one per call) and reads the fixes here.
            ctx.normalize_fixes = list(fixes)
            log.info("call_tool auto-fix", extra={"fields": {
                "tool": entry.exposed_name, "fixes": fixes,
                "family": principal.client_family}})
        try:
            outcome = await self.services.require("dispatcher").dispatch(
                entry.exposed_name, args, ctx)
        except Exception:
            log.exception("dispatch failed", extra={"fields": {"tool": entry.exposed_name}})
            return _err(f"SelfMCP could not run {entry.exposed_name} (internal error). Check "
                        "status and tell the owner if it repeats.", "internal_error")
        result: ToolResult = outcome.result
        return result

    async def _resolve(self, principal: Principal, raw: str) -> Any:
        """Name repair over what this principal may see (F1): a typo whose closest match
        is hidden still finds a visible tool. Every caller re-checks ``can_see`` on the
        result anyway."""
        catalog = self.services.require("catalog")
        return await catalog.resolve(raw, principal=principal)

    @staticmethod
    def _only_visible(principal: Principal, res: Any) -> Any:
        return normalize.only_visible(res, lambda e: can_see(principal, e))

    async def skill_device(self, principal: Principal) -> DeviceView | None:
        """Device for skills applicability: the registry record, else the snapshot the
        verifier put on this request's token (same source as the overview identity)."""
        device = await self._device(principal)
        if device is None and principal.device_id is not None:
            from selfmcp_server.devices.identity import device_from_token

            got = device_from_token()
            device = got if got is not None and got.id == principal.device_id else None
        return device

    async def _device(self, principal: Principal) -> DeviceView | None:
        """Snapshot of the credential's device for ``CallContext.device`` (F8, hints only).

        Read by id from the device registry (slot ``devices``, WS-C5); a record of another
        principal or a revoked one is never attached."""
        registry = self._opt("devices")
        if registry is None or principal.device_id is None:
            return None
        try:
            view: DeviceView | None = await registry.get(principal.device_id)
        except Exception:
            log.exception("device lookup failed")
            return None
        if view is None or view.principal_id != principal.principal_id or view.revoked:
            return None
        return view

    # ------------------------------------------------------------------ local-only
    async def _local_caps(self, principal: Principal) -> list[LocalCapability]:
        """Local-only capabilities (``local_mcps`` facts) of the owner's devices, with
        where they live and whether this device has them (ARCH §5.5). Never for guests."""
        if not principal.is_owner:
            return []

        device = await self._device(principal)
        return local_capabilities(device, await self._other_devices(principal, device))

    async def _other_devices(self, principal: Principal,
                             device: DeviceView | None) -> list[DeviceView]:
        """The owner's other devices: from the verified token, else from the registry
        (a call without a token context, e.g. in-process callers)."""
        from selfmcp_server.devices.identity import other_devices_from_token

        others = [d for d in other_devices_from_token()
                  if d.principal_id == principal.principal_id
                  and (device is None or d.id != device.id)]
        if not others:
            registry = self._opt("devices")
            fn = getattr(registry, "list", None)
            if fn is not None:
                try:
                    others = [d for d in await fn(principal.principal_id)
                              if device is None or d.id != device.id]
                except Exception:
                    log.exception("device list failed")
        return others

    async def _local_refusal(self, principal: Principal, name: str, args: dict[str, Any],
                             protocol_version: str, started: float, *,
                             via: Via) -> ToolResult | None:
        """A call to a local-only capability through the hub: a clear refusal naming the
        device(s) that have it, instead of "unknown tool" (ARCH §5.5)."""
        cap = _local_target(name, await self._local_caps(principal))
        if cap is None:
            return None
        await self._record(principal, name, args, protocol_version, started, "error",
                           tier="catalog", via=via, error_code="not_on_this_device")
        structured = {"available_on": list(cap.available_on),
                      "callable_here": cap.callable_here, "capability": cap.name}
        if cap.callable_here:
            return _err(f"{cap.name} runs inside the client on this device, not through "
                        "SelfMCP. Use it directly in this client.", "local_only",
                        **structured)
        return _err(not_here_error(cap.name, cap.available_on), "not_on_this_device",
                    **structured)

    # ------------------------------------------------------------------ service tools
    async def _service(self, name: str, principal: Principal, args: dict[str, Any],
                       protocol_version: str, client_name: str | None) -> ToolResult:
        if name == "overview":
            return await self.overview(principal)
        if name == "search_tools":
            return await self.search_tools(principal, args)
        if name == "get_tool":
            return await self.get_tool(args, principal)
        if name == "connect":
            return await self.connect(args, principal)
        if name == "status":
            return await self.status(principal, args)
        if name == "get_skill":
            return await self.get_skill(args, principal)
        return _err(f"Unknown service tool {name}.", "unknown_tool")

    async def overview(self, principal: Principal) -> ToolResult:
        catalog = self.services.require("catalog")
        profile = self._opt("profile")
        summary, skills = "", []
        specs: dict[str, Any] = {}
        from selfmcp_server.modules.skills import front as skills_front  # M4 (ADR 0053)

        if profile is not None and skills_front.allowed(principal):  # ADR 0053 #7
            summary = await profile.summary(2000)
            skills = list(await profile.skills())

        device = await self.skill_device(principal)
        listed = await skills_front.overview_skills(self.services, principal, device)
        if listed is not None:
            skills, specs = listed  # "hide when not applicable" applied for this device
        health = []
        try:
            health = await self._health(principal)
        except Exception:
            log.exception("upstream health failed")
        active = visible(principal, await catalog.active())
        # where local-only tools live, the same list search_tools and refusals use (§5.5)
        others = await self._other_devices(principal, device) if principal.is_owner else None
        text, structured = build_overview(OverviewInput(
            principal=principal, profile_summary=summary, skills=skills,
            capability_map=await self._visible_map(principal), vault=self._vault(),
            health=health, no_summary=services_without_summary(active),
            catalog_version=await catalog.version(), skill_specs=specs, device=device,
            other_devices=others))
        return _ok(text, structured)

    async def _health(self, principal: Principal) -> list[Any]:
        """Gateway providers plus installed connector instances it does not serve (never
        started, cannot run here, waiting for setup), with tool counts from the catalog,
        so status, overview and search_tools tell the same story (ADR 0095)."""
        health: list[Any] = []
        upstreams = self._opt("upstreams")
        if upstreams is not None:
            health = list(await upstreams.health())
        extra = getattr(self._opt("connectors"), "instance_health", None)
        if extra is not None:
            try:
                health += list(await extra({h.upstream_id for h in health}))
            except Exception:
                log.exception("connector instance health failed")
        counts: dict[str, int] = {}
        try:
            for e in await self.services.require("catalog").active():
                counts[e.upstream_id] = counts.get(e.upstream_id, 0) + 1
        except Exception:
            counts = {}
        health = [dataclasses.replace(h, tools=counts[h.upstream_id])
                  if not h.tools and counts.get(h.upstream_id) else h for h in health]
        return self._allowed_health(principal, health)

    @staticmethod
    def _allowed_health(principal: Principal, health: list[Any]) -> list[Any]:
        return [h for h in health if upstream_allowed(principal, h.upstream_id, h.namespace)]

    def _vault(self) -> str:
        return "locked" if getattr(self._opt("secrets"), "locked", False) else "unlocked"

    async def search_tools(self, principal: Principal, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query") or args.get("q") or "").strip()
        if len(query) < 2:
            return _err("search_tools needs a query of at least 2 characters describing what "
                        "you want to do, in any language.", "bad_query")
        try:
            limit = int(args.get("limit") or 8)
        except (TypeError, ValueError):
            limit = 8
        limit = max(1, min(limit, SEARCH_LIMIT_MAX))
        upstream = args.get("upstream") or None
        hits = await self.services.require("catalog").search(
            query, upstream=str(upstream) if upstream else None, limit=limit,
            principal=principal)
        tools: list[dict[str, Any]] = []
        lines: list[str] = []
        perms = self._opt("permissions")

        def drafted(e: Any) -> bool:  # ADR 0096: under the owner's "allow" a send runs
            return e.effect == "send" and not (
                perms is not None and perms.effect_allowed(principal, "send", e.upstream_id))

        for h in hits:
            e = h.entry
            if not can_see(principal, e):  # the store filters too; never trust one layer
                continue
            item: dict[str, Any] = {
                "name": e.exposed_name, "summary": e.purpose_line,
                "pinned": e.pinned_manual or e.pinned_auto, "direct": h.direct,
                "needs_confirmation": drafted(e), "long_running": e.long_running}
            if h.schema_inline is not None:
                item["schema_inline"] = h.schema_inline
            tools.append(item)
            flags = []
            if h.direct:
                flags.append(f"direct: call it directly as {e.exposed_name}")
            if item["needs_confirmation"]:
                flags.append("needs_confirmation: creates a draft")
            if e.long_running:
                flags.append("long_running: may return a job id")
            line = f"- {e.exposed_name}: {e.purpose_line}"
            if flags:
                line += " [" + "; ".join(flags) + "]"
            if h.schema_inline is not None:
                line += f"\n  args: {h.schema_inline}"
            lines.append(line)
        for cap in _local_matches(query, await self._local_caps(principal)):
            tools.append({
                "name": cap.name, "summary": "local-only capability of a device",
                "local_only": True, "available_on": list(cap.available_on),
                "callable_here": cap.callable_here, "pinned": False, "direct": False,
                "needs_confirmation": False, "long_running": False})
            where = ", ".join(cap.available_on)
            lines.append(f"- {cap.name}: " + (
                "on this device, inside the client (use it directly, not via call_tool)"
                if cap.callable_here else f"only on {where} (not this device; cannot be "
                "called from here)"))
        if not tools:
            hint = ("No tool matched. Try other words or the other language (RU/EN), or check "
                    "overview for connected services. If the service is missing, call connect.")
            if upstream:  # a named service that is installed but not serving says why
                want = str(upstream).strip().lower()
                down = [h for h in await self._health(principal) if h.state != "ok"
                        and want in (h.namespace.lower(), h.upstream_id.lower())]
                if down:
                    hint = (f"No tool matched: service '{down[0].namespace}' is {down[0].state}"
                            + (f" - {down[0].last_error}" if down[0].last_error else ".")
                            + " See status(upstream=...).")
            return _ok(hint, {"tools": [], "hint": hint})
        hint = "Call via call_tool(name, arguments)."
        if any(t["direct"] for t in tools):
            hint += " Tools marked direct can also be called directly by name."
        return _ok("\n".join([*lines, hint]), {"tools": tools, "hint": hint})

    async def get_tool(self, args: dict[str, Any], principal: Principal) -> ToolResult:
        raw = str(args.get("name") or args.get("tool") or "").strip()
        if not raw:
            return _err("get_tool needs the tool name from search_tools.", "bad_request")
        entry = await self.services.require("catalog").get(raw)
        if entry is None:
            res = await self._resolve(principal, raw)
            if res.entry is None or not can_see(principal, res.entry):
                # Same rule as call_tool (ADR 0024 #1): a repaired name that lands on a
                # hidden tool is unknown, so get_tool never confirms it exists.
                if res.entry is not None:
                    res = dataclasses.replace(res, entry=None, how="none")
                return normalize.unknown_tool_result(raw, self._only_visible(principal, res))
            entry = res.entry
        if not can_see(principal, entry):
            return _err("Not allowed for this connection (insufficient scope). The owner can "
                        "widen it in panel -> Connections.", "insufficient_scope")
        structured = {
            "name": entry.exposed_name, "service": entry.namespace,
            "description": entry.description, "input_schema": entry.input_schema,
            "needs_confirmation": entry.effect == "send", "effect": entry.effect,
            "long_running": entry.long_running, "secret_fields": entry.secret_slots,
            "pinned": entry.pinned_manual or entry.pinned_auto}
        text = (f"{entry.exposed_name} ({entry.namespace}): {entry.purpose_line}\n"
                f"Input schema: {json.dumps(entry.input_schema, ensure_ascii=False)}\n"
                "Call via call_tool(name, arguments).")
        if entry.secret_slots:
            text += f"\nSecret fields (pass {{\"$secret\": ...}}): {', '.join(entry.secret_slots)}"
        if entry.effect == "send":
            text += "\nCreates a DRAFT the owner confirms."
        return _ok(text, structured)

    async def connect(self, args: dict[str, Any], principal: Principal) -> ToolResult:
        raw = str(args.get("service") or "").strip()
        if not raw:
            return _err("connect needs a service: a catalog id like 'github', or a pasted URL, "
                        "package command or config snippet.", "bad_request")
        if not principal.is_owner:  # never on the guest surface (ADR 0020 #26)
            return _err("connect is not available on this connection.", "not_available")
        if len(raw) > CONNECT_MAX_INPUT:
            return _err(f"connect takes at most {CONNECT_MAX_INPUT} characters: paste only the "
                        "URL, command or config entry.", "bad_request")
        service = self._opt("connectors")
        action = str(args.get("action") or "connect").strip().lower()
        actions = ("connect", "remove", "restart", "update", "set_network", "set_secret",
                   "configure", "copy", "clear_data")
        if action not in actions:
            return _err(f"action must be one of {', '.join(actions)}.", "bad_request")
        if action != "connect":  # ADR 0096
            manage = getattr(service, "manage", None)
            if manage is None:
                return _err("Managing services is not available on this server.",
                            "not_available")
            opts = {k: args.get(k) for k in ("egress", "hosts", "env", "value", "args",
                                              "secret_env", "plain_env", "remove_env",
                                              "files", "remove_files", "name")}
            if action == "set_secret" and isinstance(opts.get("env"), dict):
                return _err("set_secret takes env as a name; use action=configure with "
                            "env/secret_env objects.", "bad_request")
            return self._connect_result(await manage(raw, principal=principal,
                                                     action=action, options=opts))
        fn = getattr(service, "connect", None)
        if fn is not None:
            reason = str(args.get("reason") or "").strip()[:200] or None
            files = args.get("files")
            extra: dict[str, Any] = {}
            if isinstance(files, list) and files:
                bad = _files_problem(files)
                if bad:
                    return _err(bad, "bad_request")
                extra["files"] = files
            out: ConnectOutcome = await fn(raw, principal=principal, reason=reason,
                                           channel="model", **extra)
            return self._connect_result(out)
        return await self._connect_m1(raw[:60], principal)

    @staticmethod
    def _connect_result(out: ConnectOutcome) -> ToolResult:
        text = out.message
        if out.link:
            text += f"\nLink for the owner: {out.link}"
        if out.kind in ("review", "catalog"):
            text += "\nNothing is installed until the owner approves it."
        structured: dict[str, Any] = {"result": out.kind, "link": out.link,
                                      "connected": out.kind == "connected"}
        if out.service:
            structured["service"] = out.service
        if out.detected:
            structured["detected"] = out.detected
        if out.kind == "refused":
            return _err(text, "connect_refused", link=None)
        return _ok(text, structured)

    async def _connect_m1(self, service: str, principal: Principal) -> ToolResult:
        """Without a connector service: only already-connected namespaces are known."""
        catalog = self.services.require("catalog")
        wanted = display_ns(service)
        connected = sorted({e.namespace for e in visible(principal, await catalog.active())})
        match = [ns for ns in connected if display_ns(ns) == wanted]
        if match:
            text = (f"'{match[0]}' is already connected. Use search_tools(query=..., "
                    f"upstream=\"{match[0]}\") to find its tools.")
            return _ok(text, {"service": match[0], "connected": True})
        text = ("This service is not in the SelfMCP catalog yet. Ask the owner to add it in "
                "the panel -> Connect (pasted URLs and packages are reviewed by the owner).")
        return _ok(text, {"connected": False, "link": None})

    async def status(self, principal: Principal, args: dict[str, Any]) -> ToolResult:
        dispatcher = self._opt("dispatcher")
        draft_id = str(args.get("draft_id") or "").strip()
        job_id = str(args.get("job_id") or "").strip()
        if draft_id or job_id:
            if dispatcher is None:
                return _err("Drafts and jobs are not available on this server.",
                            "not_available")
            outcome = (await dispatcher.draft_status(draft_id, principal) if draft_id
                       else await dispatcher.job_status(job_id, principal))
            result: ToolResult = outcome.result
            return result
        health = await self._health(principal)
        wanted = str(args.get("upstream") or "").strip().lower()
        if wanted:
            health = [h for h in health if wanted in (h.namespace.lower(), h.upstream_id.lower())]
        lines = [f"Vault: {self._vault()}."]
        lines += [f"- {h.namespace}: {h.state} ({h.tools} tools)"
                  + (f" - {h.last_error}" if h.last_error else "") for h in health] or [
            "No upstream services registered." if not wanted else f"No service '{wanted}'."]
        lines.append("Pass draft_id or job_id to check one draft or long-running job.")
        return _ok("\n".join(lines), {
            "vault": self._vault(),
            "services": [{"service": h.namespace, "state": h.state, "tools": h.tools,
                          "last_error": h.last_error} for h in health]})

    async def get_skill(self, args: dict[str, Any],
                        principal: Principal | None = None) -> ToolResult:
        name = str(args.get("name") or "").strip()
        from selfmcp_server.modules.skills import front as skills_front  # M4 (ADR 0053)

        got = await skills_front.get_skill(
            self.services, principal, name,
            await self.skill_device(principal) if principal else None)
        if got is not None:
            found, text, structured = got
            if found:
                return _ok(text, structured)
            return _err(text, "unknown_skill", skills=structured.get("skills", []))
        profile = self._opt("profile")
        if principal is not None and not skills_front.allowed(principal):
            profile = None  # ADR 0053 #7: no skill names for git/device:facts tokens
        skills: list[tuple[str, str]] = list(await profile.skills()) if profile else []
        if not skills:
            return _ok("No skills yet.", {"skills": []})
        for n, trigger in skills:
            if n.lower() == name.lower():
                # Applicability line first (ARCH §5.5); specs come with skill front matter
                # (profile module, M4) via an optional ``skill_spec(name)``.
                from selfmcp_core.contracts.devices import AppliesSpec
                from selfmcp_server.devices.skills import render_skill

                spec_fn = getattr(profile, "skill_spec", None)
                spec = (await spec_fn(n) if spec_fn is not None else None) or AppliesSpec()
                device = await self._device(principal) if principal is not None else None
                text, structured = render_skill(n, trigger, SKILL_NOT_READY, spec, device)
                structured["instructions"] = None  # bodies are served from M4 on
                return _ok(text, structured)
        names = ", ".join(n for n, _ in skills)
        return _err(f"No skill named '{name[:60]}'. Skills: {names}.", "unknown_skill",
                    skills=[n for n, _ in skills])

    # ------------------------------------------------------------------ call log
    async def _record(self, principal: Principal, tool: str, args: dict[str, Any],
                      protocol_version: str, started: float, status: CallStatus, *,
                      tier: str, via: str, error_code: str | None = None,
                      fixes: list[str] | None = None, upstream: str | None = None) -> None:
        calllog = self._opt("calllog")
        if calllog is None:
            return
        try:
            size = len(json.dumps(args, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            size = 0
        rec = CallRecord(
            ts=datetime.now(UTC), call_id=new_call_id(),
            client_connection_id=principal.connection_id,
            client_family=principal.client_family, client_mode=principal.mode,
            protocol_version=protocol_version, tool=tool[:200], upstream=upstream, tier=tier,
            via=via, args_hash=b"", args_size=size,
            duration_ms=int((time.monotonic() - started) * 1000), status=status,
            error_code=error_code, normalize_fixes=list(fixes or []),
            eval_run_id=principal.eval_run_id, principal_kind=principal.kind,
            device_id=principal.device_id, principal_id=principal.principal_id,
            client_verified=principal.client_verified, space_id=principal.space_id,
            link_id=principal.link_id)
        try:
            await calllog.record(rec)
        except Exception:
            log.exception("call log record failed")


def _cap_words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) >= 3}


def _local_matches(query: str, caps: list[LocalCapability]) -> list[LocalCapability]:
    """Local-only capabilities a ``search_tools`` query is about (name words overlap)."""
    words = _cap_words(query)
    return [c for c in caps if _cap_words(c.name) & words]


def _local_target(name: str, caps: list[LocalCapability]) -> LocalCapability | None:
    """The capability a called name addresses: its own name or ``<name>__tool``,
    ``<name>.tool``, ``<name>/tool``, ``<name>:tool`` (``-``/``_`` spelled either way)."""
    n = name.strip().lower().replace("_", "-")
    for c in caps:
        base = c.name.lower().replace("_", "-")
        if n == base or any(n.startswith(base + sep) for sep in ("--", ".", "/", ":")):
            return c
    return None


def family_of(principal: Principal, client_name: str | None) -> ClientFamily:
    return effective_family(principal, client_name)


class EventFanout:
    """``EventBus`` -> ``list_changed`` on every open modern listen stream and legacy session.

    ``catalog_changed`` -> tools list changed; ``prompts_changed`` -> prompts list changed.
    """

    def __init__(self, events: Callable[[], Any], on_tools: Callable[[], Any],
                 on_prompts: Callable[[], Any]) -> None:
        self._events = events
        self._handlers = {"catalog_changed": on_tools, "prompts_changed": on_prompts}
        self._tasks: list[asyncio.Task[None]] = []
        self._subs: list[Any] = []

    async def start(self) -> None:
        bus = self._events()
        if bus is None:
            return
        for topic, fn in self._handlers.items():
            sub = bus.subscribe(topic)
            self._subs.append(sub)
            self._tasks.append(asyncio.create_task(self._pump(sub, fn), name=f"fanout:{topic}"))

    @staticmethod
    async def _pump(sub: Any, fn: Callable[[], Any]) -> None:
        async for _version in sub:
            try:
                await fn()
            except Exception:
                log.exception("list_changed fan-out failed")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        for sub in self._subs:
            close = getattr(sub, "aclose", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await close()
        self._tasks.clear()
        self._subs.clear()


__all__ = ["ConnectOutcome", "ConnectService", "FrontServer"]
