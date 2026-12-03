"""The M3 scope contract (core) agrees with the M1 effect gate for everything the M1 gate
could express, so moving the dispatcher over changes nothing by accident (ADR 0040)."""

import itertools

import pytest

from selfmcp_core.contracts import scopes as contract
from selfmcp_server.auth import scopes as m1

pytestmark = pytest.mark.m3
SCOPES = ("mcp", "notes:read", "notes:write", "tools", "tools:read", "send")


def test_effect_gate_parity():
    for n in range(len(SCOPES) + 1):
        for combo in itertools.combinations(SCOPES, n):
            have = frozenset(combo)
            for effect in ("read", "write", "send", None):
                for ns in (None, "notes", "mail"):
                    assert contract.allows(have, contract.ToolNeeds(effect, ns)) is \
                        m1.allows(have, effect, ns), (combo, effect, ns)


def test_server_presets_are_the_contract_presets():
    """WS-Gateway moved ``server/auth/scopes.py`` onto the contract (ADR 0041): one preset
    table, and Full grew by exactly the new ``connectors:write``."""
    assert dict(contract.PRESETS) == m1.PRESETS
    assert m1.GRANULAR == contract.GRANULAR
    assert "connectors:write" in m1.PRESETS["full"]
    assert m1.PRESETS["read-only"] == {"notes:read", "tools:read"}
