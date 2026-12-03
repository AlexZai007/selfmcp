"""MCP front glue for skills and profile (prompts, resources, Skills extension).

The MCP front (``mcp_front.server`` / ``sdk_adapter``) calls these with the request's
principal and device; everything here reads slots ``skills`` and ``profile`` and returns
plain dicts the SDK validates. Owner principals only: guests have their own surface (M7).
"""

from __future__ import annotations

from typing import Any

from selfmcp_core.contracts import Principal
from selfmcp_core.contracts.devices import DeviceView
from selfmcp_core.contracts.scopes import ALL_ACCESS, MCP_EXPANSION
from selfmcp_core.contracts.skills import PROFILE_PROMPT, PROFILE_RESOURCE_URI
from selfmcp_server.modules.skills import surfaces

_MCP_SCOPES = frozenset({ALL_ACCESS, *MCP_EXPANSION})
PROFILE_RESOURCE = {"uri": PROFILE_RESOURCE_URI, "name": "profile", "mimeType": "text/markdown",
                    "description": "SelfMCP: the owner's full profile (who they are, how they "
                                   "work)."}


def allowed(principal: Principal) -> bool:
    """Owner with an MCP scope: a ``git`` or ``device:facts`` token reads no skills or
    profile even if it reaches ``/mcp`` (ADR 0053 #7)."""
    return principal.is_owner and bool(set(principal.scopes) & _MCP_SCOPES)


def _store(services: Any) -> Any:
    return getattr(services, "skills", None)


def _profile(services: Any) -> Any:
    """The M4 profile store (has ``full``); the M1 ``ProfileSource`` has no full text."""
    p = getattr(services, "profile", None)
    return p if p is not None and hasattr(p, "full") else None


def extension_capability(services: Any) -> dict[str, dict[str, Any]]:
    return {surfaces.EXTENSION: {}} if _store(services) is not None else {}


async def list_prompts(services: Any, principal: Principal,
                       device: DeviceView | None) -> list[dict[str, Any]]:
    if not allowed(principal):
        return []
    return await surfaces.prompt_defs(_store(services), device,
                                      with_profile=_profile(services) is not None)


async def get_prompt(services: Any, principal: Principal, name: str,
                     device: DeviceView | None) -> dict[str, Any] | None:
    if not allowed(principal):
        return None
    profile = _profile(services)
    if name == PROFILE_PROMPT and profile is not None:
        return surfaces.profile_prompt((await profile.full()).text)
    store = _store(services)
    if store is None:
        return None
    return await surfaces.skill_prompt(store, name, device)


async def list_resources(services: Any, principal: Principal,
                         device: DeviceView | None) -> list[dict[str, Any]]:
    if not allowed(principal):
        return []
    out = [dict(PROFILE_RESOURCE)] if _profile(services) is not None else []
    store = _store(services)
    if store is not None:
        out += await surfaces.skill_resources(store, device)
    return out


async def read_resource(services: Any, principal: Principal,
                        uri: str) -> dict[str, Any] | None:
    """``resources/read`` contents for ``self://profile`` and ``skill://``; None = not ours."""
    if not allowed(principal):
        return None
    profile = _profile(services)
    if uri == PROFILE_RESOURCE_URI and profile is not None:
        return {"uri": uri, "mimeType": "text/markdown", "text": (await profile.full()).text}
    store = _store(services)
    if store is not None and uri.startswith(surfaces.SKILL_SCHEME):
        return await surfaces.read_skill_resource(store, uri)
    return None


async def skills_list(services: Any, principal: Principal,
                      device: DeviceView | None) -> dict[str, Any]:
    store = _store(services)
    if store is None or not allowed(principal):
        return {"resultType": "complete", "skills": [], "ttlMs": surfaces.LIST_TTL_MS,
                "cacheScope": "private"}
    return await surfaces.extension_list(store, device)


async def skills_get(services: Any, principal: Principal, uri: str) -> dict[str, Any] | None:
    store = _store(services)
    if store is None or not allowed(principal):
        return None
    return await surfaces.extension_get(store, uri)


async def overview_skills(services: Any, principal: Principal, device: DeviceView | None
                          ) -> tuple[list[tuple[str, str]], dict[str, Any]] | None:
    store = _store(services)
    if store is None:
        return None
    if not allowed(principal):
        return [], {}
    skills, specs = await surfaces.overview_skills(store, device)
    return skills, dict(specs)


async def get_skill(services: Any, principal: Principal | None, name: str,
                    device: DeviceView | None) -> tuple[bool, str, dict[str, Any]] | None:
    store = _store(services)
    if store is None:
        return None
    if principal is not None and not allowed(principal):
        return False, "No skills on this connection.", {"error": "unknown_skill",
                                                        "skills": []}
    return await surfaces.get_skill(store, name, device)
