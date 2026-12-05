"""Per-folder note permissions from ``<notes>/.selfmcp/permissions.yaml`` (ARCH §8.2).

```yaml
default: {read: all, write: none}
rules:                        # longest prefix wins, field by field
  - {path: "Inbox/",   write: append}
  - {path: "AI/",      write: all}
  - {path: "Private/", read: none, write: none}
  - {path: "Health/",  sensitive: true}
  - {path: "Work/",    write: [claude-code]}   # verified client families (see below)
```

``read``: ``all | none | [who...]``; ``write``: ``all | none | append | [who...]``.
``who`` (permission subjects, ARCH §5.6 IMP-2, ADR 0020 #28/#41) is one of:
- a client family (``claude-code``, ``claude-web``, ``codex``): matches only an owner
  principal whose family is **verified** (CIMD, claude.ai redirect, owner-issued token or
  an owner "trust as" act); a self-chosen DCR name never matches;
- ``connection:<uuid>``: one client connection;
- a principal id: ``owner`` or ``guest:<uuid>``.
Connection labels are display data and never match. ``device:...``, ``other`` and any
other word are rejected when the file loads (devices are not subjects in alpha).
A rule that omits a field inherits it from the next shorter matching rule, then ``default``.
Prefixes match ignoring letter case and Unicode form, so a case-insensitive filesystem
cannot alias a hidden folder (``private/`` is ``Private/``).
The file is owner-only: tools cannot reach it (dot folder) and it is not tracked by git.
An unreadable or invalid file fails closed (nothing readable, nothing writable).

Format version: the file carries ``version: 2``. A file without it is the M1 format, whose
``who`` lists also took ``other`` and connection labels; it is migrated once on load (ADR
0031): labels and ``other`` are dropped (a list left empty becomes ``none``), so a migration
only ever narrows access; the original is kept next to it as ``permissions.yaml.m1`` and
the new file lists what was dropped in its header.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from selfmcp_core.contracts import Principal

log = logging.getLogger(__name__)

WriteLevel = Literal["none", "append", "all"]
ReadSpec = Literal["all", "none"] | tuple[str, ...]
WriteSpec = Literal["all", "none", "append"] | tuple[str, ...]

FORMAT_VERSION = 2
DEFAULT_TEMPLATE = """\
# SelfMCP note permissions (owner only; edit here or in the panel).
# Longest matching prefix wins, field by field. read: all|none|[who]; write:
# all|none|append|[who], where "who" is a verified client family (claude-code,
# claude-web, codex), connection:<id>, owner or guest:<id>. Labels and devices are
# never subjects. sensitive: reads taint the session (M2).
version: 2
default: {read: all, write: none}
rules:
  - {path: "AI/", write: all}
  - {path: "Inbox/", write: append}
  - {path: "Private/", read: none, write: none}
"""


class PermissionsError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    prefix: str  # normalized folder or file path without trailing "/", "" = root
    read: ReadSpec | None = None
    write: WriteSpec | None = None
    sensitive: bool | None = None

    @property
    def key(self) -> str:
        return path_key(self.prefix)

    def matches(self, path: str) -> bool:
        if self.prefix == "":
            return True
        k, p = self.key, path_key(path)
        return p == k or p.startswith(k + "/")


@functools.lru_cache(maxsize=8192)
def path_key(path: str) -> str:
    """Comparison form of a path: NFC + casefold (portable across filesystems)."""
    return unicodedata.normalize("NFC", path).casefold()


@dataclass(frozen=True)
class Access:
    read: bool
    write: WriteLevel
    sensitive: bool


SUBJECT_FAMILIES = frozenset({"claude-code", "claude-web", "codex"})
CONNECTION_PREFIX = "connection:"
GUEST_PREFIX = "guest:"


def _who(p: Principal) -> set[str]:
    """Subjects a principal matches. Never the label, never a device (IMP-2)."""
    who = {p.principal_id, f"{CONNECTION_PREFIX}{p.connection_id}"}
    family = p.verified_family
    if p.is_owner and family is not None and family in SUBJECT_FAMILIES:
        who.add(family)
    return who


def check_subject(raw: str) -> str:
    """Validate one ``who`` entry; returns its comparison form or raises."""
    s = raw.strip()
    if s in SUBJECT_FAMILIES or s == "owner":
        return s
    for prefix in (CONNECTION_PREFIX, GUEST_PREFIX):
        if s.startswith(prefix):
            try:
                return prefix + str(uuid.UUID(s[len(prefix):]))
            except ValueError:
                raise PermissionsError(f"invalid {prefix[:-1]} id in {raw!r}") from None
    if s.startswith("device:"):
        raise PermissionsError(f"devices are not permission subjects: {raw!r}")
    raise PermissionsError(
        f"unknown subject {raw!r}: use claude-code, claude-web, codex, owner, "
        "connection:<id> or guest:<id> (labels never match)")


class Permissions:
    def __init__(self, default: Rule, rules: list[Rule], fingerprint: str = "") -> None:
        self.default = default
        # Longest prefix first, so the first rule that sets a field wins.
        self.rules = sorted(rules, key=lambda r: len(r.prefix), reverse=True)
        self.fingerprint = fingerprint

    @classmethod
    def deny_all(cls, reason: str = "") -> Permissions:
        return cls(Rule("", read="none", write="none", sensitive=False), [],
                   fingerprint="deny-all:" + reason)

    @classmethod
    def parse(cls, text: str) -> Permissions:
        try:
            doc = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            raise PermissionsError(f"invalid YAML: {exc}") from exc
        if not isinstance(doc, dict):
            raise PermissionsError("top level must be a mapping")
        unknown = set(doc) - {"version", "default", "rules"}
        if unknown:
            raise PermissionsError(f"unknown keys: {sorted(unknown)}")
        if doc.get("version", FORMAT_VERSION) != FORMAT_VERSION:
            raise PermissionsError(f"unsupported version {doc.get('version')!r} "
                                   f"(expected {FORMAT_VERSION})")
        d = _rule("", doc.get("default") or {})
        default = Rule("", read=d.read or "all", write=d.write or "none",
                       sensitive=bool(d.sensitive))
        raw_rules = doc.get("rules") or []
        if not isinstance(raw_rules, list):
            raise PermissionsError("rules must be a list")
        rules: list[Rule] = []
        for item in raw_rules:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise PermissionsError("each rule needs a string 'path'")
            prefix = _norm_prefix(item["path"])
            rules.append(_rule(prefix, {k: v for k, v in item.items() if k != "path"}))
        fp = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        return cls(default, rules, fingerprint=fp)

    # ---- queries
    def _field(self, path: str, name: str) -> Any:
        for r in self.rules:
            value = getattr(r, name)
            if value is not None and r.matches(path):
                return value
        return getattr(self.default, name)

    def access(self, path: str, principal: Principal) -> Access:
        read_spec: ReadSpec = self._field(path, "read")
        write_spec: WriteSpec = self._field(path, "write")
        who = _who(principal)
        read = read_spec == "all" or (isinstance(read_spec, tuple) and bool(who & set(read_spec)))
        write: WriteLevel
        if isinstance(write_spec, tuple):
            write = "all" if who & set(write_spec) else "none"
        else:
            write = write_spec
        if not read:
            write = "none"  # never write blind into a folder the caller cannot see
        return Access(read=read, write=write, sensitive=bool(self._field(path, "sensitive")))

    def readable_for_someone(self, path: str) -> bool:
        """False when nobody can read ``path`` (excluded from the search index)."""
        return bool(self._field(path, "read") != "none")

    def folder_visible(self, folder: str, principal: Principal) -> bool:
        """A folder is listed if readable itself or if a deeper rule grants read inside."""
        if self.access(folder, principal).read:
            return True
        fkey = path_key(folder)
        inside = [r for r in self.rules
                  if folder == "" or r.key.startswith(fkey + "/")]
        return any(self.access(r.prefix, principal).read for r in inside if r.key != fkey)

    def append_only_at_or_under(self, path: str) -> bool:
        """True when ``path`` itself, or any folder rule inside it, is ``write: append``
        (ADR 0097): such notes never leave by a delete or a move, not even from the panel."""
        if self._field(path, "write") == "append":
            return True
        key = path_key(path)
        return any(r.write == "append" and (key == "" or r.key.startswith(key + "/"))
                   for r in self.rules)

    def writable_prefixes(self, principal: Principal) -> list[str]:
        """Human hint for denials: folders where this caller may write."""
        out = []
        for r in sorted(self.rules, key=lambda r: r.prefix):
            a = self.access(r.prefix, principal)
            if a.write != "none":
                out.append(f"{r.prefix}/ ({a.write})" if r.prefix else f"/ ({a.write})")
        return out


def _norm_prefix(raw: str) -> str:
    p = unicodedata.normalize("NFC", raw).strip().strip("/")
    if p in ("", "*"):
        return ""
    if any(part in ("", ".", "..") for part in p.split("/")):
        raise PermissionsError(f"invalid rule path: {raw!r}")
    return p


def _rule(prefix: str, spec: Any) -> Rule:
    if not isinstance(spec, dict):
        raise PermissionsError("rule must be a mapping")
    unknown = set(spec) - {"read", "write", "sensitive"}
    if unknown:
        raise PermissionsError(f"unknown rule keys: {sorted(unknown)}")
    return Rule(prefix,
                read=_spec(spec.get("read"), ("all", "none"), "read"),  # type: ignore[arg-type]
                write=_spec(spec.get("write"), ("all", "none", "append"), "write"),  # type: ignore[arg-type]
                sensitive=None if spec.get("sensitive") is None else bool(spec["sensitive"]))


def _spec(value: Any, words: tuple[str, ...], name: str) -> str | tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str) and value in words:
        return value
    if isinstance(value, list) and all(isinstance(v, str) and v for v in value):
        return tuple(check_subject(v) for v in value)
    raise PermissionsError(f"{name} must be one of {words} or a list of names")


MIGRATION_HEADER = """\
# SelfMCP note permissions (owner only; edit here or in the panel).
# Migrated from the M1 format; the original is kept as permissions.yaml.m1.
# "who" is now a verified client family (claude-code, claude-web, codex),
# connection:<id>, owner or guest:<id>. Labels, devices and "other" never match.
"""


def migrate_v1(text: str) -> tuple[str, list[str]]:
    """M1 file -> version 2 text + what was dropped. Raises ``PermissionsError`` when the
    text is not a mapping at all (then the file stays as it is and fails closed)."""
    try:
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise PermissionsError(f"invalid YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise PermissionsError("top level must be a mapping")
    dropped: list[str] = []

    def fix(where: str, spec: Any) -> Any:
        for field in ("read", "write"):
            value = spec.get(field) if isinstance(spec, dict) else None
            if not isinstance(value, list):
                continue
            kept: list[str] = []
            for who in value:
                try:
                    check_subject(str(who))
                except PermissionsError:
                    dropped.append(f"{where} {field}: {str(who)[:80]!r}")
                else:
                    kept.append(str(who).strip())
            spec[field] = kept if kept else "none"
        return spec

    if isinstance(doc.get("default"), dict):
        doc["default"] = fix("default", doc["default"])
    for item in doc.get("rules") or []:
        if isinstance(item, dict):
            fix(f"rule {str(item.get('path'))[:80]!r}", item)
    out: dict[str, Any] = {"version": FORMAT_VERSION}
    out.update({k: v for k, v in doc.items() if k != "version"})
    notes = "".join(f"# dropped: {_comment(d)}\n" for d in dropped)
    body = yaml.safe_dump(out, sort_keys=False, allow_unicode=True, default_flow_style=None)
    return MIGRATION_HEADER + notes + body, dropped


def _comment(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)


class PermissionsFile:
    """Loads the YAML file, reloading when it changes; creates the default if missing."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._stamp: tuple[int, int] | None = None
        self._current: Permissions | None = None

    def ensure_exists(self) -> None:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(DEFAULT_TEMPLATE, encoding="utf-8")

    def get(self) -> Permissions:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            self._stamp, self._current = None, Permissions.deny_all("missing")
            log.warning("notes permissions file missing; denying all note access")
            return self._current
        stamp = (st.st_mtime_ns, st.st_size)
        if self._current is not None and stamp == self._stamp:
            return self._current
        try:
            text = self.path.read_text(encoding="utf-8")
            if _needs_migration(text):
                text = self._migrate(text)
                st = os.stat(self.path)
                stamp = (st.st_mtime_ns, st.st_size)
            perms = Permissions.parse(text)
        except (OSError, UnicodeDecodeError, PermissionsError) as exc:
            log.error("notes permissions file invalid; denying all note access: %s", exc)
            perms = Permissions.deny_all("invalid")
        self._stamp, self._current = stamp, perms
        return perms

    def _migrate(self, text: str) -> str:
        """Rewrite an M1 file as version 2; the original is kept as ``<name>.m1`` (an
        existing backup is never overwritten)."""
        new, dropped = migrate_v1(text)
        backup = self.path.with_name(self.path.name + ".m1")
        if not backup.exists():
            backup.write_text(text, encoding="utf-8")
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, self.path)
        log.warning("notes permissions migrated to version %d; %d subject(s) dropped "
                    "(listed in the file header)", FORMAT_VERSION, len(dropped))
        return new


def _needs_migration(text: str) -> bool:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return False  # fails closed in ``parse``
    return isinstance(doc, dict) and "version" not in doc
