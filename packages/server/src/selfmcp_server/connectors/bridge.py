"""App side of the bridge channel (ARCH §4.8 "The bridge is untrusted", ADR 0020 #10).

Everything that arrives from a runner's bridge is re-validated here before it touches
core state: event batches (count, cursor, then ``EventCollector.ingest``) and
``secret_update`` messages (declared output slots only, size caps, fresh items only).
A hostile bridge can at most degrade or error its own instance.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from typing import Any

from selfmcp_core.contracts.connectors import (
    ConnectorError,
    IngestReport,
    SecretSink,
    is_reserved_tool,
)
from selfmcp_server.connectors.events import EventCollector
from selfmcp_server.connectors.ports import BridgeEvents
from selfmcp_server.connectors.registry import ConnectorService, output_slot_names
from selfmcp_server.connectors.secrets import InstanceScrubber

log = logging.getLogger(__name__)

MAX_POLL_ITEMS = 500
MAX_CURSOR_CHARS = 128
MAX_SECRET_CHARS = 16 * 1024
POLL_TIMEOUT_S = 35.0


class BridgeRejected(ConnectorError):
    code = "bridge_rejected"


class BridgeGateway:
    def __init__(self, registry: ConnectorService, collector: EventCollector,
                 sink: SecretSink | None, scrubber: InstanceScrubber, *,
                 bridge: BridgeEvents | None = None,
                 poll_timeout_s: float = POLL_TIMEOUT_S) -> None:
        self.registry = registry
        self.collector = collector
        self.sink = sink
        self.scrubber = scrubber
        self.bridge = bridge
        self.poll_timeout_s = poll_timeout_s
        self.cursors: dict[str, str | None] = {}
        self._task: asyncio.Task[None] | None = None
        self._pollers: dict[str, asyncio.Task[None]] = {}

    # ---- events
    async def poll_once(self, instance_id: str) -> IngestReport:
        if self.bridge is None:
            return IngestReport()
        if self.collector.is_paused(instance_id):
            return IngestReport(degraded=True)
        try:
            items, cursor = await asyncio.wait_for(
                self.bridge.poll(instance_id, self.cursors.get(instance_id)),
                self.poll_timeout_s)
        except TimeoutError:
            return IngestReport(rejected={"timeout": 1})
        if not isinstance(items, list | tuple):
            return IngestReport(rejected={"bad_batch": 1})
        extra = max(0, len(items) - MAX_POLL_ITEMS)
        if cursor is not None and (not isinstance(cursor, str)
                                   or len(cursor) > MAX_CURSOR_CHARS):
            cursor = None
        self.cursors[instance_id] = cursor
        rep = await self.collector.ingest(instance_id, list(items[:MAX_POLL_ITEMS]))
        if extra:
            rej = dict(rep.rejected)
            rej["batch_too_large"] = rej.get("batch_too_large", 0) + extra
            rep = IngestReport(accepted=rep.accepted, rejected=rej,
                               dropped_oldest=rep.dropped_oldest, degraded=rep.degraded)
        return rep

    async def _poll_loop(self, instance_id: str, interval_s: float) -> None:
        """One instance's own loop: its long poll never delays another instance."""
        while True:
            try:
                rep = await self.poll_once(instance_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a broken bridge only stalls its own loop
                log.warning("bridge poll failed", extra={"fields": {
                    "upstream": instance_id, "error_code": type(exc).__name__}})
                await asyncio.sleep(interval_s)
                continue
            # poll again at once after real events; otherwise wait (an instant empty or
            # junk answer must not spin the loop)
            await asyncio.sleep(0 if rep.accepted else interval_s)

    async def _wanted(self) -> set[str]:
        out: set[str] = set()
        for inst in await self.registry.instances():
            if inst.state == "running" \
                    and await self.registry.store.run_mode(inst.id) == "service":
                out.add(inst.id)
        return out

    async def reconcile(self, interval_s: float = 1.0) -> set[str]:
        """Start a polling task per running service instance; cancel the others."""
        want = await self._wanted()
        for iid in list(self._pollers):
            t = self._pollers[iid]
            if iid not in want or t.done():
                del self._pollers[iid]
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        loop = asyncio.get_running_loop()
        for iid in want - set(self._pollers):
            self._pollers[iid] = loop.create_task(self._poll_loop(iid, interval_s),
                                                  name=f"bridge-poll-{iid}")
        return set(self._pollers)

    async def run(self, interval_s: float = 1.0) -> None:
        """Supervisor (web process background task): one poller per running service
        instance, re-checked every ``interval_s``."""
        try:
            while True:
                try:
                    await self.reconcile(interval_s)
                except Exception as exc:
                    log.warning("bridge supervisor failed", extra={"fields": {
                        "error_code": type(exc).__name__}})
                await asyncio.sleep(interval_s)
        finally:
            await self._cancel_pollers()

    async def _cancel_pollers(self) -> None:
        tasks, self._pollers = list(self._pollers.values()), {}
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    def start(self) -> None:
        if self._task is None and self.bridge is not None:
            self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._cancel_pollers()

    # ---- secret_update (reserved bridge message)
    async def secret_update(self, instance_id: str, payload: Any) -> str:
        """One SDK ``secret_update`` message ``{"slot": ..., "value": ...}``. The slot must
        be a declared output slot of *this* instance; any other key (e.g. an
        ``upstream_id`` pointing elsewhere) rejects the message and nothing is written."""
        inst = await self.registry.instance(instance_id)
        if inst is None or inst.state == "removed":
            raise BridgeRejected("unknown instance")
        if not isinstance(payload, Mapping) or set(payload) != {"slot", "value"}:
            await self._reject(inst.connector_id, instance_id, "bad_shape")
            raise BridgeRejected("secret_update must be exactly {slot, value}")
        slot, value = payload["slot"], payload["value"]
        mj = await self.registry.manifest_json(instance_id)
        outputs = output_slot_names(mj)
        if not isinstance(slot, str) or slot not in outputs or is_reserved_tool(slot):
            await self._reject(inst.connector_id, instance_id, "undeclared_slot")
            raise BridgeRejected("not a declared output slot of this instance")
        if not isinstance(value, str) or not value or len(value) > MAX_SECRET_CHARS:
            await self._reject(inst.connector_id, instance_id, "bad_value")
            raise BridgeRejected("secret values must be non-empty strings up to 16 KB")
        if self.sink is None:
            raise BridgeRejected("no secret store")
        self.scrubber.add_permanent(instance_id, value)  # rejected values are never logged
        await self.sink.write_output(instance_id, slot, value)
        await self.registry.store.audit(actor=f"connector:{instance_id}",
                                        action="bridge.secret_update",
                                        connector_id=inst.connector_id, upstream_id=instance_id,
                                        detail={"slot": slot})
        return slot

    async def _reject(self, connector_id: str, instance_id: str, reason: str) -> None:
        await self.registry.store.audit(actor=f"connector:{instance_id}",
                                        action="bridge.secret_update_rejected",
                                        connector_id=connector_id, upstream_id=instance_id,
                                        detail={"reason": reason})
