"""``ScaffoldManager``: the ``contracts.scaffold.ScaffoldService`` implementation
(ARCH §4.14 items 3-4; ADR 0020 #15/#36/#38, ADR 0050 #11, ADR 0057).

Flow of an AI-written connector:
``connectors_scaffold`` -> ``connectors_write_file``* -> ``connectors_test`` (sandbox, no
network, 10 runs/h per connection) -> ``connectors_install`` (send effect: the gateway makes
it an outbox draft; once that draft is approved, ``install`` freezes the current commit as
a tarball under the sources dir and files an install **review** with the full diff since
the last approved version, the manifest, effects and egress) -> the owner approves the
review with the ``connector.install`` factor -> the registry installs it with origin ``ai``
(trust ``ai``) or files an update proposal when it is already installed.

``selfmcp connector push <dir>`` lands in the same review queue with origin ``upload``
(trust ``user``); install scripts stay visible on its review.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import yaml

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import ApprovalError
from selfmcp_core.contracts.inbox import InboxItem
from selfmcp_core.contracts.scaffold import (
    PUSH_MAX_BYTES,
    SCAFFOLD_LANGUAGES,
    TEST_MEMORY_MB,
    TEST_RUNS_PER_HOUR,
    TEST_TIMEOUT_S,
    ScaffoldLanguage,
    ScaffoldProject,
    ScaffoldRefused,
    ScaffoldSandbox,
    ScaffoldTestRun,
    WriteResult,
    check_package_json,
    check_scaffold_name,
)
from selfmcp_core.scrub import default_scrubber
from selfmcp_server.connectors.scaffold.projects import (
    MANIFEST,
    ProjectFiles,
    Templates,
    check_manifest_text,
    check_requirements_text,
    check_tarball,
    render_template,
)
from selfmcp_server.connectors.scaffold.store import ProjectRec, ScaffoldStore

log = logging.getLogger(__name__)

LOG_MAX = 20_000
DIFF_MAX = 200_000
# Core words; first-party connector ids are read from the bundled connectors folder (core
# names no service, ADR 0020 #1).
RESERVED_NAMES = frozenset({"selfmcp", "core", "builtin", "events"})


def bundled_ids(root: Path | None = None) -> frozenset[str]:
    """Ids of the first-party connectors shipped with SelfMCP (one folder each, with a
    ``selfmcp.connector.yaml``): ``SELFMCP_CONNECTORS_DIR`` > ``/app/connectors`` > repo."""
    if root is None:
        env = os.environ.get("SELFMCP_CONNECTORS_DIR")
        image = Path("/app/connectors")
        root = (Path(env) if env else image if image.is_dir()
                else Path(__file__).resolve().parents[6] / "connectors")
    if not root.is_dir():
        return frozenset()
    return frozenset(p.parent.name for p in root.glob("*/selfmcp.connector.yaml")
                     if not p.parent.name.startswith("_"))
ReviewKind = Literal["ai", "user"]
CONNECTOR_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")


@dataclass
class Review:
    id: str
    kind: ReviewKind
    connector_id: str
    sha256: str  # tarball = the pin of the local source
    source_path: str  # relative to the sources dir (without .tar.gz)
    manifest: dict[str, Any]
    created_at: str
    diff: str = ""
    head_sha: str | None = None  # ai: the project commit frozen here
    base_sha: str | None = None  # ai: last approved commit (None = first version)
    files: list[str] = field(default_factory=list)
    status: Literal["pending", "installed", "proposed", "rejected"] = "pending"
    connection_id: str | None = None
    result: dict[str, Any] = field(default_factory=dict)
    # the owner's explicit choice on approval: take the manifest's declared effects
    # (otherwise every tool of an `ai`/`user` connector stays `send`, ARCH §4.4a)
    accept_effects: bool = False

    def summary(self) -> dict[str, Any]:
        """What the owner reads before approving (also the Inbox body, scrubbed)."""
        m = self.manifest
        src = m.get("source") or {}
        return {"review_id": self.id, "kind": self.kind, "trust": self.kind,
                "connector": self.connector_id, "sha256": self.sha256,
                "head_sha": self.head_sha, "base_sha": self.base_sha,
                "effects": m.get("effects") or {}, "egress": m.get("network") or {},
                "build": src.get("build"), "install_scripts": bool(src.get("install_scripts")),
                "files": self.files[:200], "status": self.status,
                "accept_effects": self.accept_effects}


class ReviewStore:
    """One JSON file per review under ``<data>/connectors/scaffold-reviews`` (server data)."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, rid: str) -> Path:
        if not (rid.startswith("sr_") and rid[3:].isalnum() and len(rid) <= 40):
            raise ScaffoldRefused("not_found", rid[:40])
        return self.root / f"{rid}.json"

    def put(self, r: Review) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._path(r.id).with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(r), sort_keys=True), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self._path(r.id))

    def get(self, rid: str) -> Review | None:
        p = self._path(rid)
        if not p.is_file():
            return None
        return Review(**json.loads(p.read_text(encoding="utf-8")))

    def all(self) -> list[Review]:
        if not self.root.is_dir():
            return []
        out = [Review(**json.loads(p.read_text(encoding="utf-8")))
               for p in sorted(self.root.glob("sr_*.json"))]
        return sorted(out, key=lambda r: r.created_at)


InstallFn = Callable[[Review, Mapping[str, Any]], Awaitable[dict[str, Any]]]


class ScaffoldManager:
    def __init__(self, *, root: Path, sources_dir: Path, reviews_dir: Path,
                 templates: Templates, store: ScaffoldStore, sandbox: ScaffoldSandbox,
                 clock: Clock = system_clock, inbox: Any = None, approvals: Any = None,
                 installer: InstallFn | None = None, git_bin: str = "git",
                 allow_unverified_approve: bool = False,
                 taken: Callable[[str], Awaitable[bool]] | None = None) -> None:
        self.root = root
        self.sources_dir = sources_dir
        self.reviews = ReviewStore(reviews_dir)
        self.templates = templates
        self.store = store
        self.sandbox = sandbox
        self.clock = clock
        self.inbox = inbox
        self.approvals = approvals
        self.installer = installer
        self.git_bin = git_bin
        self.allow_unverified_approve = allow_unverified_approve
        self.taken = taken  # installed connector ids and curated catalog ids
        self._locks: dict[str, asyncio.Lock] = {}
        self._test_lock = asyncio.Lock()  # the quota check and the run start are one step

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    def _files(self, name: str) -> ProjectFiles:
        return ProjectFiles(self.root, name, git_bin=self.git_bin)

    async def _rec(self, name: str) -> ProjectRec:
        check_scaffold_name(name)
        rec = await self.store.get(name)
        if rec is None or not self._files(name).exists():
            raise ScaffoldRefused("not_found", name)
        return rec

    @staticmethod
    def _project(rec: ProjectRec) -> ScaffoldProject:
        return ScaffoldProject(rec.name, rec.language,  # type: ignore[arg-type]
                               rec.head_sha or "", rec.approved_sha, rec.created_at,
                               rec.principal_id)

    async def get(self, name: str) -> ScaffoldProject:
        return self._project(await self._rec(name))

    async def projects(self) -> list[ScaffoldProject]:
        return [self._project(r) for r in await self.store.all()]

    # ------------------------------------------------------------------ the four tools
    async def scaffold(self, name: str, language: ScaffoldLanguage, purpose: str, *,
                       principal_id: str, connection_id: str | None) -> ScaffoldProject:
        check_scaffold_name(name)
        if name in RESERVED_NAMES or name in bundled_ids():
            raise ScaffoldRefused("bad_name", f"{name} is reserved")
        if self.taken is not None and await self.taken(name):
            # an install review onto an existing id would become an update proposal that
            # keeps the old (higher) trust: refused up front (ADR 0057 #1)
            raise ScaffoldRefused("exists", f"{name} is an installed or curated connector")
        if language not in SCAFFOLD_LANGUAGES:
            raise ScaffoldRefused("bad_language", str(language)[:20])
        async with self._lock(name):
            files = self._files(name)
            if await self.store.get(name) is not None or files.dir.exists():
                raise ScaffoldRefused("exists", name)
            tmp = self.root / f".tmp-{name}-{secrets.token_hex(4)}"
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                await asyncio.to_thread(render_template, self.templates, language, name,
                                        purpose, tmp)
                tmp.rename(files.dir)
            finally:
                if tmp.exists():
                    shutil.rmtree(tmp, ignore_errors=True)
            head = await files.init(f"scaffold {name} from the {language} template")
            rec = ProjectRec(name, language, purpose[:200], principal_id,
                             _uuid(connection_id), head, None, None, self.clock.now())
            if not await self.store.add(rec):
                raise ScaffoldRefused("exists", name)
            return self._project(rec)

    async def write_file(self, name: str, path: str, content: str, *,
                         principal_id: str) -> WriteResult:
        await self._rec(name)
        async with self._lock(name):
            files = self._files(name)
            sha, size = await files.write(path, content)
            await self.store.set_head(name, sha)
            return WriteResult(name, files.check_path(path), sha, size)

    async def test(self, name: str, *, connection_id: str | None) -> ScaffoldTestRun:
        rec = await self._rec(name)
        conn = _uuid(connection_id)
        now = self.clock.now()
        async with self._test_lock:  # in-process; the store serialises across processes
            run_id, used = await self.store.start_run_within(
                name, conn, now, now - timedelta(hours=1), TEST_RUNS_PER_HOUR)
            if run_id is None:
                return ScaffoldTestRun(name, "quota", f"test quota reached "
                                       f"({TEST_RUNS_PER_HOUR} runs per hour); try later",
                                       0, 0)
        t0 = time.monotonic()
        try:
            status, log_text, ms = await self.sandbox.run(
                str(self._files(name).dir), rec.language,  # type: ignore[arg-type]
                timeout_s=TEST_TIMEOUT_S, memory_mb=TEST_MEMORY_MB)
        except Exception:
            log.exception("scaffold test run failed", extra={"fields": {"name": name}})
            status, log_text, ms = "error", "the test sandbox is not available", \
                int((time.monotonic() - t0) * 1000)
        await self.store.finish_run(run_id, status, ms)
        text = default_scrubber.scrub(log_text)[-LOG_MAX:]
        return ScaffoldTestRun(name, status, text, ms, TEST_RUNS_PER_HOUR - used - 1)

    async def install(self, name: str, *, principal_id: str,
                      connection_id: str | None) -> str:
        """Called only after the owner approved the ``connectors_install`` draft. Freezes
        the head commit and files the install review; returns the review id."""
        rec = await self._rec(name)
        async with self._lock(name):
            files = self._files(name)
            head = await files.git.head()
            assert head
            manifest = files.manifest()
            check_manifest_text(yaml.safe_dump(manifest))
            if manifest.get("id") != name:
                raise ScaffoldRefused("bad_manifest", "manifest id must equal the project name")
            pkg = files.dir / "package.json"
            if pkg.is_file():
                check_package_json(pkg.read_text(encoding="utf-8"))
            req = files.dir / "requirements.txt"
            if req.is_file():
                check_requirements_text(req.read_text(encoding="utf-8"))
            data = await asyncio.to_thread(files.tarball)
            diff = await files.diff_since(rec.approved_sha)
            sha = hashlib.sha256(data).hexdigest()
            rel = f"ai/{name}-{sha[:12]}"
            await asyncio.to_thread(self._save_source, rel, data)
            src = dict(manifest.get("source") or {})
            src.update({"kind": "local", "path": rel, "sha256": sha})
            src.pop("install_scripts", None)
            manifest["source"] = src
            review = Review(id="sr_" + secrets.token_hex(8), kind="ai", connector_id=name,
                            sha256=sha, source_path=rel, manifest=manifest,
                            created_at=self.clock.now().isoformat(),
                            diff=_cap(diff, DIFF_MAX), head_sha=head, base_sha=rec.approved_sha,
                            files=sorted(files.files()), connection_id=connection_id)
            self.reviews.put(review)
        await self._notify(review)
        return review.id

    async def push(self, tarball: bytes, *, principal_id: str) -> str:
        members = check_tarball(tarball, max_bytes=PUSH_MAX_BYTES)
        raw = members.get(MANIFEST)
        if raw is None:
            raise ScaffoldRefused("bad_manifest", f"{MANIFEST} missing at the folder root")
        try:
            manifest = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            raise ScaffoldRefused("bad_manifest", "not YAML") from None
        if not isinstance(manifest, dict) or not isinstance(manifest.get("id"), str):
            raise ScaffoldRefused("bad_manifest", "manifest needs an id")
        cid = str(manifest["id"])
        if not _connector_id_ok(cid):
            raise ScaffoldRefused("bad_manifest", "connector id must be [a-z][a-z0-9-]{0,39}")
        src = dict(manifest.get("source") or {})
        sha = hashlib.sha256(tarball).hexdigest()
        rel = f"user/{cid}-{sha[:12]}"
        await asyncio.to_thread(self._save_source, rel, tarball)
        src.update({"kind": "local", "path": rel, "sha256": sha})
        src.setdefault("build", "python")
        manifest["source"] = src
        review = Review(id="sr_" + secrets.token_hex(8), kind="user", connector_id=cid,
                        sha256=sha, source_path=rel, manifest=manifest,
                        created_at=self.clock.now().isoformat(), files=sorted(members))
        self.reviews.put(review)
        await self._notify(review)
        return review.id

    # ------------------------------------------------------------------ reviews
    def review(self, review_id: str) -> Review:
        r = self.reviews.get(review_id)
        if r is None:
            raise ScaffoldRefused("not_found", review_id[:40])
        return r

    def pending(self) -> list[Review]:
        return [r for r in self.reviews.all() if r.status == "pending"]

    async def approve(self, review_id: str, token: Any = None, *,
                      accept_effects: bool = False) -> Review:
        """Owner approval of an install review. Needs an ``ApprovalToken`` for
        ``("connector.install", review_id)``; factor-free only in dev/test profiles.
        ``accept_effects`` is a separate, explicit owner choice (default: every tool stays
        ``send``); it is recorded on the review."""
        r = self.review(review_id)
        if r.status != "pending":
            raise ScaffoldRefused("not_pending", r.status)
        if self.installer is None:
            raise ScaffoldRefused("unavailable", "the connectors module is not active")
        await self._consume(token, "connector.install", review_id)
        r.accept_effects = bool(accept_effects)
        result = await self.installer(r, r.manifest)
        r.status = "proposed" if result.get("update_id") else "installed"
        r.result = result
        self.reviews.put(r)
        if r.kind == "ai" and r.head_sha:
            await self.store.set_approved(r.connector_id, r.head_sha, r.connector_id)
        await self._resolve_inbox(r, "answered")
        return r

    async def reject(self, review_id: str) -> Review:
        r = self.review(review_id)
        if r.status == "pending":
            r.status = "rejected"
            self.reviews.put(r)
            await self._resolve_inbox(r, "declined")
        return r

    async def _consume(self, token: Any, action: str, target: str) -> None:
        if token is None:
            if self.allow_unverified_approve:
                return
            raise ScaffoldRefused("approval_required", action)
        if self.approvals is None:
            raise ScaffoldRefused("approval_required", "approvals are not available")
        try:
            await self.approvals.consume(token, action, target)
        except ApprovalError as e:
            raise ScaffoldRefused("approval_invalid", getattr(e, "code", "invalid")) from None

    # ------------------------------------------------------------------ helpers
    def _save_source(self, rel: str, data: bytes) -> None:
        path = self.sources_dir / f"{rel}.tar.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)

    async def _notify(self, r: Review) -> None:
        if self.inbox is None:
            return
        now = self.clock.now()
        body = {k: v for k, v in r.summary().items() if k != "files"}
        body["files"] = len(r.files)
        try:
            await self.inbox.add(InboxItem(
                id="n_" + secrets.token_hex(8), kind="notice", topic="scaffold.install",
                status="pending", created_at=now, expires_at=now + timedelta(days=7),
                connection_id=_uuid(r.connection_id), body=body,
                dedupe_key=f"scaffold.install:{r.connector_id}:{r.sha256}"))
        except Exception:  # the review exists either way; the panel lists it
            log.warning("scaffold inbox notice failed", exc_info=True)

    async def _resolve_inbox(self, r: Review, status: str) -> None:
        if self.inbox is None:
            return
        with contextlib.suppress(Exception):
            for item in await self.inbox.list(status="pending", kinds=["notice"]):
                if item.topic == "scaffold.install" and \
                        item.body.get("review_id") == r.id:
                    await self.inbox.resolve(item.id, status, via="scaffold")


def _cap(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n] + f"\n... ({len(text) - n} more bytes)\n"


def _uuid(v: str | uuid.UUID | None) -> uuid.UUID | None:
    if v is None or isinstance(v, uuid.UUID):
        return v
    try:
        return uuid.UUID(str(v))
    except ValueError:
        return None


def _connector_id_ok(v: str) -> bool:
    return CONNECTOR_ID_RE.fullmatch(v) is not None
