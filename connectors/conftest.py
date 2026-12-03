"""Make every connector's ``src`` importable when tests run from the repo root.

Connectors are not workspace members (each has its own ``pyproject.toml`` + ``uv.lock``,
built in the install container), so ``uv run pytest connectors`` puts their ``src``
folders on ``sys.path`` here. Their runtime dependencies come from the root
``connectors`` dependency group.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def connector_dirs() -> list[Path]:
    return sorted(p.parent for p in ROOT.rglob("selfmcp.connector.yaml")
                  if "node_modules" not in p.parts and "variants" not in p.parts)


for _d in connector_dirs():
    _src = _d / "src"
    if _src.is_dir() and str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
