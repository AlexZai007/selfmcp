"""Hub-level connector scenarios: the real connectors module, gateway and outbox around a
connector that runs in this process behind a stand-in for the orchestrator and the bridge."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[3]
TG_SRC = ROOT / "connectors" / "telegram" / "src"
if str(TG_SRC) not in sys.path:  # the connector is not a workspace member (own lock)
    sys.path.insert(0, str(TG_SRC))


def _load(name: str, path: Path) -> ModuleType:
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


@pytest.fixture(scope="session")
def rig() -> ModuleType:
    return _load("selfmcp_tg_hub_rig", Path(__file__).with_name("tg_rig.py"))
