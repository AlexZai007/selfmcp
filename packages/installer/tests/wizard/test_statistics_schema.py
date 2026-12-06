"""The wizard's disclosure names exactly the fields the server sends (ADR 0074 #6)."""

import pytest

from selfmcp_core.contracts.stats import HEARTBEAT_FIELDS as SENT_HEARTBEAT
from selfmcp_core.contracts.stats import STATS_FIELDS
from selfmcp_installer.wizard.statistics import DISCLOSURE, HEARTBEAT_FIELDS, PAYLOAD_FIELDS

pytestmark = pytest.mark.m6


def test_disclosure_fields_equal_payload_schema():
    assert PAYLOAD_FIELDS == STATS_FIELDS


def test_heartbeat_fields_equal_and_disclosed():
    assert HEARTBEAT_FIELDS == SENT_HEARTBEAT
    for words in ("Every hour", "random install id", "0, 1, 2-3, 4+", "IP addresses",
                  "Usage statistics"):
        assert words in DISCLOSURE
