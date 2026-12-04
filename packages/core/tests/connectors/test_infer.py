"""Offline inference (ARCH §4.14, ADR 0020 #12, #13, #14)."""

from __future__ import annotations

import json
import logging

import pytest

from selfmcp_core.connectors import InferCatalog, from_server_json, infer, parse_manifest

pytestmark = [pytest.mark.m2a, pytest.mark.connectors, pytest.mark.security]

TOKEN = "ghp_PLANTEDtoken0123456789abcdefXYZ"
KEY = "sk-proj-PLANTEDkey0123456789abcdef"
PASSWORD = "PLANTEDpassw0rd"


def one(text: str, channel: str = "model", **kw):
    r = infer(text, channel, **kw)  # type: ignore[arg-type]
    assert len(r.items) == 1
    return r.single


# ------------------------------------------------------------ ARCH §4.14 table

@pytest.mark.parametrize("text,outcome,detected,kind", [
    ("https://mcp.example.com/mcp", "draft", "remote", "remote"),
    ("https://feed.example.com/sse", "draft", "remote", "remote"),
    ("npx -y @example/weather-mcp@1.0.2", "draft", "npm", "npm"),
    ("npx example-mcp", "draft", "npm", "npm"),
    ("uvx example-mcp-server", "draft", "pypi", "pypi"),
    ("uvx example-mcp-server==0.4.0", "draft", "pypi", "pypi"),
    ("python -m example_mcp", "draft", "pypi", "pypi"),
    ("python3 -m example_mcp --flag", "draft", "pypi", "pypi"),
    ("docker run -i --rm ghcr.io/example/db-tools:2.1.0", "draft", "oci", "oci"),
    ("docker run -i --rm -v cache:/data/cache example/tool", "draft", "oci", "oci"),
    ("https://github.com/example/mcp-thing", "draft", "git", "git"),
    ("https://gitlab.com/example/mcp-thing.git", "draft", "git", "git"),
    ("git@github.com:example/mcp-thing.git", "draft", "git", "git"),
    ("@example/weather-mcp", "draft", "npm", "npm"),
])
def test_table_cases(text, outcome, detected, kind):
    inf = one(text)
    assert (inf.outcome, inf.detected_as) == (outcome, detected), inf.reason
    assert inf.manifest is not None and inf.manifest.source.kind == kind
    assert inf.confidence["source"] in ("inferred", "known")
    assert inf.review_probes, "network checks are listed for the owner review screen"


def test_remote_details():
    inf = one("https://mcp.example.com/sse")
    assert inf.manifest.transport == "sse" and "legacy SSE transport" in inf.notes
    assert inf.manifest.network.egress == "public"
    assert one("http://mcp.example.com/mcp").outcome == "unsupported"


def test_git_never_pins_a_branch():
    inf = one("https://github.com/example/mcp-thing/tree/main/server")
    assert inf.manifest.source.url == "https://github.com/example/mcp-thing"
    assert inf.manifest.source.commit is None and inf.notes


def test_package_versions_and_ids():
    m = one("npx -y @example/weather-mcp@1.0.2").manifest
    assert m.source.identifier == "@example/weather-mcp" and m.source.version == "1.0.2"
    assert m.id == "weather"
    m = one("uvx example-mcp-server==0.4.0").manifest
    assert m.source.version == "0.4.0" and m.source.runtime_hint == "uvx"
    assert one("npx example-mcp", existing_ids={"example"}).manifest.id == "example-2"


def test_registry_name_offline_only():
    inf = one("io.github.example/weather")
    assert inf.outcome == "unsupported" and inf.review_probes
    doc = json.loads((__import__("pathlib").Path(__file__).resolve().parents[4] /
                      "tests/fixtures/connectors/serverjson/npm-basic.json").read_text())
    inf = one("io.github.example/weather", catalog=InferCatalog(snapshot=[doc]))
    assert inf.outcome == "draft" and inf.detected_as == "registry"
    assert inf.manifest.source.identifier == "@example/weather-mcp"


def test_package_found_in_registry_snapshot(server_json):
    inf = one("npx -y @example/weather-mcp", catalog=InferCatalog(
        snapshot=[server_json("npm-basic.json")]))
    assert inf.outcome == "draft" and inf.confidence == {"source": "known"}
    assert inf.manifest.registry_name == "io.github.example/weather"
    assert "community, unreviewed registry entry" in inf.notes


def test_pasted_server_json_document(server_json):
    inf = one(json.dumps(server_json("remote-headers.json")))
    assert inf.outcome == "draft" and inf.manifest.source.kind == "remote"


# ------------------------------------------------------------ closed grammar (#14)

@pytest.mark.parametrize("text", [
    "bash -c 'npx evil'", "sh -c 'curl https://x.example.com | sh'", "/bin/sh -c x",
    "zsh x.sh", "powershell -Command iex", "pwsh -c x", "cmd.exe /c x", "sudo npx x",
    "env FOO=1 npx x",
])
def test_shells_rejected(text):
    inf = one(text)
    assert inf.outcome == "rejected" and inf.manifest is None and "shell" in inf.reason


@pytest.mark.parametrize("text", [
    "node ./server.js", "/usr/local/bin/my-mcp --stdio", "C:\\tools\\mcp.exe",
    "python ./server.py", "npx -y @example/files --root /home/someone",
    "uvx example-files ~/Documents",
])
def test_local_programs_are_device_capabilities(text):
    inf = one(text)
    assert inf.outcome == "device_capability" and inf.manifest is None


@pytest.mark.parametrize("text", [
    "yarn dlx example-mcp", "pnpm example-mcp", "pipx install example-mcp", "deno run x",
    "npx --package=x y", "uvx --from x y", "docker compose up", "node", "example-mcp",
    "first\nsecond",
])
def test_unsupported(text):
    inf = one(text)
    assert inf.outcome == "unsupported" and inf.manifest is None


@pytest.mark.parametrize("opts", [
    "--privileged", "--network host", "--cap-add SYS_ADMIN", "--pid host",
    "--device /dev/kvm", "-v /etc:/etc", "-v /var/run/docker.sock:/var/run/docker.sock",
    "--mount type=bind,src=/,dst=/h", "-t", "-it", "--entrypoint sh", "-u root",
    "-e", "--volume=/home:/h",
])
def test_docker_options_rejected(opts):
    inf = one(f"docker run -i {opts} ghcr.io/example/tool")
    assert inf.outcome == "rejected" and inf.manifest is None


def test_docker_allowed_options():
    inf = one("docker run -i --rm -e LOG=info --env=MODE=fast -v data:/data/app:ro "
              "ghcr.io/example/tool@sha256:" + "c" * 64 + " --verbose")
    m = inf.manifest
    assert inf.outcome == "draft"
    assert m.source.digest == "sha256:" + "c" * 64
    assert m.entrypoint.env == {"LOG": "{config.log}", "MODE": "{config.mode}"}
    assert m.entrypoint.args == ["--verbose"]
    assert [(v.name, v.path) for v in m.volumes] == [("data", "/data/app")]


# ------------------------------------------------------------ secrets by channel (#13)

SECRET_CASES = [
    f"npx -y example-mcp --token {TOKEN}",
    f"npx -y example-mcp --api-key={KEY}",
    f"https://mcp.example.com/mcp?api_key={KEY}",
    f"https://user:{PASSWORD}@mcp.example.com/mcp",
    json.dumps({"mcpServers": {"db": {"command": "uvx", "args": ["example-db"], "env": {
        "DATABASE_URL": f"postgres://app:{PASSWORD}@db.example.com:5432/app"}}}}),
    json.dumps({"mcpServers": {"h": {"url": "https://h.example.com/mcp",
                                     "headers": {"Authorization": f"Bearer {TOKEN}"}}}}),
    json.dumps({"command": "npx", "args": ["-y", "example-mcp"], "env": {"SERVICE_KEY": KEY}}),
    f"docker run -i --rm -e API_TOKEN={TOKEN} ghcr.io/example/tool",
    f'[mcp_servers.x]\ncommand = "uvx"\nargs = ["example-x"]\nenv = {{ X_TOKEN = "{TOKEN}" }}\n',
    # a token as the URL user name
    f"https://{TOKEN}@mcp.example.com/mcp",
    # mcp-remote: the header travels as one argument
    json.dumps({"command": "npx", "args": ["-y", "mcp-remote", "https://mcp.example.com/mcp",
                                           "--header", f"Authorization: Bearer {PASSWORD}xyz"]}),
    # a URL with a secret query value inside an argument and inside an env value
    json.dumps({"command": "npx", "args": ["-y", "example-mcp",
                                           f"https://h.example.com/mcp?apikey={PASSWORD}"]}),
    json.dumps({"command": "npx", "args": ["-y", "example-mcp"],
                "env": {"BASE": f"https://h.example.com/v1?apikey={PASSWORD}"}}),
    # libpq keyword DSN
    json.dumps({"command": "uvx", "args": ["example-db"],
                "env": {"PGCONN": f"host=db.example.com user=app password={PASSWORD}"}}),
]


def _blob(inf) -> str:
    return json.dumps(inf.public(), default=str) + repr(inf)


@pytest.mark.parametrize("text", SECRET_CASES)
def test_model_channel_drops_secrets(text, caplog):
    caplog.set_level(logging.DEBUG)
    inf = one(text, "model")
    assert inf.outcome == "draft", inf.reason
    assert inf.secrets and all(s.dropped for s in inf.secrets)
    assert all(s.origin == "model channel" for s in inf.secrets)
    assert dict(inf.owner_values) == {}
    blob = _blob(inf) + caplog.text
    assert "PLANTED" not in blob
    assert "PLANTED" not in json.dumps(inf.manifest.to_json())
    assert inf.manifest.config_defaults() == {} or "PLANTED" not in json.dumps(
        inf.manifest.config_defaults())


@pytest.mark.parametrize("text", SECRET_CASES)
def test_owner_channel_returns_values_separately(text, caplog):
    caplog.set_level(logging.DEBUG)
    inf = one(text, "owner", origin="config file ~/.example/config.json")
    assert inf.outcome == "draft", inf.reason
    assert inf.secrets and not any(s.dropped for s in inf.secrets)
    assert all(s.origin == "config file ~/.example/config.json" for s in inf.secrets)
    assert any("PLANTED" in v for v in inf.owner_values.values())
    slots = {s.name for s in inf.manifest.secrets}
    assert set(inf.owner_values) <= slots
    # values never in the draft, the public view, repr or logs
    assert "PLANTED" not in _blob(inf) + caplog.text
    assert "PLANTED" not in json.dumps(inf.manifest.to_json())


def test_secret_detection_by_value_not_only_name():
    inf = one(json.dumps({"command": "npx", "args": ["example-mcp"], "env": {
        "CONN": f"postgres://u:{PASSWORD}@db.example.com/x", "OPAQUE": TOKEN,
        "LOG_LEVEL": "info"}}))
    assert {s.slot for s in inf.secrets} == {"conn", "opaque"}
    assert inf.manifest.entrypoint.env == {"LOG_LEVEL": "{config.log_level}"}
    reasons = {s.slot: s.reason for s in inf.secrets}
    assert reasons["conn"] == "password in URL"


def test_remote_url_credentials_become_templates():
    inf = one(f"https://user:{PASSWORD}@mcp.example.com/mcp?api_key={KEY}&region=eu", "owner")
    url = inf.manifest.source.url
    assert "{secret.url_userinfo}" in url and "{secret.api_key}" in url and "region=eu" in url
    assert inf.owner_values == {"url_userinfo": f"user:{PASSWORD}", "api_key": KEY}


def test_header_bearer_prefix_kept_out_of_value():
    inf = one(json.dumps({"url": "https://h.example.com/mcp",
                          "headers": {"Authorization": f"Bearer {TOKEN}"}}), "owner")
    (slot,) = inf.manifest.secrets
    assert slot.inject == "header" and slot.prefix == "Bearer "
    assert inf.owner_values == {slot.name: TOKEN}


def test_inherited_env_has_no_value():
    inf = one("docker run -i -e API_KEY ghcr.io/example/tool", "owner")
    assert inf.secrets and inf.owner_values == {}


# ------------------------------------------------------------ zero outbound requests (#12)

ALL_INPUTS = [
    "https://mcp.example.com/mcp", "https://github.com/example/mcp-thing",
    "git@gitlab.com:example/x.git", "npx -y @example/weather-mcp", "uvx example-mcp",
    "python -m example_mcp", "docker run -i ghcr.io/example/tool:1", "io.github.example/x",
    "@example/weather-mcp", *SECRET_CASES,
]


@pytest.mark.parametrize("text", ALL_INPUTS)
@pytest.mark.parametrize("channel", ["model", "owner"])
def test_zero_outbound_requests(text, channel, no_network):
    infer(text, channel)  # type: ignore[arg-type]
    assert no_network == []


def test_infer_module_imports_no_network_client():
    import ast
    from pathlib import Path

    import selfmcp_core.connectors as pkg
    banned = {"socket", "http", "urllib.request", "httpx", "requests", "aiohttp",
              "subprocess", "ssl", "asyncio"}
    for f in Path(pkg.__file__).parent.glob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                assert not any(n == b or n.startswith(b + ".") for b in banned), (f.name, n)


# ------------------------------------------------------------ client configs (migration)

def test_claude_style_config_many_entries():
    text = json.dumps({"mcpServers": {
        "weather": {"command": "npx", "args": ["-y", "@example/weather-mcp"]},
        "files": {"command": "npx", "args": ["-y", "@example/files", "/Users/someone"]},
        "shell": {"command": "bash", "args": ["-c", "x"]},
        "remote": {"type": "http", "url": "https://mcp.example.com/mcp"},
        "legacy": {"type": "sse", "url": "https://feed.example.com/events"},
        "browser": {"command": "/Applications/Browser.app/Contents/MacOS/mcp"},
    }})
    r = infer(text, "owner", origin="config file ~/.example.json")
    got = {i.name: i.outcome for i in r.items}
    assert got == {"weather": "draft", "files": "device_capability", "shell": "rejected",
                   "remote": "draft", "legacy": "draft", "browser": "device_capability"}
    legacy = next(i for i in r.items if i.name == "legacy")
    assert legacy.manifest.transport == "sse"


def test_codex_toml_config():
    text = ('[mcp_servers.docs]\ncommand = "uvx"\nargs = ["example-docs"]\n\n'
            '[mcp_servers.api]\nurl = "https://api.example.com/mcp"\n'
            'bearer_token_env_var = "API_TOKEN"\n')
    r = infer(text, "owner")
    by = {i.name: i for i in r.items}
    assert by["docs"].manifest.source.kind == "pypi"
    assert by["api"].manifest.source.kind == "remote"
    assert any("environment variable" in n for n in by["api"].notes)


def test_ids_unique_within_one_paste():
    text = json.dumps({"mcpServers": {
        "a": {"command": "npx", "args": ["-y", "example-mcp"]},
        "b": {"command": "uvx", "args": ["example-mcp"]}}})
    ids = [i.manifest.id for i in infer(text, "owner").items]
    assert len(set(ids)) == 2


def test_bad_structured_input():
    assert one("{not json").outcome == "rejected"
    assert one('{"something": 1}').outcome == "unsupported"
    assert one("").outcome == "unsupported"
    assert one("x" * 70_000).outcome == "rejected"
    with pytest.raises(ValueError):
        infer("npx x", "guest")  # type: ignore[arg-type]


# ------------------------------------------------------------ catalog + supersedes (#1)

def test_curated_and_supersedes(manifest_text):
    curated = parse_manifest(manifest_text("full-service.yaml"))  # supersedes npm/pypi
    remote = parse_manifest(manifest_text("remote-minimal.yaml"))
    cat = InferCatalog(curated=[curated, remote])
    inf = one("npx -y example-chat-mcp@2.0.0", catalog=cat)
    assert inf.outcome == "superseded" and inf.superseded_by.connector_id == "chatlink"
    assert inf.superseded_by.account_kind == "chat-user"
    inf = one("uvx example-chat-mcp", catalog=cat)  # PEP 503 normalised
    assert inf.outcome == "superseded"
    # migration entry with a planted key: superseded, nothing kept
    inf = one(json.dumps({"command": "npx", "args": ["example-chat-mcp"],
                          "env": {"CHAT_KEY": KEY}}), catalog=cat)
    assert inf.outcome == "superseded" and inf.manifest is None
    assert "PLANTED" not in _blob(inf)


def test_curated_match_fills_only_declared_slots():
    cur = parse_manifest({
        "schema": "selfmcp.connector/v1", "id": "weather", "title": "Weather",
        "description": "Forecasts.", "version": "1.0.0",
        "source": {"kind": "npm", "identifier": "@example/weather-mcp", "lock": "x"},
        "secrets": [{"name": "api_key", "label": "Key", "env": "WEATHER_API_KEY"}]})
    text = json.dumps({"command": "npx", "args": ["-y", "@example/weather-mcp"],
                       "env": {"WEATHER_API_KEY": KEY, "OTHER_TOKEN": TOKEN}})
    inf = one(text, "owner", catalog=InferCatalog(curated=[cur]))
    assert inf.catalog_id == "weather" and inf.manifest is cur
    assert inf.owner_values == {"api_key": KEY}  # undeclared values are not kept
    assert inf.review_probes == ()
    inf = one(text, "model", catalog=InferCatalog(curated=[cur]))
    assert inf.owner_values == {} and inf.secrets[0].dropped


def test_curated_device_placement():
    cur = parse_manifest({
        "schema": "selfmcp.connector/v1", "id": "browser", "title": "Browser",
        "description": "Controls a local browser.", "version": "1.0.0",
        "source": {"kind": "npm", "identifier": "example-browser-mcp"}, "placement": "device"})
    inf = one("npx example-browser-mcp", catalog=InferCatalog(curated=[cur]))
    assert inf.outcome == "device_capability" and inf.catalog_id == "browser"


def test_registry_import_snapshot_is_unreviewed(server_json):
    doc = server_json("npm-basic.json")
    m = from_server_json(doc).manifest
    inf = one("npx @example/weather-mcp", catalog=InferCatalog(snapshot=[doc]))
    assert inf.manifest == m and inf.catalog_id is None


def test_key_in_url_path_is_a_secret():
    inf = one(f"https://mcp.example.com/api/s/{TOKEN}/mcp", "model")
    assert inf.outcome == "draft"
    assert inf.manifest.source.url == "https://mcp.example.com/api/s/{secret.url_path_secret}/mcp"
    assert "PLANTED" not in _blob(inf)


@pytest.mark.parametrize("url", [
    "https://localhost/mcp", "https://127.0.0.1/mcp", "https://10.1.2.3/mcp",
    "https://169.254.169.254/latest", "https://[::1]/mcp", "https://db.internal/mcp",
    "https://printer.local/mcp", "https://intranet/mcp", "https://127.1/mcp",
    "https://0177.0.0.1/mcp", "https://0x7f.1/mcp",
])
def test_internal_remote_hosts_rejected(url):
    inf = one(url)
    assert inf.outcome == "rejected" and "private" in inf.reason


def test_secret_fragment_is_dropped():
    inf = one(f"https://mcp.example.com/mcp#token={PASSWORD}", "owner")
    assert inf.outcome == "draft" and inf.manifest.source.url == "https://mcp.example.com/mcp"
    assert "PLANTED" not in _blob(inf)


def test_mcp_remote_header_arg_keeps_name_and_scheme():
    inf = one(json.dumps({"command": "npx", "args": [
        "-y", "mcp-remote", "https://mcp.example.com/mcp", "--header",
        f"Authorization: Bearer {TOKEN}"]}), "owner")
    (slot,) = inf.manifest.secrets
    assert inf.manifest.entrypoint.args[-1] == f"Authorization: Bearer {{secret.{slot.name}}}"
    assert inf.owner_values == {slot.name: TOKEN}


def test_url_argument_keeps_its_shape():
    inf = one(json.dumps({"command": "npx", "args": [
        "-y", "example-mcp", f"https://h.example.com/mcp?apikey={KEY}&region=eu"]}), "owner")
    assert inf.manifest.entrypoint.args == [
        "https://h.example.com/mcp?apikey={secret.apikey}&region=eu"]
    assert inf.owner_values == {"apikey": KEY}


@pytest.mark.parametrize("text", [
    f"npx --registry=https://u:{PASSWORD}@registry.example.com/ example-mcp",
    f"uvx --index-url=https://u:{PASSWORD}@pypi.example.com/simple example-mcp",
    f"uvx --index-url https://{TOKEN}@pypi.example.com/simple example-mcp",
    "docker run -v /home/u/PLANTED-private-dir:/x ghcr.io/example/tool",
    "docker run --env-file=/home/u/PLANTED.env ghcr.io/example/tool",
    f"docker run -e {TOKEN} ghcr.io/example/tool",
    "docker run -itPLANTED ghcr.io/example/tool",
    f"npx -y {TOKEN}",
    TOKEN,
    f"mytool --key {TOKEN}",
    f"/opt/PLANTED/{TOKEN}/bin/server",
])
def test_rejected_and_unsupported_reasons_never_echo_values(text):
    for ch in ("model", "owner"):
        inf = one(text, ch)
        assert inf.outcome != "draft" or inf.secrets, (text, inf.outcome)
        assert "PLANTED" not in _blob(inf), (text, inf.reason)


def _local_catalog() -> InferCatalog:
    from pathlib import Path

    from selfmcp_core.connectors.placement import load_local_only

    root = next(p for p in Path(__file__).resolve().parents if (p / "catalog").is_dir())
    manifests, signals = load_local_only(root / "catalog" / "local-only")
    return InferCatalog(local_only=manifests, signals=signals)


_LOCAL = _local_catalog()


@pytest.mark.parametrize("entry", [
    {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
    {"command": "npx", "args": ["chrome-devtools-mcp"]},
    {"command": "uvx", "args": ["blender-mcp"]},
    {"command": "npx", "args": ["-y", "@example/applescript-mcp"]},
    {"command": "npx", "args": ["-y", "example-safari-mcp"]},
    {"command": "uvx", "args": ["macos-automator-mcp"]},
    {"command": "npx", "args": ["-y", "@example/desktop-commander"]},
    {"type": "http", "url": "http://127.0.0.1:3845/mcp"},  # a desktop app's own server
    {"url": "http://localhost:9000/sse", "type": "sse"},
    {"command": "python3", "args": ["/home/owner/tools/own_server.py"]},  # own script
])
def test_local_only_mcps_stay_in_the_client(entry):
    """ADR 0083/0085: what drives the owner's own computer is a device capability (the
    words live in ``catalog/local-only``, not in code)."""
    inf = one(json.dumps({"mcpServers": {"x": entry}}), "owner", catalog=_LOCAL)
    assert inf.outcome == "device_capability" and inf.manifest is None
    assert inf.placement is not None and inf.placement.default == "device"


@pytest.mark.parametrize("pkg", ["@modelcontextprotocol/server-everything", "mcp-server-fetch",
                                 "browserbase-sdk-tools-xyz"])
def test_ordinary_packages_still_become_drafts(pkg):
    kind = "uvx" if pkg == "mcp-server-fetch" else "npx"
    inf = one(json.dumps({"mcpServers": {"x": {"command": kind, "args": [pkg]}}}), "owner",
              catalog=_LOCAL)
    assert inf.outcome == "draft"
    assert inf.placement is not None and inf.placement.default == "server"


def test_pasted_loopback_url_is_still_rejected_as_private():
    assert one("https://127.0.0.1/mcp").outcome == "rejected"
