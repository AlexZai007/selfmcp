"""The wizard's disclosure names exactly the fields the server sends (ADR 0074 #6)."""

import pytest

from selfmcp_core.contracts.stats import STATS_FIELDS
from selfmcp_installer.wizard.statistics import PAYLOAD_FIELDS

pytestmark = pytest.mark.m6


def test_disclosure_fields_equal_payload_schema():
    assert PAYLOAD_FIELDS == STATS_FIELDS
