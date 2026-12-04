"""The vendoring tool on a fake npm/PyPI (no network): only locked files are fetched and
checked by hash, licences gate roots and dependencies, wheels are picked for CPython 3.12
Linux, and publish produces the npm publish document / pypiserver upload (ADR 0057)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import httpx
import pytest
import yaml

from . import vendor_real as V

pytestmark = [pytest.mark.m4, pytest.mark.scaffold]


def npm_tgz(name: str, version: str, licence: str, bin_: object = None) -> bytes:
    pkg: dict[str, object] = {"name": name, "version": version, "license": licence,
                              "scripts": {"postinstall": "echo no"}}
    if bin_ is not None:
        pkg["bin"] = bin_
    data = json.dumps(pkg).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("package/package.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def sri(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def wheel(name: str, version: str, licence_line: str, scripts: str = "") -> bytes:
    dist = f"{name.replace('-', '_')}-{version}.dist-info"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{dist}/METADATA", f"Metadata-Version: 2.1\nName: {name}\n"
                   f"Version: {version}\n{licence_line}\n\nlong description\n")
        if scripts:
            z.writestr(f"{dist}/entry_points.txt", f"[console_scripts]\n{scripts}\n")
    return buf.getvalue()


class World:
    """A fake registry.npmjs.org / pypi.org / files.pythonhosted.org."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.json: dict[str, object] = {}
        self.requests: list[httpx.Request] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        url = str(req.url)
        if url in self.files:
            return httpx.Response(200, content=self.files[url])
        if url in self.json:
            return httpx.Response(200, json=self.json[url])
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def write_lock(cat: Path, cid: str, eco: str, pkg: str, ver: str, files: dict) -> None:
    cat.mkdir(exist_ok=True)
    (cat / f"{cid}.lock").write_text(yaml.safe_dump(
        {"format": "selfmcp.lock/v1", "ecosystem": eco, "package": pkg, "version": ver,
         "resolved": True, "files": files}))


@pytest.fixture
def world(tmp_path: Path):
    w = World()
    cat = tmp_path / "catalog"
    root = npm_tgz("@acme/server-x", "1.0.0", "MIT", {"mcp-server-x": "dist/index.js"})
    dep = npm_tgz("tiny-dep", "2.0.0", "(MIT OR GPL-3.0)")
    pins = {"@acme/server-x": ("1.0.0", root), "tiny-dep": ("2.0.0", dep)}
    packages: dict[str, object] = {"": {"name": "selfmcp-catalog-lock"}}
    for name, (ver, data) in pins.items():
        url = f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{ver}.tgz"
        w.files[url] = data
        packages[f"node_modules/{name}"] = {"version": ver, "resolved": url,
                                            "integrity": sri(data)}
    write_lock(cat, "npmx", "npm", "@acme/server-x", "1.0.0", {
        "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": packages})})

    whl_any = wheel("mcp-server-y", "0.1.0", "License-Expression: Apache-2.0",
                    "mcp-server-y = y:main")
    whl_x86 = wheel("fastcore", "3.0.0", "Classifier: License :: OSI Approved :: MIT License")
    whl_arm = wheel("fastcore", "3.0.0", "Classifier: License :: OSI Approved :: MIT License")
    whl_win = wheel("fastcore", "3.0.0", "")
    files = {"mcp_server_y-0.1.0-py3-none-any.whl": whl_any,
             "fastcore-3.0.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl":
                 whl_x86,
             "fastcore-3.0.0-cp312-cp312-manylinux_2_17_aarch64.whl": whl_arm + b"\0",
             "fastcore-3.0.0-cp312-cp312-win_amd64.whl": whl_win + b"\0\0"}
    sha = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    for fname, data in files.items():
        w.files[f"https://files.pythonhosted.org/p/{fname}"] = data

    def urls(prefix: str) -> list[dict]:
        return [{"filename": f, "url": f"https://files.pythonhosted.org/p/{f}",
                 "digests": {"sha256": sha[f]}} for f in files if f.startswith(prefix)]

    w.json["https://pypi.org/pypi/mcp-server-y/0.1.0/json"] = {"urls": urls("mcp_server_y")}
    w.json["https://pypi.org/pypi/fastcore/3.0.0/json"] = {"urls": urls("fastcore")}
    req = ("# generated\nfastcore==3.0.0 \\\n" + "".join(
        f"    --hash=sha256:{sha[f]} \\\n" for f in files if f.startswith("fastcore"))
        + "    # via mcp-server-y\nmcp-server-y==0.1.0 \\\n"
        f"    --hash=sha256:{sha['mcp_server_y-0.1.0-py3-none-any.whl']}\n")
    write_lock(cat, "pyy", "pypi", "mcp-server-y", "0.1.0", {"requirements.txt": req})
    w.catalog = cat  # type: ignore[attr-defined]
    return w


def test_fetch_takes_only_locked_files_and_records_licences(world, tmp_path: Path):
    cache = tmp_path / "cache"
    idx = V.fetch(cache, client=world.client(), catalog=world.catalog)
    npm, py = idx["entries"]["npmx"], idx["entries"]["pyy"]
    assert npm["bin"] == {"mcp-server-x": "dist/index.js"}
    assert npm["licences"] == {"@acme/server-x@1.0.0": "MIT",
                               "tiny-dep@2.0.0": "(MIT OR GPL-3.0)"}
    assert sorted(npm["files"]) == ["@acme__server-x-1.0.0.tgz", "tiny-dep-2.0.0.tgz"]
    assert py["scripts"] == ["mcp-server-y"]
    assert len(py["files"]) == 3 and not any("win" in f for f in py["files"])
    assert py["licences"]["fastcore==3.0.0"] == "MIT"
    assert json.loads((cache / "index.json").read_text())["entries"].keys() == {"npmx", "pyy"}
    hosts = {r.url.host for r in world.requests}
    assert hosts <= {"registry.npmjs.org", "pypi.org", "files.pythonhosted.org"}
    n = len(world.requests)
    V.fetch(cache, client=world.client(), catalog=world.catalog)  # cached: metadata only
    assert all(r.url.host == "pypi.org" for r in world.requests[n:])


def test_tampered_file_is_refused(world, tmp_path: Path):
    url = next(u for u in world.files if u.endswith("tiny-dep-2.0.0.tgz"))
    world.files[url] = npm_tgz("tiny-dep", "2.0.0", "MIT")  # not what the lock pins
    with pytest.raises(V.VendorError, match="integrity"):
        V.fetch(tmp_path / "c", client=world.client(), catalog=world.catalog, only=["npmx"])


def test_unresolved_lock_is_refused(tmp_path: Path):
    cat = tmp_path / "cat"
    cat.mkdir()
    (cat / "a.lock").write_text(yaml.safe_dump({
        "format": "selfmcp.lock/v1", "ecosystem": "npm", "package": "a", "version": "1",
        "resolved": False, "files": {}}))
    with pytest.raises(V.VendorError, match="unresolved locks: a"):
        V.fetch(tmp_path / "c", client=httpx.Client(), catalog=cat)


@pytest.mark.parametrize(("lic", "root", "ok"), [
    ("MIT", True, True), ("Apache-2.0", True, True), ("(MIT OR GPL-3.0)", True, True),
    ("MIT AND BSD-3-Clause", True, True), ("MPL-2.0", True, False), ("", True, False),
    ("GPL-3.0", True, False), ("MPL-2.0", False, True), ("", False, False),
    ("AGPL-3.0", False, False), ("GPL-3.0-or-later", False, False),
    ("SSPL-1.0", False, False), ("LGPL-3.0", False, False), ("unknown", False, False),
    ("(MPL-2.0 OR GPL-3.0)", False, True), ("BSD-3-Clause", False, True),
    # ADR 0060: more permissive ids, free-text aliases (exact match only)
    ("Apache-2.0 AND CNRI-Python", False, True), ("MIT-CMU", False, True),
    ("3-Clause BSD License", False, True), ("BSD License", True, True),
    ("Some BSD License", False, False),
])
def test_licence_gate(lic: str, root: bool, ok: bool):
    if ok:
        V.check_licence("p", lic, root=root)
    else:
        with pytest.raises(V.VendorError):
            V.check_licence("p", lic, root=root)


def test_hand_reviewed_licence_replaces_the_metadata_only_for_that_name():
    V.check_licence("mcp-server-sqlite", "", root=True)  # README says MIT (REVIEWED)
    V.check_licence("pypdfium2", "BSD-3-Clause, Apache-2.0, dependency licenses", root=False)
    with pytest.raises(V.VendorError):
        V.check_licence("mcp-server-sqlite-fork", "", root=True)


def test_only_allowed_download_hosts():
    with pytest.raises(V.VendorError, match="refusing"):
        V._get(httpx.Client(), "https://evil.example/pkg.tgz")


@pytest.mark.parametrize(("name", "ok"), [
    ("a-1-py3-none-any.whl", True), ("a-1-cp312-cp312-manylinux2014_aarch64.whl", True),
    ("a-1-cp39-abi3-manylinux_2_17_x86_64.whl", True),
    ("a-1-cp313-cp313-manylinux_2_17_x86_64.whl", False),
    ("a-1-cp312-cp312-musllinux_1_1_x86_64.whl", False),
    ("a-1-cp312-cp312-macosx_11_0_arm64.whl", False), ("a-1.tar.gz", False),
])
def test_wheel_fits(name: str, ok: bool):
    assert V.wheel_fits(name) is ok


def test_publish_documents(world, tmp_path: Path):
    cache = tmp_path / "cache"
    V.fetch(cache, client=world.client(), catalog=world.catalog)
    sent: list[httpx.Request] = []

    def registry(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(409 if len(sent) == 1 else 201)

    res = V.publish(cache, npm="http://npm.test/", pypi="http://pypi.test/",
                    client=httpx.Client(transport=httpx.MockTransport(registry)))
    assert res == {"published": 4, "present": 1}
    puts = [r for r in sent if r.method == "PUT"]
    assert {r.url.raw_path for r in puts} == {b"/@acme%2Fserver-x", b"/tiny-dep"}
    doc = json.loads(next(r for r in puts if r.url.path == "/tiny-dep").content)
    meta = doc["versions"]["2.0.0"]
    assert "scripts" not in meta and meta["dist"]["integrity"].startswith("sha512-")
    data = base64.b64decode(doc["_attachments"]["tiny-dep-2.0.0.tgz"]["data"])
    assert V.integrity_ok(data, meta["dist"]["integrity"])
    posts = [r for r in sent if r.method == "POST"]
    assert len(posts) == 3 and all(b"file_upload" in r.content for r in posts)


def test_publish_needs_a_cache(tmp_path: Path):
    with pytest.raises(V.VendorError, match="nothing vendored"):
        V.publish(tmp_path)
