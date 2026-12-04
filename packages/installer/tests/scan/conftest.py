"""Materialized synthetic homes (ADR 0061) shared by this folder's tests."""

import pytest

from selfmcp_installer.scan import HostReader, scan
from selfmcp_installer.testing import materialize


@pytest.fixture(scope="module", params=["macos", "windows"])
def home(request, tmp_path_factory):
    fx = materialize(request.param, tmp_path_factory.mktemp(request.param) / "fx")
    reader = HostReader(os=fx.os, placeholder=fx.is_placeholder)
    return fx, reader, scan(fx.os, fx.env, reader=reader)
