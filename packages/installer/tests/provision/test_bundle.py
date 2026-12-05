"""Static checks of the deploy bundle the provisioner ships (deploy/)."""

from __future__ import annotations

import re

import yaml
from provision_fakes import BUNDLE

COMPOSE = yaml.safe_load((BUNDLE / "compose.yaml").read_text())
SERVICES = COMPOSE["services"]


def _mb(value: str) -> int:
    # a limit the installer may raise reads ``${SELFMCP_X_MEM_LIMIT:-350m}``: the default
    # is the 2 GB budget (ADR 0095)
    d = re.fullmatch(r"\$\{SELFMCP_[A-Z]+_MEM_LIMIT:-([^}]+)\}", value)
    value = d.group(1) if d else value
    m = re.fullmatch(r"(\d+)([mg])", value)
    assert m, value
    return int(m.group(1)) * (1024 if m.group(2) == "g" else 1)


def test_every_service_has_a_memory_limit_within_budget() -> None:
    one_shot = ("local-bootstrap", "migrate")  # exit before the stack runs (ADR 0070)
    always_on = [s for name, s in SERVICES.items()
                 if name not in one_shot and "connectors" not in s.get("profiles", [])]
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
        "${POSTGRES_PASSWORD", "").replace("${SELFMCP_APP_DB_PASSWORD", ""))


def _db_user(url: str) -> str:
    return url.split("://", 1)[1].split(":", 1)[0]


def test_app_and_worker_use_the_app_role_and_only_migrate_has_the_owner() -> None:
    """ADR 0070: app, worker and local-bootstrap connect as `selfmcp_app`; the owner's
    password reaches the one-shot `migrate` service only."""
    for name in ("app", "worker", "local-bootstrap"):
        env = SERVICES[name]["environment"]
        assert _db_user(env["SELFMCP_DATABASE_URL"]) == "selfmcp_app", name
        assert "POSTGRES_PASSWORD" not in str(env), name
    mig = SERVICES["migrate"]
    assert _db_user(mig["environment"]["SELFMCP_DATABASE_URL"]) == "selfmcp"
    assert mig["restart"] == "no" and mig["networks"] == ["core"]
    assert mig["read_only"] is True and mig["cap_drop"] == ["ALL"]
    assert "volumes" not in mig or all("data" not in v for v in mig["volumes"])
    assert SERVICES["app"]["depends_on"] == {
        "migrate": {"condition": "service_completed_successfully"}}
    assert "db upgrade" not in (BUNDLE / "app-start.sh").read_text()
    assert "selfmcp_core.db.roles migrate" in (BUNDLE / "db-migrate.sh").read_text()
    for name, svc in SERVICES.items():  # nobody else holds the owner's password
        if name not in ("migrate", "postgres"):
            assert "POSTGRES_PASSWORD" not in str(svc.get("environment", {})), name


def test_vaultd_counts_only_the_owner_as_admin() -> None:
    vaultd = yaml.safe_load((BUNDLE.parent / "packages" / "vaultd" /
                             "compose.vaultd.yaml").read_text())["services"]["vaultd"]
    assert vaultd["environment"]["SELFMCP_VAULTD_ADMIN_ROLES"] == "selfmcp"


def test_hardening_dropin_sorts_first_and_disables_passwords() -> None:
    conf = (BUNDLE / "host" / "00-selfmcp.conf").read_text()
    assert "PasswordAuthentication no" in conf
    assert "KbdInteractiveAuthentication no" in conf
    assert "PermitRootLogin prohibit-password" in conf


def test_app_and_worker_drop_capabilities() -> None:
    for name in ("app", "worker"):
        assert SERVICES[name]["cap_drop"] == ["ALL"]
    assert SERVICES["caddy"]["cap_add"] == ["NET_BIND_SERVICE"]
