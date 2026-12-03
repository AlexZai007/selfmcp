from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

_here = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("selfmcp_mail_tests_greenmail",
                                               _here / "greenmail.py")
assert _spec and _spec.loader
greenmail = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = greenmail
_spec.loader.exec_module(greenmail)


@pytest.fixture(scope="session")
def gm(tmp_path_factory: pytest.TempPathFactory) -> Iterator[object]:
    try:
        server = greenmail.start(tmp_path_factory.mktemp("greenmail"))
    except greenmail.Unavailable as exc:
        if os.environ.get("SELFMCP_REQUIRE_GREENMAIL") == "1":
            pytest.fail(f"GreenMail required: {exc}")
        pytest.skip(f"GreenMail unavailable: {exc}")
    try:
        yield server
    finally:
        server.stop()
