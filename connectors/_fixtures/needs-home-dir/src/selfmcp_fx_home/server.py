"""Needs-home-dir fixture (ADR 0020 #9; ARCH §4.7: a writable ``HOME``,
the data folder ``/data/mcp`` since ADR 0100).

At start it writes ``$HOME/.cache/fx-home/blob`` (``--cache-mb``) and
``$HOME/.config/fx-home/settings.json`` and exits non-zero if it cannot, the way many npm
and PyPI servers do. ``home_status`` reports what it wrote; ``tmpfs_mb`` in the manifest
must cover the cache, and a cache over it must fail loudly, not fill the host disk.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

EXIT_NO_HOME = 3


def prepare_home(cache_mb: int, home: str | None = None) -> dict[str, Any]:
    """Write the start-up files. Raises OSError if ``$HOME`` is missing or read-only."""
    root = Path(home or os.environ.get("HOME") or "")
    if not str(root) or str(root) == ".":
        raise OSError("HOME is not set")
    cache = root / ".cache" / "fx-home"
    conf = root / ".config" / "fx-home"
    cache.mkdir(parents=True, exist_ok=True)
    conf.mkdir(parents=True, exist_ok=True)
    blob = cache / "blob"
    chunk = b"\0" * (1024 * 1024)
    with blob.open("wb") as f:
        for _ in range(max(0, cache_mb)):
            f.write(chunk)
    (conf / "settings.json").write_text(json.dumps({"first_run": False}))
    return {"home": str(root), "cache_bytes": blob.stat().st_size,
            "config_written": True}


def build_server(status: dict[str, Any]) -> MCPServer:
    srv = MCPServer("fx-home", version="0.1.0")

    @srv.tool(description="What the server wrote under $HOME at start.",
              annotations=ToolAnnotations(readOnlyHint=True))
    def home_status() -> dict[str, Any]:
        home = Path(status["home"])
        return {**status,
                "cache_present": (home / ".cache" / "fx-home" / "blob").exists()}

    return srv


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="selfmcp_fx_home")
    p.add_argument("--cache-mb", default="1")
    a = p.parse_args(argv)
    try:
        mb = int(a.cache_mb)
    except ValueError:
        mb = 1
    try:
        status = prepare_home(mb)
    except OSError as exc:
        print(f"fx-home: cannot write under HOME: {exc}", file=sys.stderr, flush=True)
        sys.exit(EXIT_NO_HOME)
    build_server(status).run()
