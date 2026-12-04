"""Strip the Windows ``cmd /c`` wrapper before inference (ARCH §13.9, ADR 0061 #9).

Claude Code on Windows asks for ``{"command": "cmd", "args": ["/c", "npx", ...]}`` because
``npx`` is a ``.cmd`` shim. The shared inference refuses shells (closed grammar), so the
migration removes exactly this wrapper and nothing else: ``cmd /c`` or ``cmd.exe /c``
(any case) followed by a program word. ``/k``, ``powershell -Command``, ``&&`` chains and
nested shells are left alone, so inference still rejects them.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from typing import Any

_CMD = frozenset({"cmd", "cmd.exe"})
_CHAIN = ("&&", "||", "&", "|", ">", "<", "^")


def _strip_dir(cmd: str) -> str:
    return cmd.replace("\\", "/").rsplit("/", 1)[-1].lower()


def unwrap_cmd(entry: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return ``(entry, changed)``; the entry is a copy without the ``cmd /c`` wrapper."""
    out = dict(entry)
    cmd = entry.get("command")
    if not isinstance(cmd, str):
        return out, False
    args = [str(a) for a in entry.get("args") or []]
    if " " in cmd.strip() and not args:  # "cmd /c npx -y pkg" in one string
        try:
            words = shlex.split(cmd, posix=False)
        except ValueError:
            return out, False
        cmd, args = words[0], words[1:]
    if _strip_dir(cmd) not in _CMD or len(args) < 2 or args[0].lower() != "/c":
        return out, False
    rest = args[1:]
    if any(tok in a for a in rest for tok in _CHAIN):
        return out, False
    out["command"], out["args"] = rest[0], rest[1:]
    return out, True
