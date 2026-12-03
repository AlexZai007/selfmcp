"""SelfMCP egress proxy (ARCH §4.8). Standard library only; see README.md."""

from selfmcp_egress_proxy.policy import HostRule, Policy, PolicyFile
from selfmcp_egress_proxy.server import EgressProxy, main

__all__ = ["EgressProxy", "HostRule", "Policy", "PolicyFile", "main"]
