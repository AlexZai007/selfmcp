"""Independent M2a review, minor findings (ADR 0033): look-alikes the first table missed,
publisher names screened like titles, ADO.NET / env-prefixed connection strings, host
rules over public suffixes, and the owner login hash fitting the app memory limit."""

from __future__ import annotations

import pytest

from selfmcp_core import netdeny
from selfmcp_core.connectors.infer import infer
from selfmcp_server.auth.config import AuthConfig
from selfmcp_server.connectors import policy

pytestmark = [pytest.mark.m2a, pytest.mark.security]


@pytest.mark.parametrize("text", [
    "$3lfMCP",                                   # 3 for e
    "S℮lfMCP",                              # U+212E estimated sign
    "Sǝlfmcp",                              # turned e
    "Səlfmcp",                              # schwa
    "ᐯault",                                # Canadian syllabics for V
    "\U0001f165\U0001f150\U0001f164\U0001f15b\U0001f163",  # negative circled VAULT
    "\U0001f185\U0001f170\U0001f184\U0001f17b\U0001f183",  # negative squared VAULT
    "vaʋlt",                                # v with hook for u
])
def test_more_look_alikes_are_blocked(text: str) -> None:
    with pytest.raises(policy.SetupTextRejected):
        policy.check_setup_text(text)


@pytest.mark.parametrize("text", ["Acme Mail", "Step 3: enter the IMAP host",
                                  "Your mail password", "Port 993 or 465"])
def test_ordinary_setup_text_still_passes(text: str) -> None:
    policy.check_setup_text(text)


def test_publisher_name_is_screened() -> None:
    assert policy.safe_publisher("SelfMCP Official") is None
    assert policy.safe_publisher("Acme Inc.") == "Acme Inc."
    line = policy.publisher_line("community", "S℮lfMCP Team")  # type: ignore[arg-type]
    assert "SelfMCP" not in line and "refused" in line
    assert "Acme" in policy.publisher_line("community", "Acme")  # type: ignore[arg-type]


@pytest.mark.parametrize("text", [
    "Server=tcp:db.example.com,1433;Initial Catalog=d;User Id=u;Password=hunter2-secret;",
    "Data Source=db.example.com;User Id=u;Password=hunter2-secret",
    "Driver={ODBC Driver 18};Server=db.example.com;Uid=u;Pwd=hunter2-secret;",
    "DATABASE_URL=postgres://u:hunter2-secret@db.example.com/app",
    "export REDIS_URL='redis://:hunter2-secret@cache.example.com:6379'",
])
def test_more_connection_strings_detected_without_echo(text: str) -> None:
    for channel in ("model", "owner"):
        r = infer(text, channel)  # type: ignore[arg-type]
        pub = r.items[0].public()
        assert pub["detected_as"] == "connection_string"
        assert "hunter2" not in str(pub)


def test_env_prefixed_commands_are_still_commands() -> None:
    assert infer("API_KEY=abc npx some-mcp", "model").items[0].public()["detected_as"] == "npm"


@pytest.mark.parametrize("name", ["*.co.uk", "*.com.au", "*.co.jp", "foo.home",
                                  "kubernetes.default.svc", "api.cluster.local"])
def test_public_suffix_wildcards_and_more_internal_names_refused(name: str) -> None:
    assert netdeny.host_problem(name) is not None


@pytest.mark.parametrize("name", ["*.example.co.uk", "mail.example.co.uk", "*.github.io"])
def test_wildcards_under_a_registrable_domain_pass(name: str) -> None:
    assert netdeny.host_problem(name) is None


def test_owner_login_hash_fits_the_app_memory_limit() -> None:
    """Two concurrent logins next to the running app (~150 MiB) stay under the app's
    350m limit; the 256 MiB default was OOM-killed on the fake VPS."""
    c = AuthConfig()
    peak_mib = c.argon2_memory_kib // 1024 * c.login_concurrency
    assert peak_mib + 150 < 350
    assert c.argon2_memory_kib >= 47104 and c.argon2_time_cost >= 1  # OWASP floor
