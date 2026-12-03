"""The default program of an npm/PyPI package without ``entrypoint.command`` (ADR 0057)."""

from __future__ import annotations

import json
from pathlib import Path

from selfmcp_bridge.install import npm_launcher, pick_launcher, pypi_launcher


def _npm(root: Path, name: str, bins: object) -> Path:
    d = root / "node_modules" / name
    d.mkdir(parents=True)
    (d / "package.json").write_text(json.dumps({"name": name, "bin": bins}))
    return root


def test_npm_single_bin_named_bin_or_string(tmp_path: Path) -> None:
    root = _npm(tmp_path / "a", "@example/server-memory", {"mcp-server-memory": "dist/i.js"})
    assert npm_launcher(root, "@example/server-memory") == "mcp-server-memory"
    root = _npm(tmp_path / "b", "@example/tool", "cli.js")
    assert npm_launcher(root, "@example/tool") == "tool"
    root = _npm(tmp_path / "c", "multi", {"one": "a", "multi": "b", "two": "c"})
    assert npm_launcher(root, "multi") == "multi"
    root = _npm(tmp_path / "d", "ambig", {"one": "a", "two": "c"})
    assert npm_launcher(root, "ambig") is None
    assert npm_launcher(tmp_path / "none", "x") is None


def test_pypi_console_script(tmp_path: Path) -> None:
    info = tmp_path / "lib" / "python3.12" / "site-packages" / "mcp_server_time-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: mcp-server-time\n")
    (info / "entry_points.txt").write_text("[console_scripts]\nmcp-server-time = m:main\n")
    assert pypi_launcher(tmp_path, "mcp_server_time") == "mcp-server-time"
    assert pypi_launcher(tmp_path, "other") is None


def test_pick_launcher_refuses_odd_names() -> None:
    assert pick_launcher("x", ["$(rm -rf /)"]) is None
    assert pick_launcher("x", []) is None
