"""``SkillAdmin``: what the owner's Skills screen does to the skills folder (ADR 0111).

Everything here is the owner's own action from the panel. The clients' view of the skills
stays in ``store.py`` / ``surfaces.py``; this file adds:

* a list of every skill folder, valid or not, switched on or off, with size, files, last
  change, where it came from and how often AI opened it;
* editing ``SKILL.md`` as fields (name, description, other settings) + body, and the
  other files as text; add / rename / delete files;
* on / off, duplicate, delete, export as zip, import (zip, folder upload, pasted text);
* undo: every change is a commit in a git repository inside the skills folder (history,
  restore a version), and anything deleted is first moved to ``.trash/`` so it can be
  put back with one click. Nothing is ever erased for good from the panel.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import secrets
import shutil
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.skills import (
    RESERVED_SKILL_NAMES,
    SKILL_DESCRIPTION_MAX,
    SKILL_FILE_MAX_BYTES,
    SKILL_FILES_MAX,
    SKILL_NAME_RE,
    SkillInvalid,
)
from selfmcp_server.modules.skills.store import (
    _FM,
    SKILL_FILE,
    STATE_DIR,
    STATE_FILE,
    DiskSkillStore,
    disabled_of,
    parse_skill,
    read_state,
    read_usage,
    safe_rel,
    split_front_matter,
    write_json,
)

log = logging.getLogger(__name__)

TRASH_DIR = ".trash"
AUTHOR = "owner via panel <noreply@selfmcp.invalid>"
FOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")  # what may be on disk
IMPORT_MAX_BYTES = 12 * 1024 * 1024
TRASH_LIST_MAX = 50
TEXT_PROBE = 8192
EXCLUDES = (f"{STATE_DIR}/", f"{TRASH_DIR}/", ".DS_Store", "Thumbs.db", "*.tmp")


class SkillAdminError(ValueError):
    """A refusal written for the owner (shown on the page as is)."""


# ------------------------------------------------------------------ views


@dataclass(frozen=True)
class SkillFileInfo:
    path: str
    size: int
    text: bool


@dataclass(frozen=True)
class Origin:
    kind: str  # panel | import_zip | import_folder | import_text | copy | restored | outside
    source: str = ""  # the skill it was copied from, the uploaded file name
    at: datetime | None = None


@dataclass(frozen=True)
class SkillEntry:
    name: str  # the folder name
    description: str
    enabled: bool
    valid: bool
    problem: str
    files: tuple[SkillFileInfo, ...]  # SKILL.md first
    size: int
    updated_at: datetime | None
    origin: Origin
    uses: int = 0
    last_used: datetime | None = None
    uses_since: datetime | None = None

    @property
    def file_count(self) -> int:
        return len(self.files)


@dataclass(frozen=True)
class SkillForm:
    """``SKILL.md`` split for the editor: the two fields everyone needs, the rest of the
    front matter as YAML text, and the Markdown body."""

    name: str
    description: str
    extra: str  # other front matter keys, YAML
    body: str
    raw: str  # the whole file as it is on disk
    parsed: bool  # False when the front matter could not be read (raw shown instead)


@dataclass(frozen=True)
class TrashItem:
    id: str
    kind: str  # skill | file
    skill: str
    path: str
    at: datetime | None


@dataclass(frozen=True)
class Change:
    sha: str
    at: datetime
    message: str
    files: tuple[str, ...]


@dataclass
class ImportResult:
    imported: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


# ------------------------------------------------------------------ helpers


def normalize_name(raw: str) -> str:
    """A valid skill name from anything (``My_Skill`` -> ``my-skill``); '' if nothing is left."""
    s = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower())
    s = re.sub(r"-{2,}", "-", s).strip("-")[:64].strip("-")
    if s in RESERVED_SKILL_NAMES:
        s += "-skill"
    return s


def check_new_name(name: str) -> None:
    if not SKILL_NAME_RE.fullmatch(name):
        raise SkillAdminError("A skill name may use lowercase letters, digits and dashes "
                              "(for example weekly-review), up to 64 characters.")
    if name in RESERVED_SKILL_NAMES:
        raise SkillAdminError(f"The name {name!r} is reserved. Pick another one.")


def _text(data: bytes) -> bool:
    head = data[:TEXT_PROBE]
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:  # a cut multibyte character at the end is fine
        return exc.start >= len(head) - 3
    return True


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def set_front_name(text: str, name: str) -> str:
    """``SKILL.md`` with its front matter ``name`` set, the rest of the file unchanged."""
    m = _FM.match(text)
    if not m:
        return f"---\nname: {name}\ndescription: \n---\n{text}"
    fm = m.group(1)
    line = re.compile(r"^name[ \t]*:.*$", re.M)
    fm = line.sub(f"name: {name}", fm, count=1) if line.search(fm) else f"name: {name}\n{fm}"
    return text[:m.start(1)] + fm + text[m.end(1):]


def _dump(meta: Mapping[str, Any]) -> str:
    import yaml

    return str(yaml.safe_dump(dict(meta), sort_keys=False, allow_unicode=True,
                              width=100_000, default_flow_style=False))


def compose(name: str, description: str, extra: Mapping[str, Any], body: str) -> str:
    meta: dict[str, Any] = {"name": name, "description": description}
    meta.update({k: v for k, v in extra.items() if k not in ("name", "description")})
    body = _lf(body)
    return "---\n" + _dump(meta) + "---\n" + (body if body.startswith("\n") or not body
                                             else "\n" + body)


def parse_extra(text: str) -> dict[str, Any]:
    import yaml

    text = _lf(text).strip()
    if not text:
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SkillAdminError("Other settings are not valid YAML (one 'key: value' per "
                              "line).") from exc
    if not isinstance(data, dict):
        raise SkillAdminError("Other settings must be 'key: value' lines.")
    return {str(k): v for k, v in data.items()}


def _dict(x: Any) -> dict[str, Any]:
    return dict(x) if isinstance(x, dict) else {}


def _when(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def group_upload(files: Sequence[tuple[str, bytes]]) -> list[tuple[str, dict[str, bytes]]]:
    """Uploaded files (zip members or a folder pick) -> ``[(folder hint, {rel: bytes})]``,
    one item per ``SKILL.md`` found. Paths are cleaned; dot files, ``__MACOSX`` and odd
    names are left out."""
    clean: dict[str, bytes] = {}
    for raw, data in files:
        path = raw.replace("\\", "/").lstrip("/")
        parts = [p for p in path.split("/") if p not in ("", ".")]
        if not parts or parts[0] == "__MACOSX" or ".." in parts:
            continue
        rel = "/".join(parts)
        if not safe_rel(rel):
            continue
        clean[rel] = data
    roots = sorted({p.rsplit("/", 1)[0] if "/" in p else "" for p in clean
                    if p.rsplit("/", 1)[-1] == SKILL_FILE}, key=lambda r: (r.count("/"), r))
    chosen: list[str] = []
    for r in roots:  # a SKILL.md inside another skill is one of its files
        if not any(r == c or r.startswith(c + "/") or c == "" for c in chosen):
            chosen.append(r)
    out = []
    for r in chosen:
        prefix = r + "/" if r else ""
        own = {p[len(prefix):]: d for p, d in clean.items() if p.startswith(prefix)}
        out.append((r.rsplit("/", 1)[-1], own))
    return out


def read_zip(data: bytes) -> list[tuple[str, bytes]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillAdminError("This file is not a zip archive.") from exc
    out: list[tuple[str, bytes]] = []
    total = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                continue  # a symlink
            if info.file_size > SKILL_FILE_MAX_BYTES:
                raise SkillAdminError(f"{info.filename[:80]}: larger than "
                                      f"{SKILL_FILE_MAX_BYTES // 1024} KB.")
            total += info.file_size
            if total > IMPORT_MAX_BYTES or len(out) > 10 * (SKILL_FILES_MAX + 1):
                raise SkillAdminError("This archive is too large for skills.")
            out.append((info.filename, zf.read(info)))
    return out


# ------------------------------------------------------------------ the admin


class SkillAdmin:
    """The owner's actions on ``<data>/skills``. One per store (``admin_for``)."""

    def __init__(self, store: DiskSkillStore, *, git_bin: str = "git") -> None:
        from selfmcp_server.modules.notes.git import GitRepo

        self.store = store
        self.root = store.root
        self.repo = GitRepo(self.root, git_bin=git_bin)
        self._git: bool | None = None
        self._lock = asyncio.Lock()

    # ---- paths
    def folder(self, name: str) -> Path:
        if not isinstance(name, str) or not FOLDER_RE.fullmatch(name):
            raise SkillAdminError("No such skill.")
        p = self.root / name
        if p.is_symlink() or not p.is_dir():
            raise SkillAdminError("No such skill.")
        return p

    def _file(self, name: str, rel: str) -> Path:
        if not isinstance(rel, str) or len(rel) > 200 or not safe_rel(rel):
            raise SkillAdminError("A file name may use letters, digits, '-', '_' and '.', "
                                  "folders separated by '/', and may not start with a dot.")
        return self.folder(name) / rel

    # ---- state file (on/off, origin)
    def _state(self) -> dict[str, Any]:
        return read_state(self.root)

    def _save_state(self, state: Mapping[str, Any]) -> None:
        write_json(self.root / STATE_DIR / STATE_FILE, state)

    def _set_origin(self, name: str, kind: str, source: str = "") -> None:
        st = self._state()
        origin = _dict(st.get("origin"))
        origin[name] = {"kind": kind, "source": source[:120],
                        "at": datetime.now(UTC).isoformat(timespec="seconds")}
        st["origin"] = origin
        self._save_state(st)

    def _move_state(self, old: str, new: str | None) -> None:
        """Carry (or drop, ``new=None``) a skill's on/off, origin and use count."""
        st = self._state()
        off = disabled_of(st)
        if old in off:
            off.discard(old)
            if new:
                off.add(new)
        st["disabled"] = sorted(off)
        origin = _dict(st.get("origin"))
        if old in origin:
            row = origin.pop(old)
            if new:
                origin[new] = row
        st["origin"] = origin
        self._save_state(st)
        usage = read_usage(self.root)
        if old in usage:
            row = usage.pop(old)
            if new:
                usage[new] = row
            write_json(self.root / STATE_DIR / "usage.json", usage)

    # ---- reading
    def _files(self, folder: Path) -> tuple[list[SkillFileInfo], int, float]:
        out: list[SkillFileInfo] = []
        size, mtime = 0, 0.0
        for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")
                                 and not os.path.islink(os.path.join(dirpath, d)))
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                rel = full.relative_to(folder).as_posix()
                if not safe_rel(rel) or full.is_symlink():
                    continue
                st = full.stat()
                size += st.st_size
                mtime = max(mtime, st.st_mtime)
                with open(full, "rb") as fh:
                    probe = fh.read(TEXT_PROBE)
                out.append(SkillFileInfo(rel, st.st_size, _text(probe)))
        out.sort(key=lambda f: (f.path != SKILL_FILE, f.path.count("/"), f.path))
        return out, size, mtime

    def _entry(self, folder: Path, state: Mapping[str, Any],
               usage: Mapping[str, Any]) -> SkillEntry:
        name = folder.name
        files, size, mtime = self._files(folder)
        description, problem = "", ""
        md = folder / SKILL_FILE
        try:
            text = md.read_text(encoding="utf-8")
            meta, _ = split_front_matter(text)
            d = meta.get("description")
            description = " ".join(d.split()) if isinstance(d, str) else ""
        except (OSError, UnicodeDecodeError):
            problem = "SKILL.md is missing" if not md.exists() else "SKILL.md is not UTF-8"
        except SkillInvalid as exc:
            problem = str(exc)
        loaded = self.store.owner_view(name)
        if not problem and loaded is None:
            problem = self.store.problems().get(name, "")
            if not problem and not SKILL_NAME_RE.fullmatch(name):
                problem = "folder name: lowercase letters, digits, -"
        valid = loaded is not None and not problem
        problem = _plain(problem) if problem else ""
        o = _dict(state.get("origin")).get(name)
        o = o if isinstance(o, dict) else None
        origin = Origin(str(o.get("kind", "outside")), str(o.get("source", "")),
                        _when(o.get("at"))) if o else Origin("outside")
        u = _dict(usage.get(name))
        return SkillEntry(
            name=name, description=description, enabled=name not in disabled_of(state),
            valid=valid, problem=problem, files=tuple(files), size=size,
            updated_at=datetime.fromtimestamp(mtime, UTC) if mtime else None,
            origin=origin, uses=int(u.get("n", 0) or 0), last_used=_when(u.get("last")),
            uses_since=_when(u.get("since")))

    async def entries(self) -> list[SkillEntry]:
        await self.store.refresh()

        def _all() -> list[SkillEntry]:
            if not self.root.is_dir():
                return []
            state, usage = self._state(), read_usage(self.root)
            out = []
            for p in sorted(self.root.iterdir(), key=lambda x: x.name.lower()):
                if p.name.startswith(".") or p.is_symlink() or not p.is_dir():
                    continue
                if not FOLDER_RE.fullmatch(p.name):
                    continue
                out.append(self._entry(p, state, usage))
            return out

        return await asyncio.to_thread(_all)

    async def entry(self, name: str) -> SkillEntry:
        await self.store.refresh()
        folder = self.folder(name)
        return await asyncio.to_thread(self._entry, folder, self._state(),
                                       read_usage(self.root))

    async def form(self, name: str) -> SkillForm:
        md = self.folder(name) / SKILL_FILE
        try:
            raw = await asyncio.to_thread(md.read_text, encoding="utf-8")
        except FileNotFoundError:
            return SkillForm(name, "", "", "", "", True)
        except (OSError, UnicodeDecodeError) as exc:
            raise SkillAdminError("SKILL.md cannot be read as text.") from exc
        try:
            meta, body = split_front_matter(raw)
        except SkillInvalid:
            return SkillForm(name, "", "", raw, raw, False)
        desc = meta.get("description")
        extra = {k: v for k, v in meta.items() if k not in ("name", "description")}
        return SkillForm(str(meta.get("name") or name), desc if isinstance(desc, str) else "",
                         _dump(extra) if extra else "", body.lstrip("\n"), raw, True)

    async def read_text(self, name: str, rel: str) -> str | None:
        """A file's text for the editor; None when it is not text (shown as binary)."""
        p = self._file(name, rel)
        if p.is_symlink() or not p.is_file():
            raise SkillAdminError("No such file in this skill.")
        data = await asyncio.to_thread(p.read_bytes)
        if len(data) > SKILL_FILE_MAX_BYTES or not _text(data):
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    # ---- history (git)
    async def _git_ready(self) -> bool:
        if self._git is not None:
            return self._git
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if not (self.root / ".git").exists():
                await self.repo.run("init", "-q", "-b", "main")
            exclude = self.root / ".git" / "info" / "exclude"
            exclude.parent.mkdir(parents=True, exist_ok=True)
            have = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
            missing = [e for e in EXCLUDES if e not in have]
            if missing:
                with exclude.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(missing) + "\n")
            if await self.repo.head() is None:
                await self.repo.run("add", "-A")
                await self.repo.run("commit", "-q", "--allow-empty", "--no-verify", "-m",
                                    "History started: the skills as they were",
                                    f"--author={AUTHOR}")
            self._git = True
        except (OSError, RuntimeError) as exc:
            log.warning("skills history unavailable: %s", type(exc).__name__)
            self._git = False
        return self._git

    async def _commit(self, message: str) -> str | None:
        if not await self._git_ready():
            return None
        try:
            await self.repo.run("add", "-A")
            staged = await self.repo.run("diff", "--cached", "--name-only")
            if not staged.strip():
                return None
            await self.repo.run("commit", "-q", "--no-verify", "-m", message[:200],
                                f"--author={AUTHOR}")
            return await self.repo.head()
        except RuntimeError as exc:
            log.warning("skills commit failed: %s", type(exc).__name__)
            return None

    async def _checkpoint(self) -> None:
        """Changes that reached the folder some other way (installer, command line, files
        copied in) get their own commit, so a panel change never hides them."""
        await self._commit("Changes made outside the panel")

    async def history_available(self) -> bool:
        return await self._git_ready()

    async def history(self, name: str, limit: int = 50) -> list[Change]:
        self.folder(name)
        if not await self._git_ready():
            return []
        async with self._lock:
            await self._checkpoint()
        commits = await self.repo.log(f"{name}/", limit, follow=False)
        touched = await self.repo.touched_paths([c.sha for c in commits])
        prefix = name + "/"
        return [Change(c.sha, c.at, c.message, tuple(
            p[len(prefix):] for p in touched.get(c.sha, []) if p.startswith(prefix)))
            for c in commits]

    async def change_diff(self, name: str, sha: str) -> str:
        self.folder(name)
        if not re.fullmatch(r"[0-9a-f]{7,64}", sha) or not await self._git_ready():
            raise SkillAdminError("No such change.")
        out = await self.repo.run("show", "--format=", "--patch", "--no-color",
                                  "--no-ext-diff", sha, "--", f"{name}/", check=False)
        return out[:400_000]

    async def restore_version(self, name: str, sha: str) -> None:
        """Put the skill folder back as it was right after change ``sha`` (one new commit;
        the current state stays in history)."""
        self.folder(name)
        if not re.fullmatch(r"[0-9a-f]{7,64}", sha) or not await self._git_ready():
            raise SkillAdminError("No such change.")
        async with self._lock:
            listed = await self.repo.run("ls-tree", "-r", "--name-only", sha, "--",
                                         f"{name}/", check=False)
            if not listed.strip():
                raise SkillAdminError("This skill did not exist at that point.")
            await self._checkpoint()
            await asyncio.to_thread(shutil.rmtree, self.root / name)
            await self.repo.run("checkout", sha, "--", f"{name}/")
            at = (await self.repo.run("show", "-s", "--format=%aI", sha)).strip()
            await self._commit(f"Restored {name} to the version of {at[:16].replace('T', ' ')}")
        await self.store.refresh(force=True)

    # ---- trash
    def _to_trash(self, kind: str, skill: str, src: Path, rel: str = "") -> str:
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        tid = f"{stamp}-{secrets.token_hex(3)}"
        dest = self.root / TRASH_DIR / tid
        dest.mkdir(parents=True)
        target = dest / ("skill" if kind == "skill" else "file")
        shutil.move(str(src), str(target))
        write_json(dest / "info.json", {"kind": kind, "skill": skill, "path": rel,
                                        "at": datetime.now(UTC).isoformat(
                                            timespec="seconds")})
        return tid

    async def trash(self) -> list[TrashItem]:
        def _list() -> list[TrashItem]:
            base = self.root / TRASH_DIR
            if not base.is_dir():
                return []
            out = []
            for d in sorted(base.iterdir(), reverse=True):
                try:
                    info = json.loads((d / "info.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                out.append(TrashItem(d.name, str(info.get("kind", "")),
                                     str(info.get("skill", "")), str(info.get("path", "")),
                                     _when(info.get("at"))))
                if len(out) >= TRASH_LIST_MAX:
                    break
            return out

        return await asyncio.to_thread(_list)

    async def restore_trash(self, tid: str) -> str:
        """Put a deleted skill or file back; returns the skill name it went to."""
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", tid):
            raise SkillAdminError("Nothing to restore.")
        base = self.root / TRASH_DIR / tid
        try:
            info = json.loads((base / "info.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SkillAdminError("Nothing to restore.") from exc
        skill, rel = str(info.get("skill", "")), str(info.get("path", ""))
        async with self._lock:
            await self._checkpoint()
            if info.get("kind") == "skill":
                name = skill
                if (self.root / name).exists():
                    name = self._free_name(normalize_name(skill) or "skill")
                dest = self.root / name

                def _back() -> None:
                    shutil.move(str(base / "skill"), str(dest))
                    md = dest / SKILL_FILE
                    if name != skill and md.is_file():
                        md.write_text(set_front_name(md.read_text(encoding="utf-8"), name),
                                      encoding="utf-8")
                    shutil.rmtree(base)

                await asyncio.to_thread(_back)
                await asyncio.to_thread(self._set_origin, name, "restored", skill)
                await self._commit(f"Restored deleted skill {name}")
            else:
                target = self._file(skill, rel)
                if target.exists():
                    raise SkillAdminError(f"{rel} already exists in {skill}. Rename it first.")

                def _back_file() -> None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(base / "file"), str(target))
                    shutil.rmtree(base)

                await asyncio.to_thread(_back_file)
                name = skill
                await self._commit(f"{name}: restored deleted file {rel}")
        await self.store.refresh(force=True)
        return name

    # ---- writing
    def _free_name(self, base: str) -> str:
        base = base[:58]
        for i in range(2, 1000):
            cand = f"{base}-{i}"
            if not (self.root / cand).exists():
                return cand
        raise SkillAdminError("Pick another name.")

    def _check_count(self, folder: Path, adding: int = 1) -> None:
        files, _, _ = self._files(folder)
        if len(files) + adding > SKILL_FILES_MAX + 1:
            raise SkillAdminError(f"A skill holds at most {SKILL_FILES_MAX} files besides "
                                  "SKILL.md.")

    @staticmethod
    def _check_skill_md(name: str, text: str) -> None:
        if len(text.encode()) > SKILL_FILE_MAX_BYTES:
            raise SkillAdminError(f"SKILL.md is larger than {SKILL_FILE_MAX_BYTES // 1024} KB.")
        try:
            parse_skill(name, text)
        except SkillInvalid as exc:
            raise SkillAdminError(_plain(str(exc))) from exc

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(3)}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    async def create(self, name: str, description: str, body: str) -> str:
        name = name.strip()
        check_new_name(name)
        text = compose(name, _lf(description).strip(), {}, body)
        self._check_skill_md(name, text)
        async with self._lock:
            if (self.root / name).exists():
                raise SkillAdminError(f"A skill named {name} already exists.")
            await self._checkpoint()
            await asyncio.to_thread(self._write, self.root / name / SKILL_FILE, text.encode())
            await asyncio.to_thread(self._set_origin, name, "panel")
            await self._commit(f"New skill {name}")
        await self.store.refresh(force=True)
        return name

    async def save_skill_md(self, name: str, *, new_name: str, description: str, extra: str,
                            body: str, raw: str | None = None) -> str:
        """Save the fields (or, with ``raw``, the whole file). A changed name renames the
        folder. Checked first: an invalid skill never reaches the disk."""
        folder = self.folder(name)
        new_name = new_name.strip() or name
        if not SKILL_NAME_RE.fullmatch(new_name):  # e.g. a migrated "My_Skill" folder
            new_name = normalize_name(new_name) or new_name
        if new_name != name:
            check_new_name(new_name)
        if raw is not None:
            text = _lf(raw)
            if new_name != name:
                text = set_front_name(text, new_name)
        else:
            description = " ".join(_lf(description).split("\n")).strip()
            if len(description) > SKILL_DESCRIPTION_MAX:
                raise SkillAdminError(f"The description is longer than "
                                      f"{SKILL_DESCRIPTION_MAX} characters.")
            meta = parse_extra(extra)
            current = await self.form(name)
            same = (current.parsed and current.name == new_name
                    and current.description.strip() == description
                    and parse_extra(current.extra) == meta)
            m = _FM.match(current.raw) if same else None
            if m is not None:  # only the body changed: keep the front matter as written
                b = _lf(body)
                text = current.raw[:m.end()] + ("" if b.startswith("\n") or not b else "\n") + b
            else:
                text = compose(new_name, description, meta, body)
        self._check_skill_md(new_name, text)
        async with self._lock:
            await self._checkpoint()
            if new_name != name:
                if (self.root / new_name).exists():
                    raise SkillAdminError(f"A skill named {new_name} already exists.")
                await asyncio.to_thread(os.rename, folder, self.root / new_name)
                await asyncio.to_thread(self._move_state, name, new_name)
            await asyncio.to_thread(self._write, self.root / new_name / SKILL_FILE,
                                    text.encode())
            what = f"renamed {name} to {new_name}" if new_name != name else "edited SKILL.md"
            await self._commit(f"{new_name}: {what}")
        await self.store.refresh(force=True)
        return new_name

    async def save_file(self, name: str, rel: str, text: str) -> None:
        if rel == SKILL_FILE:
            raise SkillAdminError("Edit SKILL.md with its own form.")
        p = self._file(name, rel)
        if p.is_symlink() or not p.is_file():
            raise SkillAdminError("No such file in this skill.")
        data = _lf(text).encode()
        if len(data) > SKILL_FILE_MAX_BYTES:
            raise SkillAdminError(f"A file may be at most {SKILL_FILE_MAX_BYTES // 1024} KB.")
        async with self._lock:
            await self._checkpoint()
            await asyncio.to_thread(self._write, p, data)
            await self._commit(f"{name}: edited {rel}")
        await self.store.refresh(force=True)

    async def add_file(self, name: str, rel: str, data: bytes = b"") -> None:
        p = self._file(name, rel)
        if rel == SKILL_FILE or p.exists():
            raise SkillAdminError(f"{rel} already exists in this skill.")
        if any(par.is_file() for par in p.parents if par != self.root):
            raise SkillAdminError("A folder in this path is a file.")
        if len(data) > SKILL_FILE_MAX_BYTES:
            raise SkillAdminError(f"A file may be at most {SKILL_FILE_MAX_BYTES // 1024} KB.")
        async with self._lock:
            await asyncio.to_thread(self._check_count, self.folder(name))
            await self._checkpoint()
            await asyncio.to_thread(self._write, p, data)
            await self._commit(f"{name}: added {rel}")
        await self.store.refresh(force=True)

    async def rename_file(self, name: str, rel: str, new: str) -> None:
        if SKILL_FILE in (rel, new):
            raise SkillAdminError("SKILL.md keeps its name: every skill needs one.")
        src, dst = self._file(name, rel), self._file(name, new)
        if src.is_symlink() or not src.is_file():
            raise SkillAdminError("No such file in this skill.")
        if dst.exists():
            raise SkillAdminError(f"{new} already exists in this skill.")
        async with self._lock:
            await self._checkpoint()

            def _mv() -> None:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)
                _prune(src.parent, self.folder(name))

            await asyncio.to_thread(_mv)
            await self._commit(f"{name}: renamed {rel} to {new}")
        await self.store.refresh(force=True)

    async def delete_file(self, name: str, rel: str) -> str:
        if rel == SKILL_FILE:
            raise SkillAdminError("SKILL.md cannot be deleted: delete the whole skill "
                                  "instead.")
        p = self._file(name, rel)
        if p.is_symlink() or not p.is_file():
            raise SkillAdminError("No such file in this skill.")
        async with self._lock:
            await self._checkpoint()

            def _rm() -> str:
                tid = self._to_trash("file", name, p, rel)
                _prune(p.parent, self.folder(name))
                return tid

            tid = await asyncio.to_thread(_rm)
            await self._commit(f"{name}: deleted {rel}")
        await self.store.refresh(force=True)
        return tid

    async def set_enabled(self, name: str, on: bool) -> None:
        self.folder(name)
        async with self._lock:
            st = self._state()
            off = disabled_of(st)
            (off.discard if on else off.add)(name)
            st["disabled"] = sorted(off)
            await asyncio.to_thread(self._save_state, st)
        await self.store.refresh(force=True)

    async def duplicate(self, name: str, new_name: str = "") -> str:
        src = self.folder(name)
        base = (normalize_name(name) or "skill")[:58].strip("-") + "-copy"
        new_name = new_name.strip() or (base if not (self.root / base).exists()
                                        else self._free_name(base))
        check_new_name(new_name)
        async with self._lock:
            if (self.root / new_name).exists():
                raise SkillAdminError(f"A skill named {new_name} already exists.")
            await self._checkpoint()

            def _copy() -> None:
                shutil.copytree(src, self.root / new_name, symlinks=False,
                                ignore=lambda d, names: [n for n in names
                                                         if n.startswith(".")])
                md = self.root / new_name / SKILL_FILE
                if md.is_file():
                    md.write_text(set_front_name(md.read_text(encoding="utf-8"), new_name),
                                  encoding="utf-8")

            await asyncio.to_thread(_copy)
            await asyncio.to_thread(self._set_origin, new_name, "copy", name)
            await self._commit(f"New skill {new_name} (copy of {name})")
        await self.store.refresh(force=True)
        return new_name

    async def delete(self, name: str) -> str:
        folder = self.folder(name)
        async with self._lock:
            await self._checkpoint()
            tid = await asyncio.to_thread(self._to_trash, "skill", name, folder)
            await asyncio.to_thread(self._move_state, name, None)
            await self._commit(f"Deleted skill {name}")
        await self.store.refresh(force=True)
        return tid

    async def export_zip(self, name: str) -> bytes:
        folder = self.folder(name)

        def _zip() -> bytes:
            files, _, _ = self._files(folder)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in files:
                    zf.write(folder / f.path, f"{name}/{f.path}")
            return buf.getvalue()

        return await asyncio.to_thread(_zip)

    async def import_skills(self, items: Iterable[tuple[str, dict[str, bytes]]], *,
                            kind: str, source: str = "", rename: str = "") -> ImportResult:
        """Add uploaded skills. A name taken by another skill is skipped (said why); the
        name in ``SKILL.md`` is made valid (``My_Skill`` -> ``my-skill``) when needed."""
        result = ImportResult()
        items = list(items)
        if not items:
            raise SkillAdminError("No SKILL.md found. A skill is a folder with a SKILL.md "
                                  "file in it.")
        if rename and len(items) > 1:
            raise SkillAdminError("A new name works for one skill at a time.")
        async with self._lock:
            await self._checkpoint()
            for hint, files in items:
                md = files.get(SKILL_FILE, b"")
                try:
                    text = _lf(md.decode("utf-8"))
                except UnicodeDecodeError:
                    result.skipped.append((hint or "?", "SKILL.md is not UTF-8 text"))
                    continue
                declared = ""
                try:
                    meta, _ = split_front_matter(text)
                    declared = str(meta.get("name") or "")
                except SkillInvalid:
                    meta = {}
                name = normalize_name(rename or declared or hint)
                if not name:
                    result.skipped.append((hint or "?", "no name: give the skill a name"))
                    continue
                if (self.root / name).exists():
                    result.skipped.append((name, "a skill with this name already exists"))
                    continue
                if len(files) > SKILL_FILES_MAX + 1:
                    result.skipped.append((name, f"more than {SKILL_FILES_MAX} files"))
                    continue
                big = [r for r, d in files.items() if len(d) > SKILL_FILE_MAX_BYTES]
                if big:
                    result.skipped.append((name, f"{big[0]} is larger than "
                                                 f"{SKILL_FILE_MAX_BYTES // 1024} KB"))
                    continue
                files = dict(files)
                files[SKILL_FILE] = (set_front_name(text, name) if meta or not text.strip()
                                     else f"---\nname: {name}\ndescription: \n---\n{text}"
                                     ).encode()

                def _put(name: str = name, files: dict[str, bytes] = files) -> None:
                    for rel, data in files.items():
                        self._write(self.root / name / rel, data)

                await asyncio.to_thread(_put)
                await asyncio.to_thread(self._set_origin, name, kind, source or hint)
                result.imported.append(name)
            if result.imported:
                await self._commit("Imported " + ", ".join(result.imported))
        await self.store.refresh(force=True)
        return result


def _prune(folder: Path, top: Path) -> None:
    """Remove empty folders left behind, up to the skill folder."""
    while folder != top and folder.is_relative_to(top):
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


_PLAIN = (
    ("front matter needs a description",
     "There is no description. Add one: it tells the AI when to use this skill."),
    ("front matter name must equal the folder name",
     "The name inside SKILL.md differs from the skill's name. Press Save to fix it."),
    ("SKILL.md must start with a --- front matter block",
     "SKILL.md has no header with name and description. Fill in the fields and save."),
    ("front matter is not valid YAML",
     "The header of SKILL.md cannot be read (often a ':' in the description without "
     "quotes). Fix it in the plain file view, or retype the description and save."),
    ("front matter must be a mapping",
     "The header of SKILL.md must be 'key: value' lines."),
    ("folder name: lowercase letters, digits, -",
     "The name may use only lowercase letters, digits and dashes. Open the skill and "
     "press Save: the name is fixed for you."),
    ("skill name", "The name may use only lowercase letters, digits and dashes."),
    ("SKILL.md is missing", "There is no SKILL.md in this folder. Add one with Add a file."),
)


def _plain(reason: str) -> str:
    """The store's short reasons, said for a person."""
    for key, text in _PLAIN:
        if reason.startswith(key):
            return text
    if "reserved" in reason:
        return "This name is reserved. Give the skill another name."
    return reason[:1].upper() + reason[1:] + ("" if reason.endswith(".") else ".")


_ADMINS: dict[int, SkillAdmin] = {}


def admin_for(store: Any) -> SkillAdmin | None:
    """The admin of a disk store (one per store object); None for any other store."""
    if not isinstance(store, DiskSkillStore):
        return None
    got = _ADMINS.get(id(store))
    if got is None or got.store is not store:
        got = _ADMINS[id(store)] = SkillAdmin(store)
    return got


__all__ = ["Change", "ImportResult", "Origin", "SkillAdmin", "SkillAdminError", "SkillEntry",
           "SkillFileInfo", "SkillForm", "TrashItem", "admin_for", "compose", "group_upload",
           "normalize_name", "read_zip", "set_front_name"]
