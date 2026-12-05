"""What the guest front needs from the M7 slots, whichever shape fills them.

The ``spaces`` slot holds either a bare ``contracts.spaces.SpaceService`` (fakes) or WS-Spaces'
``SpacesModule`` (``service``, ``thread``, ``provenance``, ``registry``, ``repo``). Separate
``thread``/``provenance``/``link_registry`` slots win when filled. Nothing here caches a
scope: ``service.scope_for`` is asked on every call (G22).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from selfmcp_core.contracts.spaces import Space


class M7Deps:
    def __init__(self, services: Callable[[], Any]) -> None:
        self._services = services

    @property
    def _s(self) -> Any:
        return self._services()

    @property
    def _module(self) -> Any:
        return getattr(self._s, "spaces", None)

    @property
    def service(self) -> Any:
        """The ``SpaceService`` (``scope_for``, ``resolve_link``, ``revoke``) or None."""
        mod = self._module
        if mod is None:
            return None
        inner = getattr(mod, "service", None)
        return inner if inner is not None and hasattr(inner, "scope_for") else mod

    def _pick(self, slot: str, attr: str) -> Any:
        own = getattr(self._s, slot, None)
        if own is not None:
            return own
        return getattr(self._module, attr, None)

    @property
    def thread(self) -> Any:
        return self._pick("thread", "thread")

    @property
    def provenance(self) -> Any:
        return self._pick("provenance", "provenance")

    @property
    def registry(self) -> Any:
        """The registry ``revoke`` closes: the spaces module's own one first."""
        reg = getattr(self._module, "registry", None)
        if reg is None and hasattr(self.service, "registry"):
            reg = self.service.registry
        return reg if reg is not None else getattr(self._s, "link_registry", None)

    async def space(self, space_id: uuid.UUID) -> Space:
        svc = self.service
        got: Any = None
        getter = getattr(svc, "get_space", None)
        if getter is not None:
            got = await getter(space_id)
        elif isinstance(getattr(svc, "spaces", None), dict):
            got = svc.spaces.get(space_id)
        return got if isinstance(got, Space) else Space(space_id, "shared space")

    async def anonymous_guest_id(self, link_id: uuid.UUID) -> uuid.UUID | None:
        fn = getattr(self.service, "anonymous_guest_id", None)
        return await fn(link_id) if fn is not None else None

    def note_verified(self, guest_id: uuid.UUID, link_id: uuid.UUID) -> None:
        """In-memory spaces only: make a guest verified by sign-in known to the scope
        lookup (Postgres shares the ``guest`` table, so nothing to do there)."""
        repo = getattr(self._module, "repo", None)
        guests = getattr(repo, "guests", None)
        if isinstance(guests, dict):
            guests[guest_id] = (link_id, False)

    async def add_file(self, space_id: uuid.UUID, file_id: str) -> bool:
        adder = getattr(self.service, "add_item", None)
        if adder is None:
            return False
        res = adder(space_id, "file", file_id)
        if hasattr(res, "__await__"):
            await res
        return True
