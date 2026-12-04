"""ADR 0085: the keep-on-this-computer decision holds no package names in code.

Which packages drive the owner's computer (browsers, desktop apps, OS automation) is
data: ``catalog/local-only`` (``signals.yaml`` name parts and the ``placement: device``
manifests). This test fails if any of those names comes back into the deciding code as
a string or an identifier. Docstrings and comments may explain with examples; they do
not decide anything. F6 (``test_no_service_names``) does not cover these words.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LOCAL_ONLY = ROOT / "catalog/local-only"
DECIDING = (
    ROOT / "packages/core/src/selfmcp_core/connectors/placement.py",
    ROOT / "packages/core/src/selfmcp_core/connectors/infer.py",
    ROOT / "packages/installer/src/selfmcp_installer/migrate/plan.py",
    ROOT / "packages/server/src/selfmcp_server/connectors/module.py",
)
# Plain English words that are also name parts; the reasons shown to the owner use them
# ("drives a browser, app or the desktop").
GENERIC = frozenset({"browser"})


def _names() -> set[str]:
    sig = yaml.safe_load((LOCAL_ONLY / "signals.yaml").read_text(encoding="utf-8"))
    out = {str(k).lower() for k in sig["name_parts"]}
    for p in LOCAL_ONLY.glob("*.yaml"):
        if p.name == "signals.yaml":
            continue
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
        out.add(str(doc["id"]).lower())
        out.add(str(doc["source"]["identifier"]).lower())
    return out - GENERIC


def _code_text(path: Path) -> str:
    """String constants (not docstrings) and identifiers of one module."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
    parts: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docs:
            parts.append(node.value)
        elif isinstance(node, ast.Name):
            parts.append(node.id)
        elif isinstance(node, ast.Attribute):
            parts.append(node.attr)
    return "\n".join(parts).lower()


def test_names_exist() -> None:
    names = _names()
    assert "blender" in names and "playwright" in names  # the data is really read


@pytest.mark.parametrize("path", DECIDING, ids=lambda p: p.name)
def test_deciding_code_names_no_local_only_package(path: Path) -> None:
    text = _code_text(path)
    hits = sorted(n for n in _names()
                  if re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", text))
    assert not hits, f"{path.relative_to(ROOT)} names {hits}; put them in catalog/local-only"
