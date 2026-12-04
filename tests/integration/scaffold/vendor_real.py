"""Vendor the real npm/PyPI packages of the curated catalog into the local test registries
(PLAN M4, ADR 0020 #9, ADR 0057).

Two steps, so tests never touch the network:

- ``fetch`` (owner-run, network, once): for every curated entry whose lock is resolved
  (``python -m selfmcp_server.catalog.curated resolve``), download exactly the files the
  lock pins (npm tarballs checked against ``integrity``; wheels whose sha256 is one of the
  ``--hash`` values, for CPython 3.12 on Linux x86_64 and aarch64) into
  ``build/vendor-real/`` (git-ignored) and write ``index.json``. Root packages must carry a
  permissive licence; dependencies must be permissive too (or MPL-2.0, ``DEP_EXTRA``).
- ``publish`` (offline): push the cache into verdaccio (``PUT /<name>``, the npm publish
  document) and pypiserver (``file_upload``) of ``deploy/compose.test.yaml --profile
  registries``. Idempotent: an existing version is kept.

Run: ``uv run python tests/integration/scaffold/vendor_real.py fetch|publish|status``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import sys
import tarfile
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[3]
CATALOG = ROOT / "catalog" / "connectors"
CACHE = ROOT / "build" / "vendor-real"
NPM_UPSTREAM = "https://registry.npmjs.org/"
PYPI_JSON = "https://pypi.org/pypi/{name}/{version}/json"
VERDACCIO = "http://127.0.0.1:4873/"
PYPISERVER = "http://127.0.0.1:18080/"
PY_TAGS = frozenset({"py3", "py2.py3", "cp312", "py312"})
PLATFORMS = ("x86_64", "aarch64")
MAX_FILE = 64 * 1024 * 1024

PERMISSIVE = frozenset({
    "MIT", "MIT-0", "APACHE-2.0", "BSD-2-CLAUSE", "BSD-3-CLAUSE", "BSD", "ISC", "0BSD",
    "PSF-2.0", "PYTHON-2.0", "UNLICENSE", "CC0-1.0", "ZLIB", "BLUEOAK-1.0.0",
    "CNRI-PYTHON",  # OSI-approved permissive (Python 1.6), e.g. part of ``regex``
    "MIT-CMU", "HPND",  # permissive MIT variants, e.g. ``pillow``
})
# Dependencies only: file-level weak copyleft, redistributed unmodified into a git-ignored
# test cache (e.g. certifi). LGPL, GPL, AGPL, SSPL, non-free and unknown are refused.
DEP_EXTRA = frozenset({"MPL-2.0"})
DENIED = re.compile(r"\bA?GPL|SSPL|BUSL|Commons Clause|Proprietary|Non-?Commercial",
                    re.IGNORECASE)
CLASSIFIERS = {
    "MIT License": "MIT", "Apache Software License": "Apache-2.0", "BSD License": "BSD",
    "ISC License (ISCL)": "ISC", "Python Software Foundation License": "PSF-2.0",
    "The Unlicense (Unlicense)": "Unlicense",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "GNU General Public License v3 (GPLv3)": "GPL-3.0",
    "GNU Affero General Public License v3": "AGPL-3.0",
    "GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0",
}


class VendorError(RuntimeError):
    pass


# ------------------------------------------------------------------ licences

# Free-text ``License:`` fields of older wheels -> SPDX ids (exact match only)
ALIASES = {
    "3-CLAUSE BSD LICENSE": "BSD-3-CLAUSE", "BSD 3-CLAUSE": "BSD-3-CLAUSE",
    "NEW BSD LICENSE": "BSD-3-CLAUSE", "BSD LICENSE": "BSD", "MIT LICENSE": "MIT",
    "APACHE 2.0": "APACHE-2.0", "APACHE LICENSE 2.0": "APACHE-2.0",
    "APACHE LICENSE, VERSION 2.0": "APACHE-2.0", "APACHE SOFTWARE LICENSE": "APACHE-2.0",
}


def _norm(lic: str) -> str:
    n = lic.strip().strip("()").strip().upper()
    return ALIASES.get(n, n)


def permissive(expr: str) -> bool:
    """SPDX-ish: ``A OR B`` needs one permissive side, ``A AND B`` needs both."""
    text = expr.strip()
    if not text:
        return False
    if " OR " in text.upper():
        return any(permissive(p) for p in re.split(r"\s+OR\s+", text.strip("()"),
                                                   flags=re.IGNORECASE))
    if " AND " in text.upper():
        return all(permissive(p) for p in re.split(r"\s+AND\s+", text.strip("()"),
                                                   flags=re.IGNORECASE))
    return _norm(text) in PERMISSIVE


# Packages whose metadata licence is missing or free text that the rules above cannot
# read, reviewed by hand (ADR 0060): the SPDX expression used instead, per exact name.
REVIEWED = {
    # the wheel carries no licence field; its README section "License" says MIT
    "mcp-server-sqlite": "MIT",
    # "BSD-3-Clause, Apache-2.0, dependency licenses": PDFium binary (BSD-3-Clause) plus
    # permissive build components and the GCC runtime (runtime library exception)
    "pypdfium2": "Apache-2.0 OR BSD-3-Clause",
}


def check_licence(name: str, lic: str, *, root: bool) -> None:
    """Roots: permissive. Dependencies: permissive, or a listed weak copyleft
    (``DEP_EXTRA``); a hand-reviewed entry (``REVIEWED``) replaces the metadata licence.
    Empty or unknown licences are refused."""
    lic = REVIEWED.get(name, lic)
    if root and not permissive(lic):
        raise VendorError(f"{name}: root package licence {lic or 'unknown'!r} is not "
                          "permissive")
    if not root and not (permissive(lic) or _dep_extra(lic)):
        raise VendorError(f"{name}: dependency licence {lic or 'unknown'!r} is not allowed")


def _dep_extra(expr: str) -> bool:
    text = expr.strip()
    if not text or " AND " in text.upper():
        return False
    parts = re.split(r"\s+OR\s+", text.strip("()"), flags=re.IGNORECASE)
    return any(not DENIED.search(p) and (_norm(p) in {x.upper() for x in DEP_EXTRA}
                                         or permissive(p)) for p in parts)


def npm_licence(pkg: Mapping[str, Any]) -> str:
    lic = pkg.get("license")
    if isinstance(lic, dict):
        lic = lic.get("type")
    if isinstance(lic, str):
        return lic
    lics = pkg.get("licenses")
    if isinstance(lics, list):
        return " OR ".join(str(x.get("type", "")) for x in lics if isinstance(x, dict))
    return ""


def wheel_metadata(data: bytes) -> dict[str, Any]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        meta_name = next((n for n in z.namelist()
                          if n.count("/") == 1 and n.endswith(".dist-info/METADATA")), None)
        if meta_name is None:
            raise VendorError("wheel without METADATA")
        text = z.read(meta_name).decode("utf-8", "replace")
        ep_name = meta_name.rsplit("/", 1)[0] + "/entry_points.txt"
        eps = z.read(ep_name).decode() if ep_name in z.namelist() else ""
    head = text.split("\n\n", 1)[0]
    fields: dict[str, list[str]] = {}
    for line in head.splitlines():
        if ":" in line and not line.startswith(" "):
            k, _, v = line.partition(":")
            fields.setdefault(k.strip(), []).append(v.strip())
    lic = (fields.get("License-Expression") or [""])[0]
    if not lic:
        for c in fields.get("Classifier", []):
            if c.startswith("License :: "):
                lic = CLASSIFIERS.get(c.rsplit(" :: ", 1)[-1], lic or c.rsplit(" :: ", 1)[-1])
                if lic in CLASSIFIERS.values():
                    break
    if not lic:
        raw = (fields.get("License") or [""])[0]
        lic = raw if len(raw) <= 40 else ""
    scripts = []
    section = ""
    for line in eps.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line.strip("[]")
        elif "=" in line and section == "console_scripts":
            scripts.append(line.split("=", 1)[0].strip())
    return {"name": fields.get("Name", [""])[0], "version": fields.get("Version", [""])[0],
            "license": lic, "scripts": scripts}


# ------------------------------------------------------------------ the locks

@dataclass
class Entry:
    id: str
    ecosystem: str
    package: str
    version: str
    resolved: bool
    files: dict[str, str] = field(default_factory=dict)


def entries(catalog: Path = CATALOG) -> list[Entry]:
    out = []
    for p in sorted(catalog.glob("*.lock")):
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        out.append(Entry(p.stem, d["ecosystem"], d["package"], d["version"],
                         bool(d.get("resolved")), dict(d.get("files") or {})))
    return out


def npm_closure(lock_text: str) -> list[dict[str, str]]:
    """``{name, version, resolved, integrity}`` of every package in a package-lock v2/v3."""
    lock = json.loads(lock_text)
    out: dict[tuple[str, str], dict[str, str]] = {}
    for path, p in (lock.get("packages") or {}).items():
        if not path or p.get("link"):
            continue
        name = p.get("name") or path.rsplit("node_modules/", 1)[-1]
        if not p.get("resolved") or not p.get("integrity"):
            raise VendorError(f"{path}: no resolved URL or integrity in the lock")
        out[(name, p["version"])] = {"name": name, "version": p["version"],
                                     "resolved": p["resolved"], "integrity": p["integrity"]}
    return sorted(out.values(), key=lambda x: (x["name"], x["version"]))


def pypi_pins(req_text: str) -> list[tuple[str, str, set[str]]]:
    """``(name, version, {sha256})`` of every hash-pinned line of a requirements file."""
    out = []
    for raw in req_text.replace("\\\n", " ").splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith(("#", "-")):
            continue
        spec = line.split()[0].split(";")[0]
        if "==" not in spec:
            raise VendorError(f"not an exact pin: {spec}")
        name, version = spec.split("==", 1)
        hashes = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", line))
        if not hashes:
            raise VendorError(f"{name}: no --hash")
        out.append((name.split("[")[0].lower(), version, hashes))
    return out


def wheel_fits(filename: str) -> bool:
    if not filename.endswith(".whl"):
        return False
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return False
    py, abi, plat = parts[-3], parts[-2], parts[-1]
    pys = set(py.split("."))
    if not (pys & PY_TAGS or (abi == "abi3" and any(
            t.startswith("cp3") and t[3:].isdigit() and int(t[3:]) <= 12 for t in pys))):
        return False
    if plat == "any":
        return True
    plats = plat.split(".")
    return any(pl.startswith("manylinux") and pl.endswith(PLATFORMS) for pl in plats)


def integrity_ok(data: bytes, integrity: str) -> bool:
    for item in integrity.split():
        algo, _, b64 = item.partition("-")
        if algo in ("sha512", "sha384", "sha256", "sha1"):
            return base64.b64encode(hashlib.new(algo, data).digest()).decode() == b64
    return False


def npm_file(name: str, version: str) -> str:
    return f"{name.replace('/', '__')}-{version}.tgz"


def npm_package_json(tgz: bytes) -> dict[str, Any]:
    with tarfile.open(fileobj=io.BytesIO(tgz), mode="r:gz") as tar:
        for m in tar.getmembers():
            if m.isfile() and m.name.count("/") == 1 and m.name.endswith("/package.json"):
                fh = tar.extractfile(m)
                if fh is not None:
                    return dict(json.loads(fh.read()))
    raise VendorError("npm tarball without package.json")


# ------------------------------------------------------------------ fetch (network)

def _get(c: httpx.Client, url: str) -> bytes:
    if not url.startswith(("https://registry.npmjs.org/", "https://files.pythonhosted.org/",
                           "https://pypi.org/")):
        raise VendorError(f"refusing to download from {url[:80]}")
    r = c.get(url)
    r.raise_for_status()
    if len(r.content) > MAX_FILE:
        raise VendorError(f"{url[:80]}: larger than {MAX_FILE} bytes")
    return r.content


def fetch(cache: Path = CACHE, *, client: httpx.Client | None = None,
          only: Iterable[str] = (), catalog: Path = CATALOG) -> dict[str, Any]:
    want = set(only)
    todo = [e for e in entries(catalog) if not want or e.id in want]
    unresolved = [e.id for e in todo if not e.resolved]
    if unresolved:
        raise VendorError(f"unresolved locks: {', '.join(unresolved)} (run "
                          "`python -m selfmcp_server.catalog.curated resolve` first)")
    c = client or httpx.Client(timeout=120, follow_redirects=True)
    (cache / "npm").mkdir(parents=True, exist_ok=True)
    (cache / "pypi").mkdir(parents=True, exist_ok=True)
    index: dict[str, Any] = {"entries": {}}
    for e in todo:
        if e.ecosystem == "npm":
            index["entries"][e.id] = _fetch_npm(c, cache, e)
        else:
            index["entries"][e.id] = _fetch_pypi(c, cache, e)
    old = status(cache)
    old.setdefault("entries", {}).update(index["entries"])
    (cache / "index.json").write_text(json.dumps(old, indent=2, sort_keys=True))
    return old


def _fetch_npm(c: httpx.Client, cache: Path, e: Entry) -> dict[str, Any]:
    files, licences, bins = [], {}, {}
    for p in npm_closure(e.files["package-lock.json"]):
        dest = cache / "npm" / npm_file(p["name"], p["version"])
        data = dest.read_bytes() if dest.is_file() else _get(c, p["resolved"])
        if not integrity_ok(data, p["integrity"]):
            raise VendorError(f"{p['name']}@{p['version']}: integrity mismatch")
        pkg = npm_package_json(data)
        lic = npm_licence(pkg)
        check_licence(p["name"], lic, root=p["name"] == e.package)
        licences[f"{p['name']}@{p['version']}"] = lic or "unknown"
        if p["name"] == e.package:
            b = pkg.get("bin")
            bins = {pkg["name"].rsplit("/", 1)[-1]: b} if isinstance(b, str) else dict(b or {})
        dest.write_bytes(data)
        files.append(dest.name)
    return {"ecosystem": "npm", "package": e.package, "version": e.version,
            "files": files, "licences": licences, "bin": bins}


def _fetch_pypi(c: httpx.Client, cache: Path, e: Entry) -> dict[str, Any]:
    files, licences, scripts = [], {}, []
    for name, version, hashes in pypi_pins(e.files["requirements.txt"]):
        meta = json.loads(_get(c, PYPI_JSON.format(name=quote(name), version=version)))
        picked = [u for u in meta.get("urls", [])
                  if u.get("digests", {}).get("sha256") in hashes and wheel_fits(u["filename"])]
        if not picked:
            raise VendorError(f"{name}=={version}: no pinned wheel for CPython 3.12 Linux")
        for u in picked:
            dest = cache / "pypi" / u["filename"]
            data = dest.read_bytes() if dest.is_file() else _get(c, u["url"])
            if hashlib.sha256(data).hexdigest() not in hashes:
                raise VendorError(f"{u['filename']}: sha256 not in the lock")
            dest.write_bytes(data)
            files.append(dest.name)
        info = wheel_metadata((cache / "pypi" / picked[0]["filename"]).read_bytes())
        root = name == e.package.lower()
        check_licence(name, info["license"], root=root)
        licences[f"{name}=={version}"] = info["license"] or "unknown"
        if root:
            scripts = info["scripts"]
    return {"ecosystem": "pypi", "package": e.package, "version": e.version,
            "files": sorted(set(files)), "licences": licences, "scripts": scripts}


def status(cache: Path = CACHE) -> dict[str, Any]:
    p = cache / "index.json"
    return dict(json.loads(p.read_text())) if p.is_file() else {}


# ------------------------------------------------------------------ publish (offline)

def npm_publish_doc(tgz: bytes, registry: str) -> tuple[str, dict[str, Any]]:
    pkg = npm_package_json(tgz)
    name, version = str(pkg["name"]), str(pkg["version"])
    base = name.rsplit("/", 1)[-1]
    fname = f"{base}-{version}.tgz"
    meta = {k: v for k, v in pkg.items() if k not in ("scripts",)}
    meta.update({"_id": f"{name}@{version}", "dist": {
        "tarball": f"{registry.rstrip('/')}/{name}/-/{fname}",
        "shasum": hashlib.sha1(tgz).hexdigest(),
        "integrity": "sha512-" + base64.b64encode(hashlib.sha512(tgz).digest()).decode()}})
    doc = {"_id": name, "name": name, "dist-tags": {"latest": version},
           "versions": {version: meta},
           "_attachments": {fname: {"content_type": "application/octet-stream",
                                    "data": base64.b64encode(tgz).decode(),
                                    "length": len(tgz)}}}
    return name, doc


def publish(cache: Path = CACHE, *, npm: str = VERDACCIO, pypi: str = PYPISERVER,
            client: httpx.Client | None = None) -> dict[str, int]:
    idx = status(cache)
    if not idx.get("entries"):
        raise VendorError(f"nothing vendored in {cache} (run `fetch` first)")
    c = client or httpx.Client(timeout=120)
    done = {"published": 0, "present": 0}
    seen: set[str] = set()
    for ent in idx["entries"].values():
        for f in ent["files"]:
            if f in seen:
                continue
            seen.add(f)
            data = (cache / ent["ecosystem"] / f).read_bytes()
            if ent["ecosystem"] == "npm":
                name, doc = npm_publish_doc(data, npm)
                r = c.put(npm.rstrip("/") + "/" + quote(name, safe="@"), json=doc,
                          headers={"Authorization": "Bearer vendored"})
            else:
                r = c.post(pypi, data={":action": "file_upload"},
                           files={"content": (f, data, "application/octet-stream")})
            if r.status_code in (200, 201):
                done["published"] += 1
            elif r.status_code in (403, 409):  # this version is already there
                done["present"] += 1
            else:
                raise VendorError(f"{f}: publish failed ({r.status_code}) {r.text[:200]}")
    return done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=["fetch", "publish", "status"])
    ap.add_argument("ids", nargs="*")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "fetch":
            res: Any = {k: len(v["files"]) for k, v in fetch(only=a.ids)["entries"].items()}
        elif a.cmd == "publish":
            res = publish()
        else:
            res = {"resolved": [e.id for e in entries() if e.resolved],
                   "unresolved": [e.id for e in entries() if not e.resolved],
                   "vendored": sorted(status().get("entries", {}))}
    except VendorError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
