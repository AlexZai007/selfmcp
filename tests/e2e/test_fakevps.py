"""``make fakevps-e2e``: provision a fresh fake VPS over SSH, deploy the stack behind
Caddy with a pebble certificate, smoke it over HTTPS, then prove the run is idempotent.

Acceptance: PLAN M1 WS7. Needs Docker (privileged containers) and SELFMCP_FAKEVPS_E2E=1.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get("SELFMCP_FAKEVPS_E2E") != "1",
                       reason="set by `make fakevps-e2e` (needs Docker)"),
]

IDEMPOTENT_BUDGET_S = 120


@pytest.fixture(scope="module")
def harness() -> Iterator[Any]:
    import harness as h  # tests/fake_vps/harness.py (path set in conftest)

    yield h
    try:
        print(f"\ndocker stats snapshot: {h.docker_stats()}")
    except Exception as exc:  # never mask the real result
        print(f"\ndocker stats snapshot failed: {exc}")


@pytest.fixture(scope="module")
def first_run(harness: Any) -> Any:
    from selfmcp_installer.provision import provision

    return asyncio.run(provision(harness.config()))


@pytest.fixture(scope="module")
def probe(harness: Any, first_run: Any) -> dict[str, Any]:
    marker = "qm" + secrets.token_hex(6)
    token = harness.static_token()
    assert token, "`selfmcp token create` produced no token in the app container"
    note = f"AI/e2e/probe-{marker}.md"  # AI/ is writable by default
    result: dict[str, Any] = harness.run_probe(token=token, query_marker=marker,
                                               note_path=note)
    result["_marker"] = marker
    result["_note"] = note
    return result


def test_first_run_provisions(harness: Any, first_run: Any) -> None:
    from selfmcp_installer.provision import FAKEVPS_SKIPS

    print(first_run.to_json())
    status = {s.name: s.status for s in first_run.steps}
    for step in ("preflight", "admin_user", "docker", "sshd_hardening", "firewall",
                 "deploy_files", "images", "validate", "compose_up", "healthz",
                 "owner_bootstrap"):
        assert step in status, step
    assert set(first_run.skipped) <= FAKEVPS_SKIPS
    assert first_run.unavailable == []          # "unavailable" is not a back door for skips
    assert status["owner_bootstrap"] == "changed"
    assert first_run.host_fingerprint.startswith("SHA256:")
    assert first_run.host_key_first_seen
    mode = harness.app_exec("stat -c %a /data/secrets/owner-bootstrap.token").strip()
    assert mode == "600", mode


def test_password_login_rejected(harness: Any, first_run: Any) -> None:
    """Ask the live sshd which methods it offers to non-root users (root proves nothing:
    PermitRootLogin prohibit-password refuses root passwords regardless)."""
    from selfmcp_installer.ssh import KnownHosts, offered_auth_methods

    known = KnownHosts(harness.STATE / "ssh" / "known_hosts")
    for user in ("selfmcp", "e2e-nobody-" + secrets.token_hex(3), "root"):
        methods = asyncio.run(offered_auth_methods("127.0.0.1", harness.SSH_PORT, user,
                                                   known_hosts=known))
        assert methods == {"publickey"}, (user, methods)
    effective = asyncio.run(harness.admin_run("sudo -n sshd -T"))
    assert "passwordauthentication no" in effective
    assert "permitrootlogin without-password" in effective
    timer = asyncio.run(harness.admin_run(
        "systemctl is-active selfmcp-sshd-revert.timer || true")).strip()
    assert timer != "active", "auto-revert timer still armed"


def test_https_healthz_with_acme_certificate(probe: dict[str, Any]) -> None:
    assert probe["healthz"]["status"] == 200, probe["healthz"]
    assert probe["healthz"]["body"]["status"] == "ok"
    assert probe["untrusted_ca_rejected"] is True  # cert comes from pebble, not a public CA
    assert probe["http_redirect"]["status"] in (301, 302, 307, 308)
    assert probe["http_redirect"]["location"].startswith("https://")


def test_mcp_requires_auth_over_https(probe: dict[str, Any]) -> None:
    unauth = probe["mcp_unauthenticated"]
    assert unauth["status"] == 401, unauth
    assert "resource_metadata" in unauth["www_authenticate"], unauth


def test_mcp_round_trip(harness: Any, probe: dict[str, Any]) -> None:
    mcp = probe["mcp"]
    assert "error" not in mcp, mcp
    assert mcp["discover_ok"], mcp                    # server/discover, not initialize
    assert mcp["tools"], "tools/list returned nothing"
    assert mcp["legacy_tools"] > 0, mcp               # legacy era too
    assert not mcp["notes_write"]["is_error"], mcp["notes_write"]
    assert mcp["fixture_search"], mcp                 # fixture tools are in the catalog
    assert "echo" in mcp, mcp
    assert not mcp["echo"]["is_error"], mcp["echo"]
    assert "ping" in mcp["echo"]["text"], mcp["echo"]
    log = harness.app_exec("git -C /data/notes log -1 --format='%an <%ae>%x09%s' -- "
                           + probe["_note"]).strip()
    author, _, subject = log.partition("\t")
    # F10: author from the credential (``owner via <client> on <device>``), never a label
    assert author.startswith("owner via ") and author.endswith(" <noreply@selfmcp.invalid>"), log
    assert subject, log
    content = harness.app_exec(f"cat /data/notes/{probe['_note']}")
    assert "written by the fake VPS e2e" in content


def test_logs_have_no_query_string(harness: Any, probe: dict[str, Any]) -> None:
    """Access log (normal request) and error log (upstream down) both drop the query."""
    err_marker = "qe" + secrets.token_hex(6)
    harness.compose_on_bed("stop app 2>&1")
    try:
        down = harness.run_probe(get_once=f"/healthz?probe={err_marker}")
    finally:
        harness.compose_on_bed("up -d --wait 2>&1")
    assert down["status"] == 502, down
    logs = harness.compose_on_bed("logs --no-color caddy 2>&1")
    assert "/healthz" in logs
    assert "http.log.error" in logs                 # the error path really was exercised
    assert probe["_marker"] not in logs
    assert err_marker not in logs


def test_second_run_is_idempotent(harness: Any, first_run: Any, probe: dict[str, Any]) -> None:
    from selfmcp_installer.provision import provision

    again = asyncio.run(provision(harness.config()))
    status = {s.name: s.status for s in again.steps}
    assert again.changed == [], again.to_json()
    assert again.unavailable == []
    assert status["owner_bootstrap"] == "ok"
    assert again.login.startswith("key as")
    assert not again.host_key_first_seen
    assert again.host_fingerprint == first_run.host_fingerprint
    assert again.seconds < IDEMPOTENT_BUDGET_S, again.seconds
