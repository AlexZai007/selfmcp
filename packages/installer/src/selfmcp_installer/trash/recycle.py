"""May this file go to the OS Trash without being deleted for good? (ARCH §13.7, §13.9)

macOS: the Finder Trash of the file's volume (``send2trash`` asks Finder); always "yes"
for a local file.

Windows: ``send2trash`` has two backends. Without ``pywin32`` it calls ``SHFileOperationW``
with ``FOF_ALLOWUNDO | FOF_NOCONFIRMATION``; with ``pywin32`` (which ``mcp`` pulls in on
Windows) it uses ``IFileOperation`` with ``FOF_NOCONFIRMATION`` and
``FOFX_RECYCLEONDELETE``. With either, Windows **deletes for good, silently**, when the
volume has no Recycle Bin (network, some removable drives), when "Don't move files
to the Recycle Bin" (``NukeOnDelete``) is set, or when the item is larger than the bin's
maximum size. So before every move we ask, and skip with a plain reason:

- drive type is fixed or removable (``GetDriveTypeW``), not network/CD/RAM;
- the volume has a Recycle Bin (``SHQueryRecycleBinW`` succeeds);
- ``NukeOnDelete`` is not set and the item fits ``MaxCapacity`` (per-volume
  ``BitBucket`` settings in ``HKCU``; the global value as fallback). When neither can be
  read, only items up to ``UNKNOWN_CAPACITY_MAX`` go (fail closed);
- the path has a drive or share root at all; ``\\\\?\\UNC\\server\\share`` is read as the share
  (a network drive), never as ``C:``.

The Win32 calls sit behind ``WindowsBinApi`` so the rules run on any host with a fake
(``ctypes``/``winreg`` exist only on Windows; Windows CI runs the real one, B1/B7).
Long paths: ``paths.host.long_path`` (WS-Scan) gives the ``\\\\?\\`` form.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Protocol

from selfmcp_installer.contracts.types import OsName

DRIVE_REMOVABLE, DRIVE_FIXED = 2, 3
UNKNOWN_CAPACITY_MAX = 16 * 1024 * 1024  # when MaxCapacity cannot be read
DRIVE_NAMES = {0: "unknown", 1: "invalid", 2: "removable", 3: "fixed", 4: "network",
               5: "CD/DVD", 6: "RAM disk"}


@dataclass(frozen=True)
class BinCheck:
    ok: bool
    reason: str | None = None  # plain text: why the item is skipped


class TrashProbe(Protocol):
    def check(self, path: str, size: int) -> BinCheck: ...


class MacTrashProbe:
    def check(self, path: str, size: int) -> BinCheck:
        return BinCheck(True)


class WindowsBinApi(Protocol):
    def drive_type(self, root: str) -> int: ...

    def has_recycle_bin(self, root: str) -> bool: ...

    def nuke_on_delete(self, root: str) -> bool: ...

    def max_capacity_bytes(self, root: str) -> int | None: ...


def drive_root(path: str) -> str | None:
    """``C:\\`` or ``\\\\server\\share\\`` for an absolute path (long forms included), else
    ``None``: a path without a full anchor is never guessed to be on ``C:``."""
    if path[:8].upper() == "\\\\?\\UNC\\":
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    p = PureWindowsPath(path)
    if not p.drive or not p.root:
        return None
    return p.anchor


@dataclass
class WindowsRecycleBinProbe:
    api: WindowsBinApi
    root_of: Callable[[str], str | None] = drive_root  # tests on a POSIX host map paths

    def check(self, path: str, size: int) -> BinCheck:
        root = self.root_of(path)
        if root is None:
            return BinCheck(False, "not an absolute path on a known drive; kept")
        kind = self.api.drive_type(root)
        if kind not in (DRIVE_FIXED, DRIVE_REMOVABLE):
            return BinCheck(False, f"{root} is a {DRIVE_NAMES.get(kind, 'unknown')} drive "
                                   "without a Recycle Bin; kept")
        if not self.api.has_recycle_bin(root):
            return BinCheck(False, f"{root} has no Recycle Bin; kept")
        if self.api.nuke_on_delete(root):
            return BinCheck(False, f"the Recycle Bin of {root} is set to delete files right "
                                   "away; kept")
        cap = self.api.max_capacity_bytes(root)
        if cap is None and size > UNKNOWN_CAPACITY_MAX:
            return BinCheck(False, "the Recycle Bin size could not be read and the file is "
                                   "large (it might be deleted for good); kept")
        if cap is not None and size > cap:
            return BinCheck(False, "too large for the Recycle Bin (it would be deleted for "
                                   "good); kept")
        return BinCheck(True)


class Win32BinApi:  # pragma: no cover - exercised on Windows CI only (B1/B7)
    """The real calls (``ctypes`` + ``winreg``)."""

    def drive_type(self, root: str) -> int:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(root))  # type: ignore[attr-defined]

    def has_recycle_bin(self, root: str) -> bool:
        import ctypes
        from ctypes import wintypes

        class SHQUERYRBINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong),
                        ("i64NumItems", ctypes.c_longlong)]

        info = SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(info)
        hr = ctypes.windll.shell32.SHQueryRecycleBinW(  # type: ignore[attr-defined]
            root, ctypes.byref(info))
        return int(hr) == 0

    def _volume_key(self, root: str) -> str | None:
        import ctypes

        buf = ctypes.create_unicode_buffer(64)
        ok = ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(  # type: ignore[attr-defined]
            root, buf, 64)
        if not ok:
            return None
        guid = buf.value.rsplit("{", 1)[-1].split("}", 1)[0]
        return ("Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\BitBucket\\Volume\\"
                f"{{{guid}}}")

    def _value(self, root: str, name: str) -> int | None:
        import importlib
        from typing import Any

        winreg: Any = importlib.import_module("winreg")

        keys = [self._volume_key(root),
                "Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\BitBucket"]
        for key in keys:
            if key is None:
                continue
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                    return int(winreg.QueryValueEx(k, name)[0])
            except OSError:
                continue
        return None

    def nuke_on_delete(self, root: str) -> bool:
        return bool(self._value(root, "NukeOnDelete"))

    def max_capacity_bytes(self, root: str) -> int | None:
        mb = self._value(root, "MaxCapacity")
        return None if mb is None else mb * 1024 * 1024


def default_probe(os_name: OsName) -> TrashProbe:
    if os_name == "windows":
        if sys.platform != "win32":
            raise RuntimeError("the Windows Recycle Bin probe needs Windows")
        return WindowsRecycleBinProbe(Win32BinApi())  # pragma: no cover
    return MacTrashProbe()
