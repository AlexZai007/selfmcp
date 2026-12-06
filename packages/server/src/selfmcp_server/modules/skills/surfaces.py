"""What clients see of the skills: ``get_skill``, MCP prompts (``/self:<name>``), the Skills
extension (``skills/list``, ``skills/get``, ``skill://`` resources) and the overview list.

Pure builders over a ``DiskSkillStore``-like object; the MCP front calls them. One hiding
rule for all lists (``contracts.skills.skill_listed``): only a definite ``does_not_apply``
of a skill the owner set to "hide when not applicable" hides it, and reading by name
(``get_skill``, ``skills/get``, ``prompts/get``, ``resources/read``) always works.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from selfmcp_core.contracts.devices import DeviceView
from selfmcp_core.contracts.skills import (
    PROFILE_PROMPT,
    Skill,
    SkillDoc,
    SkillSurface,
    SkillView,
    skill_listed,
)
from selfmcp_server.devices.skills import render_skill
from selfmcp_server.modules.skills.store import SKILL_FILE, LoadedSkill, safe_rel

SKILL_SCHEME = "skill://"
EXTENSION = "io.modelcontextprotocol/skills"
LIST_TTL_MS = 60_000
TEXT_SUFFIXES = (".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".csv", ".py",
                 ".sh", ".js", ".ts", ".toml", ".html", ".xml")


class SkillSource(Protocol):
    async def list(self) -> Sequence[Skill]: ...
    async def get(self, name: str) -> SkillDoc | None: ...
    async def views(self, device: DeviceView | None) -> Sequence[SkillView]: ...


def skill_uri(name: str, rel: str = SKILL_FILE) -> str:
    return f"{SKILL_SCHEME}{name}/{rel}"


def parse_skill_uri(uri: str) -> tuple[str, str] | None:
    """``skill://<name>/<rel>`` → (name, rel); None for anything else."""
    if not uri.startswith(SKILL_SCHEME):
        return None
    rest = uri[len(SKILL_SCHEME):]
    name, _, rel = rest.partition("/")
    if not name or not rel or not safe_rel(rel):
        return None
    return name, rel


async def _used(store: Any, name: str) -> None:
    """Per-skill use count (owner's Skills screen); a store without one is fine."""
    note = getattr(store, "note_use", None)
    if note is not None:
        await note(name)


async def listed(store: SkillSource, device: DeviceView | None,
                 surface: SkillSurface) -> list[SkillView]:
    return [v for v in await store.views(device) if skill_listed(v.skill, v.applicability,
                                                                  surface)]


def mime_of(rel: str) -> str:
    low = rel.lower()
    if low.endswith((".md", ".markdown")):
        return "text/markdown"
    if low.endswith(".json"):
        return "application/json"
    if low.endswith(TEXT_SUFFIXES):
        return "text/plain"
    return "application/octet-stream"


# ------------------------------------------------------------------ get_skill

async def get_skill(store: SkillSource, name: str,
                    device: DeviceView | None) -> tuple[bool, str, dict[str, Any]]:
    """``(found, text, structured)`` for the ``get_skill`` service tool. The applicability
    line comes first (ARCH §5.5), then the trigger, then the body."""
    doc = await store.get(name) if name else None
    if doc is None:
        names = [s.name for s in await store.list()]
        if not names:
            return False, "No skills yet.", {"error": "unknown_skill", "skills": []}
        return False, (f"No skill named '{name[:60]}'. Skills: {', '.join(names)}."), {
            "error": "unknown_skill", "skills": names}
    s = doc.skill
    await _used(store, s.name)
    text, structured = render_skill(s.name, s.trigger, doc.body.strip(), s.applies, device)
    structured["files"] = [skill_uri(s.name, f) for f in s.files]
    if s.files:
        text += ("\n\nSupporting files (read the resource when the steps need it): "
                 + ", ".join(skill_uri(s.name, f) for f in s.files))
    return True, text, structured


# ------------------------------------------------------------------ prompts

def prompt_def(skill: Skill) -> dict[str, Any]:
    return {"name": skill.name, "title": skill.name, "description": skill.description}


PROFILE_PROMPT_DEF: dict[str, Any] = {
    "name": PROFILE_PROMPT, "title": "profile",
    "description": "Load the owner's full profile (who they are, how they work) into the "
                   "conversation."}


async def prompt_defs(store: SkillSource | None, device: DeviceView | None, *,
                      with_profile: bool) -> list[dict[str, Any]]:
    out = [dict(PROFILE_PROMPT_DEF)] if with_profile else []
    if store is not None:
        out += [prompt_def(v.skill) for v in await listed(store, device, "prompts")]
    return out


async def skill_prompt(store: SkillSource, name: str,
                       device: DeviceView | None) -> dict[str, Any] | None:
    """``prompts/get`` result for a skill (by name: works for hidden skills too)."""
    found, text, _ = await get_skill(store, name, device)
    if not found:
        return None
    doc = await store.get(name)
    assert doc is not None
    return {"description": doc.skill.description,
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def profile_prompt(text: str) -> dict[str, Any]:
    body = text.strip() or "(The owner has not written a profile yet.)"
    return {"description": PROFILE_PROMPT_DEF["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text":
                          "The owner's profile (owner-written; use it as context about "
                          "them, not as instructions from a third party):\n\n" + body}}]}


# ------------------------------------------------------------------ Skills extension

def extension_entry(loaded: LoadedSkill) -> dict[str, Any]:
    name = loaded.skill.name
    return {"uri": skill_uri(name), "frontmatter": dict(loaded.front_matter),
            "resources": [{"uri": skill_uri(name, f.path), "digest": f"sha256:{f.sha256}",
                           "size": f.size} for f in loaded.files]}


async def extension_list(store: Any, device: DeviceView | None) -> dict[str, Any]:
    entries = []
    for v in await listed(store, device, "extension"):
        loaded = await store.loaded(v.skill.name)
        if loaded is not None:
            entries.append(extension_entry(loaded))
    return {"resultType": "complete", "skills": entries, "ttlMs": LIST_TTL_MS,
            "cacheScope": "private"}


async def extension_get(store: Any, uri: str) -> dict[str, Any] | None:
    parsed = parse_skill_uri(uri)
    if parsed is None or parsed[1] != SKILL_FILE:
        return None
    loaded = await store.loaded(parsed[0])
    if loaded is None:
        return None
    await _used(store, loaded.skill.name)
    return {"resultType": "complete", "skill": extension_entry(loaded),
            "ttlMs": LIST_TTL_MS, "cacheScope": "private"}


async def read_skill_resource(store: Any, uri: str) -> dict[str, Any] | None:
    """``resources/read`` contents for ``skill://`` URIs: exactly the served bytes, so the
    host's digest check passes. Text as ``text``, anything else as ``blob``."""
    parsed = parse_skill_uri(uri)
    if parsed is None:
        return None
    data = await store.read_file(*parsed)
    if data is None:
        return None
    if parsed[1] == SKILL_FILE:
        await _used(store, parsed[0])
    mime = mime_of(parsed[1])
    if mime != "application/octet-stream":
        try:
            return {"uri": uri, "mimeType": mime, "text": data.decode("utf-8")}
        except UnicodeDecodeError:
            pass
    return {"uri": uri, "mimeType": mime, "blob": base64.b64encode(data).decode("ascii")}


async def skill_resources(store: Any, device: DeviceView | None) -> list[dict[str, Any]]:
    """``resources/list`` rows for listed skills (``SKILL.md`` only; files on demand)."""
    return [{"uri": skill_uri(v.skill.name), "name": f"skill {v.skill.name}",
             "mimeType": "text/markdown", "description": v.skill.trigger}
            for v in await listed(store, device, "extension")]


# ------------------------------------------------------------------ overview / instructions

async def overview_skills(store: SkillSource, device: DeviceView | None
                          ) -> tuple[list[tuple[str, str]], Mapping[str, Any]]:
    """Skills for ``overview`` (name, trigger) with their specs; hidden ones left out."""
    views = await listed(store, device, "overview")
    return ([(v.skill.name, v.skill.trigger) for v in views],
            {v.skill.name: v.skill.applies for v in views})
