"""``DiskSkillStore``: the owner's skills from ``<data>/skills/<name>/SKILL.md`` (ARCH §9).

A skill is a folder: ``SKILL.md`` (YAML front matter + Markdown body) and optional
supporting files. The folder name must equal the front matter ``name`` (Agent Skills
spec). Invalid skills are left out and reported by ``problems()``; they never break the
others. The store rescans when a file under the root changes (on access and from a poll
task) and publishes ``prompts_changed`` so clients refresh their prompt lists.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from selfmcp_core.contracts.devices import ApplicabilityChecker, AppliesSpec, DeviceView
from selfmcp_core.contracts.skills import (
    SKILL_DESCRIPTION_MAX,
    SKILL_FILE_MAX_BYTES,
    SKILL_FILES_MAX,
    SKILL_NAME_RE,
    SKILL_TRIGGER_MAX,
    Skill,
    SkillDoc,
    SkillInvalid,
    SkillView,
    check_skill,
)

log = logging.getLogger(__name__)

SKILL_FILE = "SKILL.md"
# Owner state next to the skills, never served and never part of a skill (dot folder):
# which skills are switched off, where each came from, and how often AI opened each.
STATE_DIR = ".selfmcp"
STATE_FILE = "skills.json"
USAGE_FILE = "usage.json"
FRONT_MATTER_MAX = 16 * 1024
MAX_SKILLS = 500
_FM = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)
_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f:\\]")

DeviceIds = Callable[[], Awaitable[Mapping[str, str]]]
Publish = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class SkillFile:
    """One file of a skill's manifest (Skills extension: uri, digest, size)."""

    path: str  # relative to the skill folder, POSIX
    sha256: str
    size: int


@dataclass(frozen=True)
class LoadedSkill:
    skill: Skill
    front_matter: Mapping[str, Any]  # all fields, unchanged (Skills extension)
    body: str
    files: tuple[SkillFile, ...]  # SKILL.md first


@dataclass
class _State:
    signature: tuple[tuple[str, int, int], ...] = ()
    skills: dict[str, LoadedSkill] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)
    disabled: dict[str, LoadedSkill] = field(default_factory=dict)  # valid, switched off


def read_state(root: Path) -> dict[str, Any]:
    """``<root>/.selfmcp/skills.json``: ``{"disabled": [...], "origin": {name: {...}}}``.
    A missing or broken file is an empty state (every skill on)."""
    import json

    try:
        data = json.loads((root / STATE_DIR / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: Any) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, path)


def read_usage(root: Path) -> dict[str, Any]:
    import json

    try:
        data = json.loads((root / STATE_DIR / USAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def disabled_of(state: Mapping[str, Any]) -> set[str]:
    raw = state.get("disabled")
    return {x for x in raw if isinstance(x, str)} if isinstance(raw, list) else set()


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """``(front matter, body)``; raises ``SkillInvalid`` when the block is missing or bad."""
    import yaml

    if text.startswith("\ufeff"):
        text = text[1:]
    m = _FM.match(text[: FRONT_MATTER_MAX + 16])
    if not m:
        raise SkillInvalid("SKILL.md must start with a --- front matter block")
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        raise SkillInvalid("front matter is not valid YAML") from exc
    if not isinstance(meta, dict):
        raise SkillInvalid("front matter must be a mapping")
    return meta, text[m.end():]


def default_trigger(description: str) -> str:
    """First sentence of the description, one line, <= 160 characters."""
    line = " ".join(description.split())
    m = re.search(r"(?<=[.!?])\s", line)
    first = line[: m.start()] if m else line
    if len(first) > SKILL_TRIGGER_MAX:
        first = first[: SKILL_TRIGGER_MAX - 1].rsplit(" ", 1)[0] + "…"
    return first


def parse_skill(folder: str, text: str, *, spec: AppliesSpec | None = None,
                files: tuple[str, ...] = (), sha: str = "",
                updated_at: datetime | None = None) -> tuple[Skill, dict[str, Any], str]:
    """Front matter → checked ``Skill``. ``spec`` overrides the parsed ``applies_to`` /
    ``requires`` (device names resolved to ids by the caller)."""
    from selfmcp_server.devices.applies import SpecError, spec_from_front_matter

    meta, body = split_front_matter(text)
    name = meta.get("name")
    if not isinstance(name, str) or name != folder:
        raise SkillInvalid("front matter name must equal the folder name")
    desc = meta.get("description")
    if not isinstance(desc, str) or not desc.strip():
        raise SkillInvalid("front matter needs a description")
    if len(desc) > SKILL_DESCRIPTION_MAX:
        raise SkillInvalid(f"description: at most {SKILL_DESCRIPTION_MAX} characters")
    trig = meta.get("trigger")
    if trig is not None and not isinstance(trig, str):
        raise SkillInvalid("trigger must be text")
    hide = meta.get("hide_when_not_applicable", False)
    if not isinstance(hide, bool):
        raise SkillInvalid("hide_when_not_applicable must be true or false")
    if spec is None:
        try:
            spec = spec_from_front_matter(meta)
        except SpecError as exc:
            raise SkillInvalid(str(exc)) from exc
    skill = check_skill(Skill(
        name=name, description=desc.strip(),
        trigger=(trig.strip() if trig else default_trigger(desc)),
        applies=spec, hide_when_not_applicable=hide, files=files, sha=sha,
        updated_at=updated_at))
    return skill, meta, body


def safe_rel(rel: str) -> bool:
    """A supporting file path a skill may carry and a reader may ask for."""
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = PurePosixPath(rel).parts
    return all(p not in ("", ".", "..") and not p.startswith(".")
               and not _BAD_CHARS.search(p) and not _WINDOWS_RESERVED.match(p)
               for p in parts)


class DiskSkillStore:
    """``contracts.skills.SkillStore`` over a folder tree. Thread-safe enough for one
    process: every rescan runs under an ``asyncio.Lock``; reads take a snapshot."""

    def __init__(self, root: Path, applicability: ApplicabilityChecker, *,
                 device_ids: DeviceIds | None = None, publish: Publish | None = None,
                 min_rescan_s: float = 1.0) -> None:
        self.root = root
        self.applicability = applicability
        self.device_ids = device_ids
        self.publish = publish
        self.min_rescan_s = min_rescan_s
        self._state = _State()
        self._lock = asyncio.Lock()
        self._checked_at = 0.0
        self._loaded = False

    # ------------------------------------------------------------ scanning
    def _signature(self) -> tuple[tuple[str, int, int], ...]:
        out: list[tuple[str, int, int]] = []
        if not self.root.is_dir():
            return ()
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                out.append((os.path.relpath(full, self.root), st.st_mtime_ns, st.st_size))
                if len(out) > MAX_SKILLS * (SKILL_FILES_MAX + 1):
                    return tuple(out)
        try:  # switching a skill on or off is a change too
            st = os.stat(self.root / STATE_DIR / STATE_FILE)
            out.append((f"{STATE_DIR}/{STATE_FILE}", st.st_mtime_ns, st.st_size))
        except OSError:
            pass
        return tuple(out)

    def _load_one(self, folder: Path, names: Mapping[str, str]) -> LoadedSkill:
        from selfmcp_server.devices.applies import SpecError, spec_from_front_matter

        if folder.is_symlink():
            raise SkillInvalid("skill folder is a symlink")
        md = folder / SKILL_FILE
        if md.is_symlink() or not md.is_file():
            raise SkillInvalid("SKILL.md is missing")
        files: list[tuple[str, bytes]] = []
        for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
            for d in list(dirnames):
                if d.startswith(".") or os.path.islink(os.path.join(dirpath, d)):
                    dirnames.remove(d)
            for name in sorted(filenames):
                full = Path(dirpath) / name
                rel = full.relative_to(folder).as_posix()
                if not safe_rel(rel) or full.is_symlink():
                    continue  # dot files, odd names and links are never served
                if full.stat().st_size > SKILL_FILE_MAX_BYTES:
                    raise SkillInvalid(f"{rel}: larger than {SKILL_FILE_MAX_BYTES} bytes")
                files.append((rel, full.read_bytes()))
                if len(files) > SKILL_FILES_MAX + 1:
                    raise SkillInvalid(f"more than {SKILL_FILES_MAX} files")
        files.sort(key=lambda f: (f[0] != SKILL_FILE, f[0]))
        raw = files[0][1]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillInvalid("SKILL.md is not UTF-8") from exc
        manifest = tuple(SkillFile(rel, hashlib.sha256(b).hexdigest(), len(b))
                         for rel, b in files)
        sha = hashlib.sha256(b"".join(f"{f.path}\0{f.sha256}\0".encode()
                                      for f in manifest)).hexdigest()
        meta, _ = split_front_matter(text)
        try:
            spec = spec_from_front_matter(meta, names or None)
        except SpecError as exc:
            raise SkillInvalid(str(exc)) from exc
        mtime = max((folder / f.path).stat().st_mtime for f in manifest)
        skill, meta, body = parse_skill(
            folder.name, text, spec=spec, files=tuple(f.path for f in manifest[1:]), sha=sha,
            updated_at=datetime.fromtimestamp(mtime, UTC))
        return LoadedSkill(skill, meta, body, manifest)

    def _load_all(self, names: Mapping[str, str]) -> _State:
        state = _State()
        if not self.root.is_dir():
            return state
        off = disabled_of(read_state(self.root))
        for entry in sorted(self.root.iterdir()):
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            if len(state.skills) >= MAX_SKILLS:
                state.problems[entry.name[:64]] = f"more than {MAX_SKILLS} skills"
                continue
            if not SKILL_NAME_RE.fullmatch(entry.name):
                state.problems[entry.name[:64]] = "folder name: lowercase letters, digits, -"
                continue
            try:
                loaded = self._load_one(entry, names)
            except (SkillInvalid, OSError) as exc:
                state.problems[entry.name] = str(exc)[:200] if isinstance(
                    exc, SkillInvalid) else type(exc).__name__
                continue
            if entry.name in off:
                state.disabled[entry.name] = loaded
            else:
                state.skills[entry.name] = loaded
        return state

    async def refresh(self, *, force: bool = False) -> bool:
        """Rescan when files changed; True when the set of skills changed."""
        loop = asyncio.get_running_loop()
        if not force and self._loaded and loop.time() - self._checked_at < self.min_rescan_s:
            return False
        async with self._lock:
            sig = await asyncio.to_thread(self._signature)
            self._checked_at = loop.time()
            if self._loaded and sig == self._state.signature and not force:
                return False
            names: Mapping[str, str] = {}
            if self.device_ids is not None:
                try:
                    names = await self.device_ids()
                except Exception:
                    log.warning("device names unavailable; device: items stay unresolved")
            new = await asyncio.to_thread(self._load_all, names)
            new.signature = sig
            before = {n: s.skill.sha for n, s in self._state.skills.items()}
            after = {n: s.skill.sha for n, s in new.skills.items()}
            first = not self._loaded
            self._state, self._loaded = new, True
            for name, why in new.problems.items():
                log.warning("skill left out", extra={"fields": {
                    "event": "skill_invalid", "module": "skills", "skill": name,
                    "reason": why}})
        changed = before != after
        if changed and not first and self.publish is not None:
            try:
                await self.publish()
            except Exception:
                log.exception("prompts_changed publish failed")
        return changed

    # ------------------------------------------------------------ SkillStore
    async def list(self) -> Sequence[Skill]:
        await self.refresh()
        return [s.skill for _, s in sorted(self._state.skills.items())]

    async def get(self, name: str) -> SkillDoc | None:
        loaded = await self.loaded(name)
        return SkillDoc(loaded.skill, loaded.body) if loaded is not None else None

    async def views(self, device: DeviceView | None) -> Sequence[SkillView]:
        return [SkillView(s, self.applicability.applies(s.applies, device))
                for s in await self.list()]

    # ------------------------------------------------------------ extras
    async def loaded(self, name: str) -> LoadedSkill | None:
        await self.refresh()
        return self._state.skills.get(name.strip().lower()) if isinstance(name, str) else None

    async def read_file(self, name: str, rel: str) -> bytes | None:
        """Bytes of a manifest file; only paths in the manifest, never anything else."""
        loaded = await self.loaded(name)
        if loaded is None or not safe_rel(rel):
            return None
        entry = next((f for f in loaded.files if f.path == rel), None)
        if entry is None:
            return None
        data = await asyncio.to_thread((self.root / loaded.skill.name / rel).read_bytes)
        if hashlib.sha256(data).hexdigest() != entry.sha256:
            await self.refresh(force=True)  # changed since the scan: serve the new manifest
            return await self.read_file(name, rel) if name in self._state.skills else None
        return data

    def problems(self) -> Mapping[str, str]:
        return dict(self._state.problems)

    def disabled(self) -> Mapping[str, LoadedSkill]:
        """Valid skills the owner switched off: no client sees or reads them."""
        return dict(self._state.disabled)

    def owner_view(self, name: str) -> LoadedSkill | None:
        """A skill for the owner's panel: on or off (never for clients)."""
        return self._state.skills.get(name) or self._state.disabled.get(name)

    async def note_use(self, name: str) -> None:
        """Count that an AI client opened a skill (``get_skill``, a prompt, the Skills
        extension). The call log never stores arguments, so this is the only per-skill
        count; it lives in ``.selfmcp/usage.json`` next to the skills."""
        if name not in self._state.skills:
            return
        now = datetime.now(UTC).isoformat(timespec="seconds")

        def _bump() -> None:
            path = self.root / STATE_DIR / USAGE_FILE
            data = read_usage(self.root)
            row = data.get(name) if isinstance(data.get(name), dict) else None
            row = dict(row or {"n": 0, "since": now})
            row["n"] = int(row.get("n", 0)) + 1
            row["last"] = now
            data[name] = row
            write_json(path, data)

        try:
            await asyncio.to_thread(_bump)
        except OSError:
            log.warning("skill usage count not saved")

    async def write(self, name: str, text: str) -> Skill:
        """Create or replace ``SKILL.md`` (panel or CLI, owner only). Checked before it is
        written; an invalid text never reaches the disk."""
        if not SKILL_NAME_RE.fullmatch(name):
            raise SkillInvalid("skill name: lowercase letters, digits, -")
        if len(text.encode()) > SKILL_FILE_MAX_BYTES:
            raise SkillInvalid(f"SKILL.md: larger than {SKILL_FILE_MAX_BYTES} bytes")
        parse_skill(name, text)  # raises on anything invalid (incl. reserved names)
        folder = self.root / name

        def _write() -> None:
            folder.mkdir(parents=True, exist_ok=True)
            tmp = folder / f".{SKILL_FILE}.tmp"
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, folder / SKILL_FILE)

        await asyncio.to_thread(_write)
        await self.refresh(force=True)
        loaded = self.owner_view(name)
        if loaded is None:
            raise SkillInvalid(self._state.problems.get(name, "skill could not be loaded"))
        return loaded.skill

    async def poll(self, interval_s: float = 30.0) -> None:
        """Background rescan so edits on disk reach clients as ``prompts_changed``."""
        while True:
            await asyncio.sleep(interval_s)
            try:
                await self.refresh()
            except Exception:
                log.exception("skills rescan failed")
