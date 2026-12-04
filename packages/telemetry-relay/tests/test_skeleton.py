import pytest

import selfmcp_telemetry_relay
from selfmcp_core.contracts.stats import RELAY_FORWARD_HEADERS, RELAY_PATH

pytestmark = pytest.mark.m6


def test_relay_contract_is_importable():
    assert selfmcp_telemetry_relay.__version__
    assert RELAY_PATH == "/v1/stats"
    assert frozenset({"content-type"}) == RELAY_FORWARD_HEADERS  # no address, no forwarded-for
