"""WS-C3 test fixtures; helpers live in ``support.py``."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_server.auth.crypto import ServerKey


def _support() -> ModuleType:
    name = "selfmcp_connectors_test_support"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("support.py"))
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


S = _support()


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


@pytest.fixture
def orch() -> S.FakeOrchestrator:  # type: ignore[name-defined]
    return S.FakeOrchestrator()


@pytest.fixture
def key(tmp_path: Path) -> ServerKey:
    return ServerKey(tmp_path / "server.key")


@pytest.fixture
def mod(tmp_path: Path, key: ServerKey, clock: FrozenClock, orch: object) -> object:
    return S.make_module(tmp_path, key, clock, orch)


