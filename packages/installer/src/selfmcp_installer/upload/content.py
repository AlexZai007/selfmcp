"""Phase 8, content part (ARCH §13.3 row 8, §13.6): the reviewed filter plan becomes vault
items, the redaction map and redacted uploads; every uploaded file is recorded in
``~/.selfmcp/upload-manifest.jsonl`` for phase 9 and the cleanup gates.

What goes up: notes and images of the Obsidian vaults, CLAUDE.md, skills, agents,
commands, memory and Codex AGENTS.md. Never: client configs (their entries are migrated,
not copied), ``client_env``, project ``.mcp.json``, hard excludes, cloud placeholders. A
file goes up only through the ``RedactionBundle`` gate (``redacted`` / ``image_allowed``):
a file the filter never read, or one that changed since the review, is refused.

Owner rule (2026-12-06): one file or value the server refuses is recorded as a problem
(``progress.report_problem``) and the upload goes on. Only a server that cannot be
reached (``HubUnavailable``), or many refusals in a row (the server is broken, not the
file), stop the phase so the wizard offers Retry / Skip. Both loops drive a live
``progress.Meter``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import SecretStr

from selfmcp_installer.contracts.findings import FindingKind
from selfmcp_installer.contracts.redaction import REDACTION_MAP_REF
from selfmcp_installer.contracts.ui import WizardBridge
from selfmcp_installer.device.hub import HubError, HubUnavailable, OwnerSession
from selfmcp_installer.migrate.ledger import Ledger
from selfmcp_installer.progress import RETRY_LATER, report_problem, start_meter
from selfmcp_installer.redaction.build import RedactionBundle
from selfmcp_installer.scan.phase import write_own_file
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import ScanResult
from selfmcp_installer.trash.groups import UploadedFile
from selfmcp_installer.upload.api import ContentApi, InstallerApi

MANIFEST_NAME = "upload-manifest.jsonl"
UPLOAD_KINDS: tuple[FindingKind, ...] = (
    "note_file", "claude_md", "claude_skill", "claude_agent", "claude_command",
    "claude_memory", "codex_agents_md")


class UploadRefused(RuntimeError):
    """A server call failed; ``str(e)`` is plain text."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# The server keeps note paths portable (no Windows-reserved characters, no trailing dot
# or space). Local names may still have them (macOS allows "?" in a file name), so the
# upload maps each one to its full-width look-alike instead of failing the whole phase.
_PORTABLE = str.maketrans({c: chr(ord(c) + 0xFEE0) for c in '<>:"|?*\\'})


def server_rel(rel: str) -> str:
    """``rel`` as the server accepts it; the local file keeps its name."""
    parts = []
    for part in rel.split("/"):
        part = part.translate(_PORTABLE)
        if part.endswith((" ", ".")):
            part = part[:-1] + ("\uff0e" if part[-1] == "." else "\u3000")
        parts.append(part)
    return "/".join(parts)


def content_files(result: ScanResult) -> list[tuple[str, Path]]:
    """``(rel, path)`` of every text file that may be uploaded, de-duplicated."""
    out: dict[str, Path] = {}
    for f in result.of(*UPLOAD_KINDS):
        if f.kind == "claude_skill":
            for rel, p in zip(f.payload["files"], f.payload["paths"], strict=True):
                out.setdefault(rel, Path(p))
        else:
            out.setdefault(str(f.payload["rel"]), f.source_path)
    return sorted(out.items())


def upload_only_rels(result: ScanResult) -> set[str]:
    """``rel`` of every file the scan flagged ``upload_only`` (reached through a link out
    of its content root): uploaded, recorded as such, never offered for the Trash."""
    out: set[str] = set()
    for f in result.of(*UPLOAD_KINDS):
        if f.payload.get("upload_only"):
            out.update(f.payload["files"] if f.kind == "claude_skill"
                       else [str(f.payload["rel"])])
    return out


def content_images(result: ScanResult) -> list[tuple[str, Path]]:
    return sorted({str(f.payload["rel"]): f.source_path for f in result.images()}.items())


@dataclass
class UploadReport:
    files: list[UploadedFile]
    vault_items: int
    refused: list[tuple[str, str]]  # (rel, plain reason): not uploaded

    def manifest_lines(self) -> list[str]:
        return [json.dumps({"local_path": str(u.local_path), "server_path": u.server_path,
                            "local_sha256": u.local_sha256, "sent_sha256": u.sent_sha256,
                            "server_sha256": u.server_sha256,
                            **({"upload_only": True} if u.upload_only else {})},
                           sort_keys=True)
                for u in self.files]


def write_manifest(selfmcp_dir: Path, files: Iterable[UploadedFile]) -> str:
    """Write the upload manifest; return the SHA-256 over its lines."""
    text = "\n".join(UploadReport(list(files), 0, []).manifest_lines()) + "\n"
    write_own_file(selfmcp_dir / MANIFEST_NAME, text)
    return sha256(text.encode("utf-8"))


MAX_REFUSED_IN_A_ROW = 10


class _Streak:
    """Refusals in a row: past the limit it is the server, not the item."""

    def __init__(self) -> None:
        self.n = 0

    def ok(self) -> None:
        self.n = 0

    def refused(self, why: str) -> None:
        self.n += 1
        if self.n >= MAX_REFUSED_IN_A_ROW:
            raise UploadRefused(f"your server refused the last {self.n} items in a row "
                                f"(last reason: {why}); check the server, then press Retry")


@dataclass
class VaultReport:
    """What ``store_vault_items`` did: how many vault items the content needs, and the
    files that must not go up because a value of theirs did not reach the vault."""

    items: int = 0
    held: set[str] = field(default_factory=set)


def _why(e: BaseException) -> str:
    return " ".join(str(e).split())[:300] or type(e).__name__


async def store_vault_items(bundle: RedactionBundle, api: InstallerApi,
                            owner: OwnerSession, ledger: Ledger, reader: HostReader,
                            save: Callable[[], None],
                            ui: WizardBridge | None = None) -> VaultReport:
    """Each moved value / document once (ledger fingerprints make it resumable), then the
    redaction map. A value the server refuses is recorded as a problem and every file
    that refers to it is held back: its text would point at a vault item that does not
    exist, and the local copy must stay the only one."""
    total = len(bundle.items) + (1 if bundle.map_ref is not None else 0)
    meter = start_meter(ui, "Saving passwords and documents to your vault", total=total,
                        unit="items")
    rep = VaultReport()
    streak = _Streak()

    def refused(item: str, why: str, sources: Iterable[str]) -> None:
        meter.step(ok=False)
        report_problem(ui, item=item, reason=f"not saved to the vault ({why})",
                       fix="It is still in the file on this computer, which was not "
                           f"uploaded. Run: {RETRY_LATER}")
        rep.held.update(sources)
        streak.refused(why)

    try:
        for it in bundle.items:
            meter.begin(it.ref)
            try:
                if it.kind == "secret":
                    if not ledger.holds(it.ref, it.value):
                        ref = await api.put_secret(owner, title=it.ref,
                                                   value=SecretStr(it.value))
                        ledger.stored(it.ref, it.value, ref)
                        save()
                else:
                    assert it.file is not None
                    data = reader.read_bytes(Path(it.file))
                    fp = sha256(data)
                    if not ledger.holds(it.ref, fp):
                        ref = await api.put_document(owner, title=it.ref,
                                                     filename=Path(it.file).name, data=data)
                        ledger.stored(it.ref, fp, ref)
                        save()
            except HubUnavailable as e:
                raise UploadRefused(f"saving a value to the vault failed: {e}") from None
            except (HubError, OSError) as e:
                refused(f"Vault item {it.ref}", _why(e), it.sources)
                continue
            rep.items += 1
            meter.step()
            streak.ok()
        if bundle.map_ref is not None:
            meter.begin(REDACTION_MAP_REF)
            raw = bundle.map.to_vault_json()
            try:
                if not ledger.holds(REDACTION_MAP_REF, raw):
                    ref = await api.put_secret(owner, title=REDACTION_MAP_REF,
                                               value=SecretStr(raw))
                    ledger.stored(REDACTION_MAP_REF, raw, ref)
                    save()
                rep.items += 1
                meter.step()
            except HubUnavailable as e:
                raise UploadRefused(f"saving a value to the vault failed: {e}") from None
            except HubError as e:  # without the map the originals cannot be restored
                refused("The list of replaced passwords", _why(e),
                        {r.path for r in bundle.map.redactions})
    finally:
        meter.close()
    return rep


async def upload_files(result: ScanResult, bundle: RedactionBundle, api: ContentApi,
                       owner: OwnerSession, reader: HostReader, ui: WizardBridge, *,
                       held: Iterable[str] = (), include_memory: bool = True,
                       ) -> tuple[list[UploadedFile], list[tuple[str, str]]]:
    """Redacted texts and kept images. Raises ``FileChanged`` (from the bundle) when a
    reviewed file changed; the caller re-runs the review. A file the server refuses is
    recorded as a problem (and in ``refused``) and the upload goes on; ``held`` files (a
    value of theirs missed the vault) are not sent. ``include_memory`` False keeps Claude
    Code's memory files home even if a scan listed them (the owner's choice wins)."""
    files: list[UploadedFile] = []
    refused: list[tuple[str, str]] = []
    linked = upload_only_rels(result)
    hold = set(held)
    memory = set() if include_memory else _memory_rels(result)
    moved = set(bundle.documents)
    todo: list[tuple[str, Path, bool]] = [(r, p, False) for r, p in content_files(result)]
    todo += [(r, p, True) for r, p in content_images(result) if r not in moved]
    sizes = {r: _size(reader, p) for r, p, _ in todo}
    meter = start_meter(ui, "Uploading your notes, skills and instructions",
                        total=len(todo), total_bytes=sum(sizes.values()))
    streak = _Streak()
    try:
        for rel, path, image in todo:
            meter.begin(rel)
            why = _not_sent(rel, image, bundle, hold, memory)
            if why is not None:
                refused.append((rel, why))
                meter.step(sizes[rel])
                continue
            dest = server_rel(rel)
            try:
                if image:
                    raw = out = reader.read_bytes(path)
                    if not bundle.image_allowed(rel, raw):
                        refused.append((rel, "image not checked, or changed since the "
                                             "review"))
                        meter.step(sizes[rel])
                        continue
                else:
                    raw = reader.read_bytes(path)
                    out = bundle.redacted(rel, reader.read_text(path)).encode("utf-8")
                got = await api.put_file(owner, server_path=dest, data=out)
            except HubUnavailable as e:
                raise UploadRefused(f"uploading {rel} failed: {e}") from None
            except (HubError, OSError, UnicodeError) as e:
                why = _why(e)
                refused.append((rel, f"upload failed: {why}"))
                meter.step(sizes[rel], ok=False)
                report_problem(ui, item=rel, reason=f"not uploaded ({why})",
                               fix=f"It stays on this computer. Run: {RETRY_LATER}")
                streak.refused(why)
                continue
            files.append(UploadedFile(path, dest, sha256(raw), sha256(out), None,
                                      (rel in linked) and not image))
            meter.step(sizes[rel])
            streak.ok()
            if got != sha256(out):
                ui.progress(f"the server stored a different copy of {rel}; phase 9 will "
                            "report it")
            await asyncio.sleep(0)  # let signals and the wizard run between files
    finally:
        meter.close()
    return files, refused


def _not_sent(rel: str, image: bool, bundle: RedactionBundle, hold: set[str],
              memory: set[str]) -> str | None:
    if rel in memory:
        return "Claude Code memory file (you chose to leave these on this computer)"
    if rel in hold:
        return "a password in it did not reach the vault; it stays on this computer"
    if not image and not bundle.allowed(rel):
        return "not checked for passwords (skipped by the filter)"
    return None


def _memory_rels(result: ScanResult) -> set[str]:
    return {str(f.payload["rel"]) for f in result.of("claude_memory")}


def _size(reader: HostReader, path: Path) -> int:
    try:
        return int(reader.size(path))
    except (OSError, ValueError):
        return 0

