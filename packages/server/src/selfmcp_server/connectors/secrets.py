"""Per-instance scrubbing and the M2a connector secret store (ARCH §4.5, §4.6, §4.11).

* ``InstanceScrubber``: setup answers (TTL 24 h) and secret outputs (permanent) registered
  per instance before they are passed on; every string core persists or logs for that
  instance goes through ``scrub`` (ADR 0020 #18). Outputs also join the process-wide
  scrubber.
* ``FileSecretStore``: the M2a stub of vaultd for connector slots, one AES-GCM blob under
  the server key. It implements ``SecretSink`` with the fresh-item rule (ADR 0020 #19):
  an output slot is only ever written into an item this store created for exactly that
  (instance, slot); owner items are never written and never bound to output slots.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.connectors.store import Cipher

ANSWER_TTL = timedelta(hours=24)
MAX_SCRUB_VALUE = 16 * 1024
KEEP_REPLACED = 3  # replaced secret outputs kept per (instance, slot)


class InstanceScrubber:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._values: dict[str, dict[str, datetime | None]] = {}  # instance -> value -> exp
        self._cache: dict[str, Scrubber] = {}

    def add(self, instance_id: str, value: str, *, ttl: timedelta | None = ANSWER_TTL) -> None:
        if not value or len(value) > MAX_SCRUB_VALUE:
            return  # oversized values are refused by every caller; never compiled
        exp = None if ttl is None else self._clock.now() + ttl
        with self._lock:
            vals = self._values.setdefault(instance_id, {})
            if value in vals:
                old = vals[value]
                exp = None if old is None or exp is None else max(old, exp)
            vals[value] = exp
            self._cache.pop(instance_id, None)
        if ttl is None:
            default_scrubber.add_secret(value)

    def add_permanent(self, instance_id: str, value: str) -> None:
        self.add(instance_id, value, ttl=None)

    def _scrubber(self, instance_id: str) -> Scrubber:
        now = self._clock.now()
        with self._lock:
            vals = self._values.get(instance_id, {})
            expired = [v for v, e in vals.items() if e is not None and e <= now]
            for v in expired:
                del vals[v]
            if expired:
                self._cache.pop(instance_id, None)
            sc = self._cache.get(instance_id)
            if sc is None:
                sc = Scrubber(vals.keys())
                self._cache[instance_id] = sc
            return sc

    def scrub(self, instance_id: str, text: str) -> str:
        return default_scrubber.scrub(self._scrubber(instance_id).scrub(text))

    def scrub_obj(self, instance_id: str, obj: Any) -> Any:
        return default_scrubber.scrub_obj(self._scrubber(instance_id).scrub_obj(obj))

    def known(self, instance_id: str) -> int:
        self._scrubber(instance_id)
        return len(self._values.get(instance_id, {}))


@dataclass
class _Item:
    value: str
    owner: str  # "core:<instance>/<slot>" for connector items, "owner" for owner items
    created_at: str


@dataclass
class _State:
    items: dict[str, _Item] = field(default_factory=dict)
    bindings: dict[str, dict[str, str]] = field(default_factory=dict)  # instance -> slot -> ref
    trash: list[dict[str, str]] = field(default_factory=list)


SlotLookup = Callable[[str], Awaitable[tuple[frozenset[str], frozenset[str]]]]  # (in, out)


class FileSecretStore:
    """``SecretSink`` + input-slot binding, persisted as one encrypted file."""

    def __init__(self, path: Path, cipher: Cipher, *, slots: SlotLookup,
                 scrubber: InstanceScrubber, clock: Clock = system_clock) -> None:
        self.path = path
        self._cipher = cipher
        self._slots = slots
        self._scrub = scrubber
        self._clock = clock
        self._lock = threading.Lock()

    # ---- persistence
    def _load(self) -> _State:
        if not self.path.exists():
            return _State()
        raw = json.loads(self._cipher.decrypt(self.path.read_bytes(), b"connector-secrets/v1"))
        return _State(items={k: _Item(**v) for k, v in raw["items"].items()},
                      bindings=raw["bindings"], trash=raw["trash"])

    def _save(self, st: _State) -> None:
        body = json.dumps({"items": {k: vars(v) for k, v in st.items.items()},
                           "bindings": st.bindings, "trash": st.trash}).encode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(self._cipher.encrypt(body, b"connector-secrets/v1"))
        os.replace(tmp, self.path)

    def _new_ref(self) -> str:
        return f"svc_{secrets.token_urlsafe(12)}"

    # ---- SecretSink
    async def write_output(self, upstream_id: str, slot: str, value: str) -> str:
        _inputs, outputs = await self._slots(upstream_id)
        if slot not in outputs:
            raise SecretNotAllowed(f"{slot} is not an output slot of {upstream_id}")
        if not isinstance(value, str) or not value:
            raise SecretNotAllowed("empty secret output")
        self._scrub.add_permanent(upstream_id, value)  # before anything else sees it
        owner_tag = f"core:{upstream_id}/{slot}"
        with self._lock:
            st = self._load()
            old = st.bindings.get(upstream_id, {}).get(slot)
            if old is not None:  # the previous item is kept and recorded, never overwritten
                st.trash.append({"instance": upstream_id, "slot": slot, "ref": old,
                                 "at": self._clock.now().isoformat(), "why": "replaced"})
                self._prune_replaced(st, upstream_id, slot, owner_tag)
            ref = self._new_ref()  # always a fresh item (ADR 0020 #19, ADR 0027 #8)
            st.items[ref] = _Item(value=value, owner=owner_tag,
                                  created_at=self._clock.now().isoformat())
            st.bindings.setdefault(upstream_id, {})[slot] = ref
            self._save(st)
        return ref

    @staticmethod
    def _prune_replaced(st: _State, upstream_id: str, slot: str, owner_tag: str) -> None:
        """Keep the last ``KEEP_REPLACED`` replaced outputs of a slot: a bridge that keeps
        sending ``secret_update`` must not grow the store without bound. Only items core
        created for exactly this (instance, slot) are ever dropped."""
        mine = [t for t in st.trash if t.get("why") == "replaced"
                and t.get("instance") == upstream_id and t.get("slot") == slot]
        for t in mine[:-KEEP_REPLACED]:
            st.trash.remove(t)
            item = st.items.get(t["ref"])
            if item is not None and item.owner == owner_tag:
                del st.items[t["ref"]]

    async def unbind(self, upstream_id: str) -> int:
        with self._lock:
            st = self._load()
            bound = st.bindings.pop(upstream_id, {})
            for slot, ref in bound.items():
                st.trash.append({"instance": upstream_id, "slot": slot, "ref": ref,
                                 "at": self._clock.now().isoformat()})
            self._save(st)
        return len(bound)

    # ---- input slots (typed by the owner on the setup page)
    async def bind_input(self, upstream_id: str, slot: str, value: str) -> str:
        inputs, outputs = await self._slots(upstream_id)
        if slot in outputs or slot not in inputs:
            raise SecretNotAllowed(f"{slot} is not an input slot of {upstream_id}")
        self._scrub.add_permanent(upstream_id, value)
        with self._lock:
            st = self._load()
            ref = self._new_ref()
            st.items[ref] = _Item(value=value, owner=f"core:{upstream_id}/{slot}",
                                  created_at=self._clock.now().isoformat())
            st.bindings.setdefault(upstream_id, {})[slot] = ref
            self._save(st)
        return ref

    async def add_owner_item(self, value: str) -> str:
        """An owner item (tests and the owner-channel paste pre-fill)."""
        with self._lock:
            st = self._load()
            ref = self._new_ref()
            st.items[ref] = _Item(value=value, owner="owner",
                                  created_at=self._clock.now().isoformat())
            self._save(st)
        return ref

    async def bind_existing(self, upstream_id: str, slot: str, ref: str) -> None:
        """Bind an existing item to an input slot. Output slots never take one (#19)."""
        inputs, outputs = await self._slots(upstream_id)
        if slot in outputs:
            raise SecretNotAllowed("output slots can only hold items core creates")
        if slot not in inputs:
            raise SecretNotAllowed(f"{slot} is not a slot of {upstream_id}")
        with self._lock:
            st = self._load()
            if ref not in st.items:
                raise SecretNotFound(ref)
            st.bindings.setdefault(upstream_id, {})[slot] = ref
            self._save(st)

    async def bindings(self, upstream_id: str) -> dict[str, str]:
        with self._lock:
            return dict(self._load().bindings.get(upstream_id, {}))

    async def resolve(self, upstream_id: str, slot: str) -> str:
        """Value of a slot bound to this instance (orchestrator injection only)."""
        with self._lock:
            st = self._load()
            ref = st.bindings.get(upstream_id, {}).get(slot)
            if ref is None or ref not in st.items:
                raise SecretNotFound(f"{upstream_id}/{slot}")
            return st.items[ref].value

    async def item_value(self, ref: str) -> str:
        with self._lock:
            st = self._load()
            if ref not in st.items:
                raise SecretNotFound(ref)
            return st.items[ref].value
