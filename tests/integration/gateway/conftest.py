from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

_SUPPORT = (Path(__file__).resolve().parents[3] / "packages" / "server" / "tests" / "gateway"
            / "support.py")


def _support() -> ModuleType:
    name = "selfmcp_gateway_test_support"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _SUPPORT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


@pytest.fixture(scope="session")
def support() -> ModuleType:
    return _support()


@pytest.fixture(scope="session")
def remote_fixture_url(support: ModuleType) -> Iterator[str]:
    """The remote fixture MCP server on 127.0.0.1 (one per test session)."""
    url, stop, _srv = support.remote_fixture().serve_in_thread()
    try:
        yield url
    finally:
        stop()
