"""Names, invites, tenant files and the front proxy config (ADR 0104)."""

from __future__ import annotations

import pytest

from selfmcp_cloud import front, names
from selfmcp_cloud.config import CloudConfig
from selfmcp_cloud.provisioner import files as F
from selfmcp_cloud.store import Store, Tenant


@pytest.mark.parametrize("raw", ["abc", "max", "beta1", "a-b-c", "x1234567890123456789012"])
def test_good_names(raw: str) -> None:
    assert names.check_name(raw) == raw


@pytest.mark.parametrize("raw,why", [
    ("ab", "3 to 24"), ("1abc", "start with a letter"), ("abc-", "end with"),
    ("a--b", "Two dashes"), ("admin", "reserved"), ("www", "reserved"),
    ("Has Space", "lowercase"), ("run", "reserved"), ("a" * 25, "3 to 24"),
])
def test_bad_names(raw: str, why: str) -> None:
    with pytest.raises(names.NameRefused, match=why):
        names.check_name(raw)


def test_taken_name() -> None:
    with pytest.raises(names.NameRefused, match="taken"):
        names.check_name("beta1", {"beta1"})


def test_invites_use_expire_revoke() -> None:
    now = [1000.0]
    s = Store(":memory:", clock=lambda: now[0])
    inv, code = s.create_invite(note="for Max", max_uses=2, ttl_days=1)
    assert len(code) == 14 and inv.hint == code[-4:]
    assert "for Max" == s.invite_by_code(code.lower().replace("-", " ")).note  # type: ignore[union-attr]
    assert code not in str(s.db.execute("SELECT * FROM invite").fetchall())  # hash only
    assert s.use_invite(inv.id) and s.use_invite(inv.id)
    assert not s.use_invite(inv.id)  # used up
    inv2, _ = s.create_invite(ttl_days=1)
    now[0] += 2 * 86400
    assert not s.use_invite(inv2.id)  # expired
    inv3, _ = s.create_invite(ttl_days=None)
    s.revoke_invite(inv3.id)
    assert not s.use_invite(inv3.id)


def test_tenant_rows_and_rename_away() -> None:
    s = Store(":memory:")
    s.add_tenant(Tenant(name="beta1", status="ready", project="smt-beta1",
                        dir="/opt/selfmcp-cloud/tenants/beta1", port=8101,
                        primary_host="beta1.example.org"))
    assert s.free_port(8101) == 8102
    s.update_tenant("beta1", status="trashed", trash="beta1-x")
    s.rename_away("beta1", "beta1~1")
    assert "beta1" not in s.taken_names() and s.free_port(8101) == 8101


def spec(**kw: object) -> F.TenantSpec:
    base: dict[str, object] = {"name": "beta1", "project": "smt-beta1", "port": 8101,
                               "public_url": "https://beta1.example.org",
                               "telemetry_endpoint": "https://example.org"}
    base.update(kw)
    return F.TenantSpec(**base)  # type: ignore[arg-type]


IMAGES = {"SELFMCP_APP_IMAGE": "selfmcp-app:t", "SELFMCP_VAULTD_IMAGE": "selfmcp-vaultd:t"}


def test_tenant_env_keeps_secrets_and_isolates_names() -> None:
    env1 = F.parse_env(F.render_env(spec(), IMAGES, {}))
    assert env1["COMPOSE_PROJECT_NAME"] == "smt-beta1"
    assert env1["COMPOSE_PROFILES"] == "connectors"  # no Caddy of its own
    assert env1["SELFMCP_LOCAL_PORT"] == "8101"
    assert env1["SELFMCP_DATA_VOLUME"] == "smt-beta1_data"
    assert "compose.tenant.yaml" in env1["COMPOSE_FILE"]
    assert "SELFMCP_VAULTD_DATABASE_URL" not in env1
    env2 = F.parse_env(F.render_env(spec(), IMAGES, env1, vault_role=True))
    for k in F.SECRET_KEYS:
        assert env2[k] == env1[k] and len(env1[k]) >= 32
    assert env1["SELFMCP_VAULTD_DB_PASSWORD"] in env2["SELFMCP_VAULTD_DATABASE_URL"]
    # a re-render without the flag keeps the vault role once it is set
    env3 = F.parse_env(F.render_env(spec(), IMAGES, env2))
    assert env3["SELFMCP_VAULTD_DATABASE_URL"] == env2["SELFMCP_VAULTD_DATABASE_URL"]
    other = F.parse_env(F.render_env(spec(name="beta2", project="smt-beta2"), IMAGES, {}))
    assert other["POSTGRES_PASSWORD"] != env1["POSTGRES_PASSWORD"]


def test_tenant_app_env_and_overlay() -> None:
    app = F.parse_env(F.render_app_env(spec(), {}))
    assert app["SELFMCP_ORCH_PREFIX"] == "smt-beta1"
    assert app["SELFMCP_ORCH_POLICY_VOLUME"] == "smt-beta1-egress-policy"
    assert app["SELFMCP_CONNECTORS_MAX_INSTANCES"] == "10"
    assert app["SELFMCP_TELEMETRY_TENANT"] == "1"
    assert len(app["SELFMCP_CLOUD_USAGE_TOKEN"]) >= 32
    ov = F.render_overlay(spec(limits=F.Limits(postgres_mb=160, cpus=0.5)))
    assert "/run/selfmcp-fw/t-beta1:/run/selfmcp-fw" in ov
    assert "name: smt-beta1-bridge-sockets" in ov
    assert "SELFMCP_ORCH_SOCKETS_VOLUME: smt-beta1-bridge-sockets" in ov
    assert "mem_limit: 160m" in ov and "cpus: 0.5" in ov
    with pytest.raises(ValueError):
        F.Limits.from_dict({"app_mb": 10})


def test_release_images_validated() -> None:
    assert F.release_images("SELFMCP_APP_IMAGE=ghcr.io/x/app@sha256:ab\nOTHER=1\n") == {
        "SELFMCP_APP_IMAGE": "ghcr.io/x/app@sha256:ab"}
    with pytest.raises(ValueError):
        F.release_images("SELFMCP_APP_IMAGE=bad image;rm\n")
    with pytest.raises(ValueError):
        F.release_images("SELFMCP_VAULTD_IMAGE=a:b\n")


def fcfg(**kw: object) -> front.FrontConfig:
    base: dict[str, object] = {
        "site_hosts": ("example.org", "cloud.example.org"),
        "admin_hosts": ("admin.example.org",),
        "tenants": (front.TenantRoute("beta1", 8101, "beta1.example.org",
                                      ("beta1.example.org",)),
                    front.TenantRoute("beta2", 8102, "beta2.example.org",
                                      ("beta2.example.org",), suspended=True)),
        "telemetry_upstream": "127.0.0.1:8091"}
    base.update(kw)
    return front.FrontConfig(**base)  # type: ignore[arg-type]


def test_front_routes_and_ask() -> None:
    cfg = fcfg()
    text = front.render(cfg)
    assert "ask http://127.0.0.1:8700/internal/tls-ask" in text
    assert "reverse_proxy @stream 127.0.0.1:8101" in text
    assert "header_up Host beta1.example.org" in text
    assert "respond @usage 404" in text            # the usage counts stay inside
    assert "flush_interval -1" in text
    assert "127.0.0.1:8102" not in text            # suspended: no route to the app
    assert "paused by the host" in text
    assert "log_skip @stats" in text
    assert "{env.SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET}" in text
    assert "forward_auth 127.0.0.1:8700" in text
    assert "rate_limit" in text and "zone t_beta1" in text
    assert front.allowed(cfg, "beta1.example.org") and front.allowed(cfg, "Admin.Example.org.")
    assert not front.allowed(cfg, "evil.example.org")
    assert "rate_limit" not in front.render(fcfg(rate_limit=False))
    assert "local_certs" in front.render(fcfg(tls="internal"))
    with pytest.raises(ValueError):
        front.render(fcfg(site_hosts=("bad host {",)))


def test_config_from_env() -> None:
    cfg = CloudConfig.from_env({"SELFMCP_CLOUD_DOMAINS": "Example.org, test.example.net",
                                "SELFMCP_CLOUD_TENANT_APP_MB": "300"})
    assert cfg.domains == ("example.org", "test.example.net")
    assert cfg.defaults.app_mb == 300
    with pytest.raises(ValueError):
        CloudConfig.from_env({"SELFMCP_CLOUD_DOMAINS": "not a domain"})
