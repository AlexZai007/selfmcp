from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from provision_fakes import BUNDLE
from pydantic import ValidationError

from selfmcp_installer.provision import ConfigError, ProvisionConfig, load_config, render
from selfmcp_installer.provision.local import write_local_env


def make(cfg_data: dict[str, Any], **kw: Any) -> ProvisionConfig:
    return ProvisionConfig.model_validate({**cfg_data, **kw})


def test_valid_config_defaults(cfg_data: dict[str, Any]) -> None:
    cfg = make(cfg_data)
    assert cfg.public_url == "https://selfmcp.test"
    assert cfg.images["app"].ref == "selfmcp-app:dev"
    assert cfg.images["caddy"].ref.startswith("caddy:")
    assert cfg.admin_user == "selfmcp"


@pytest.mark.parametrize("field,value", [
    ("host", "bad host!"),
    ("site_address", "localhost"),             # not fully qualified
    ("site_address", "-bad-.test"),
    ("acme_ca", "http://pebble:14000/dir"),   # must be https
    ("acme_ca", "https://pebble:14000/dir}\n{"),  # would break out of the global block
    ("acme_ca", "https://pebble:14000/dir#x"),
    ("acme_email", "ops{x}@example.test"),
    ("acme_email", 'a"b@example.test'),
    ("deploy_dir", "/opt/../etc"),
    ("deploy_dir", "relative/path"),
    ("admin_user", "Root;rm"),
    ("extra_hosts", {"bad host": "198.51.100.7"}),
    ("extra_hosts", {"pebble": "not-an-ip"}),
    ("app_env", {"SELFMCP_DATABASE_URL": "x"}),  # owned by the provisioner
    ("app_env", {"OTHER": "x"}),
    ("app_env", {"SELFMCP_X": "a\nb"}),
    ("port", 0),
])
def test_invalid_values_rejected(cfg_data: dict[str, Any], field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make(cfg_data, **{field: value})


def test_cross_field_rules(cfg_data: dict[str, Any], tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="acme_root needs acme_ca"):
        make(cfg_data, acme_ca=None)
    with pytest.raises(ValidationError, match="not allowed in prod"):
        make(cfg_data, env="prod", app_env={"SELFMCP_USE_FAKES": "1"})
    not_pem = tmp_path / "x.pem"
    not_pem.write_text("nope")
    with pytest.raises(ValidationError, match="PEM"):
        make(cfg_data, acme_root=not_pem)
    with pytest.raises(ValidationError, match="lacks"):
        make(cfg_data, bundle_dir=tmp_path)


def test_load_config_resolves_relative_paths_and_refuses_passwords(tmp_path: Path) -> None:
    (tmp_path / "root.pem").write_bytes(b"-----BEGIN CERTIFICATE-----\nx\n")
    data = {"host": "192.0.2.10", "site_address": "selfmcp.test",
            "acme_ca": "https://pebble:14000/dir", "acme_root": "root.pem",
            "bundle_dir": str(BUNDLE), "key_path": "keys/id"}
    path = tmp_path / "provision.yaml"
    path.write_text(yaml.safe_dump(data))
    cfg = load_config(path, password="from-stdin")
    assert cfg.acme_root == (tmp_path / "root.pem").resolve()
    assert cfg.key_path == (tmp_path / "keys" / "id").resolve()
    assert cfg.password is not None and cfg.password.get_secret_value() == "from-stdin"
    path.write_text(yaml.safe_dump({**data, "password": "x"}))
    with pytest.raises(ConfigError, match="password"):
        load_config(path)


def test_caddyfile_render(cfg_data: dict[str, Any]) -> None:
    tmpl = (BUNDLE / "Caddyfile.tmpl").read_text()
    out = render.render_caddyfile(tmpl, make(cfg_data, acme_email="ops@example.org"))
    assert "selfmcp.test {" in out
    assert "acme_ca https://pebble:14000/dir" in out
    assert f"acme_ca_root {render.CADDY_ACME_ROOT}" in out
    assert "email ops@example.org" in out
    # access log drops query strings, share-link and public-link tokens (ADR 0088, 0097)
    assert out.count('request>uri regexp "(/[sp]/)[^/?#]+|\\?.*" "${1}?"') == 2
    assert "request>headers>Authorization delete" in out
    assert "flush_interval -1" in out                       # /mcp streams unbuffered
    plain = render.render_caddyfile(tmpl, make(cfg_data, acme_ca=None, acme_root=None))
    assert "acme_ca" not in plain


def test_caddyfile_template_errors(cfg_data: dict[str, Any]) -> None:
    with pytest.raises(render.TemplateError):
        render.render_caddyfile("$unknown {\n}\n", make(cfg_data))


def test_compose_env_keeps_secret_and_is_deterministic(cfg_data: dict[str, Any]) -> None:
    cfg = make(cfg_data)
    first = render.render_compose_env(cfg, {})
    pw = render.parse_env(first)["POSTGRES_PASSWORD"]
    assert len(pw) == 48
    again = render.render_compose_env(cfg, render.parse_env(first))
    assert again == first
    regenerated = render.render_compose_env(cfg, {"POSTGRES_PASSWORD": "weak"})
    assert render.parse_env(regenerated)["POSTGRES_PASSWORD"] != "weak"
    # the app role's own password (ADR 0070): generated, kept, never the owner's
    app_pw = render.parse_env(first)["SELFMCP_APP_DB_PASSWORD"]
    assert len(app_pw) == 48 and app_pw != pw
    assert render.parse_env(regenerated)["SELFMCP_APP_DB_PASSWORD"] != app_pw  # new bed
    env = render.parse_env(first)
    assert env["COMPOSE_PROFILES"] == "cloud"
    assert env["SELFMCP_PUBLIC_URL"] == "https://selfmcp.test"
    assert env["SELFMCP_ENV"] == "fakevps"


def test_overlay_is_test_only_and_added_to_compose_file(cfg_data: dict[str, Any],
                                                        tmp_path: Path) -> None:
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("services: {}\n")
    with pytest.raises(ValidationError, match="test-only"):
        make(cfg_data, env="prod", overlay={"compose.yaml": overlay})
    with pytest.raises(ValidationError, match="invalid file name"):
        make(cfg_data, overlay={"../x": overlay})
    with pytest.raises(ValidationError, match="not found"):
        make(cfg_data, overlay={"x.py": tmp_path / "missing"})
    env = render.parse_env(render.render_compose_env(
        make(cfg_data, overlay={"compose.yaml": overlay}), {}))
    assert env["COMPOSE_FILE"] == "compose.yaml:compose.override.yaml:overlay/compose.yaml"
    env = render.parse_env(render.render_compose_env(
        make(cfg_data, extra_hosts={}, overlay={"compose.yaml": overlay}), {}))
    assert env["COMPOSE_FILE"] == "compose.yaml:overlay/compose.yaml"
    assert "COMPOSE_FILE" not in render.parse_env(render.render_compose_env(make(cfg_data), {}))


def test_compose_override_and_app_env(cfg_data: dict[str, Any]) -> None:
    cfg = make(cfg_data, app_env={"SELFMCP_LOG_LEVEL": "DEBUG"})
    override = render.render_compose_override(cfg)
    assert override is not None
    assert yaml.safe_load(override)["services"]["caddy"]["extra_hosts"] == [
        "pebble:198.51.100.7"]
    assert render.render_compose_override(make(cfg_data, extra_hosts={})) is None
    assert "SELFMCP_LOG_LEVEL=DEBUG" in render.render_app_env(cfg)


@pytest.mark.parametrize("output,changed", [
    (" Container selfmcp-app-1  Running\n Container selfmcp-caddy-1  Running\n", False),
    (" Container selfmcp-app-1  Recreated\n Container selfmcp-app-1  Started\n", True),
    (" Network selfmcp_core  Creating\n", True),
    # the one-shot migrate service runs again on every up: not a change (ADR 0070)
    (" Container selfmcp-migrate-1  Starting\n Container selfmcp-migrate-1  Started\n"
     " Container selfmcp-migrate-1  Waiting\n Container selfmcp-migrate-1  Exited\n"
     " Container selfmcp-app-1  Running\n", False),
    (" Container selfmcp-migrate-1  Recreated\n", True),
    (" Container selfmcp-migrater-1  Started\n", True),
])
def test_compose_up_changed(output: str, changed: bool) -> None:
    assert render.compose_up_changed(output) is changed


def test_local_env_keeps_password(tmp_path: Path) -> None:
    state = tmp_path / ".local"
    path = write_local_env(state, port=8123)
    env = render.parse_env(path.read_text())
    assert env["SELFMCP_PUBLIC_URL"] == "http://127.0.0.1:8123"
    assert env["COMPOSE_PROFILES"] == "local"
    # absolute: compose resolves a relative env_file against deploy/, not the state dir
    assert env["SELFMCP_APP_ENV_FILE"] == (state.resolve() / "app.env").as_posix()
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
        assert (state / "app.env").stat().st_mode & 0o777 == 0o600
    (state / "app.env").write_text("SELFMCP_LOG_LEVEL=DEBUG\n")
    path2 = write_local_env(state, port=8123)
    env2 = render.parse_env(path2.read_text())
    assert env2["POSTGRES_PASSWORD"] == env["POSTGRES_PASSWORD"]
    # the app role's password (ADR 0070): generated once, kept, distinct from the owner's
    assert env2["SELFMCP_APP_DB_PASSWORD"] == env["SELFMCP_APP_DB_PASSWORD"]
    assert env["SELFMCP_APP_DB_PASSWORD"] != env["POSTGRES_PASSWORD"]
    assert (state / "app.env").read_text() == "SELFMCP_LOG_LEVEL=DEBUG\n"  # never overwritten
    with pytest.raises(ValueError):
        write_local_env(state, port=0)


def test_local_env_vaultd_is_opt_in_and_kept(tmp_path: Path) -> None:
    """ADR 0073 #2: ``make local-up`` (no vaultd image) gets no vault keys; the installer's
    Local mode gets the image and a kept role password, and the role URL once switched."""
    state = tmp_path / ".local"
    plain = render.parse_env(write_local_env(state, port=8123).read_text())
    assert not [k for k in plain if "VAULTD" in k]
    first = render.parse_env(write_local_env(state, port=8123,
                                             vaultd_image="selfmcp-vaultd:t").read_text())
    assert first["SELFMCP_VAULTD_IMAGE"] == "selfmcp-vaultd:t"
    assert "SELFMCP_VAULTD_DATABASE_URL" not in first
    switched = render.parse_env(write_local_env(
        state, port=8123, vaultd_image="selfmcp-vaultd:t", vault_role=True).read_text())
    pw = first["SELFMCP_VAULTD_DB_PASSWORD"]
    assert switched["SELFMCP_VAULTD_DB_PASSWORD"] == pw
    assert switched["SELFMCP_VAULTD_DATABASE_URL"] == render.vault_role_url(pw)
    kept = render.parse_env(write_local_env(state, port=8123,
                                            vaultd_image="selfmcp-vaultd:t").read_text())
    assert kept == switched  # a re-run never switches vaultd back to the shared role
    with pytest.raises(ValueError):
        write_local_env(state, vaultd_image="not an image!")


def test_mem_limits_for_a_bigger_host(cfg_data: dict[str, Any]) -> None:
    """ADR 0095: the owner raises container limits through the config, not by hand."""
    env = render.parse_env(render.render_compose_env(make(cfg_data), {}))
    assert not any(k.endswith("_MEM_LIMIT") for k in env)  # compose's 2 GB defaults
    cfg = make(cfg_data, mem_limits={"app": 768, "worker": 384, "orchestrator": 256})
    env = render.parse_env(render.render_compose_env(cfg, {}))
    assert (env["SELFMCP_APP_MEM_LIMIT"], env["SELFMCP_WORKER_MEM_LIMIT"],
            env["SELFMCP_ORCHESTRATOR_MEM_LIMIT"]) == ("768m", "384m", "256m")
    for bad in ({"app": 64}, {"app": 99999}, {"postgres": 512}):
        with pytest.raises(ValidationError):
            make(cfg_data, mem_limits=bad)
    compose = yaml.safe_load((BUNDLE / "compose.yaml").read_text())["services"]
    assert compose["app"]["mem_limit"] == "${SELFMCP_APP_MEM_LIMIT:-350m}"
    assert compose["worker"]["mem_limit"] == "${SELFMCP_WORKER_MEM_LIMIT:-300m}"
    assert compose["orchestrator"]["mem_limit"] == "${SELFMCP_ORCHESTRATOR_MEM_LIMIT:-192m}"
