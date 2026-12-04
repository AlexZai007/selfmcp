"""Every Alembic revision after the grandfathered ones is expand-only (ADR 0074 #3)."""

from selfmcp_core.db import expand_only


def test_revisions_are_expand_only():
    assert expand_only.check_after(None) == []


def test_grandfathered_list_is_closed():
    # new revisions never join the list; 0010 is the first one checked
    assert max(expand_only.GRANDFATHERED) == "0009_m5_tool_call_write_key"
    assert any(p.stem == "0010_m6_ops_history" for p in expand_only.revisions())
