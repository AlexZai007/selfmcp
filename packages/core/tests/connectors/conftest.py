"""Shared paths and helpers for the WS-C1 tests (manifest, trust, import, inference)."""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[4]
FIXTURES = ROOT / "tests/fixtures/connectors"
SERVER_JSON = FIXTURES / "serverjson"
MANIFESTS = FIXTURES / "manifests"


def _load_server_json(name: str) -> dict[str, Any]:
    return json.loads((SERVER_JSON / name).read_text(encoding="utf-8"))


def _manifest_text(name: str) -> str:
    return (MANIFESTS / name).read_text(encoding="utf-8")


@pytest.fixture
def server_json() -> Callable[[str], dict[str, Any]]:
    return _load_server_json


@pytest.fixture
def server_json_files() -> list[Path]:
    return sorted(SERVER_JSON.glob("*.json"))


@pytest.fixture
def manifest_text() -> Callable[[str], str]:
    return _manifest_text


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record and refuse every outbound connection or DNS lookup (ADR 0020 #12)."""
    attempts: list[str] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        attempts.append(repr(args[1:] if args else kwargs)[:200])
        raise OSError("network disabled in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket.socket, "sendto", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "gethostbyname", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    yield attempts
