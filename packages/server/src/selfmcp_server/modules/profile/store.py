"""``DiskProfileStore``: ``<data>/profile/PROFILE.md`` (ARCH §9).

``summary`` (the ``## Summary`` section or the first 2,000 chars) feeds instructions and
``overview``; ``full`` is resource ``self://profile`` and prompt ``/self:profile``. The
skills list for instructions comes from the skill store (M1 ``ProfileSource.skills``).
Writes come from the panel or the server CLI only (``actor="owner"``).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.devices import AppliesSpec, DeviceView
from selfmcp_core.contracts.skills import PROFILE_SUMMARY_MAX, ProfileDoc, extract_summary

PROFILE_MAX_BYTES = 256 * 1024
Publish = Callable[[], Awaitable[None]]


class ProfileTooLarge(ValueError):
    pass


class DiskProfileStore:
    def __init__(self, path: Path, *, skills: Any = None, publish: Publish | None = None
                 ) -> None:
        self.path = path
        self.skill_store = skills  # DiskSkillStore | None
        self.publish = publish
        self._cache: tuple[tuple[int, int], ProfileDoc] | None = None

    def _read(self) -> ProfileDoc:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return ProfileDoc("", hashlib.sha256(b"").hexdigest(), None)
        key = (st.st_mtime_ns, st.st_size)
        if self._cache is not None and self._cache[0] == key:
            return self._cache[1]
        raw = self.path.read_bytes()[:PROFILE_MAX_BYTES]
        text = raw.decode("utf-8", "replace")
        doc = ProfileDoc(text, hashlib.sha256(raw).hexdigest(),
                         datetime.fromtimestamp(st.st_mtime, UTC))
        self._cache = (key, doc)
        return doc

    # ---- ProfileSource (M1)
    async def summary(self, max_chars: int) -> str:
        doc = await asyncio.to_thread(self._read)
        return extract_summary(doc.text, max(0, min(max_chars, PROFILE_SUMMARY_MAX)))

    async def skills(self) -> list[tuple[str, str]]:
        """(name, trigger) of every valid skill. No device here, so nothing is hidden:
        ``unknown`` never hides (ADR 0050 #8); device-aware lists use the skill store."""
        if self.skill_store is None:
            return []
        return [(s.name, s.trigger) for s in await self.skill_store.list()]

    async def skills_for(self, device: DeviceView | None) -> list[tuple[str, str]]:
        """(name, trigger) listed for this device: the same hiding rule as prompts and
        ``overview`` (``skill_listed``, ADR 0004 #4). Used for the MCP instructions."""
        if self.skill_store is None:
            return []
        from selfmcp_server.modules.skills.surfaces import overview_skills

        return (await overview_skills(self.skill_store, device))[0]

    async def skill_spec(self, name: str) -> AppliesSpec | None:
        """Hook the MCP front's M2a ``get_skill`` reads (``applies_to`` / ``requires``)."""
        if self.skill_store is None:
            return None
        doc = await self.skill_store.get(name)
        return doc.skill.applies if doc is not None else None

    # ---- ProfileStore (M4)
    async def full(self) -> ProfileDoc:
        return await asyncio.to_thread(self._read)

    async def write(self, text: str, *, actor: str) -> ProfileDoc:
        if actor != "owner":
            raise PermissionError("profile is written from the panel only")
        raw = text.replace("\r\n", "\n").encode("utf-8")
        if len(raw) > PROFILE_MAX_BYTES:
            raise ProfileTooLarge(f"profile: at most {PROFILE_MAX_BYTES} bytes")

        def _write() -> None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.tmp")
            with open(tmp, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            if self.path.exists():  # one previous version is kept next to it
                os.replace(self.path, self.path.with_name(self.path.stem + ".prev.md"))
            os.replace(tmp, self.path)

        await asyncio.to_thread(_write)
        self._cache = None
        if self.publish is not None:
            await self.publish()
        return await self.full()
