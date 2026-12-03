"""Notify sinks (WS-Notify, PLAN M2b; ARCH §7.3; ADR 0020 #22, #24, #25; ADR 0035)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from selfmcp_server.connectors.notify.model import (
    ENABLE_WARNING,
    TITLES,
    BadDeepLink,
    Delivery,
    Notification,
    SinkMessage,
)
from selfmcp_server.connectors.notify.service import NotifyRefused, NotifyService
from selfmcp_server.connectors.notify.sinks import (
    NOTIFY_TOOL,
    RULE_SINK_PREFIX,
    LogSink,
    ReservedCaller,
    RuleSinks,
)

if TYPE_CHECKING:
    from selfmcp_core.clock import Clock
    from selfmcp_server.connectors.module import ConnectorModule

__all__ = ["ENABLE_WARNING", "NOTIFY_TOOL", "RULE_SINK_PREFIX", "TITLES", "BadDeepLink",
           "Delivery", "LogSink", "Notification", "NotifyRefused", "NotifyService",
           "SinkMessage", "attach"]


def attach(module: ConnectorModule, *, caller: ReservedCaller | None = None,
           clock: Clock | None = None) -> NotifyService:
    """Build the service for one ``ConnectorModule`` and let owner rules on connector
    events target connector sinks (``sink:<instance id>``) next to the fixed ``log``."""
    from selfmcp_core.clock import system_clock

    caller = caller or module.runner or module.setup.caller
    service = NotifyService(module.registry, base_url=module.base_url, caller=caller,
                            scrubber=module.scrubber, clock=clock or system_clock)
    module.rules.sinks = RuleSinks(module.rules.sinks, service.rule_deliver)
    return service
