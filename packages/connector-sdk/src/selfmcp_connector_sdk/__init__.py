"""SDK for SelfMCP connectors (ARCH §4.15). Standard library only."""

from selfmcp_connector_sdk import bridge, log, setup

RESERVED_PREFIX = "__"
RESERVED_TOOLS = ("__setup", "__health", "__notify")
EVENT_MAX_BYTES = 16 * 1024

__all__ = ["EVENT_MAX_BYTES", "RESERVED_PREFIX", "RESERVED_TOOLS", "bridge", "log", "setup"]
