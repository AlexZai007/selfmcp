"""The only way the scanner and the filter touch the disk (read-only).

``HostReader`` opens files through ``paths.host`` (long Windows paths, placeholder bits)
and never writes. Tests pass hooks instead of changing the host: ``denied`` makes a path
(and everything under it) raise ``PermissionError`` as macOS TCC or a Windows ACL would,
and ``placeholder`` replaces the cloud-placeholder check (``HomeFixture.is_placeholder``).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.paths import host

# A file bigger than this is not read as text (notes and configs are small).
MAX_TEXT_BYTES = 4 * 1024 * 1024


class TooLarge(OSError):
    pass


@dataclass
class HostReader:
    os: OsName = host.HOST_OS
    denied: Iterable[Path] = ()
    placeholder: Callable[[Path], bool] | None = None
    max_text_bytes: int = MAX_TEXT_BYTES
    opened: list[Path] = field(default_factory=list, repr=False)  # every content read

    def _check(self, path: Path) -> None:
        for d in self.denied:
            if path == d or d in path.parents:
                raise PermissionError(13, "Permission denied", str(path))

    def _p(self, path: Path) -> str:
        return host.os_open_path(path, self.os)

    def is_placeholder(self, path: Path) -> bool:
        if self.placeholder is not None:
            return self.placeholder(path)
        return host.is_placeholder(path, self.os)

    def exists(self, path: Path) -> bool:
        return os.path.exists(self._p(path))

    def is_file(self, path: Path) -> bool:
        return os.path.isfile(self._p(path))

    def is_dir(self, path: Path) -> bool:
        return os.path.isdir(self._p(path))

    def is_link(self, path: Path) -> bool:
        return os.path.islink(self._p(path))

    def realpath(self, path: Path) -> Path:
        """``path`` with every link resolved (what a read of it would really open)."""
        real = os.path.realpath(self._p(path))
        if real.startswith("\\\\?\\UNC\\"):
            real = "\\\\" + real[8:]
        elif real.startswith("\\\\?\\"):
            real = real[4:]
        return Path(real)

    def size(self, path: Path) -> int:
        self._check(path)
        return os.stat(self._p(path)).st_size

    def list_dir(self, path: Path) -> list[Path]:
        """Sorted children; ``PermissionError`` propagates (the caller reports it)."""
        self._check(path)
        with os.scandir(self._p(path)) as it:
            names = sorted(e.name for e in it)
        return [path / n for n in names]

    def read_bytes(self, path: Path) -> bytes:
        self._check(path)
        self.opened.append(path)
        with open(self._p(path), "rb") as f:
            return f.read()

    def read_text(self, path: Path, *, limit: int | None = None) -> str:
        self._check(path)
        cap = limit or self.max_text_bytes
        if self.size(path) > cap:
            raise TooLarge(f"{path} is larger than {cap} bytes")
        self.opened.append(path)
        with open(self._p(path), encoding="utf-8", errors="replace", newline="") as f:
            return f.read()
