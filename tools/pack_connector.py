"""Pack a connector folder as a self-contained ``local`` source (ADR 0032).

    uv run python tools/pack_connector.py connectors/mail OUT_DIR

Writes ``OUT_DIR/<source.path>.tar.gz``: the connector's packages (src layout), the
connector SDK and its locked dependencies as wheels unpacked side by side at the tarball
root, plus an empty ``requirements.txt``. The install container then builds it offline
(no registry access), and the runner starts it with ``python -m <module>``.

Dependencies are fetched once with ``uv pip install --only-binary :all:`` inside the
python runner image (Linux wheels for the host architecture); that needs PyPI. Packing is
deterministic, so the same folder and lock give the same sha256 (= the install pin).

A dependency that is published only as a source archive must be named by the connector in
``[tool.selfmcp.pack] sdist = ["name"]`` (ADR 0038: Telethon's pure-Python ``pyaes``). Only
those names are built from source, at pack time, from the archive whose hash the lock pins;
nothing is ever built in the install container.

``[tool.selfmcp.pack] precompile = ["package"]`` ships a dependency as bytecode only
(``package/x.pyc`` in place of ``x.py``, compiled by the runner image's Python). Runners
never write bytecode (read-only root), so a very large generated package would otherwise be
compiled in memory at every start: Telethon costs about 200 MB that way and about 90 MB as
bytecode (measured, ADR 0038).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
SDK_SRC = ROOT / "packages" / "connector-sdk" / "src"
RUNNER_IMAGE = "selfmcp-runner-python:dev"
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?")


def _sh(*args: str, cwd: Path | None = None) -> str:
    r = subprocess.run(list(args), capture_output=True, text=True, cwd=cwd,  # noqa: S603
                       check=False)
    if r.returncode != 0:
        raise SystemExit(f"{args[0]} failed: {r.stderr[-800:]}")
    return r.stdout


def _names(meta: dict[str, Any], key: str) -> list[str]:
    names = meta.get("tool", {}).get("selfmcp", {}).get("pack", {}).get(key) or []
    if not isinstance(names, list) or not all(
            isinstance(n, str) and NAME.fullmatch(n) for n in names):
        raise SystemExit(f"[tool.selfmcp.pack] {key} must be a list of package names")
    return names


def sdist_args(meta: dict[str, Any]) -> list[str]:
    """``--no-binary <name>`` for each source-only dependency the connector names."""
    return [arg for n in _names(meta, "sdist") for arg in ("--no-binary", n)]


def precompile(work: Path, tree: Path, packages: list[str]) -> None:
    """Replace the sources of the named top-level packages in ``tree`` by bytecode."""
    for name in packages:
        pkg = tree / name
        if "." in name or not pkg.is_dir():
            raise SystemExit(f"precompile: no top-level package {name!r} in the packed tree")
        _sh("docker", "run", "--rm", "-v", f"{work}:/w", "--entrypoint", "python3",
            RUNNER_IMAGE, "-m", "compileall", "-q", "-b", "--invalidation-mode",
            "unchecked-hash", f"/w/{tree.name}/{name}")
        for py in sorted(pkg.rglob("*.py")):
            if not py.with_suffix(".pyc").is_file():
                raise SystemExit(f"precompile: {py.relative_to(tree)} did not compile")
            py.unlink()


def pack(connector: Path, out_dir: Path) -> Path:
    sys.path.insert(0, str(ROOT / "packages" / "server" / "src"))
    from selfmcp_server.connectors.runner import pack_dir

    manifest = yaml.safe_load((connector / "selfmcp.connector.yaml").read_text())
    rel = manifest["source"]["path"]
    req = _sh("uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-header",
              "--format", "requirements-txt", "--no-emit-package", "selfmcp-connector-sdk",
              cwd=connector)
    meta = tomllib.loads((connector / "pyproject.toml").read_text())
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "req.txt").write_text(req)
        _sh("docker", "run", "--rm", "-v", f"{work}:/w", "--entrypoint", "uv", RUNNER_IMAGE,
            "pip", "install", "--quiet", "--no-cache", "--only-binary", ":all:",
            *sdist_args(meta), "--python", "python3", "--target", "/w/site",
            "-r", "/w/req.txt")
        tree = work / "tree"
        site = work / "site"
        shutil.copytree(site, tree, ignore=shutil.ignore_patterns("bin", "__pycache__"))
        for pkg in [*(connector / "src").iterdir(), *SDK_SRC.iterdir()]:
            if pkg.is_dir() and pkg.name != "__pycache__":
                shutil.copytree(pkg, tree / pkg.name, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("__pycache__"))
        # data files the wheel would carry (hatch force-include), at their wheel paths
        wheel = meta.get("tool", {}).get("hatch", {}).get("build", {}).get(
            "targets", {}).get("wheel", {})
        for src_rel, dest_rel in (wheel.get("force-include") or {}).items():
            (tree / dest_rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(connector / src_rel, tree / dest_rel)
        (tree / "requirements.txt").write_text("")
        precompile(work, tree, _names(meta, "precompile"))
        _sh("docker", "run", "--rm", "-v", f"{work}:/w", "--entrypoint", "chmod",
            RUNNER_IMAGE, "-R", "a+rX", "/w")
        data = pack_dir(tree)
    target = out_dir / f"{rel}.tar.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    print(pack(Path(argv[1]).resolve(), Path(argv[2]).resolve()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
