"""Host behaviour behind the path tables (ARCH §13.5, §13.9): long Windows paths, cloud
placeholders and the plain-language fix for a refused folder.

Every function takes the OS name (and, where it matters, the raw attribute bits) as
arguments instead of asking the running system, so the Windows rules are tested on
macOS and Linux too; ``HOST_OS`` is only the default.
"""

from __future__ import annotations

import os
import re
import stat as stat_mod
import sys
from pathlib import Path, PureWindowsPath

from selfmcp_installer.contracts.types import OsName

HOST_OS: OsName = "windows" if sys.platform == "win32" else "macos"

# Windows: a path this long needs the ``\\?\`` prefix unless long paths are enabled.
MAX_PATH = 260
# The prefix is added from this length: a folder must leave room for an 8.3 file name
# (``CreateDirectory`` allows MAX_PATH - 12) and ``os.scandir`` appends ``\*``.
LONG_PATH_FROM = MAX_PATH - 12
# File attributes that mean "content is not on this disk" (OneDrive Files On-Demand):
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_WIN_CLOUD_BITS = (FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN
                   | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS)
# macOS: a "dataless" file of a File Provider (iCloud Drive, OneDrive) — st_flags bit.
SF_DATALESS = 0x40000000
# macOS: an evicted iCloud file shows up as ``.<name>.icloud``.
_ICLOUD_STUB = re.compile(r"^\.(?P<name>.+)\.icloud$")


def long_path(path: str, os_name: OsName = HOST_OS) -> str:
    """``path`` in a form the OS opens even when it is long. On Windows an absolute path
    of ``LONG_PATH_FROM`` characters or more (files and folders alike) gets ``\\\\?\\``
    (``\\\\?\\UNC\\`` for shares); elsewhere the path is returned unchanged."""
    if os_name != "windows" or len(path) < LONG_PATH_FROM or path.startswith("\\\\?\\"):
        return path
    p = str(PureWindowsPath(path))
    if not PureWindowsPath(p).is_absolute():
        return path
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def os_open_path(path: Path, os_name: OsName = HOST_OS) -> str:
    """The string to hand to ``open``/``stat`` for ``path`` on this host."""
    return long_path(str(path), os_name)


def placeholder_by_bits(os_name: OsName, *, attributes: int = 0, flags: int = 0) -> bool:
    """True when the attribute bits say the file is only a cloud placeholder.
    Windows: ``st_file_attributes``; macOS: ``st_flags``."""
    if os_name == "windows":
        return bool(attributes & _WIN_CLOUD_BITS)
    return bool(flags & SF_DATALESS)


def icloud_stub_target(name: str) -> str | None:
    """``.Note.md.icloud`` -> ``Note.md`` (an evicted iCloud file), else ``None``."""
    m = _ICLOUD_STUB.match(name)
    return m.group("name") if m else None


def is_placeholder(path: Path, os_name: OsName = HOST_OS) -> bool:
    """Real check on this host: never reads the content (that would hydrate it)."""
    if icloud_stub_target(path.name):
        return True
    try:
        st = os.stat(os_open_path(path, os_name), follow_symlinks=False)
    except OSError:
        return False
    if not stat_mod.S_ISREG(st.st_mode):
        return False
    return placeholder_by_bits(os_name, attributes=getattr(st, "st_file_attributes", 0),
                               flags=getattr(st, "st_flags", 0))


def permission_fix(os_name: OsName, path: Path) -> str:
    """The plain instruction shown with a refused folder (O7), followed by "Rescan"."""
    if os_name == "macos":
        return (f"macOS blocked access to {path}. Open System Settings > Privacy & "
                "Security > Full Disk Access, turn on the app you run the installer from "
                "(Terminal, iTerm or your editor), then press Rescan.")
    return (f"Windows refused access to {path}. Right-click the folder > Properties > "
            "Security and give your user Read access (or run the installer as the user "
            "who owns the folder), then press Rescan.")
