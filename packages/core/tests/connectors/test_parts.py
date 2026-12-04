"""Secret scan, docker options, supersedes, schema export, repo manifests."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
import yaml

from selfmcp_core.connectors import (
    ManifestInvalid,
    SupersedesIndex,
    json_schema,
    parse_docker_run,
    parse_manifest,
    secret_name,
    secret_value_reason,
)
from selfmcp_core.connectors.dockeropts import DockerOptionRejected
from selfmcp_core.connectors.secretscan import split_url
from selfmcp_core.connectors.supersedes import normalize

pytestmark = [pytest.mark.m2a, pytest.mark.connectors]
ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("value,reason", [
    ("postgres://app:pw0rd@db.example.com/x", "password in URL"),
    ("Bearer abcdefgh12345678", "authorization value"),
    ("sk-ant-api03-abcdefghijkl", "known token prefix"),
    ("ghp_abcdefghijklmnopqrst", "known token prefix"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.c2lnbmF0dXJlXzEyMzQ1", "JSON web token"),
    ("q8Zt3LmN0vB7xK2wR9pY5sD1", "high-entropy string"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nabc", "private key"),
])
def test_secret_values(value, reason):
    assert secret_value_reason(value) == reason


@pytest.mark.parametrize("value", [
    "info", "https://api.example.com/v1/items", "/usr/local/share/data",
    "my-project-name-for-tests", "1.2.3", "eu-west-1", "api.example.com", "true",
    "aaaaaaaaaaaaaaaaaaaaaaaaa",
])
def test_not_secret_values(value):
    assert secret_value_reason(value) is None


def test_secret_names():
    for n in ("API_KEY", "GITHUB_TOKEN", "DB_PASSWORD", "SESSION", "DSN", "client_secret"):
        assert secret_name(n)
    for n in ("KEYWORDS", "AUTH_URL", "SESSION_TIMEOUT", "LOG_LEVEL", "TOKEN_URL"):
        assert not secret_name(n)


def test_split_url():
    url, found = split_url("https://u:pw@h.example.com/p?token=abc&x=1")
    assert found == {"url_userinfo": "u:pw", "token": "abc"}
    assert "pw" not in url and "abc" not in url and "x=1" in url
    assert url.startswith("https://{secret.url_userinfo}@h.example.com/p?")
    # a token as the user name, a secret fragment, templates left alone
    url, found = split_url("https://ghp_PLANTEDtok0123456789@h.example.com/mcp#token=PLANTED1")
    assert found == {"url_userinfo": "ghp_PLANTEDtok0123456789"} and "PLANTED" not in url
    url, found = split_url("https://h.example.com/mcp?key={secret.key}#section-2")
    assert found == {} and url.endswith("#section-2")


def test_docker_parser():
    r = parse_docker_run(["-i", "--rm", "-e", "A=1", "-e", "B", "-v", "vol:/data/d:ro", "img", "x"])
    assert r.image == "img" and r.args == ("x",)
    assert r.env == {"A": "1", "B": None} and r.volumes == (("vol", "/data/d", True),)
    for bad in (["--rm=true", "img"], ["-v", "vol:relative", "img"], ["-e", "1BAD=x", "img"],
                ["-v", "vol:/app", "img"], ["-v", "vol:/run/secrets/x", "img"],
                [], ["-i"], ["img", "-v", "/var/run/docker.sock:/s"]):
        with pytest.raises(DockerOptionRejected):
            parse_docker_run(bad)


def test_supersedes_normalisation():
    assert normalize("pypi", "Example_Chat.MCP") == "example-chat-mcp"
    assert normalize("oci", "docker.io/library/tool:1@sha256:" + "a" * 64) == "tool"
    assert normalize("git", "https://Git.Example.com/A/B.git/") == "git.example.com/a/b"
    m = parse_manifest({"schema": "selfmcp.connector/v1", "id": "x", "title": "X",
                        "description": "d", "version": "1",
                        "source": {"kind": "local", "path": "c/x"},
                        "supersedes": [{"remote": "https://mcp.example.com/x"},
                                       {"oci": "ghcr.io/example/tool"}]})
    idx = SupersedesIndex([m])
    assert idx.find("remote", "https://mcp.example.com/x/mcp") is not None
    assert idx.find("remote", "https://mcp.example.com/xy") is None
    assert idx.find("oci", "ghcr.io/example/tool:2") is not None
    assert idx.find("npm", "x") is None and idx.find("bogus", "x") is None


def test_schema_file_is_current():
    path = ROOT / "docs/schemas/connector.v1.json"
    committed = json.loads(path.read_text(encoding="utf-8"))
    assert committed == json_schema(), (
        "regenerate: uv run python -m selfmcp_core.connectors > docs/schemas/connector.v1.json")
    jsonschema.Draft202012Validator.check_schema(committed)
    props = committed["properties"]
    assert not {"trust", "first_party", "verified"} & set(props)
    assert committed["additionalProperties"] is False


def _repo_manifests() -> list[Path]:
    out = [p for p in (ROOT / "connectors").rglob("selfmcp.connector.yaml")
           if "node_modules" not in p.parts]
    out += sorted((ROOT / "tests/fixtures/connectors/manifests").glob("*.yaml"))
    return sorted(out)


@pytest.mark.parametrize("path", _repo_manifests(), ids=lambda p: str(p.relative_to(ROOT)))
def test_repo_manifests_parse_and_match_schema(path):
    """Every manifest in the repo parses, except the ones that exist to claim trust."""
    text = path.read_text(encoding="utf-8")
    if "claims" in path.parent.name or path.name.startswith("claims"):
        with pytest.raises(ManifestInvalid) as e:
            parse_manifest(text)
        assert e.value.code == "trust_claim"
        return
    m = parse_manifest(text)
    validator = jsonschema.Draft202012Validator(json_schema())
    assert list(validator.iter_errors(yaml.safe_load(text))) == []
    assert parse_manifest(m.to_json()) == m


def test_url_at_sentence_end_is_not_a_credential() -> None:
    # ADR 0067 #3: the installer prints "open http://127.0.0.1:<port>." in messages
    from selfmcp_core.connectors.secretscan import secret_value_reason

    assert secret_value_reason("http://127.0.0.1:8765.") is None
    assert secret_value_reason("http://localhost:8765/mcp).") is None
    assert secret_value_reason("http://u:" + "p" * 3 + "@h:1.") == "password in URL"
    assert secret_value_reason("http://h:99999999.") == "credential in URL"


def test_api_hash_names_are_secret() -> None:
    # ADR 0066 "found outside": a Telegram API hash must reach the vault
    from selfmcp_core.connectors.secretscan import is_secret, secret_name

    assert secret_name("API_HASH") and secret_name("TELEGRAM_API_HASH")
    assert secret_name("apiHash")
    assert not secret_name("COMMIT_HASH")
    assert is_secret("API_HASH", "0" * 32)
