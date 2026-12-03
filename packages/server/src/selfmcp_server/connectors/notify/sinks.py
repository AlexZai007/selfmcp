"""Sinks: the built-in log sink and a connector instance reached through ``__notify``."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol

from selfmcp_server.connectors.notify.model import SinkMessage

log = logging.getLogger(__name__)

NOTIFY_TOOL = "__notify"
NOTIFY_TIMEOUT_S = 10.0
RULE_SINK_PREFIX = "sink:"  # notification_rule.sinks entry for a connector sink


class ReservedCaller(Protocol):
    """``Orchestrator.call_reserved``: the only way core reaches a ``__*`` tool."""

    async def call_reserved(self, instance_id: str, tool: str,
                            arguments: Mapping[str, Any]) -> Any: ...


class SinkFailed(RuntimeError):
    pass


class LogSink:
    """Always-on core sink. ``deliver`` logs the title and the deep link, never a preview;
    ``send`` keeps the M2a rule-line behaviour (``connectors.ports.NotifySink``)."""

    name = "log"

    def __init__(self, keep: int = 200) -> None:
        self.keep = keep
        self.sent: list[tuple[str, str]] = []
        self.delivered: list[SinkMessage] = []

    async def send(self, title: str, text: str) -> None:
        self.sent.append((title, text))
        del self.sent[:-self.keep]
        log.info(text, extra={"fields": {"event": "notification", "module": "connectors"}})

    async def deliver(self, msg: SinkMessage) -> None:
        msg = SinkMessage(msg.title, msg.deep_link)  # previews stay out of server logs
        self.delivered.append(msg)
        del self.delivered[:-self.keep]
        log.info(msg.title, extra={"fields": {"event": "notification", "module": "notify",
                                              "deep_link": msg.deep_link}})


def result_ok(raw: Any) -> bool:
    """The bridge is untrusted: only an explicit ``{"ok": true}`` or ``{"status": "ok"}``
    counts as delivered; anything else is a failure and is never shown to a client."""
    return isinstance(raw, Mapping) and (raw.get("ok") is True or raw.get("status") == "ok")


class ConnectorSink:
    """One instance with ``provides: notify``. Whether it is enabled and whether it gets
    a preview is decided by ``NotifyService``; this class only makes the call."""

    def __init__(self, instance_id: str, caller: ReservedCaller, *,
                 timeout_s: float = NOTIFY_TIMEOUT_S) -> None:
        self.name = instance_id
        self.caller = caller
        self.timeout_s = timeout_s

    async def deliver(self, msg: SinkMessage) -> None:
        try:
            raw = await asyncio.wait_for(
                self.caller.call_reserved(self.name, NOTIFY_TOOL, msg.arguments()),
                self.timeout_s)
        except TimeoutError:
            raise SinkFailed("the sink did not answer in time") from None
        except Exception as exc:
            raise SinkFailed(f"the sink call failed ({type(exc).__name__})") from None
        if not result_ok(raw):
            raise SinkFailed("the sink did not confirm delivery")


class RuleSink:
    """``NotifySink`` adapter so owner rules on connector events (ARCH §4.9) can target a
    connector sink: rule sink name ``sink:<instance id>``."""

    def __init__(self, instance_id: str,
                 deliver: Callable[[str, str], Awaitable[Any]]) -> None:
        self.name = RULE_SINK_PREFIX + instance_id
        self.instance_id = instance_id
        self._deliver = deliver

    async def send(self, title: str, text: str) -> None:
        await self._deliver(self.instance_id, text)


class RuleSinks(dict[str, Any]):
    """Drop-in for ``NotificationRules.sinks``: fixed sinks (``log``) plus every
    ``sink:<instance id>`` name, resolved when the rule fires. Membership is a shape
    check only (it is synchronous); callers that take the name from the owner validate the
    instance first with ``NotifyService.rule_sink``."""

    def __init__(self, fixed: Mapping[str, Any],
                 deliver: Callable[[str, str], Awaitable[Any]]) -> None:
        super().__init__(fixed)
        self._deliver = deliver

    def __contains__(self, name: object) -> bool:
        return super().__contains__(name) or (
            isinstance(name, str) and name.startswith(RULE_SINK_PREFIX)
            and len(name) > len(RULE_SINK_PREFIX))

    def get(self, name: str, default: Any = None) -> Any:  # type: ignore[override]
        if super().__contains__(name):
            return super().__getitem__(name)
        if name in self:
            return RuleSink(name[len(RULE_SINK_PREFIX):], self._deliver)
        return default
