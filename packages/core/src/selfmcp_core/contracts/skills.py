"""Skills and profile (PLAN M4; ARCH §3.4, §5.5, §9; ADR 0004, ADR 0050).

Pure types and pure rules. The modules live in ``selfmcp_server.modules.skills`` and
``selfmcp_server.modules.profile`` (WS-Skills). Applicability comes from the M2a
``ApplicabilityChecker``; device facts are untrusted hints, so "unknown" never hides.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from selfmcp_core.contracts.devices import ApplicabilityResult, AppliesSpec, DeviceView
from selfmcp_core.contracts.profile import ProfileSource

# ------------------------------------------------------------------ skills

# Same shape as the Agent Skills spec: lowercase letters, digits, hyphens, <= 64.
SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
SKILL_DESCRIPTION_MAX = 1_024
SKILL_TRIGGER_MAX = 160  # one line in ``overview`` / instructions (U7)
SKILL_FILE_MAX_BYTES = 256 * 1024
SKILL_FILES_MAX = 50
SKILLS_ROOT = "skills"  # under the data dir: /data/skills/<name>/SKILL.md
# Prompt names a skill may not take: ``profile`` is the profile prompt (``/self:profile``).
RESERVED_SKILL_NAMES: frozenset[str] = frozenset({"profile", "overview", "catalog"})

SkillSurface = Literal["overview", "instructions", "prompts", "extension", "get_skill"]


class SkillInvalid(ValueError):
    pass


@dataclass(frozen=True)
class Skill:
    """Front matter of ``SKILL.md`` plus where it lives. Body is read on demand."""

    name: str
    description: str  # front matter ``description`` (what + when)
    trigger: str  # one line for ``overview``; first sentence of description if not given
    applies: AppliesSpec = field(default_factory=AppliesSpec)
    hide_when_not_applicable: bool = False
    files: tuple[str, ...] = ()  # extra files next to SKILL.md, relative paths
    sha: str = ""  # content hash of the folder (prompts_changed on change)
    updated_at: datetime | None = None


@dataclass(frozen=True)
class SkillDoc:
    skill: Skill
    body: str  # SKILL.md without front matter


@dataclass(frozen=True)
class SkillView:
    skill: Skill
    applicability: ApplicabilityResult

    def listed_on(self, surface: SkillSurface) -> bool:
        return skill_listed(self.skill, self.applicability, surface)


def check_skill(skill: Skill) -> Skill:
    if not SKILL_NAME_RE.fullmatch(skill.name):
        raise SkillInvalid(f"skill name {skill.name[:64]!r}: lowercase letters, digits, -")
    if skill.name in RESERVED_SKILL_NAMES:
        raise SkillInvalid(f"skill name {skill.name!r} is reserved")
    if not skill.description.strip() or len(skill.description) > SKILL_DESCRIPTION_MAX:
        raise SkillInvalid(f"description: 1-{SKILL_DESCRIPTION_MAX} characters")
    if "\n" in skill.trigger or len(skill.trigger) > SKILL_TRIGGER_MAX:
        raise SkillInvalid(f"trigger: one line, <= {SKILL_TRIGGER_MAX} characters")
    if len(skill.files) > SKILL_FILES_MAX:
        raise SkillInvalid(f"more than {SKILL_FILES_MAX} files")
    return skill


def skill_listed(skill: Skill, result: ApplicabilityResult, surface: SkillSurface) -> bool:
    """ARCH §9: a "hide when not applicable" skill that does not apply here is left out of
    ``overview``, instructions, prompts and the Skills extension; ``get_skill`` by name
    always works (and prepends the applicability line). ``unknown`` never hides."""
    if surface == "get_skill":
        return True
    return not (skill.hide_when_not_applicable and result.status == "does_not_apply")


def applicability_line(result: ApplicabilityResult, device_name: str | None) -> str:
    """Core-written line ``get_skill`` prepends; no skill text inside."""
    where = f"device {device_name}" if device_name else "this device"
    if result.status == "applies":
        return f"Applies on {where}."
    if result.status == "does_not_apply":
        miss = ", ".join(result.missing) or "required capabilities"
        return f"Does NOT apply on {where}: missing {miss}. Say so instead of trying."
    return f"Unknown whether this applies on {where}: check before relying on device apps."


class SkillStore(Protocol):
    """Skills of the owner from ``/data/skills`` (WS-Skills). Writes (panel, import) bump
    ``prompts_changed``."""

    async def list(self) -> Sequence[Skill]: ...
    async def get(self, name: str) -> SkillDoc | None: ...
    async def views(self, device: DeviceView | None) -> Sequence[SkillView]: ...


# ------------------------------------------------------------------ profile

PROFILE_PATH = "profile/PROFILE.md"  # under the data dir
PROFILE_RESOURCE_URI = "self://profile"
PROFILE_PROMPT = "profile"  # ``/self:profile``
PROFILE_SUMMARY_MAX = 2_000  # ARCH §9
_SUMMARY_HEADING = re.compile(r"^##[ \t]+Summary[ \t]*$", re.MULTILINE | re.IGNORECASE)
_NEXT_HEADING = re.compile(r"^#{1,2}[ \t]+\S", re.MULTILINE)


def extract_summary(markdown: str, max_chars: int = PROFILE_SUMMARY_MAX) -> str:
    """The ``## Summary`` section, else the first ``max_chars`` of the text (ARCH §9).
    Cut on a line boundary when possible; front matter is dropped."""
    text = markdown.replace("\r\n", "\n")
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            text = text[end + 4:].lstrip("\n")
    m = _SUMMARY_HEADING.search(text)
    if m:
        rest = text[m.end():]
        nxt = _NEXT_HEADING.search(rest)
        text = rest[: nxt.start()] if nxt else rest
    text = text.strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    nl = cut.rfind("\n")
    return (cut[:nl] if nl > max_chars // 2 else cut).rstrip()


@dataclass(frozen=True)
class ProfileDoc:
    text: str
    sha: str
    updated_at: datetime | None = None


class ProfileStore(ProfileSource, Protocol):
    """M4 profile module: ``ProfileSource`` (summary + skills list for instructions, kept
    for M1 callers) plus the full text for ``self://profile`` and ``/self:profile``."""

    async def full(self) -> ProfileDoc: ...
    async def write(self, text: str, *, actor: str) -> ProfileDoc: ...  # panel only
