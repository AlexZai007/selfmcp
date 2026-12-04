"""What the setup API remembers between calls (ADR 0071): one JSON file
``<data>/setup/state.json`` (mode 0600), written atomically under a process lock.

Plain choices (statistics, backup target, whether the authenticator was confirmed) are
stored as they are. Secrets are sealed with the server key (``ServerKey``, AES-GCM with a
purpose label): the backup credentials and its restic password. TOTP recovery codes are
kept as SHA-256 hashes only. The installer's own bookkeeping (vault items it created,
devices it registered, files it uploaded and where they landed) lives here too, so a
``read_secret`` or a draft can only name items this installer made.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from selfmcp_server.setup_api.tokens import write_private

FILE = "state.json"


def empty() -> dict[str, Any]:
    return {"version": 1, "password_kind": None, "totp_confirmed": False,
            "statistics": None, "backup": None, "recovery_codes": [],
            "items": {}, "devices": [], "uploads": {}}


class SetupStore:
    def __init__(self, root: Path) -> None:
        self.path = root / FILE
        self.lock = asyncio.Lock()

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty()
        base = empty()
        base.update(data if isinstance(data, dict) else {})
        return base

    def _save(self, data: dict[str, Any]) -> None:
        write_private(self.path, json.dumps(data, sort_keys=True, indent=1))

    async def update(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """Load, apply ``fn`` (it mutates the dict and may return a value), save."""
        async with self.lock:
            data = self.load()
            out = fn(data)
            self._save(data)
            return out
