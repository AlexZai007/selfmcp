"""Static checks of the deploy bundle the provisioner ships (deploy/)."""

from __future__ import annotations

import re

import yaml
from provision_fakes import BUNDLE

COMPOSE = yaml.safe_load((BUNDLE / "compose.yaml").read_text())
SERVICES = COMPOSE["services"]


def _mb(value: str) -> int:
    m = re.fullmatch(r"(\d+)([mg])", value)
    assert m, value
    return int(m.group(1)) * (1024 if m.group(2) == "g" else 1)


def test_every_service_has_a_memory_limit_within_budget() -> None:
    always_on = [s for name, s in SERVICES.items()
                 if name != "local-bootstrap" and "connectors" not in s.get("profiles", [])]
    assert all("mem_limit" in s for s in SERVICES.values())
    total = sum(_mb(s["mem_limit"]) for s in always_on)
    assert total <= 1100, total  # ARCH §1.2: leaves room for host, vaultd, runners in 2 GB
    # opt-in connectors profile (ADR 0032): + orchestrator; runners have their own budget
    with_connectors = total + sum(_mb(s["mem_limit"]) for s in SERVICES.values()
                                  if "connectors" in s.get("profiles", []))
    assert with_connectors <= 1300, with_connectors
    # M3 total of limits (ARCH §1.2, ADR 0033): + service-runner budget 300, two on-demand
    # runners 2 x 160, egress proxy 48, vaultd 320. Limits are caps, not reservations; on a
    # 2 GB host this relies on the installer's swapfile, 3 GB is recommended.
    m3 = with_connectors + 300 + 2 * 160 + 48 + 320
    assert m3 <= 2250, m3


def test_modes_are_profiles() -> None:
    assert SERVICES["caddy"]["profiles"] == ["cloud"]
    assert SERVICES["local-bootstrap"]["profiles"] == ["local"]
    for core in ("postgres", "app", "worker"):
        assert "profiles" not in SERVICES[core]


def test_only_caddy_is_public_and_app_is_loopback() -> None:
    assert SERVICES["caddy"]["ports"] == ["80:80", "443:443"]
    assert all(p.startswith("127.0.0.1:") for p in SERVICES["app"]["ports"])
    for name in ("postgres", "worker"):
        assert "ports" not in SERVICES[name]
    assert SERVICES["postgres"]["networks"] == ["core"]
    assert COMPOSE["networks"]["core"]["internal"] is True


def test_no_inline_secrets() -> None:
    text = (BUNDLE / "compose.yaml").read_text()
    assert "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?" in text
    assert not re.search(r"(?i)password\s*[:=]\s*[\"']?[a-z0-9]{8,}", text.replace(
        "${POSTGRES_PASSWORD", ""))


def test_hardening_dropin_sorts_first_and_disables_passwords() -> None:
    conf = (BUNDLE / "host" / "00-selfmcp.conf").read_text()
    assert "PasswordAuthentication no" in conf
    assert "KbdInteractiveAuthentication no" in conf
    assert "PermitRootLogin prohibit-password" in conf


def test_app_and_worker_drop_capabilities() -> None:
    for name in ("app", "worker"):
        assert SERVICES[name]["cap_drop"] == ["ALL"]
    assert SERVICES["caddy"]["cap_add"] == ["NET_BIND_SERVICE"]
