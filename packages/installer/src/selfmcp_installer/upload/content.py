"""Phase 8, content part (ARCH §13.3 row 8, §13.6): the reviewed filter plan becomes vault
items, the redaction map and redacted uploads; every uploaded file is recorded in
``~/.selfmcp/upload-manifest.jsonl`` for phase 9 and the cleanup gates.

What goes up: notes and images of the Obsidian vaults, CLAUDE.md, skills, agents,
commands, memory and Codex AGENTS.md. Never: client configs (their entries are migrated,
not copied), ``client_env``, project ``.mcp.json``, hard excludes, cloud placeholders. A
file goes up only through the ``RedactionBundle`` gate (``redacted`` / ``image_allowed``):
a file the filter never read, or one that changed since the review, is refused.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr

from selfmcp_installer.contracts.findings import FindingKind
from selfmcp_installer.contracts.redaction import REDACTION_MAP_REF
from selfmcp_installer.contracts.ui import WizardBridge
from selfmcp_installer.device.hub import HubError, OwnerSession
from selfmcp_installer.migrate.ledger import Ledger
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


async def store_vault_items(bundle: RedactionBundle, api: InstallerApi,
                            owner: OwnerSession, ledger: Ledger, reader: HostReader,
                            save: Callable[[], None]) -> int:
    """Each moved value / document once (ledger fingerprints make it resumable), then the
    redaction map. Returns how many vault items this content needs."""
    n = 0
    try:
        for it in bundle.items:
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
            n += 1
        if bundle.map_ref is not None:
            raw = bundle.map.to_vault_json()
            if not ledger.holds(REDACTION_MAP_REF, raw):
                ref = await api.put_secret(owner, title=REDACTION_MAP_REF,
                                           value=SecretStr(raw))
                ledger.stored(REDACTION_MAP_REF, raw, ref)
                save()
            n += 1
    except HubError as e:
        raise UploadRefused(f"saving a value to the vault failed: {e}") from None
    return n


async def upload_files(result: ScanResult, bundle: RedactionBundle, api: ContentApi,
                       owner: OwnerSession, reader: HostReader,
                       ui: WizardBridge) -> tuple[list[UploadedFile], list[tuple[str, str]]]:
    """Redacted texts and kept images. Raises ``FileChanged`` (from the bundle) when a
    reviewed file changed; the caller re-runs the review."""
    files: list[UploadedFile] = []
    refused: list[tuple[str, str]] = []
    linked = upload_only_rels(result)
    for rel, path in content_files(result):
        if not bundle.allowed(rel):
            refused.append((rel, "not checked for passwords (skipped by the filter)"))
            continue
        raw = reader.read_bytes(path)
        text = reader.read_text(path)
        out = bundle.redacted(rel, text).encode("utf-8")
        dest = server_rel(rel)
        try:
            got = await api.put_file(owner, server_path=dest, data=out)
        except HubError as e:
            raise UploadRefused(f"uploading {rel} failed: {e}") from None
        files.append(UploadedFile(path, dest, sha256(raw), sha256(out), None,
                                  rel in linked))
        if got != sha256(out):
            ui.progress(f"the server stored a different copy of {rel}; phase 9 will "
                        "report it")
    moved = set(bundle.documents)
    for rel, path in content_images(result):
        if rel in moved:
            continue  # went to the vault as a document
        data = reader.read_bytes(path)
        if not bundle.image_allowed(rel, data):
            refused.append((rel, "image not checked, or changed since the review"))
            continue
        dest = server_rel(rel)
        try:
            await api.put_file(owner, server_path=dest, data=data)
        except HubError as e:
            raise UploadRefused(f"uploading {rel} failed: {e}") from None
        files.append(UploadedFile(path, dest, sha256(data), sha256(data), None))
    return files, refused
