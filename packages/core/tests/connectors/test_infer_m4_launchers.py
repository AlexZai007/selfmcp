"""M4 launchers in the closed grammar: ``pnpm dlx``, ``bunx`` -> npm; ``pipx run`` -> PyPI
(ARCH §4.14, ADR 0050 #12, ADR 0057)."""

from __future__ import annotations

import json

import pytest

from selfmcp_core.connectors import infer

pytestmark = [pytest.mark.m4, pytest.mark.scaffold, pytest.mark.connectors]


def one(text: str, channel: str = "model"):
    r = infer(text, channel)  # type: ignore[arg-type]
    assert len(r.items) == 1
    return r.single


@pytest.mark.parametrize("text,kind,ident,version", [
    ("pnpm dlx @example/weather-mcp@1.0.2", "npm", "@example/weather-mcp", "1.0.2"),
    ("pnpm dlx example-mcp --port 1", "npm", "example-mcp", None),
    ("bunx example-mcp", "npm", "example-mcp", None),
    ("bunx @example/files@2.0.0", "npm", "@example/files", "2.0.0"),
    ("pipx run example-mcp-server", "pypi", "example-mcp-server", None),
    ("pipx run example-mcp-server==0.4.0", "pypi", "example-mcp-server", "0.4.0"),
    ("pnpm.cmd dlx example-mcp", "npm", "example-mcp", None),
])
def test_m4_launchers_make_package_drafts(text, kind, ident, version):
    inf = one(text)
    assert inf.outcome == "draft" and inf.detected_as == kind, inf.reason
    src = inf.draft["source"]
    assert src["kind"] == kind and src["identifier"] == ident
    assert src.get("version") == version
    # installed like npx/uvx: the launcher only names the registry
    assert src["runtime_hint"] == ("npx" if kind == "npm" else "uvx")
    assert any(text.split()[0].removesuffix(".cmd") in n for n in inf.notes)


@pytest.mark.parametrize("text", [
    "pnpm dlx", "bunx", "pipx run", "pnpm dlx --package=x y", "bunx --bun example-mcp",
    "pipx run --spec x y", "pnpm install example-mcp", "pipx install example-mcp",
    "yarn dlx example-mcp",
])
def test_other_forms_stay_unsupported(text):
    inf = one(text)
    assert inf.outcome == "unsupported" and inf.manifest is None


def test_option_values_never_echoed():
    inf = one("pnpm dlx --registry=https://user:pw@registry.example.com/ example-mcp")
    assert inf.outcome == "unsupported"
    assert "pw@" not in (inf.reason or "") and "registry.example.com" not in (inf.reason or "")


def test_local_paths_stay_on_the_device():
    assert one("bunx example-files /home/someone").outcome == "device_capability"
    assert one("pipx run example-files ~/Documents").outcome == "device_capability"


def test_secret_env_dropped_from_model_channel():
    cfg = {"mcpServers": {"w": {"command": "bunx", "args": ["example-weather"],
                                "env": {"WEATHER_API_KEY": "PLANTED" + "x" * 24}}}}
    inf = one(json.dumps(cfg))
    assert inf.outcome == "draft"
    assert "PLANTED" not in json.dumps(inf.draft)
    assert inf.secrets and inf.secrets[0].dropped


def test_launchers_are_the_contract_set():
    import importlib

    from selfmcp_core.contracts.scaffold import M4_LAUNCHERS

    mod = importlib.import_module("selfmcp_core.connectors.infer")

    assert mod.M4_LAUNCHERS is M4_LAUNCHERS
