"""Static tokens: issue, verify → Principal, mandatory expiry, revoke, CLI, bootstrap."""

from __future__ import annotations

import os
import stat
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from selfmcp_server.auth.service import AuthService

from .conftest import BASE, PASSWORD


def test_static_token_principal(make_harness):
    h = make_harness()
    tok = h.static_token(label="laptop", mode="full", family="claude-code",
                         eval_run_id="run-1")
    assert tok.startswith("smcp_st_")
    r = h.whoami(tok)
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["label"] == "laptop" and p["mode"] == "full" and p["family"] == "claude-code"
    assert p["token_kind"] == "static" and p["eval_run_id"] == "run-1" and p["kind"] == "owner"
    assert "mcp" in p["scopes"]


def test_read_only_preset(make_harness):
    h = make_harness()
    p = h.whoami(h.static_token(preset="read-only")).json()
    assert p["scopes"] == ["notes:read", "tools:read"]


def test_missing_or_bad_token_gets_401_with_prm(make_harness):
    h = make_harness()
    for headers in ({}, {"Authorization": "Bearer smcp_st_nope"},
                    {"Authorization": "Basic Zm9vOmJhcg=="}):
        r = h.client.get("/mcp/", headers=headers)
        assert r.status_code == 401
        www = r.headers["www-authenticate"]
        assert www.startswith("Bearer") and \
            f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in www


def test_expiry_enforced(make_harness):
    h = make_harness()
    tok = h.static_token(expires="2h")
    assert h.whoami(tok).status_code == 200
    h.clock.advance(timedelta(hours=2, seconds=1))
    assert h.whoami(tok).status_code == 401


@pytest.mark.parametrize("expires", ["366d", "0d", "53w", "forever"])
def test_expiry_bounds(make_harness, expires):
    h = make_harness()
    with pytest.raises(ValueError):
        h.static_token(expires=expires)


def test_expiry_default_is_90d(make_harness):
    h = make_harness()
    issued = h.call(h.svc.create_static_token, label="x")
    assert issued.expires_at - h.clock.now() == pytest.approx(timedelta(days=90),
                                                              abs=timedelta(seconds=5))


def test_revoke_is_immediate(make_harness):
    h = make_harness()
    issued = h.call(h.svc.create_static_token, label="x")
    assert h.whoami(issued.token).status_code == 200
    assert h.call(h.svc.revoke_connection, issued.connection.id)
    assert h.whoami(issued.token).status_code == 401


def test_token_bound_to_resource(make_harness):
    """A token minted for another public URL (another server) is refused."""
    h = make_harness()
    tok = h.static_token()
    other_settings = h.ctx.settings.model_copy(update={"public_url": "http://other.test"})
    other = AuthService(other_settings, h.svc.config, h.svc.store, h.clock)
    assert h.call(h.svc.lookup, tok) is not None
    assert h.call(other.lookup, tok) is None


def test_impersonation_headers_ignored(make_harness):
    """ADR 0004: identity comes from the credential only."""
    h = make_harness()
    tok = h.static_token(label="guest-ish", preset="read-only", family="other")
    r = h.client.get("/mcp/", headers={
        "Authorization": f"Bearer {tok}", "X-SelfMCP-Principal": "owner",
        "X-Client-Family": "claude-code", "X-Scopes": "mcp admin", "X-Mode": "full"})
    p = r.json()
    assert p["family"] == "other" and p["mode"] == "compact"
    assert p["scopes"] == ["notes:read", "tools:read"] and p["label"] == "guest-ish"
    assert h.client.get("/mcp/", headers={"Authorization": "Bearer owner"}).status_code == 401


def test_only_hash_is_stored(make_harness):
    h = make_harness()
    tok = h.static_token()
    if h.kind == "memory":
        blob = repr(h.svc.store.__dict__)
    else:
        import psycopg

        url = h.ctx.settings.libpq_conninfo()
        with psycopg.connect(url) as conn:
            rows = conn.execute("SELECT t.*::text FROM token t UNION ALL "
                                "SELECT c.*::text FROM client_connection c UNION ALL "
                                "SELECT e.*::text FROM auth_event e").fetchall()
        blob = repr(rows)
    assert tok not in blob and tok[8:] not in blob


# ---------------------------------------------------------------- CLI
def _cli(h):
    from selfmcp_server.cli import build_cli

    root = build_cli(h.ctx.settings, load_modules=False)
    for sub, name in h.ctx.cli_groups:
        root.add_typer(sub, name=name)
    return root


def test_cli_create_list_revoke(make_harness):
    h = make_harness()
    if h.kind == "sql":
        h.client.__exit__(None, None, None)  # CLI runs its own loop and engine
    run = CliRunner()
    cli = _cli(h)
    r = run.invoke(cli, ["token", "create", "--label", "eval", "--mode", "full",
                         "--expires", "30d", "--eval-run-id", "r42", "--family", "codex"])
    assert r.exit_code == 0, r.output
    token = r.stdout.strip().splitlines()[0]
    assert token.startswith("smcp_st_")
    r = run.invoke(cli, ["token", "list"])
    assert r.exit_code == 0 and "eval\tcodex\tfull\tactive" in r.stdout and token not in r.stdout
    conn_id = r.stdout.split("\t", 1)[0]
    assert run.invoke(cli, ["token", "create", "--label", "x", "--expires", "400d"]).exit_code == 2
    r = run.invoke(cli, ["token", "revoke", conn_id])
    assert r.exit_code == 0, r.output
    assert "revoked" in run.invoke(cli, ["token", "list"]).stdout
    assert run.invoke(cli, ["token", "revoke", "00000000-0000-0000-0000-000000000000"]
                      ).exit_code == 1


def test_cli_bootstrap_idempotent(make_harness, tmp_path: Path):
    h = make_harness()
    if h.kind == "sql":
        h.client.__exit__(None, None, None)
    run = CliRunner()
    cli = _cli(h)
    pw = tmp_path / "pw"
    pw.write_text(PASSWORD + "\n")
    tf = tmp_path / "out" / "token"
    r = run.invoke(cli, ["admin", "bootstrap", "--token-file", str(tf),
                         "--password-file", str(pw)])
    assert r.exit_code == 0, r.output
    assert "otpauth://totp/" in r.stdout and "written" in r.stdout
    first = tf.read_text().strip()
    assert first.startswith("smcp_st_")
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(tf).st_mode) == 0o600
    r = run.invoke(cli, ["admin", "bootstrap", "--token-file", str(tf),
                         "--password-file", str(pw)])
    assert r.exit_code == 0 and "kept" in r.stdout and "otpauth" not in r.stdout
    assert tf.read_text().strip() == first
    tf.write_text("smcp_st_invalid\n")
    r = run.invoke(cli, ["admin", "bootstrap", "--token-file", str(tf)])
    assert r.exit_code == 0 and "written" in r.stdout
    assert tf.read_text().strip() not in (first, "smcp_st_invalid")


def test_bootstrap_rejects_short_password(make_harness):
    h = make_harness()
    with pytest.raises(ValueError):
        h.call(h.svc.owner.bootstrap, "owner", "short")


def test_service_validation(make_harness):
    h = make_harness()
    svc: AuthService = h.svc
    for kw in ({"label": ""}, {"label": "x", "mode": "huge"}, {"label": "x", "family": "x"},
               {"label": "x", "preset": "admin"}):
        with pytest.raises(ValueError):
            h.call(svc.create_static_token, **kw)


def test_upstream_allow_list_reaches_the_principal(make_harness):
    """F1: the allow-list comes from ``client_connection.upstream_allow`` via the resolver."""
    h = make_harness()
    raw = h.static_token(label="scoped")
    row = h.call(h.svc.lookup, raw)
    assert h.svc.principal(row).upstream_allow is None
    raw = h.static_token(label="scoped2", upstream_allow=["notes", "u_media"])
    row = h.call(h.svc.lookup, raw)
    assert h.svc.principal(row).upstream_allow == frozenset({"notes", "u_media"})


def test_owner_access_rules_reach_the_principal(make_harness):
    """ADR 0099: device and client rules from the panel land in ``upstream_modes`` on
    every lookup, so a change applies without reconnecting."""
    from selfmcp_server.modules.permissions.access import AccessRules, client_key

    h = make_harness()
    h.svc.access = AccessRules(None)
    raw = h.static_token(label="phone")
    row = h.call(h.svc.lookup, raw)
    assert h.svc.principal(row).upstream_modes == ()
    h.svc.access.set_mode(client_key(row.connection.id), "u_tg", "off")
    assert h.svc.principal(row).upstream_modes == (("u_tg", "off"),)
