"""Wheel check (ADR 0070): build the published wheels twice, require identical bytes, then
install them into a throwaway virtual environment and check the installer's package data
from there (not from this source checkout).

    uv run python tools/dist_check.py [--out DIR]

Wheels: selfmcp-core, selfmcp-device-helper, selfmcp-installer (what `uvx selfmcp-install`
needs). SOURCE_DATE_EPOCH is the last commit's time (or a fixed one outside git), as in the
publish workflow. The install uses uv's cache only (``--offline``) when it can, so the
check runs without network after a ``uv sync``. Everything goes under ``build/dist-check``
(or ``--out``); nothing else is touched.
"""
# Dev tool: runs local uv/docker/git with fixed arguments.
# ruff: noqa: S603, S607

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("selfmcp-core", "selfmcp-device-helper", "selfmcp-installer")
FALLBACK_EPOCH = "1795996800"

PROBE = r"""
import json, sys
from pathlib import Path
import selfmcp_installer
from selfmcp_installer.localmode.stack import packaged_bundle
from selfmcp_installer.provision.phase_set import repo_bundle
from selfmcp_installer.upload.runtime import default_catalog, packaged_catalog
site = Path(selfmcp_installer.__file__).resolve().parent
bundle, cat = packaged_bundle(), packaged_catalog()
catalog = default_catalog()
print(json.dumps({
    "site": str(site),
    "bundle": str(bundle) if bundle else None,
    "provision_bundle": str(repo_bundle()),
    "catalog": [str(p) for p in cat] if cat else None,
    "bundle_files": sorted(p.name for p in bundle.iterdir()) if bundle else [],
    "curated": len(catalog.curated),
    "local_only": len(catalog.local_only),
    "signals": catalog.signals is not None,
    "first_party": sorted(m.id for m in catalog.installed),
}))
"""


def _epoch() -> str:
    got = subprocess.run(["git", "log", "-1", "--format=%ct"], cwd=ROOT, text=True,
                         capture_output=True)
    return got.stdout.strip() if got.returncode == 0 and got.stdout.strip() else FALLBACK_EPOCH


def build(out: Path, epoch: str) -> dict[str, str]:
    if out.exists():
        shutil.rmtree(out)
    env = dict(os.environ, SOURCE_DATE_EPOCH=epoch)
    for pkg in PACKAGES:
        subprocess.run(["uv", "build", "-q", "--package", pkg, "--wheel", "-o", str(out)],
                       cwd=ROOT, env=env, check=True)
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(out.glob("*.whl"))}


def install_and_probe(base: Path, wheels: Path) -> dict[str, Any]:
    venv = base / "venv"
    if venv.exists():
        shutil.rmtree(venv)
    subprocess.run(["uv", "venv", "-q", "--python", "3.12", str(venv)], check=True)
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    cmd = ["uv", "pip", "install", "-q", "--python", str(py),
           *map(str, sorted(wheels.glob("*.whl")))]
    if subprocess.run([*cmd, "--offline"], capture_output=True).returncode != 0:
        subprocess.run(cmd, check=True)  # cache miss: fetch the third-party wheels
    # run outside the checkout so nothing can be found next to the sources
    got = subprocess.run([str(py), "-I", "-c", PROBE], cwd=base, check=True, text=True,
                         capture_output=True)
    script = venv / ("Scripts/selfmcp-install.exe" if os.name == "nt"
                     else "bin/selfmcp-install")
    subprocess.run([str(script), "--help"], cwd=base, check=True, capture_output=True)
    result: dict[str, Any] = json.loads(got.stdout)
    return result


# Whole folders the installer wheel force-includes: nothing in them may ship that git does
# not track (a local draft or a .env left there; ADR 0068 #3).
TREES = {"catalog/connectors": "selfmcp_installer/_catalog/curated/",
         "catalog/local-only": "selfmcp_installer/_catalog/local_only/",
         "deploy/host": "selfmcp_installer/_deploy/host/"}


def untracked_in_wheel(wheels: Path) -> list[str]:
    import zipfile

    got = subprocess.run(["git", "ls-files", *TREES], cwd=ROOT, text=True,
                         capture_output=True)
    if got.returncode != 0:
        return []  # not a git checkout (an sdist build): nothing to compare against
    tracked = set(got.stdout.split())
    wheel = next(iter(sorted(wheels.glob("selfmcp_installer-*.whl"))), None)
    if wheel is None:
        return []
    extra = []
    with zipfile.ZipFile(wheel) as z:
        for name in z.namelist():
            for src, dst in TREES.items():
                if name.startswith(dst) and f"{src}/{name[len(dst):]}" not in tracked:
                    extra.append(name)
    return extra


def main(argv: list[str]) -> int:
    base = Path(argv[argv.index("--out") + 1]) if "--out" in argv else (
        ROOT / "build" / "dist-check")
    base.mkdir(parents=True, exist_ok=True)
    epoch = _epoch()
    first = build(base / "wheels-a", epoch)
    second = build(base / "wheels-b", epoch)
    errors: list[str] = []
    if first != second:
        errors.append(f"wheels differ between two builds: {first} != {second}")
    if len(first) != len(PACKAGES):
        errors.append(f"expected {len(PACKAGES)} wheels, got {sorted(first)}")
    extra = untracked_in_wheel(base / "wheels-a")
    if extra:
        errors.append(f"wheel ships files git does not track: {extra}")
    info = install_and_probe(base, base / "wheels-a")
    site = str(info["site"])
    if (ROOT / "packages").as_posix() in Path(site).as_posix():
        errors.append(f"probe imported the source checkout, not the wheel: {site}")
    for key in ("bundle", "provision_bundle"):
        if not str(info[key] or "").startswith(site):
            errors.append(f"{key} is not the packaged one: {info[key]}")
    need = {"compose.yaml", "compose.vaultd.yaml", "compose.peers.yaml", "app-start.sh",
            "db-migrate.sh", "local-bootstrap.sh", "Caddyfile.tmpl", "host"}
    missing = need - set(info["bundle_files"])
    if missing:
        errors.append(f"bundle lacks {sorted(missing)}")
    if not info["catalog"] or not int(info["curated"]) > 0:
        errors.append("no curated catalog in the wheel")
    if not int(info["local_only"]) > 0 or not info["signals"]:
        errors.append("no local-only catalog (placement signals) in the wheel")
    if not {"mail", "telegram"} <= set(info["first_party"]):
        errors.append(f"first-party manifests missing: {info['first_party']}")
    print(json.dumps({"epoch": epoch, "wheels": first, **info}, indent=2))
    for e in errors:
        print("FAILED: " + e, file=sys.stderr)
    if not errors:
        print("dist-check ok: wheels reproducible, package data found from the install")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
