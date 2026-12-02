"""``overview`` result (ARCH §3.4, ADR 0004): who is talking, profile, services, skills,
vault, health and hints. Always live (read at call time), at most 6,000 chars.

The identity line is rendered by the server from the credential, never from client input.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from selfmcp_core.contracts import Principal, UpstreamHealth

log = logging.getLogger(__name__)

MAX_OVERVIEW = 6000
PROFILE_MAX = 2000


@dataclass
class OverviewInput:
    principal: Principal
    profile_summary: str = ""
    skills: list[tuple[str, str]] = field(default_factory=list)
    capability_map: str = ""
    vault: str = "unlocked"
    health: list[UpstreamHealth] = field(default_factory=list)
    no_summary: list[str] = field(default_factory=list)
    catalog_version: int = 0


def identity_line(p: Principal) -> str:
    who = "a GUEST" if p.kind == "guest" else "the OWNER"
    device = "device not registered yet" if p.device_id is None else "registered device"
    line = (f"You are talking to {who} through {p.client_label or p.client_family} "
            f"({p.client_family}, {p.mode} mode, {device}).")
    if p.kind == "guest":
        line += " Access is limited to one shared space."
    return line


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def build_overview(inp: OverviewInput) -> tuple[str, dict[str, Any]]:
    p = inp.principal
    sections = [identity_line(p)]
    profile = _cut(inp.profile_summary.strip(), PROFILE_MAX) if inp.profile_summary else ""
    sections.append("Owner profile:\n" + (profile or "(no profile yet)"))
    sections.append("Connected services (use search_tools to find their tools):\n"
                    + (inp.capability_map.strip() or "none yet"))
    if inp.skills:
        sections.append("Skills (call get_skill with the name, then follow it):\n" + "\n".join(
            f"- {n}: {t}" for n, t in inp.skills))
    else:
        sections.append("Skills: none yet.")
    sections.append(f"Vault: {inp.vault}. Never ask the owner for passwords; pass "
                    "{\"$secret\": \"<item>/<field>\"} in fields marked secret.")
    bad = [h for h in inp.health if h.state != "ok"]
    if bad:
        sections.append("Service problems:\n" + "\n".join(
            f"- {h.namespace}: {h.state}" for h in bad))
    sections.append("Drafts and long jobs: sending creates a draft the owner confirms; check "
                    "status(draft_id=...) or status(job_id=...) before saying anything was "
                    "sent or finished.")
    if inp.no_summary:
        sections.append("Services without a summary yet: " + ", ".join(inp.no_summary)
                        + ". Their tools are still found by search_tools.")
    text = _cut("\n\n".join(sections), MAX_OVERVIEW)
    structured: dict[str, Any] = {
        "principal": {"kind": p.kind, "client": p.client_label, "family": p.client_family,
                      "mode": p.mode,
                      "device_id": str(p.device_id) if p.device_id else None},
        "profile": profile,
        "services": [ln for ln in inp.capability_map.splitlines() if ln.strip()],
        "skills": [{"name": n, "trigger": t} for n, t in inp.skills],
        "vault": inp.vault,
        "health": [{"service": h.namespace, "state": h.state, "tools": h.tools}
                   for h in inp.health],
        "services_without_summary": inp.no_summary,
        "catalog_version": inp.catalog_version,
    }
    return text, structured
