"""Protocol-independent MCP front: tool lists, instructions, service tools, call routing.

``sdk_adapter`` turns MCP requests into calls on ``FrontServer``; nothing here imports the
SDK. Services are read from the app context at call time (``ctx.services``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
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
    Principal,
    ToolResult,
    ToolView,
)
from selfmcp_core.contracts.dispatch import Tier, Via
from selfmcp_core.ids import call_id as new_call_id
from selfmcp_server.catalog.capability_map import display_ns, services_without_summary
from selfmcp_server.mcp_front import normalize
from selfmcp_server.mcp_front.client_detect import effective_family
from selfmcp_server.mcp_front.overview import OverviewInput, build_overview
from selfmcp_server.mcp_front.service_tools import SERVICE_TOOL_NAMES

log = logging.getLogger(__name__)

SEARCH_LIMIT_MAX = 20
SKILL_NOT_READY = "Skill bodies are not served yet in this version; follow the trigger line."


def _ok(text: str, structured: dict[str, Any] | None = None) -> ToolResult:
    return ToolResult.text(text, structured=structured)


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

    async def catalog_markdown(self) -> str:
        """Resource ``self://catalog``: one line per active tool (resource readers only)."""
        lines = ["# SelfMCP catalog", ""]
        for e in await self.services.require("catalog").active():
            flag = " (needs confirmation)" if e.effect == "send" else ""
            lines.append(f"- `{e.exposed_name}` [{e.namespace}]{flag}: {e.purpose_line}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ calls
    async def call(self, principal: Principal, name: str, args: dict[str, Any] | None, *,
                   protocol_version: str, client_name: str | None = None) -> ToolResult:
        args = dict(args or {})
        started = time.monotonic()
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
            res = await catalog.resolve(name)
            if res.entry is None:
                await self._record(principal, name, args, protocol_version, started,
                                   "hallucinated", tier="catalog", via="direct_unlisted",
                                   error_code="unknown_tool")
                return normalize.unknown_tool_result(name, res)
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
        catalog = self.services.require("catalog")
        res = await catalog.resolve(parsed.name)
        if res.entry is None:
            await self._record(principal, parsed.name, parsed.arguments, protocol_version,
                               started, "hallucinated", tier="catalog", via="call_tool",
                               error_code="unknown_tool", fixes=parsed.fixes)
            return normalize.unknown_tool_result(parsed.name, res)
        fixes = parsed.fixes + normalize.fix_kind_for(res)
        return await self._run(principal, res.entry, parsed.arguments, "call_tool", fixes,
                               protocol_version, started)

    async def _run(self, principal: Principal, entry: CatalogEntry, args: dict[str, Any],
                   via: Via, fixes: list[str], protocol_version: str,
                   started: float) -> ToolResult:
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
        ctx = CallContext(principal=principal, call_id=new_call_id(),
                          protocol_version=protocol_version, via=via, tier=tier)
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

    # ------------------------------------------------------------------ service tools
    async def _service(self, name: str, principal: Principal, args: dict[str, Any],
                       protocol_version: str, client_name: str | None) -> ToolResult:
        if name == "overview":
            return await self.overview(principal)
        if name == "search_tools":
            return await self.search_tools(principal, args)
        if name == "get_tool":
            return await self.get_tool(args)
        if name == "connect":
            return await self.connect(args)
        if name == "status":
            return await self.status(principal, args)
        if name == "get_skill":
            return await self.get_skill(args)
        return _err(f"Unknown service tool {name}.", "unknown_tool")

    async def overview(self, principal: Principal) -> ToolResult:
        catalog = self.services.require("catalog")
        profile = self._opt("profile")
        summary, skills = "", []
        if profile is not None:
            summary = await profile.summary(2000)
            skills = list(await profile.skills())
        health = []
        upstreams = self._opt("upstreams")
        if upstreams is not None:
            try:
                health = list(await upstreams.health())
            except Exception:
                log.exception("upstream health failed")
        active = await catalog.active()
        text, structured = build_overview(OverviewInput(
            principal=principal, profile_summary=summary, skills=skills,
            capability_map=await catalog.capability_map(), vault=self._vault(),
            health=health, no_summary=services_without_summary(active),
            catalog_version=await catalog.version()))
        return _ok(text, structured)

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
        for h in hits:
            e = h.entry
            item: dict[str, Any] = {
                "name": e.exposed_name, "summary": e.purpose_line,
                "pinned": e.pinned_manual or e.pinned_auto, "direct": h.direct,
                "needs_confirmation": e.effect == "send", "long_running": e.long_running}
            if h.schema_inline is not None:
                item["schema_inline"] = h.schema_inline
            tools.append(item)
            flags = []
            if h.direct:
                flags.append(f"direct: call it directly as {e.exposed_name}")
            if e.effect == "send":
                flags.append("needs_confirmation: creates a draft")
            if e.long_running:
                flags.append("long_running: may return a job id")
            line = f"- {e.exposed_name}: {e.purpose_line}"
            if flags:
                line += " [" + "; ".join(flags) + "]"
            if h.schema_inline is not None:
                line += f"\n  args: {h.schema_inline}"
            lines.append(line)
        if not tools:
            hint = ("No tool matched. Try other words or the other language (RU/EN), or check "
                    "overview for connected services. If the service is missing, call connect.")
            return _ok(hint, {"tools": [], "hint": hint})
        hint = "Call via call_tool(name, arguments)."
        if any(t["direct"] for t in tools):
            hint += " Tools marked direct can also be called directly by name."
        return _ok("\n".join([*lines, hint]), {"tools": tools, "hint": hint})

    async def _lookup(self, raw: str) -> tuple[CatalogEntry | None, Any]:
        catalog = self.services.require("catalog")
        entry = await catalog.get(raw)
        if entry is not None:
            return entry, None
        res = await catalog.resolve(raw)
        return res.entry, res

    async def get_tool(self, args: dict[str, Any]) -> ToolResult:
        raw = str(args.get("name") or args.get("tool") or "").strip()
        if not raw:
            return _err("get_tool needs the tool name from search_tools.", "bad_request")
        entry, res = await self._lookup(raw)
        if entry is None:
            return normalize.unknown_tool_result(raw, res)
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

    async def connect(self, args: dict[str, Any]) -> ToolResult:
        service = str(args.get("service") or "").strip()[:60]
        if not service:
            return _err("connect needs a service name, e.g. 'github'.", "bad_request")
        catalog = self.services.require("catalog")
        wanted = display_ns(service)
        connected = sorted({e.namespace for e in await catalog.active()})
        match = [ns for ns in connected if display_ns(ns) == wanted]
        if match:
            text = (f"'{match[0]}' is already connected. Use search_tools(query=..., "
                    f"upstream=\"{match[0]}\") to find its tools.")
            return _ok(text, {"service": match[0], "connected": True})
        text = ("This service is not in the SelfMCP catalog yet. Ask the owner to add it in "
                "the panel -> Connect -> Custom (custom URLs and packages are added by the "
                "owner only).")
        return _ok(text, {"service": service, "connected": False, "link": None})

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
        health = []
        upstreams = self._opt("upstreams")
        if upstreams is not None:
            health = list(await upstreams.health())
        wanted = str(args.get("upstream") or "").strip().lower()
        if wanted:
            health = [h for h in health if wanted in (h.namespace.lower(), h.upstream_id.lower())]
        lines = [f"Vault: {self._vault()}."]
        lines += [f"- {h.namespace}: {h.state} ({h.tools} tools)" for h in health] or [
            "No upstream services registered." if not wanted else f"No service '{wanted}'."]
        lines.append("Pass draft_id or job_id to check one draft or long-running job.")
        return _ok("\n".join(lines), {
            "vault": self._vault(),
            "services": [{"service": h.namespace, "state": h.state, "tools": h.tools,
                          "last_error": h.last_error} for h in health]})

    async def get_skill(self, args: dict[str, Any]) -> ToolResult:
        name = str(args.get("name") or "").strip()
        profile = self._opt("profile")
        skills: list[tuple[str, str]] = list(await profile.skills()) if profile else []
        if not skills:
            return _ok("No skills yet.", {"skills": []})
        for n, trigger in skills:
            if n.lower() == name.lower():
                return _ok(f"Skill {n}: {trigger}\n{SKILL_NOT_READY}",
                           {"name": n, "trigger": trigger, "instructions": None})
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
            device_id=principal.device_id)
        try:
            await calllog.record(rec)
        except Exception:
            log.exception("call log record failed")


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
