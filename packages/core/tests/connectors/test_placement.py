"""Placement advice for client-config entries (ADR 0083, ADR 0085): data-driven defaults,
the reason shown to the owner, and the owner's "move to the server" override."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from selfmcp_core.connectors import InferCatalog, infer
from selfmcp_core.connectors.placement import (
    DeviceSignals,
    SignalsInvalid,
    advise,
    load_local_only,
    parse_signals,
)

pytestmark = [pytest.mark.connectors]

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "catalog").is_dir())
LOCAL_DIR = ROOT / "catalog" / "local-only"
MANIFESTS, SIGNALS = load_local_only(LOCAL_DIR)
CAT = InferCatalog(local_only=MANIFESTS, signals=SIGNALS)


def entry(e: dict[str, object], *, placement: str = "auto"):  # type: ignore[no-untyped-def]
    r = infer(json.dumps({"mcpServers": {"x": e}}), "owner", catalog=CAT,
              placement=placement)  # type: ignore[arg-type]
    return r.single


def test_shipped_data_loads_and_every_manifest_is_device() -> None:
    assert SIGNALS is not None and SIGNALS.threshold >= 1
    assert MANIFESTS and all(m.placement == "device" for m in MANIFESTS)
    assert "--user-data-dir" in SIGNALS.device_options


def test_no_data_means_no_heuristic() -> None:
    """Without the catalog data the code has no word list (F6 spirit)."""
    r = infer(json.dumps({"mcpServers": {"x": {"command": "uvx", "args": ["blender-mcp"]}}}),
              "owner")
    assert r.single.outcome == "draft"


@pytest.mark.parametrize("args,default", [
    (["@playwright/mcp@latest"], "device"),
    (["@playwright/mcp@latest", "--browser", "chrome"], "device"),
    (["@playwright/mcp@latest", "--extension"], "device"),
    (["@playwright/mcp@latest", "--headless", "--isolated"], "server"),
    (["example-tool-mcp", "--user-data-dir=profile-a", "--browser=chrome"], "device"),
    (["example-tool-mcp"], "server"),
])
def test_options_move_the_score(args: list[str], default: str) -> None:
    inf = entry({"command": "npx", "args": ["-y", *args]})
    assert inf.placement is not None and inf.placement.default == default, inf.placement
    assert inf.placement.movable
    assert (inf.outcome == "device_capability") == (default == "device")


def test_reason_names_the_signal_not_the_value() -> None:
    inf = entry({"command": "npx", "args": ["-y", "@playwright/mcp", "--browser",
                                            "chrome", "--user-data-dir=secret-place"]})
    assert inf.placement is not None
    why = inf.placement.reason
    assert "--browser" in why and "--user-data-dir" in why and "playwright" in why
    assert "secret-place" not in why and "chrome" not in why.replace("chrome-devtools", "")


def test_catalog_manifest_is_device_and_not_movable() -> None:
    inf = entry({"command": "uvx", "args": ["blender-mcp"]})
    assert inf.outcome == "device_capability" and inf.catalog_id == "blender-mcp"
    assert inf.placement is not None and not inf.placement.movable
    # "move to the server" cannot override a catalog local-only entry
    assert entry({"command": "uvx", "args": ["blender-mcp"]},
                 placement="server").outcome == "device_capability"


def test_description_words_raise_the_score() -> None:
    plain = entry({"command": "npx", "args": ["-y", "example-helper-mcp"]})
    assert plain.outcome == "draft"
    desc = entry({"command": "npx", "args": ["-y", "example-helper-mcp", "--headed"],
                  "description": "Takes a screenshot of the desktop and moves the mouse"})
    assert desc.outcome == "device_capability"
    assert desc.placement is not None and "description" in desc.placement.reason
    one_word = entry({"command": "npx", "args": ["-y", "example-helper-mcp"],
                      "description": "Fetches pages like a browser would"})
    assert one_word.outcome == "draft"  # one weak word is not enough


@pytest.mark.parametrize("description", [
    "Takes a screenshot of the desktop and moves the mouse",
    "Fetches web pages like a browser and takes a screenshot",
    "Weather forecasts for Claude Desktop; shows them on screen",
])
def test_description_alone_never_keeps_it_on_the_computer(description: str) -> None:
    """``description_cap`` is below ``threshold``: words only confirm another signal."""
    inf = entry({"command": "npx", "args": ["-y", "example-helper-mcp"],
                 "description": description})
    assert inf.outcome == "draft", inf.placement
    assert SIGNALS is not None and SIGNALS.description_cap < SIGNALS.threshold


def test_headless_options_do_not_move_desktop_automation() -> None:
    """``--headless`` counts for browser packages only, not for OS or desktop ones."""
    mac = entry({"command": "npx", "args": ["-y", "example-mac-automation-mcp",
                                            "--headless", "--isolated"]})
    assert mac.outcome == "device_capability" and mac.placement is not None
    assert "without a screen" not in mac.placement.reason
    pw = entry({"command": "npx", "args": ["-y", "@playwright/mcp", "--headless",
                                           "--isolated"]})
    assert pw.outcome == "draft"


@pytest.mark.parametrize("args", [
    ["--user-data-dir", "/Users/someone/pw"],
    ["--user-data-dir=/Users/someone/pw"],
    ["--storage-state=~/pw"],  # a folder; a config file is moved instead (ADR 0100)
    ["--output-dir=./out"],
    ["--profile=C:\\Users\\someone"],
])
def test_local_path_in_either_spelling_is_not_movable(args: list[str]) -> None:
    for pref in ("auto", "server"):
        inf = entry({"command": "npx", "args": ["-y", "@playwright/mcp", *args]},
                    placement=pref)
        assert inf.outcome == "device_capability", (args, pref)
        assert inf.placement is not None and not inf.placement.movable


@pytest.mark.parametrize("args", [
    ["--cdp-endpoint", "http://localhost:9222"],
    ["--cdp-endpoint=http://127.0.0.1:9222"],
    ["--ws-endpoint=ws://[::1]:9222/devtools"],
    ["--cdp-endpoint", "http://127.1:9222"],
    ["--cdp-endpoint", "http://0.0.0.0:9222"],
    ["--endpoint", "http://app.localhost:9222"],
])
def test_loopback_in_arguments_is_not_movable(args: list[str]) -> None:
    for pref in ("auto", "server"):
        inf = entry({"command": "npx", "args": ["-y", "@playwright/mcp", *args]},
                    placement=pref)
        assert inf.outcome == "device_capability", (args, pref)
        assert inf.placement is not None and not inf.placement.movable


@pytest.mark.parametrize("url", ["http://127.1:3845/mcp", "http://0.0.0.0:3845/mcp",
                                 "http://tool.localhost:3845/mcp", "http://[::1]:3845/mcp",
                                 "http://LOCALHOST.:3845/mcp"])
def test_loopback_url_forms_stay_on_the_computer(url: str) -> None:
    inf = entry({"type": "http", "url": url}, placement="server")
    assert inf.outcome == "device_capability"
    assert inf.placement is not None and not inf.placement.movable


def test_remote_arguments_are_not_loopback() -> None:
    inf = entry({"command": "npx", "args": ["-y", "@playwright/mcp", "--cdp-endpoint",
                                            "https://browser.example.com:9222"]},
                placement="server")
    assert inf.outcome == "draft"


def test_registry_snapshot_description_counts() -> None:
    doc = {"name": "io.example/helper", "description": "Control desktop apps on screen",
           "version": "1.0.0",
           "packages": [{"registryType": "npm", "identifier": "example-helper-mcp",
                         "version": "1.0.0", "transport": {"type": "stdio"}}]}
    cat = InferCatalog(local_only=MANIFESTS, signals=SIGNALS, snapshot=[doc])
    def run(*extra: str) -> str:
        r = infer(json.dumps({"mcpServers": {"x": {"command": "npx",
                                                   "args": ["example-helper-mcp", *extra]}}}),
                  "owner", catalog=cat)
        return r.single.outcome

    assert run("--headed") == "device_capability"  # description confirms a weak option
    assert run() == "draft"  # the description alone does not decide


def test_move_to_server_builds_a_draft_with_the_advice() -> None:
    inf = entry({"command": "npx", "args": ["-y", "@playwright/mcp", "--browser", "chrome"]},
                placement="server")
    assert inf.outcome == "draft" and inf.manifest is not None
    assert inf.manifest.source.identifier == "@playwright/mcp"  # type: ignore[union-attr]
    assert inf.placement is not None and inf.placement.default == "device"  # still says why


@pytest.mark.parametrize("e", [
    {"command": "npx", "args": ["-y", "example-mcp", "/Users/someone/data"]},
    {"command": "/opt/tools/own-server"},
    {"type": "http", "url": "http://127.0.0.1:3845/mcp"},
])
def test_what_cannot_run_on_a_server_is_never_movable(e: dict[str, object]) -> None:
    for pref in ("auto", "server"):
        inf = entry(e, placement=pref)
        assert inf.outcome == "device_capability"
        assert inf.placement is not None and not inf.placement.movable


def test_every_draft_says_why_it_goes_to_the_server() -> None:
    for text in ("https://mcp.example.com/mcp", "uvx mcp-server-fetch",
                 "docker run -i --rm ghcr.io/example/tool:1"):
        inf = infer(text, "owner", catalog=CAT).single
        assert inf.outcome == "draft" and inf.placement is not None
        assert inf.placement.default == "server" and inf.placement.reasons
        assert inf.public()["placement"]["default"] == "server"


@pytest.mark.parametrize("bad", [
    "schema: other/v1\n",
    "schema: selfmcp.placement-signals/v1\nname_parts: {Bad Word!: 2}\n",
    "schema: selfmcp.placement-signals/v1\nname_parts: {ok: 9}\n",
    "schema: selfmcp.placement-signals/v1\ndevice_options: {notanoption: 1}\n",
    "schema: selfmcp.placement-signals/v1\nthreshold: 0\n",
    "schema: selfmcp.placement-signals/v1\nthreshold: 2\ndescription_cap: 2\n",
    "schema: selfmcp.placement-signals/v1\nname_parts: {a: 2}\nheadless_parts: [b]\n",
])
def test_bad_signals_are_refused(bad: str) -> None:
    with pytest.raises(SignalsInvalid):
        parse_signals(bad)


def test_server_manifest_in_local_only_folder_is_refused(tmp_path: Path) -> None:
    (tmp_path / "x.yaml").write_text(
        "schema: selfmcp.connector/v1\nid: x\ntitle: X\ndescription: d\nversion: 1.0.0\n"
        "source: {kind: npm, identifier: example-x}\ntransport: stdio\n")
    with pytest.raises(SignalsInvalid):
        load_local_only(tmp_path)


def test_advise_without_signals_is_server() -> None:
    a = advise(None, "@playwright/mcp", ["--browser", "chrome"])
    assert a.default == "server" and a.movable
    b = advise(DeviceSignals(name_parts={"chrome-devtools": 2}), "chrome-devtools-mcp")
    assert b.default == "device"
