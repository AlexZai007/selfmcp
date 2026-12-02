"""Strict note path validation (ARCH §8.2). Shared with federation and git push later.

A valid note path is relative, uses ``/`` only, and every component is a plain,
portable file name: no ``.``/``..``/dot-files (covers ``.git`` and ``.selfmcp``), no
Windows-reserved device names (``CON``, ``COM1``, ...), no ``:`` (NTFS alternate data
streams), no control or Windows-forbidden characters, no trailing dot or space.
``resolve()`` additionally refuses any symlink on the way and anything outside the root.
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from pathlib import Path, PurePosixPath

MAX_PATH_LEN = 1024
MAX_COMPONENT_BYTES = 255

_WIN_RESERVED = re.compile(
    r"^(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?$", re.IGNORECASE)
_FORBIDDEN_CHARS = frozenset('<>:"|?*\\')


class PathError(ValueError):
    """The path is not acceptable. ``str(exc)`` is safe to show to the model."""


class PathValidator:
    """Validates and normalizes relative note paths; resolves them under a root."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root

    def normalize(self, raw: str, *, allow_root: bool = False) -> str:
        """Return the canonical form (NFC, no leading/trailing ``/``) or raise ``PathError``.

        ``allow_root`` accepts the empty path (the notes root, for listings).
        """
        if not isinstance(raw, str):
            raise PathError("path must be a string")
        if "\x00" in raw:
            raise PathError("path contains a NUL byte")
        path = unicodedata.normalize("NFC", raw).strip()
        if "\\" in path:
            raise PathError("use '/' as the path separator")
        if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
            raise PathError("path must be relative to the notes root")
        path = path.rstrip("/")
        if path == "":
            if allow_root:
                return ""
            raise PathError("path is empty")
        if len(path) > MAX_PATH_LEN:
            raise PathError(f"path is longer than {MAX_PATH_LEN} characters")
        for part in path.split("/"):
            self._check_component(part)
        return path

    def _check_component(self, part: str) -> None:
        if part == "":
            raise PathError("path contains an empty component ('//')")
        if part in (".", ".."):
            raise PathError("'.' and '..' are not allowed in paths")
        if part.startswith("."):
            raise PathError("hidden names (starting with '.') are not allowed")
        if any(ord(c) < 32 or ord(c) == 127 for c in part):
            raise PathError("control characters are not allowed in paths")
        if any(c in _FORBIDDEN_CHARS for c in part):
            raise PathError('characters < > : " | ? * \\ are not allowed in paths')
        if part.endswith((" ", ".")):
            raise PathError("a path component must not end with a space or a dot")
        if _WIN_RESERVED.match(part):
            raise PathError(f"'{part}' is a reserved device name on Windows")
        if len(part.encode("utf-8")) > MAX_COMPONENT_BYTES:
            raise PathError("a path component is too long")

    def canonical(self, rel: str) -> str:
        """Return ``rel`` spelled as it is stored on disk (case and Unicode form).

        On case-insensitive filesystems (macOS, Windows, Docker Desktop bind mounts)
        ``private/x.md`` opens ``Private/x.md``; permission rules must see the stored
        spelling. Each existing component is matched exactly first, then by
        ``casefold()`` of its NFC form. A component that the OS opens but that no
        directory entry spells (Windows 8.3 short names such as ``PRIVAT~1``) is
        refused. Missing components are kept as given (they are being created).
        """
        if self.root is None or not rel:
            return rel
        out: list[str] = []
        current = self.root
        parts = rel.split("/")
        for i, part in enumerate(parts):
            try:
                names = os.listdir(current)
            except OSError:  # missing or not a folder: the rest is new (resolve() checks)
                out.extend(parts[i:])
                break
            if part in names:
                stored = part
            else:
                key = unicodedata.normalize("NFC", part).casefold()
                found = [n for n in names
                         if unicodedata.normalize("NFC", n).casefold() == key]
                if len(found) > 1:
                    raise PathError("the path matches several names that differ only in case")
                if found:
                    stored = found[0]
                elif os.path.lexists(current / part):
                    raise PathError("use the full file name (short or alias names are not "
                                    "allowed)")
                else:
                    out.extend(parts[i:])
                    break
            out.append(stored)
            current = current / stored
        return "/".join(out)

    def resolve(self, rel: str) -> Path:
        """Map a normalized path to the filesystem, refusing symlinks and escapes.

        Missing trailing components are fine (for create); existing ones must be plain
        directories or regular files, never symlinks or other special files.
        """
        if self.root is None:
            raise PathError("validator has no root")
        root = self.root
        current = root
        parts = PurePosixPath(rel).parts if rel else ()
        for i, part in enumerate(parts):
            current = current / part
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(st.st_mode) or _is_reparse_point(st):
                raise PathError("symbolic links are not allowed in the notes tree")
            last = i == len(parts) - 1
            if not last and not stat.S_ISDIR(st.st_mode):
                raise PathError("a parent component of the path is not a folder")
            if last and not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise PathError("special files are not allowed in the notes tree")
        target = root.joinpath(*parts) if parts else root
        real_root = os.path.realpath(root)
        real_target = os.path.realpath(target)
        if os.path.commonpath([real_root, real_target]) != real_root:
            raise PathError("path escapes the notes root")
        return target


def _is_reparse_point(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def is_visible_name(name: str) -> bool:
    """Directory-walk filter: hidden or invalid names are never listed or indexed."""
    try:
        PathValidator()._check_component(name)
    except PathError:
        return False
    return True
