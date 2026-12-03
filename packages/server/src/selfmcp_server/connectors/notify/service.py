"""``NotifyService``: who gets which notification (ARCH §7.3, ADR 0020 #22, #24).

Rules enforced here, in one place:
- a connector sink is used only after the owner enabled it for that instance, having seen
  the warning; ``provides: notify`` alone never delivers anything;
- titles are core-written (``model.TITLES``); a sink never gets text written by a model,
  a connector or an event unless the owner turned previews on for that sink;
- only deep links to core's own pages are sent; a failing sink never blocks the others.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.connectors import ConnectorError, InstanceRecord
from selfmcp_server.connectors.notify.model import (
    ENABLE_WARNING,
    BadDeepLink,
    Delivery,
    Notification,
    NotificationKind,
    SinkMessage,
    check_deep_link,
    clean_preview,
)
from selfmcp_server.connectors.notify.sinks import (
    RULE_SINK_PREFIX,
    ConnectorSink,
    LogSink,
    ReservedCaller,
    SinkFailed,
)
from selfmcp_server.connectors.registry import ConnectorService
from selfmcp_server.connectors.secrets import InstanceScrubber
from selfmcp_server.connectors.states import SERVING

log = logging.getLogger(__name__)

RATE_MAX = 20  # messages per sink per window: a draft storm must not flood the owner
RATE_WINDOW = timedelta(minutes=1)
ACTIVITY_PATH = "/panel/activity"
INBOX_PATH = "/panel/inbox"
LOCAL_LINKS_NOTE = ("This SelfMCP runs on this computer only: links in notifications open "
                    "on this computer, not on a phone.")


class NotifyRefused(ConnectorError):
    code = "notify_refused"


def provides_notify(manifest_json: Mapping[str, Any]) -> bool:
    return "notify" in (manifest_json.get("provides") or [])


def links_note(base_url: str) -> str | None:
    """Set when the server is not on a public https origin (Local mode, PLAN M5): a sink
    still gets the title and the link, but the link opens only on the server's machine."""
    u = urlsplit(base_url)
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    return LOCAL_LINKS_NOTE if u.scheme != "https" or local else None


def previews_default(inst: InstanceRecord) -> bool:
    """Pre-checked only for first-party sinks (ADR 0020 #24)."""
    return inst.trust == "first_party"


class NotifyService:
    def __init__(self, registry: ConnectorService, *, base_url: str,
                 caller: ReservedCaller | None = None,
                 scrubber: InstanceScrubber | None = None,
                 log_sink: LogSink | None = None, clock: Clock = system_clock) -> None:
        self.registry = registry
        self.base_url = base_url.rstrip("/")
        self.caller = caller
        self.scrubber = scrubber
        self.log_sink = log_sink or LogSink()
        self.clock = clock
        self._recent: dict[str, deque[datetime]] = {}

    # ---- owner settings -------------------------------------------------------------

    async def _sink_instance(self, instance_id: str) -> InstanceRecord:
        inst = await self.registry.instance(instance_id)
        if inst is None or inst.state == "removed":
            raise NotifyRefused(f"unknown instance {instance_id}")
        if not provides_notify(await self.registry.manifest_json(instance_id)):
            raise NotifyRefused(f"{inst.title} cannot deliver notifications")
        return inst

    async def options(self) -> list[dict[str, Any]]:
        """Every instance that could be a sink, with its current settings."""
        out = []
        for inst in await self.registry.instances():
            if inst.state == "removed" \
                    or not provides_notify(await self.registry.manifest_json(inst.id)):
                continue
            out.append({"instance": inst.id, "title": inst.title, "trust": inst.trust,
                        "state": inst.state, "enabled": inst.notify_enabled,
                        "previews": inst.notify_enabled and inst.notify_previews,
                        "previews_default": previews_default(inst),
                        "warning": ENABLE_WARNING})
        return out

    @property
    def links_note(self) -> str | None:
        return links_note(self.base_url)

    async def rule_sink(self, instance_id: str) -> str:
        """Rule sink name (``sink:<instance id>``) for an owner rule on connector events.
        Refuses an unknown or removed instance and one without ``provides: notify``, so
        ``rule-add --sink`` fails when the rule is written, not silently when it fires."""
        return RULE_SINK_PREFIX + (await self._sink_instance(instance_id)).id

    async def enable(self, instance_id: str, *, accept_warning: bool,
                     previews: bool | None = None, actor: str = "owner") -> InstanceRecord:
        """Turn one instance into a sink. ``accept_warning`` is the owner's confirmation
        of ``ENABLE_WARNING``. ``previews=None`` takes the default for the sink's trust on
        the first enable and keeps the owner's current choice on a sink already enabled."""
        inst = await self._sink_instance(instance_id)
        if not accept_warning:
            raise NotifyRefused(ENABLE_WARNING + " Confirm to enable.")
        if previews is not None:
            want = bool(previews)
        elif inst.notify_enabled:
            want = inst.notify_previews  # a privacy setting never flips by itself
        else:
            want = previews_default(inst)
        out = await self.registry.store.update_instance(
            instance_id, notify_enabled=True, notify_previews=want)
        await self.registry.store.audit(
            actor=actor, action="notify.enabled", connector_id=inst.connector_id,
            upstream_id=instance_id, detail={"previews": want})
        return out

    async def set_previews(self, instance_id: str, on: bool, *,
                           actor: str = "owner") -> InstanceRecord:
        inst = await self._sink_instance(instance_id)
        if not inst.notify_enabled:
            raise NotifyRefused(f"{inst.title} is not enabled as a notification sink")
        out = await self.registry.store.update_instance(instance_id, notify_previews=bool(on))
        await self.registry.store.audit(
            actor=actor, action="notify.previews", connector_id=inst.connector_id,
            upstream_id=instance_id, detail={"previews": bool(on)})
        return out

    async def disable(self, instance_id: str, *, actor: str = "owner") -> InstanceRecord:
        inst = await self.registry.instance(instance_id)
        if inst is None:
            raise NotifyRefused(f"unknown instance {instance_id}")
        out = await self.registry.store.update_instance(
            instance_id, notify_enabled=False, notify_previews=False)
        await self.registry.store.audit(
            actor=actor, action="notify.disabled", connector_id=inst.connector_id,
            upstream_id=instance_id, detail={})
        return out

    # ---- delivery -------------------------------------------------------------------

    async def _enabled(self) -> list[InstanceRecord]:
        out = []
        for inst in await self.registry.instances():
            # the approved manifest is re-read: an update that dropped ``provides: notify``
            # ends delivery even though the owner's flag is still set
            if inst.notify_enabled and inst.state in SERVING \
                    and provides_notify(await self.registry.manifest_json(inst.id)):
                out.append(inst)
        return out

    def _message(self, n: Notification, inst: InstanceRecord) -> SinkMessage:
        preview = None
        if n.preview and inst.notify_previews:
            text = n.preview
            if self.scrubber is not None:
                for iid in {inst.id, n.about} - {None}:
                    text = self.scrubber.scrub(str(iid), text)
            preview = clean_preview(text) or None
        return SinkMessage(n.title, n.deep_link, preview)

    def _rate_ok(self, sink: str) -> bool:
        now = self.clock.now()
        q = self._recent.setdefault(sink, deque())
        while q and now - q[0] >= RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_MAX:
            return False
        q.append(now)
        return True

    async def _to_sink(self, n: Notification, inst: InstanceRecord) -> Delivery:
        if self.caller is None:
            return Delivery(inst.id, False, error="no_runner")
        if not self._rate_ok(inst.id):
            return Delivery(inst.id, False, error="rate_limited")
        msg = self._message(n, inst)
        try:
            await ConnectorSink(inst.id, self.caller).deliver(msg)
        except SinkFailed as exc:
            log.warning("notify sink failed", extra={"fields": {
                "event": "notify_failed", "module": "notify", "upstream_id": inst.id}})
            return Delivery(inst.id, False, msg.preview is not None, str(exc))
        return Delivery(inst.id, True, msg.preview is not None)

    async def notify(self, n: Notification, *,
                     only: Sequence[str] | None = None) -> list[Delivery]:
        """Deliver to the log sink and every enabled connector sink (``only`` narrows the
        connector sinks to the given instance ids). Never raises for a sink failure.
        Raises ``BadDeepLink`` before any sink is called when the link is not one of
        core's own pages; the ``emit``-based helpers below turn that into a failed row."""
        check_deep_link(self.base_url, n.deep_link)
        out: list[Delivery] = []
        if only is None:
            await self.log_sink.deliver(SinkMessage(n.title, n.deep_link))
            out.append(Delivery(self.log_sink.name, True))
        targets = [i for i in await self._enabled() if only is None or i.id in only]
        out += await asyncio.gather(*(self._to_sink(n, i) for i in targets))
        return out

    def link(self, path: str = "/") -> str:
        return self.base_url + path

    async def emit(self, kind: NotificationKind, path: str = "/", *,
                   preview: str | None = None, about: str | None = None) -> list[Delivery]:
        """``notify`` for callers that must not fail (outbox, vault, collectors): a path
        that is not a valid own page (e.g. a malformed id) sends nothing and comes back
        as one failed ``log`` row instead of an exception."""
        try:
            return await self.notify(Notification(kind, self.link(path), preview, about))
        except BadDeepLink:
            log.warning("notification dropped: bad deep link", extra={"fields": {
                "event": "notify_failed", "module": "notify", "kind": kind}})
            return [Delivery(self.log_sink.name, False, error=BadDeepLink.code)]

    async def draft_created(self, draft_id: str, *, preview: str | None = None,
                            about: str | None = None) -> list[Delivery]:
        """New outbox draft: the button opens the approve page; a sink cannot approve."""
        return await self.emit("draft.created", f"/i/{draft_id}", preview=preview,
                               about=about)

    async def draft_expiring(self, draft_id: str) -> list[Delivery]:
        return await self.emit("draft.expiring", f"/i/{draft_id}")

    async def draft_expired(self, draft_id: str) -> list[Delivery]:
        return await self.emit("draft.expired", f"/i/{draft_id}")

    async def inbox_question(self, *, about: str | None = None) -> list[Delivery]:
        """A connector asked the owner a question (upstream elicitation, ADR 0036 #5b).
        Sinks get the fixed title and the Inbox link: never the question, its form or
        the connector's name. ``about`` only scrubs and is not sent."""
        return await self.emit("inbox.question", INBOX_PATH, about=about)

    async def vault_locked(self) -> list[Delivery]:
        return await self.emit("vault.locked")

    async def connector_error(self, instance_id: str) -> list[Delivery]:
        """Owner notice about an instance (error, degraded, paused collection). The reason
        stays in the panel; sinks only learn that something needs attention."""
        return await self.emit("connector.error", f"/c/{instance_id}/setup",
                               about=instance_id)

    async def test(self, instance_id: str) -> Delivery:
        inst = await self._sink_instance(instance_id)
        if not inst.notify_enabled:
            raise NotifyRefused(f"{inst.title} is not enabled as a notification sink")
        got = await self.notify(Notification("test", self.link()), only=[instance_id])
        return got[0] if got else Delivery(instance_id, False, error=f"state_{inst.state}")

    async def rule_deliver(self, instance_id: str, text: str) -> Delivery:
        """Target of ``sinks.RuleSink``: an owner rule on a connector event fired with the
        core-templated line ``text`` (ARCH §4.9). Never raises: event collection goes on."""
        try:
            got = await self.notify(
                Notification("event.rule", self.link(ACTIVITY_PATH), text),
                only=[instance_id])
        except Exception as exc:
            log.warning("rule notification failed", extra={"fields": {
                "event": "notify_failed", "module": "notify", "upstream_id": instance_id}})
            return Delivery(instance_id, False, error=type(exc).__name__)
        return got[0] if got else Delivery(instance_id, False, error="not_enabled")
