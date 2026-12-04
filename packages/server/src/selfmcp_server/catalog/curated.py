"""The shipped curated catalog: ``catalog/connectors/<id>.{yaml,lock,catalog.yaml}`` (PLAN M4;
ARCH §4.4a, §4.14; ADR 0050 #1, ADR 0052).

``FileCuratedCatalog`` loads and checks every entry. A bad entry is left out and named in
``problems`` (``check`` turns problems into a failing exit code, so CI and the release build
refuse a broken catalog). Checks per entry:

- the three files agree: file stem == manifest id == record id, ``source.lock`` names the
  sibling lock, the lock pins exactly ``source.identifier`` + ``source.version``;
- the record's effect per tool equals what the manifest's ``effects`` give that tool, and
  every manifest glob matches a listed tool (no silent extra powers);
- tags and summary words pass the shared template (``validate_curated_entry``);
- manifest title/description and every tool tag pass the poisoning scan;
- the ``server.json`` export round trip matches the record's ``server_json_lossless``
  (``source.lock`` has no ``server.json`` home and is not counted);
- ``strict`` (release builds): the lock is resolved and the record has ``reviewed_at``.

Trust is never read from these files: ``release_digests()`` feeds
``ReleaseDigests.catalog``/``catalog_manifests`` and ``derive_trust`` compares.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from selfmcp_core.connectors import ManifestInvalid, manifest_hash, parse_manifest, to_server_json
from selfmcp_core.connectors.manifest import Manifest
from selfmcp_core.contracts.curated import (
    CATALOG_ID_RE,
    CURATED_MIN,
    CuratedEntry,
    CuratedTool,
    validate_curated_entry,
)
from selfmcp_server.catalog.poisoning import scan_text

LOCK_FORMAT = "selfmcp.lock/v1"
LOCK_FILES: Mapping[str, frozenset[str]] = {
    # what ``InstallSpec.files`` accepts per ecosystem (orchestrator models)
    "npm": frozenset({"package.json", "package-lock.json"}),
    "pypi": frozenset({"requirements.txt"}),
}
EXPORT_NAMESPACE = "io.github.selfmcp-catalog"  # only to name entries without registry_name
NOT_IN_SERVER_JSON = frozenset({"source.lock"})
MAX_FILE_BYTES = 4 * 1024 * 1024


def default_root() -> Path:
    """``SELFMCP_CATALOG_DIR`` > ``/app/catalog`` (image) > the repo's ``catalog``."""
    env = os.environ.get("SELFMCP_CATALOG_DIR")
    if env:
        return Path(env)
    image = Path("/app/catalog")
    if (image / "connectors").is_dir():
        return image
    return Path(__file__).resolve().parents[5] / "catalog"


def sha256_pin(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ lock files


@dataclass(frozen=True)
class CatalogLock:
    ecosystem: Literal["npm", "pypi"]
    package: str
    version: str
    resolved: bool
    files: Mapping[str, str] = field(default_factory=dict, repr=False)
    # PyPI only: extra requirement lines for the resolver when the root's own ranges admit
    # a release that breaks it (e.g. ``mcp<2``); reviewed with the entry (ADR 0060)
    constraints: tuple[str, ...] = ()


def parse_lock(text: str) -> CatalogLock:
    data = yaml.safe_load(text)
    if not isinstance(data, Mapping) or data.get("format") != LOCK_FORMAT:
        raise ValueError(f"lock: format must be {LOCK_FORMAT}")
    unknown = set(data) - {"format", "ecosystem", "package", "version", "resolved", "files",
                           "constraints"}
    if unknown:
        raise ValueError(f"lock: unknown keys {sorted(unknown)}")
    eco = data.get("ecosystem")
    if eco not in ("npm", "pypi"):
        raise ValueError("lock: ecosystem must be npm or pypi")
    pkg, ver, resolved = data.get("package"), data.get("version"), data.get("resolved")
    if not isinstance(pkg, str) or not isinstance(ver, str) or not pkg or not ver:
        raise ValueError("lock: package and version are required strings")
    if not isinstance(resolved, bool):
        raise ValueError("lock: resolved must be true or false")
    files = data.get("files") or {}
    if not isinstance(files, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        raise ValueError("lock: files maps file names to text")
    eco_s = str(eco)
    if set(files) - LOCK_FILES[eco_s]:
        raise ValueError(f"lock: only {sorted(LOCK_FILES[eco_s])} for {eco_s}")
    cons = data.get("constraints") or []
    if not isinstance(cons, list) or not all(
            isinstance(c, str) and _CONSTRAINT.fullmatch(c) for c in cons):
        raise ValueError("lock: constraints are requirement lines like 'name<2'")
    if cons and eco_s != "pypi":
        raise ValueError("lock: constraints are for pypi locks only")
    if resolved:
        _check_resolved(eco_s, pkg, ver, files)
    elif files:
        raise ValueError("lock: an unresolved lock carries no files")
    return CatalogLock(eco, pkg, ver, resolved, dict(files),  # type: ignore[arg-type]
                       tuple(cons))


# a name and version ranges only: no URLs, markers, options or extra lines
_CONSTRAINT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\s*(?:(?:[<>=!~]=?|===)\s*[A-Za-z0-9.*+!]+"
                         r"\s*,?\s*)+")


NPM_REGISTRY = "https://registry.npmjs.org/"  # where every tarball of a curated lock comes from


def _pep503(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _check_resolved(eco: str, pkg: str, ver: str, files: Mapping[str, str]) -> None:
    """A resolved lock pins the whole tree by hash, not just the root package: every npm
    package has an integrity hash and a tarball on the public registry (no ``link``
    entries), and the PyPI root is pinned to exactly ``pkg==ver``."""
    if eco == "npm":
        raw = files.get("package-lock.json")
        if raw is None:
            raise ValueError("lock: resolved npm lock needs package-lock.json")
        lock = json.loads(raw)
        pkgs = lock.get("packages") if isinstance(lock, Mapping) else None
        if not isinstance(pkgs, Mapping) or lock.get("lockfileVersion") not in (2, 3):
            raise ValueError("lock: package-lock.json v2/v3 with packages")
        root = pkgs.get(f"node_modules/{pkg}")
        if not isinstance(root, Mapping) or root.get("version") != ver:
            raise ValueError(f"lock: package-lock.json does not pin {pkg}@{ver}")
        for name, p in pkgs.items():
            if not name:
                continue  # the lock's own root entry
            if not isinstance(p, Mapping):
                raise ValueError(f"lock: {name} is not an object")
            if p.get("link"):
                raise ValueError(f"lock: {name} is a link, not a registry package")
            if not p.get("integrity"):
                raise ValueError(f"lock: {name} has no integrity hash")
            res = p.get("resolved")
            if not isinstance(res, str) or not res.startswith(NPM_REGISTRY):
                raise ValueError(f"lock: {name} does not come from {NPM_REGISTRY}")
    else:
        req = files.get("requirements.txt", "")
        lines = [ln.strip() for ln in req.replace("\\\n", " ").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        want = f"{_pep503(pkg)}=={ver.lower()}"

        def pin_of(ln: str) -> str:  # "name==ver" token: before whitespace, ";" or "\\"
            tok = re.split(r"[\s;\\]", ln, maxsplit=1)[0]
            name, _, v = tok.partition("==")
            return f"{_pep503(name)}=={v.lower()}"

        if not any(pin_of(ln) == want for ln in lines):
            raise ValueError(f"lock: requirements.txt does not pin {pkg}=={ver}")
        bad = [ln.split()[0] for ln in lines if "--hash=sha256:" not in ln]
        if bad:
            raise ValueError(f"lock: {bad[0]} has no --hash")


# ------------------------------------------------------------------ one entry


@dataclass
class LoadedEntry:
    entry: CuratedEntry
    manifest: Manifest
    manifest_text: str
    lock: CatalogLock | None
    lost_in_server_json: tuple[str, ...] = ()


def _read(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{path.name}: larger than {MAX_FILE_BYTES} bytes")
    return path.read_text(encoding="utf-8")


def _tool(raw: Any) -> CuratedTool:
    if not isinstance(raw, Mapping):
        raise ValueError("tools: each item is a mapping")
    unknown = set(raw) - {"name", "effect", "tags_en", "tags_ru", "sensitive_output"}
    if unknown:
        raise ValueError(f"tools: unknown keys {sorted(unknown)}")
    if raw.get("effect") not in ("read", "write", "send"):
        raise ValueError(f"{raw.get('name')}: effect must be read, write or send")
    return CuratedTool(str(raw["name"]), raw["effect"], tuple(raw.get("tags_en") or ()),
                       tuple(raw.get("tags_ru") or ()), bool(raw.get("sensitive_output")))


def _export_loss(m: Manifest) -> tuple[str | None, tuple[str, ...]]:
    ns = None if m.registry_name else EXPORT_NAMESPACE
    x = to_server_json(m, namespace=ns)
    if x.status != "ok":
        return (x.reason or x.status, ())
    return (None, tuple(p for p in x.lost if p not in NOT_IN_SERVER_JSON))


def load_entry(conn_dir: Path, cid: str, *, strict: bool = False) -> tuple[LoadedEntry | None,
                                                                           list[str]]:
    """Load ``<cid>`` from ``conn_dir`` (= ``<root>/connectors``). (entry | None, problems)."""
    errs: list[str] = []
    if not CATALOG_ID_RE.fullmatch(cid):
        return None, [f"{cid}: not a catalog id"]
    try:
        mtext = _read(conn_dir / f"{cid}.yaml")
        m = parse_manifest(mtext)
        record = yaml.safe_load(_read(conn_dir / f"{cid}.catalog.yaml"))
    except FileNotFoundError as e:
        return None, [f"{cid}: missing {Path(str(e.filename)).name}"]
    except (ManifestInvalid, ValueError, yaml.YAMLError) as e:
        return None, [f"{cid}: {str(e)[:300]}"]
    if not isinstance(record, Mapping):
        return None, [f"{cid}: catalog record is not a mapping"]
    unknown = set(record) - {"id", "title", "reviewed_at", "server_json_lossless",
                             "summary_words", "tools", "upstream_registry_name"}
    if unknown:
        errs.append(f"{cid}: record has unknown keys {sorted(unknown)}")
    if m.id != cid or record.get("id") != cid:
        errs.append(f"{cid}: file name, manifest id and record id must be equal")
    if record.get("title") != m.title:
        errs.append(f"{cid}: record title differs from the manifest title")
    try:
        tools = tuple(_tool(t) for t in record.get("tools") or ())
    except (ValueError, KeyError) as e:
        return None, [*errs, f"{cid}: {e}"]

    kind = m.source.kind
    lock: CatalogLock | None = None
    lock_path: str | None = None
    if kind in ("npm", "pypi"):
        lock_path = f"connectors/{cid}.lock"
        src = m.source
        if getattr(src, "lock", None) != f"{cid}.lock":
            errs.append(f"{cid}: source.lock must be {cid}.lock")
        try:
            lock_bytes = (conn_dir / f"{cid}.lock").read_bytes()
            lock = parse_lock(lock_bytes.decode("utf-8"))
            pin = sha256_pin(lock_bytes)
        except FileNotFoundError:
            return None, [*errs, f"{cid}: missing {cid}.lock"]
        except ValueError as e:
            return None, [*errs, f"{cid}: {e}"]
        if (lock.ecosystem, lock.package, lock.version) != (
                kind, getattr(src, "identifier", None), getattr(src, "version", None)):
            errs.append(f"{cid}: lock does not pin the manifest's package and version")
        if strict and not lock.resolved:
            errs.append(f"{cid}: lock is not resolved (release builds need the full tree)")
    elif kind == "oci":
        digest = getattr(m.source, "digest", None)
        if not digest:
            errs.append(f"{cid}: curated oci entries are pinned by digest")
        pin = digest or ""
    elif kind == "remote":
        pin = sha256_pin(str(getattr(m.source, "url", "")).encode())
    else:
        pin = ""

    entry = CuratedEntry(
        id=cid, title=m.title, source_kind=kind, manifest_path=f"connectors/{cid}.yaml",
        manifest_hash=manifest_hash(m), artifact_pin=pin, tools=tools,
        summary_words=tuple(str(w) for w in record.get("summary_words") or ()),
        lock_path=lock_path, reviewed_at=str(record.get("reviewed_at") or ""),
        server_json_lossless=bool(record.get("server_json_lossless")),
        upstream_registry_name=record.get("upstream_registry_name") or m.registry_name)
    errs += [f"{cid}: {p}" for p in validate_curated_entry(entry)]

    # effects: the record is what the review screen shows; the manifest is what runs
    names = [t.name for t in tools]
    for t in tools:
        if m.effects.of(t.name) != t.effect:
            errs.append(f"{cid}: {t.name}: record says {t.effect}, "
                        f"manifest gives {m.effects.of(t.name)}")
        hint = m.tool_hints.get(t.name)
        if bool(hint and hint.sensitive_output) != t.sensitive_output:
            errs.append(f"{cid}: {t.name}: sensitive_output differs from the manifest hint")
    from fnmatch import fnmatchcase
    for eff in ("read", "write", "send"):
        for g in getattr(m.effects, eff):
            if not any(fnmatchcase(n, g) for n in names):
                errs.append(f"{cid}: effects.{eff} {g!r} matches no listed tool")
    for tool in m.tool_hints:
        if tool not in names:
            errs.append(f"{cid}: tool_hints.{tool} is not a listed tool")

    # poisoning: our own text is scanned like anyone's (a review slip must not ship)
    texts = [("title", m.title), ("description", m.description)]
    texts += [(f"{t.name}.tags", " / ".join(t.tags_en + t.tags_ru)) for t in tools]
    for where, txt in texts:
        hits = scan_text(txt, where)
        if hits:
            errs.append(f"{cid}: poisoning scan: {sorted({h.rule for h in hits})} in {where}")

    reason, lost = _export_loss(m)
    if reason is not None:
        errs.append(f"{cid}: server.json export failed: {reason}")
    elif (not lost) != entry.server_json_lossless:
        errs.append(f"{cid}: server_json_lossless is {entry.server_json_lossless} but the "
                    f"round trip loses {list(lost) or 'nothing'}")
    if strict and not entry.reviewed_at:
        errs.append(f"{cid}: not reviewed against the pinned artifact (reviewed_at empty)")
    return LoadedEntry(entry, m, mtext, lock, lost), errs


# ------------------------------------------------------------------ the catalog


class FileCuratedCatalog:
    """``contracts.curated.CuratedCatalog`` over ``<root>/connectors``. Loaded once; the
    shipped catalog does not change while the app runs."""

    def __init__(self, root: Path | None = None, *, strict: bool = False) -> None:
        self.root = root or default_root()
        self.strict = strict
        self._entries: dict[str, LoadedEntry] = {}
        self.problems: list[str] = []
        conn = self.root / "connectors"
        stems = sorted(p.name.removesuffix(".yaml") for p in conn.glob("*.yaml")
                       if not p.name.endswith(".catalog.yaml")) if conn.is_dir() else []
        for cid in stems:
            loaded, errs = load_entry(conn, cid, strict=strict)
            if errs or loaded is None:
                self.problems += errs or [f"{cid}: not loaded"]
                continue
            self._entries[cid] = loaded
        orphans = {p.name.split(".")[0] for p in conn.glob("*.catalog.yaml")} - set(stems) \
            if conn.is_dir() else set()
        self.problems += [f"{o}: record without a manifest" for o in sorted(orphans)]
        if len(self._entries) < CURATED_MIN:
            self.problems.append(f"{len(self._entries)} valid entries, need {CURATED_MIN}")

    # ---- CuratedCatalog
    def ids(self) -> Sequence[str]:
        return sorted(self._entries)

    def get(self, catalog_id: str) -> CuratedEntry | None:
        e = self._entries.get(catalog_id)
        return e.entry if e else None

    def manifest_text(self, catalog_id: str) -> str:
        return self._entries[catalog_id].manifest_text

    def release_digests(self) -> tuple[Mapping[str, str], Mapping[str, str]]:
        return ({k: e.entry.artifact_pin for k, e in self._entries.items()},
                {k: e.entry.manifest_hash for k, e in self._entries.items()})

    # ---- extras
    def loaded(self, catalog_id: str) -> LoadedEntry | None:
        return self._entries.get(catalog_id)

    def manifest(self, catalog_id: str) -> Manifest:
        return self._entries[catalog_id].manifest

    def install_files(self, catalog_id: str) -> dict[str, str]:
        """``InstallSpec.files`` for this entry ({} while the lock is unresolved)."""
        lock = self._entries[catalog_id].lock
        return dict(lock.files) if lock is not None else {}

    def origin_path(self, catalog_id: str) -> str:
        """The path ``derive_trust`` accepts for curated (``/app/catalog/connectors/…``)."""
        from selfmcp_core.connectors.trust import CATALOG_ROOT

        return f"{CATALOG_ROOT}/{catalog_id}.yaml"

    def release_json(self) -> dict[str, Any]:
        """The ``catalog``/``catalog_manifests`` tables of the release digest file."""
        pins, hashes = self.release_digests()
        return {"catalog": dict(pins), "catalog_manifests": dict(hashes)}

    def summary(self) -> dict[str, Any]:
        return {"entries": len(self._entries), "problems": list(self.problems),
                "unresolved_locks": sorted(k for k, e in self._entries.items()
                                           if e.lock is not None and not e.lock.resolved),
                "unreviewed": sorted(k for k, e in self._entries.items()
                                     if not e.entry.reviewed_at),
                "server_json_lossy": {k: list(e.lost_in_server_json)
                                      for k, e in self._entries.items()
                                      if e.lost_in_server_json}}


# ------------------------------------------------------------------ resolving locks

Runner = Callable[[list[str], Path], None]  # argv, cwd; raises on failure


def _run(argv: list[str], cwd: Path) -> None:
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True, timeout=600)  # noqa: S603


def resolve_lock(lock_path: Path, *, run: Runner = _run) -> CatalogLock:
    """Fill an unresolved lock with the full tree (npm ``package-lock.json`` without running
    install scripts, or ``requirements.txt`` with hashes). Owner-run: needs the public
    registries (never in tests or CI; tests pass a fake ``run``)."""
    text = lock_path.read_text(encoding="utf-8")
    lock = parse_lock(text)
    header = "".join(ln + "\n" for ln in text.splitlines() if ln.startswith("#"))
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        if lock.ecosystem == "npm":
            pkg_json = json.dumps({"name": "selfmcp-catalog-lock", "private": True,
                                   "dependencies": {lock.package: lock.version}}, indent=2)
            (work / "package.json").write_text(pkg_json + "\n")
            run([shutil.which("npm") or "npm", "install", "--package-lock-only",
                 "--ignore-scripts", "--no-audit", "--no-fund"], work)
            files = {"package.json": pkg_json + "\n",
                     "package-lock.json": (work / "package-lock.json").read_text()}
        else:
            (work / "requirements.in").write_text(
                "".join(f"{r}\n" for r in (f"{lock.package}=={lock.version}",
                                           *lock.constraints)))
            # resolve for the runner (CPython 3.12 on Linux), not for the owner's host
            run([shutil.which("uv") or "uv", "pip", "compile", "--generate-hashes",
                 "--no-header", "--python-version", "3.12", "--python-platform",
                 "x86_64-manylinux_2_28", "requirements.in", "-o", "requirements.txt"], work)
            files = {"requirements.txt": (work / "requirements.txt").read_text()}
    data: dict[str, Any] = {"format": LOCK_FORMAT, "ecosystem": lock.ecosystem,
                            "package": lock.package, "version": lock.version}
    if lock.constraints:
        data["constraints"] = list(lock.constraints)
    data.update(resolved=True, files=files)
    new_text = header.replace("Unresolved lock stub: the exact package pin without the "
                              "dependency tree.", "Resolved lock: the full tree, pinned by "
                              "hash.") + yaml.safe_dump(data, sort_keys=False, width=100)
    resolved = parse_lock(new_text)  # refuse to write a lock that does not check
    lock_path.write_text(new_text, encoding="utf-8")
    return resolved


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m selfmcp_server.catalog.curated")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="load and check every entry (offline)")
    c.add_argument("--root", type=Path, default=None)
    c.add_argument("--strict", action="store_true", help="release rules")
    c.add_argument("--digests", type=Path, help="write the release digest tables here "
                   "(implies --strict; nothing is written while any problem is left)")
    r = sub.add_parser("resolve", help="resolve unresolved locks (owner-run, network)")
    r.add_argument("--root", type=Path, default=None)
    r.add_argument("ids", nargs="*")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        # release digests grant trust ``curated``: only for resolved, reviewed entries
        cat = FileCuratedCatalog(a.root, strict=a.strict or a.digests is not None)
        print(json.dumps(cat.summary(), indent=1, ensure_ascii=False))
        if cat.problems:
            return 1
        if a.digests:
            a.digests.write_text(json.dumps(cat.release_json(), indent=1, sort_keys=True))
        return 0
    root = (a.root or default_root()) / "connectors"
    for p in sorted(root.glob("*.lock")):
        if a.ids and p.stem not in a.ids:
            continue
        if parse_lock(p.read_text(encoding="utf-8")).resolved:
            continue
        resolve_lock(p)
        print(f"resolved {p.stem}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
