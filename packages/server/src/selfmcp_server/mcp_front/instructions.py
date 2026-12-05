"""MCP ``instructions`` renderer (ARCH §3.4): headline + profile + capability map + skills.

The first 512 chars (the headline) are self-contained and carry the four rules (Codex reads
only those). The whole text fits the per-family budget. Instructions are a bonus channel:
everything here is also reachable through ``overview`` and tool descriptions.
"""

from __future__ import annotations

from collections.abc import Sequence

from selfmcp_core.contracts import ClientFamily

BUDGETS: dict[str, int] = {"claude-code": 4000, "codex": 6000, "claude-web": 12000,
                           "other": 8000}
HEADLINE_MAX = 512
PROFILE_MAX = 2000

RULES = (
    "1) Call overview at the start of conversations about the owner.",
    "2) Call search_tools before saying you can't do something.",
    "3) A send may be a draft the owner confirms - say \"sent\" only when the result says so.",
    "4) Never ask for passwords; use {\"$secret\":...}.",
    # ADR 0096: moving an MCP from the client config is one call, no copying by hand
    "5) To add an MCP, pass its whole client config entry (URL + headers, or command + env) "
    "to connect in one call.",
)


def budget(family: ClientFamily | str) -> int:
    return BUDGETS.get(family, BUDGETS["other"])


def headline(n_services: int, vault: str) -> str:
    text = (
        "You are connected to SelfMCP, the owner's personal hub (\"self\"): profile, notes, "
        f"skills, vault and {n_services} connected service{'s' if n_services != 1 else ''}. "
        + " ".join(RULES) + f" Vault: {vault}."
    )
    assert len(text) <= HEADLINE_MAX, len(text)
    return text


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rsplit(" ", 1)[0] + "…"


def render_instructions(*, family: ClientFamily | str, capability_map: str, n_services: int,
                        profile_summary: str = "", skills: Sequence[tuple[str, str]] = (),
                        vault: str = "unlocked", canary: str | None = None) -> str:
    limit = budget(family)
    parts = [headline(n_services, vault)]
    if canary:
        parts.append(f"Canary: {canary}")
    services = capability_map.strip() or "none yet (ask the owner to connect one)"
    parts.append("Connected services (find tools with search_tools):\n" + services)
    if skills:
        lines = [f"- {name}: {trigger}" for name, trigger in skills]
        parts.append("Owner's skills (load with get_skill):\n" + "\n".join(lines))
    fixed = "\n\n".join(parts)
    room = limit - len(fixed) - len("\n\nOwner profile:\n")
    if profile_summary.strip() and room > 80:
        parts.insert(2 if canary else 1,
                     "Owner profile:\n" + _cut(profile_summary, min(room, PROFILE_MAX)))
    text = "\n\n".join(parts)
    return _cut(text, limit)
