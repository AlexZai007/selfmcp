"""Shared fixtures for provisioning unit tests (no Docker, no network)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from provision_fakes import BUNDLE, PEM


@pytest.fixture
def cfg_data(tmp_path: Path) -> dict[str, Any]:
    root = tmp_path / "acme-root.pem"
    root.write_bytes(PEM)
    return {
        "host": "192.0.2.10",  # TEST-NET-1 documentation address
        "port": 2222,
        "password": "not-a-real-password",
        "key_path": tmp_path / "ssh" / "id",
        "known_hosts_path": tmp_path / "ssh" / "known_hosts",
        "env": "fakevps",
        "site_address": "selfmcp.test",
        "acme_ca": "https://pebble:14000/dir",
        "acme_root": root,
        "extra_hosts": {"pebble": "198.51.100.7"},
        "bundle_dir": BUNDLE,
        # M1 shape: fixed site name, no vaultd. The M5 defaults (hostname chain, vaultd
        # overlay) have their own tests (test_chain.py, test_m5_steps.py).
        "hostname_chain": False,
        "vault": False,
    }
