from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_SUPPORT = (Path(__file__).resolve().parents[3] / "packages" / "server" / "tests" / "gateway"
            / "support.py")


@pytest.fixture(scope="session")
def support() -> ModuleType:
    """The gateway test helpers (Harness, PgTestCatalog), loaded by path."""
    name = "selfmcp_gateway_test_support"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _SUPPORT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]
