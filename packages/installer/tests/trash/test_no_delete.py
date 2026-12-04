"""Installer code never deletes a local file (ARCH §13.7, CLAUDE.md): the only removal is
``send2trash`` in ``trash/mover.py``. This test is the lint rule (AST, not grep, so comments
and strings do not count and aliases are caught)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.m5

PACKAGES = Path(__file__).resolve().parents[3]
ROOTS = [PACKAGES / "installer" / "src" / "selfmcp_installer",
         PACKAGES / "device-helper" / "src" / "selfmcp_device_helper"]
DELETE_ATTRS = frozenset({"unlink", "rmdir", "rmtree", "removedirs", "remove"})
DELETE_MODULES = frozenset({"os", "shutil", "pathlib"})
# (file relative to its root, function): replaces the installer's own key file (ADR 0061)
ALLOWED = {("ssh/keys.py", "write_private")}
TRASH_ONLY = "trash/mover.py"


def _files():
    for root in ROOTS:
        for p in sorted(root.rglob("*.py")):
            yield root, p


def _violations(root: Path, path: Path) -> list[str]:
    rel = path.relative_to(root).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    out: list[str] = []
    imported: dict[str, str] = {}  # local alias -> module.attr for from-imports

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                imported[a.asname or a.name] = f"{node.module}.{a.name}"
                if node.module.split(".")[0] in DELETE_MODULES and a.name in DELETE_ATTRS:
                    out.append(f"{rel}:{node.lineno} imports {node.module}.{a.name}")
                if node.module.startswith("send2trash") and rel != TRASH_ONLY:
                    out.append(f"{rel}:{node.lineno} uses send2trash outside {TRASH_ONLY}")
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.startswith("send2trash") and rel != TRASH_ONLY:
                    out.append(f"{rel}:{node.lineno} uses send2trash outside {TRASH_ONLY}")

    def enclosing(target: ast.AST) -> str | None:
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) \
                    and any(n is target for n in ast.walk(fn)):
                return fn.name
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        bad = None
        if isinstance(f, ast.Attribute) and f.attr in DELETE_ATTRS - {"remove"}:
            bad = f.attr
        elif isinstance(f, ast.Attribute) and f.attr == "remove" \
                and isinstance(f.value, ast.Name) and f.value.id in ("os", "shutil"):
            bad = f"{f.value.id}.remove"
        elif isinstance(f, ast.Name) and imported.get(f.id, "").split(".")[0] \
                in DELETE_MODULES and imported[f.id].rsplit(".", 1)[-1] in DELETE_ATTRS:
            bad = imported[f.id]
        if bad and (rel, enclosing(node)) not in ALLOWED:
            out.append(f"{rel}:{node.lineno} calls {bad}")
    return out


def test_no_delete_calls_in_installer_code():
    found = [v for root, p in _files() for v in _violations(root, p)]
    assert found == [], "installer code must move files to the OS Trash (send2trash in "\
        f"{TRASH_ONLY}), never delete them:\n" + "\n".join(found)


def test_the_lint_catches_what_it_should(tmp_path):
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "bad.py").write_text(
        "import os, shutil\nfrom pathlib import Path\nfrom os import remove as rm\n"
        "def f(p):\n    os.remove(p)\n    Path(p).unlink()\n    shutil.rmtree(p)\n"
        "    rm(p)\n    os.rmdir(p)\n    [1].remove(1)\n"
        "import send2trash\n")
    v = _violations(src, src / "bad.py")
    assert len(v) == 7, v  # list.remove is fine; send2trash outside mover is not
    assert any("send2trash" in x for x in v)
