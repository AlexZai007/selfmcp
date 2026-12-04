"""SelfMCP device helper (ARCH §5.5): one stdlib-only script, run at session start."""

from selfmcp_device_helper.helper import CONFIG_SCHEMA, collect, main, report, safe

__all__ = ["CONFIG_SCHEMA", "collect", "main", "report", "safe"]
