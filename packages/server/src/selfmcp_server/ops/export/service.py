"""``selfmcp export`` / ``selfmcp import``: move one server's data to a fresh install of
any mode (ARCH §14.3, §1.3; ADR 0074 #5, ADR 0075).

Export reads the database as its owner (vaultd's tables included, ciphertext only), the
notes repository (``git bundle``, history included) and the data-dir sections, and
writes one encrypted file. Import checks the target is fresh, extracts into a staging
folder with every hash checked, moves whatever the target already had aside (never
deletes it), places the files and loads the tables, all in ``RESTORE_ORDER``.
Devices move; tokens, sessions, OAuth clients and client connections never do.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Literal

import psycopg

from selfmcp_core import __version__
from selfmcp_core.contracts.backups import RESTORE_ORDER, RestoreStep, check_restore_order
from selfmcp_core.contracts.bundle import (
    EXPORT_TABLES,
    MAX_MEMBER_BYTES,
    MAX_MEMBERS,
    PASSWORD_KDF,
    SECTION_PATHS,
    BundleError,
    ExportManifest,
    ManifestEntry,
    Section,
    can_import,
    check_member,
)
from selfmcp_core.settings import Settings
from selfmcp_server.ops.export import archive, dbcopy

MANIFEST_NAME = "manifest.json"
# The app's own key files (``<data_dir>/secrets``): outbox drafts, saved files, connector
# config and the call-log HMAC are sealed or keyed by them (ADR 0075 #3).
APP_KEY_FILES: tuple[str, ...] = ("server.key", "outbox.key", "files.key", "calllog.key")
ASIDE_DIR = "import-aside"  # <data_dir>/import-aside/<stamp>/: what the target had
TMP_DIR = "tmp"  # never backed up (contracts.backups.NEVER_BACKED_UP)
# data-dir folder of each directory section
DIR_SECTIONS: dict[Section, str] = {
    "skills": "skills", "profile": "profile", "vault": "vault",
    "connector_sources": "connectors/sources", "connector_volumes": "connectors/volumes",
    "outbox_sent": "outbox/sent",
}


@dataclass
class ExportResult:
    path: Path
    size: int
    migration_head: str
    tables: dict[str, int]
    device_count: int
    sections: list[str]
    password_slot: bool
    server_key: Literal["wrapped", "absent"]

    def summary(self) -> dict[str, Any]:
        return {"file": str(self.path), "bytes": self.size, "migration_head": self.migration_head,
                "devices": self.device_count, "rows": sum(self.tables.values()),
                "sections": self.sections, "password_slot": self.password_slot,
                "server_key": self.server_key}


@dataclass
class ImportResult:
    source_mode: str
    source_version: str
    migration_head: str
    tables: dict[str, int]
    aside: Path | None
    steps: list[RestoreStep] = field(default_factory=list)
    remaining: list[RestoreStep] = field(default_factory=list)
    server_key: Literal["placed", "absent"] = "absent"
    drafts_closed: list[str] = field(default_factory=list)
    statistics: bool | None = None

    def summary(self) -> dict[str, Any]:
        return {"from_mode": self.source_mode, "from_version": self.source_version,
                "migration_head": self.migration_head, "rows": sum(self.tables.values()),
                "devices": self.tables.get("device", 0),
                "moved_aside": str(self.aside) if self.aside else None,
                "done": list(self.steps), "next": list(self.remaining),
                "server_key": self.server_key, "drafts_closed": list(self.drafts_closed),
                "statistics": self.statistics}


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    res = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}",  # noqa: S603, S607
                          "-c", f"safe.directory={repo}", *args], cwd=repo, env=env,
                         capture_output=True, text=True, check=False, timeout=600)
    if res.returncode != 0:
        raise BundleError(f"git {args[0]} failed: {res.stderr.strip()[:300]}")
    return res.stdout


def notes_dir(settings: Settings) -> Path:
    from selfmcp_server.modules.notes.settings import NotesSettings

    return NotesSettings().dir or settings.notes_dir


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def _walk(root: Path) -> Iterator[Path]:
    """Regular files and folders under ``root``, sorted; links and devices are skipped."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        d = Path(dirpath)
        for name in [*dirnames, *sorted(filenames)]:
            p = d / name
            if p.is_symlink():
                continue
            if p.is_dir() or p.is_file():
                yield p


@dataclass(frozen=True)
class _Member:
    name: str  # archive name
    src: Path
    section: Section
    is_dir: bool = False


def _vault_row(conn: psycopg.Connection[Any]) -> tuple[Any, ...] | None:
    row = conn.execute("SELECT kdf_params, wrapped_vk, wrapped_vk_recovery FROM vault_meta "
                       "WHERE wrapped_vk IS NOT NULL LIMIT 1").fetchone()
    return tuple(row) if row is not None else None


def _verify_vault_secrets(conn: psycopg.Connection[Any], phrase: str,
                          password: str | None) -> None:
    """When the vault is initialised, the phrase (and the password, if given) must open
    it: an archive sealed with a mistyped phrase could never be opened again. A vault
    without a phrase wrap needs the password, which is then checked (ADR 0080 #5)."""
    from selfmcp_vaultd import crypto as vcrypto

    archive.phrase_entropy(phrase)  # at least a valid 24-word phrase
    row = _vault_row(conn)
    if row is None:
        return
    kdf, wrapped_vk, wrapped_rec = row
    if wrapped_rec is None and password is None:
        raise archive.WrongKey("this server's vault has no recovery-phrase wrap, so the "
                               "phrase cannot be checked; export with --with-password "
                               "(the vault password opens the archive too)")
    try:
        if wrapped_rec is not None:
            vcrypto.open_(vcrypto.recovery_key(phrase), bytes(wrapped_rec), b"vk|recovery")
        if password is not None:
            from selfmcp_core.contracts.approvals import b64url_decode

            kek = vcrypto.password_kek(password, b64url_decode(kdf["salt"]),
                                       vcrypto.KdfParams.from_json(kdf))
            vcrypto.open_(kek, bytes(wrapped_vk), b"vk|password")
    except vcrypto.CryptoError as e:
        raise archive.WrongKey("that recovery phrase or vault password does not open "
                               "this server's vault") from e


def _fresh_wrapped_keys(settings: Settings) -> bytes:
    """The wrapped key set of a server with a vault, refused when missing or stale (a key
    made after the last wrap would be lost on the new server)."""
    from selfmcp_server.ops.backup import keys

    path = settings.secrets_dir / keys.WRAPPED
    if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
        raise BundleError("this server has a vault but no wrapped server keys; unlock the "
                          "vault and run `selfmcp backup wrap-keys`, then stop the stack "
                          "and export again")
    if not keys.key_set_state(settings.secrets_dir)["fresh"]:
        raise BundleError("the wrapped server keys are older than the key files; unlock "
                          "the vault and run `selfmcp backup wrap-keys`, then stop the "
                          "stack and export again")
    return path.read_bytes()


def _statistics_choice(data: Path) -> bool | None:
    from selfmcp_server.modules.telemetry import wizard_choice

    return wizard_choice(data)


def export_archive(settings: Settings, out: Path, *, phrase: str, password: str | None = None,
                   conninfo: str | None = None,
                   password_kdf: dict[str, Any] | None = None,
                   check_vault: bool = True) -> ExportResult:
    """Write the encrypted archive to ``out`` (0600; written beside it, then renamed)."""
    data = settings.data_dir
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    staging = data / TMP_DIR / f"export-{stamp}-{os.getpid()}"
    # plain copies of the database and keys sit here until the archive is sealed:
    # owner-only folder (0700) and files (0600), whatever the umask (ADR 0084)
    dbcopy.private_dir(staging)
    try:
        with psycopg.connect(conninfo or settings.libpq_conninfo()) as conn:
            conn.read_only = True  # one snapshot for every table (REPEATABLE READ)
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            if check_vault:
                _verify_vault_secrets(conn, phrase, password)
            has_vault = _vault_row(conn) is not None
            with conn.transaction():
                head = dbcopy.current_head(conn)
                (staging / "db").mkdir()
                with dbcopy.open_private(staging / "db" / "data.dump") as fh:
                    tables = dbcopy.dump(conn, fh, staging)
                devices = conn.execute("SELECT count(*) FROM device").fetchone()
                saved = conn.execute("SELECT path FROM file WHERE saved").fetchall()
        members: list[_Member] = [
            _Member(SECTION_PATHS["db"], staging / "db" / "data.dump", "db")]
        # notes: the whole repository with history
        repo = notes_dir(settings)
        if not (repo / ".git").exists():
            raise BundleError(f"no notes repository at {repo}")
        _git(repo, "bundle", "create", str(staging / "notes.bundle"), "--all")
        os.chmod(staging / "notes.bundle", 0o600)
        members.append(_Member(SECTION_PATHS["notes"], staging / "notes.bundle", "notes"))
        # files the owner marked saved
        for (rel,) in saved:
            p = data / rel
            if rel.startswith("files/") and p.is_file() and not p.is_symlink():
                members.append(_Member(rel, p, "files"))
        for section, folder in DIR_SECTIONS.items():
            root = data / folder
            if root.is_dir():
                for p in _walk(root):
                    name = f"{folder}/{p.relative_to(root).as_posix()}"
                    members.append(_Member(name, p, section, is_dir=p.is_dir()))
        # With a vault: vaultd's server key + the app keys, sealed by vaultd under VK
        # (ADR 0074 #4, ADR 0078), and nothing else; no key file travels in plain (S24,
        # ADR 0080 #1). The wrapped set must hold today's keys (ADR 0079 #2).
        # Without a vault there is no VK: the app keys travel inside the encrypted
        # archive (ADR 0075 #3) and the server_key section is an empty file.
        (staging / "secrets").mkdir()
        sk = staging / "secrets" / "server.key.wrapped"
        wrapped = b""
        if has_vault:
            wrapped = _fresh_wrapped_keys(settings)
        with dbcopy.open_private(sk) as fh:
            fh.write(wrapped)
        members.append(_Member(SECTION_PATHS["server_key"], sk, "server_key"))
        if not has_vault:
            for key in APP_KEY_FILES:
                p = settings.secrets_dir / key
                if p.is_file() and not p.is_symlink():
                    members.append(_Member(SECTION_PATHS["app_keys"] + key, p, "app_keys"))
        # the owner's statistics choice (ADR 0080 #7): the new server's wizard never
        # asks again once the owner exists, so the answer travels
        st = staging / SECTION_PATHS["settings"]
        with dbcopy.open_private(st) as fh:
            fh.write(json.dumps({"statistics": _statistics_choice(data)},
                                sort_keys=True).encode())
        members.append(_Member(SECTION_PATHS["settings"], st, "settings"))
        if len(members) > MAX_MEMBERS:
            raise BundleError("too many files to export")
        entries = []
        for m in members:
            if not m.is_dir:
                size = m.src.stat().st_size
                if size > MAX_MEMBER_BYTES:
                    raise BundleError(f"{m.name}: larger than {MAX_MEMBER_BYTES} bytes")
                entries.append(ManifestEntry(m.name, _sha256(m.src), size, m.section))
        manifest = ExportManifest(app_version=__version__, migration_head=head,
                                  created_at=datetime.now(UTC),
                                  tables=tuple(t.name for t in tables),
                                  entries=tuple(entries),
                                  device_count=int(devices[0]) if devices else 0)
        ExportManifest.from_json(manifest.to_json())  # same checks the reader runs
        data_key = os.urandom(32)
        slots = archive.make_slots(data_key, phrase=phrase, password=password,
                                   password_kdf=password_kdf or PASSWORD_KDF)
        header = archive.new_header(app_version=__version__, migration_head=head,
                                    source_mode=settings.mode, slots=slots)
        out = out.expanduser().resolve()
        part = out.with_name(out.name + ".partial")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as raw:
                writer = archive.ArchiveWriter(raw, header, data_key)
                with tarfile.open(fileobj=writer, mode="w|gz",  # type: ignore[call-overload]
                                  format=tarfile.PAX_FORMAT) as tar:
                    body = json.dumps(manifest.to_json(), sort_keys=True).encode()
                    _add_bytes(tar, MANIFEST_NAME, body)
                    for m in members:
                        _add_path(tar, m, entries)
                writer.close()
            os.replace(part, out)
        except BaseException:
            if part.exists():  # our own unfinished output, never user data
                part.unlink()
            raise
        return ExportResult(path=out, size=out.stat().st_size, migration_head=head,
                            tables={t.name: t.rows for t in tables},
                            device_count=manifest.device_count,
                            sections=sorted(manifest.sections()),
                            password_slot=password is not None,
                            server_key="wrapped" if wrapped else "absent")
    finally:
        shutil.rmtree(staging, ignore_errors=True)  # our own temporary copies


def _info(name: str, *, size: int = 0, is_dir: bool = False) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = size, 0, 0, 0, "", ""
    ti.type = tarfile.DIRTYPE if is_dir else tarfile.REGTYPE
    ti.mode = 0o700 if is_dir else 0o600
    return ti


def _add_bytes(tar: tarfile.TarFile, name: str, body: bytes) -> None:
    tar.addfile(_info(name, size=len(body)), io.BytesIO(body))


class _Hashing:
    def __init__(self, fh: IO[bytes]) -> None:
        self.fh, self.h = fh, hashlib.sha256()

    def read(self, n: int = -1) -> bytes:
        b = self.fh.read(n)
        self.h.update(b)
        return b


def _add_path(tar: tarfile.TarFile, m: _Member, entries: Sequence[ManifestEntry]) -> None:
    if m.is_dir:
        tar.addfile(_info(m.name, is_dir=True))
        return
    want = next(e for e in entries if e.path == m.name)
    with m.src.open("rb") as fh:
        hashing = _Hashing(fh)
        tar.addfile(_info(m.name, size=want.size), hashing)  # type: ignore[arg-type]
    if hashing.h.hexdigest() != want.sha256:
        raise BundleError(f"{m.name} changed during the export; stop the stack and retry")


# ------------------------------------------------------------------ import


def read_header(path: Path) -> Any:
    with path.open("rb") as fh:
        return archive.read_header(fh)


def _extract(src: IO[bytes], staging: Path) -> ExportManifest:
    """Stream the tar into ``staging``: manifest first, every member listed with its
    size and hash, files and folders only, safe names only."""
    manifest: ExportManifest | None = None
    seen: set[str] = set()
    with tarfile.open(fileobj=src, mode="r|gz") as tar:  # type: ignore[call-overload]
        for ti in tar:
            kind = "file" if ti.isreg() else "dir" if ti.isdir() else "other"
            check_member(ti.name, kind, ti.size)
            if manifest is None:
                if ti.name != MANIFEST_NAME or kind != "file" or ti.size > 64 * 1024 * 1024:
                    raise BundleError("the archive does not start with its manifest")
                fh = tar.extractfile(ti)
                assert fh is not None
                manifest = ExportManifest.from_json(json.loads(fh.read()))
                continue
            dest = staging / ti.name
            if kind == "dir":
                dest.mkdir(parents=True, exist_ok=True)  # under the 0700 staging root
                continue
            entry = next((e for e in manifest.entries if e.path == ti.name), None)
            if entry is None or ti.name in seen or entry.size != ti.size:
                raise BundleError(f"{ti.name[:80]!r} is not in the manifest")
            seen.add(ti.name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            fh = tar.extractfile(ti)
            assert fh is not None
            h = hashlib.sha256()
            with dbcopy.open_private(dest) as out:
                while block := fh.read(1024 * 1024):
                    h.update(block)
                    out.write(block)
            os.chmod(dest, 0o600)
            if h.hexdigest() != entry.sha256:
                raise BundleError(f"{ti.name[:80]!r} does not match its hash")
    if manifest is None:
        raise BundleError("the archive is empty")
    if missing := {e.path for e in manifest.entries} - seen:
        raise BundleError(f"the archive lacks {sorted(missing)[0][:80]!r}")
    return manifest


def _move_aside(path: Path, aside: Path, data: Path) -> Path | None:
    """Move an existing non-empty file or folder to the aside folder (never delete).
    Returns where it went."""
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
        path.rmdir()  # an empty folder holds nothing
        return None
    dest = aside / path.relative_to(data)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(dest))
    return dest


# Drafts that were open on the old server are closed on the new one (ADR 0080 #4): the
# old server keeps its own copy and its own send ledger, so approving the same draft on
# both would send it twice. Same closing as a restore (ADR 0079 #1).
MOVED_DRAFT = {"error": "moved to this server by `selfmcp import`: the old server may "
               "still send it, so it was closed here; ask for a new one if it is still "
               "needed", "code": "restored"}


def _close_open_drafts(conn: psycopg.Connection[Any]) -> list[str]:
    from selfmcp_core.ids import inbox_notice_id

    present = set(dbcopy.public_tables(conn))
    if "outbox" not in present:
        return []
    rows = conn.execute("SELECT id, status, principal_id, exposed_name, title, upstream_id "
                        "FROM outbox WHERE status IN ('pending', 'sending') ORDER BY id"
                        ).fetchall()
    closed = []
    for did, status, principal, tool, title, upstream in rows:
        conn.execute("UPDATE outbox SET status = 'failed', result_json = %s "
                     "WHERE id = %s AND status = %s",
                     (json.dumps(MOVED_DRAFT), did, status))
        closed.append(str(did))
        if "inbox_item" in present:
            conn.execute(
                "INSERT INTO inbox_item (id, kind, topic, status, principal_id, body_json, "
                "dedupe_key) VALUES (%s, 'notice', 'draft.restored', 'pending', %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (inbox_notice_id(), principal or "owner",
                 json.dumps({"draft_id": did, "tool": tool, "title": title,
                             "upstream_id": upstream, "was": status, "moved": True}),
                 f"draft.restored:{did}"))
    return closed


def _merge_statistics(data: Path, theirs: object) -> tuple[bool | None, Path | None]:
    """Apply the old server's statistics answer: an opt-out on either side wins, else a
    yes on either side stands, else nothing is chosen (nothing is sent). Returns the
    result and the copy of the previous state file when it was changed."""
    from selfmcp_server.setup_api.store import SetupStore

    store = SetupStore(data / "setup")
    st = store.load()
    mine = st.get("statistics")
    mine = mine if isinstance(mine, bool) else None
    other = theirs if isinstance(theirs, bool) else None
    if False in (mine, other):
        result: bool | None = False
    elif True in (mine, other):
        result = True
    else:
        result = None
    if result == mine:
        return result, None
    backup: Path | None = None
    if store.path.is_file():
        backup = store.path.with_name(store.path.name + ".pre-import")
        shutil.copy2(store.path, backup)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    st["statistics"] = result
    store._save(st)  # the stack is stopped: no setup API writes concurrently
    return result, backup


class _Undo:
    """What the import changed in the data dir, so a failure puts the target back: the
    archive's copies we placed go back into staging (our own temporary copies, still in
    the archive), and what we moved aside returns to its place (ADR 0080 #3)."""

    def __init__(self, data: Path, aside: Path, trash: Path) -> None:
        self.data, self.aside, self.trash = data, aside, trash
        self.placed: list[Path] = []
        self.moved: list[tuple[Path, Path]] = []

    def aside_move(self, path: Path) -> bool:
        dest = _move_aside(path, self.aside, self.data)
        if dest is not None:
            self.moved.append((path, dest))
        return dest is not None

    def run(self) -> None:
        self.trash.mkdir(parents=True, exist_ok=True)
        for i, p in enumerate(reversed(self.placed)):
            if p.exists() or p.is_symlink():
                shutil.move(str(p), str(self.trash / f"{i:06d}"))
        for orig, dest in reversed(self.moved):
            orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dest), str(orig))


def import_archive(settings: Settings, src_path: Path, *, phrase: str | None = None,
                   password: str | None = None, conninfo: str | None = None) -> ImportResult:
    data = settings.data_dir
    steps: list[RestoreStep] = []

    def step(s: RestoreStep) -> None:
        steps.append(s)
        check_restore_order(steps)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    staging = data / TMP_DIR / f"import-{stamp}-{os.getpid()}"
    aside = data / ASIDE_DIR / stamp
    with src_path.open("rb") as fh:  # a file that is not an export fails before anything
        archive.read_header(fh)
    conn = psycopg.connect(conninfo or settings.libpq_conninfo())
    undo = _Undo(data, aside, staging / "undo")
    try:
        target_head = dbcopy.current_head(conn)
        if problems := dbcopy.fresh_problems(conn):
            raise dbcopy.NotFresh("the target server already has data ("
                                  + ", ".join(problems) + "); import goes into a fresh "
                                  "install only")
        conn.rollback()
        with src_path.open("rb") as fh:
            header = archive.read_header(fh)
            if not can_import(header.migration_head, target_head):
                raise dbcopy.NewerHead(
                    f"the archive is from a newer release ({header.app_version}, "
                    f"{header.migration_head}); update this server first")
            data_key = archive.open_slots(header, phrase=phrase, password=password)
            dbcopy.private_dir(staging)
            reader = archive.ArchiveReader(fh, header, data_key)
            manifest = _extract(reader, staging)  # type: ignore[arg-type]
            reader.drain()
        step("fetch")
        if not can_import(manifest.migration_head, target_head):
            raise dbcopy.NewerHead("the archive is from a newer release")
        if set(manifest.tables) - set(EXPORT_TABLES):
            raise BundleError("the archive lists a table that never moves")
        with (staging / SECTION_PATHS["db"]).open("rb") as fh:
            index = dbcopy.read_index(fh)
        if tuple(t.name for t in index) != manifest.tables:
            raise BundleError("the table dump does not match the manifest")
        dbcopy.check_compatible(conn, index)  # before any file is touched
        conn.rollback()
        if not _git(staging, "bundle", "list-heads", str(staging / SECTION_PATHS["notes"])):
            raise BundleError("the notes history in the archive is empty")
        files_root = (data / "files").resolve()
        for e in manifest.entries:
            if e.section == "files" and not (data / e.path).resolve().is_relative_to(
                    files_root):
                raise BundleError(f"{e.path[:80]!r} would land outside the files folder")
        repo = notes_dir(settings)
        if not repo.is_relative_to(data):
            raise BundleError(f"the notes repository {repo} is outside the data dir")
        theirs: object = None
        if (staging / SECTION_PATHS["settings"]).is_file():
            doc = json.loads((staging / SECTION_PATHS["settings"]).read_text("utf-8"))
            theirs = doc.get("statistics") if isinstance(doc, dict) else None
        step("verify")
        step("stop")  # the caller (installer, or the owner) stopped app, worker, vaultd
        try:
            # files: whatever the target had goes aside, then the archive's copy is placed
            undo.aside_move(repo)
            repo.parent.mkdir(parents=True, exist_ok=True)
            undo.placed.append(repo)
            _git(staging, "clone", "-q", "--no-hardlinks",
                 str(staging / SECTION_PATHS["notes"]), str(repo))
            _git(repo, "remote", "remove", "origin")
            for folder in DIR_SECTIONS.values():
                got = staging / folder
                if got.exists():
                    undo.aside_move(data / folder)
                    (data / folder).parent.mkdir(parents=True, exist_ok=True)
                    undo.placed.append(data / folder)
                    shutil.move(str(got), str(data / folder))
            for e in manifest.entries:
                if e.section == "files":
                    dest = data / e.path
                    undo.aside_move(dest)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    undo.placed.append(dest)
                    shutil.move(str(staging / e.path), str(dest))
            # only an archive of a server without a vault carries key files
            keys = staging / SECTION_PATHS["app_keys"]
            if keys.is_dir():
                settings.secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                for k in sorted(keys.iterdir()):
                    if k.name in APP_KEY_FILES and k.is_file():
                        dest = settings.secrets_dir / k.name
                        undo.aside_move(dest)
                        undo.placed.append(dest)
                        shutil.move(str(k), str(dest))
                        os.chmod(dest, 0o600)
            wrapped = (staging / SECTION_PATHS["server_key"]).read_bytes()
            if wrapped:
                # The "server_key" step (vaultd unwraps it with VK once the owner
                # unlocked the vault, `selfmcp backup restore-keys`) reads it from where
                # a restic restore puts it (ADR 0074 #4, ADR 0078).
                sk = data / SECTION_PATHS["server_key"]
                undo.aside_move(sk)
                sk.parent.mkdir(parents=True, exist_ok=True)
                undo.placed.append(sk)
                sk.write_bytes(wrapped)
                os.chmod(sk, 0o600)
            step("files")
            with conn.transaction():
                if problems := dbcopy.fresh_problems(conn):
                    raise dbcopy.NotFresh("the target changed during the import: "
                                          + ", ".join(problems))
                with (staging / SECTION_PATHS["db"]).open("rb") as fh:
                    idx = dbcopy.read_index(fh)
                    counts = dbcopy.load(conn, fh, idx, aside / "db")
                closed = _close_open_drafts(conn)
            step("database")
            step("migrate")  # rows were loaded into the target's head (>= the archive's)
        except BaseException as exc:
            conn.rollback()
            try:
                undo.run()
            except Exception as undo_exc:
                raise BundleError(
                    f"the import failed ({exc}) and putting the target back failed too "
                    f"({undo_exc}); what it had is in {aside}, the database is unchanged"
                ) from exc
            raise
        # last, after the data is in: nothing to undo if this fails
        stats, state_copy = _merge_statistics(data, theirs)
        if state_copy is not None:
            dest = aside / "setup" / "state.json"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(state_copy), str(dest))
        moved = bool(undo.moved) or any((aside / "db").glob("*.copy")) or (
            state_copy is not None)
        result = ImportResult(source_mode=header.source_mode,
                              source_version=header.app_version,
                              migration_head=target_head, tables=counts,
                              aside=aside if moved else None,
                              server_key="placed" if wrapped else "absent",
                              drafts_closed=closed, statistics=stats)
        result.steps = steps
        result.remaining = list(RESTORE_ORDER[len(steps):])
        return result
    finally:
        conn.close()
        shutil.rmtree(staging, ignore_errors=True)  # our own temporary copies
