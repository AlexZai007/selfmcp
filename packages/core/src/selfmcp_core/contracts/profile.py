"""Owner profile source (PLAN M1 Interfaces). M1 reads /data/profile/PROFILE.md; M4 full."""

from __future__ import annotations

from typing import Protocol


class ProfileSource(Protocol):
    async def summary(self, max_chars: int) -> str: ...
    async def skills(self) -> list[tuple[str, str]]: ...  # (name, one-line trigger)
