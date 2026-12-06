"""Phase 8 content upload after the first real install (2026-12-06): one refused file is a
problem, not a stop; a server that is gone pauses; a live meter; memory stays home."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from selfmcp_installer.contracts.findings import Finding
from selfmcp_installer.device.hub import HubError, HubUnavailable, OwnerSession
from selfmcp_installer.redaction.build import RedactionBundle, VaultItem
from selfmcp_installer.scan.scanner import ScanResult
from selfmcp_installer.testing import FakeWizard
from selfmcp_installer.upload import content
from selfmcp_installer.upload.content import (
    UploadRefused,
    store_vault_items,
    upload_files,
)

pytestmark = pytest.mark.m5
OWNER = OwnerSession("s1", datetime.now(UTC), "totp")


class Reader:
    def read_bytes(self, p: Path) -> bytes:
        return p.read_bytes()

    def read_text(self, p: Path) -> str:
        return p.read_text("utf-8")

    def size(self, p: Path) -> int:
        return p.stat().st_size


class Api:
    def __init__(self, refuse: set[str] | None = None, down: bool = False) -> None:
        self.refuse, self.down = refuse or set(), down
        self.files: dict[str, bytes] = {}
        self.vault: dict[str, str] = {}

    async def put_file(self, owner: Any, *, server_path: str, data: bytes) -> str:
        if self.down:
            raise HubUnavailable("your server did not answer (ConnectError)")
        if any(server_path.endswith(r) for r in self.refuse):
            raise HubError("server refused (HTTP 500)")
        self.files[server_path] = data
        return hashlib.sha256(data).hexdigest()

    async def put_secret(self, owner: Any, *, title: str, value: Any,
                         kind: str = "personal") -> str:
        if title in self.refuse:
            raise HubError("server refused (HTTP 500)")
        self.vault[title] = value.get_secret_value()
        return f"vault:{len(self.vault)}"


class Bundle(RedactionBundle):
    def __init__(self, rels: list[str], items: list[VaultItem] | None = None) -> None:
        super().__init__(items=items or [])
        self.reviewed = {r: "x" for r in rels}

    def redacted(self, rel: str, original: str) -> str:
        return original


class Ledger:
    def __init__(self) -> None:
        self.refs: dict[str, str] = {}

    def holds(self, ref: str, value: str) -> bool:
        return ref in self.refs

    def stored(self, ref: str, value: str, vault_ref: str) -> None:
        self.refs[ref] = vault_ref


def world(tmp_path: Path, n: int = 4, memory: int = 0) -> tuple[ScanResult, list[str]]:
    res = ScanResult("macos")
    rels = []
    for i in range(n):
        rel = f"vaults/Main/note {i}.md"
        p = tmp_path / f"n{i}.md"
        p.write_text(f"note {i} " * 50)
        res.findings.append(Finding("note_file", p, "macos", {"rel": rel}))
        rels.append(rel)
    for i in range(memory):
        rel = f"claude/projects/x/memory/m{i}.md"
        p = tmp_path / f"m{i}.md"
        p.write_text("old memory")
        res.findings.append(Finding("claude_memory", p, "macos", {"rel": rel}))
        rels.append(rel)
    return res, rels


async def test_one_refused_file_is_a_problem_and_the_rest_go_up(tmp_path: Path) -> None:
    res, rels = world(tmp_path)
    api, ui = Api(refuse={"note 1.md"}), FakeWizard()
    files, refused = await upload_files(res, Bundle(rels), api, OWNER, Reader(), ui)
    assert len(files) == 3 and len(api.files) == 3
    assert refused == [("vaults/Main/note 1.md", "upload failed: server refused (HTTP 500)")]
    ((item, reason, fix),) = ui.problems
    assert item == "vaults/Main/note 1.md" and "HTTP 500" in reason
    assert "resume --retry-problems" in fix
    (m,) = ui.meters
    assert m.finished and m.done == 4 and m.failed == 1 and m.total == 4
    assert m.total_bytes == sum((tmp_path / f"n{i}.md").stat().st_size for i in range(4))
    assert m.done_bytes == m.total_bytes


async def test_a_server_that_is_gone_stops_the_loop(tmp_path: Path) -> None:
    res, rels = world(tmp_path)
    with pytest.raises(UploadRefused, match="did not answer"):
        await upload_files(res, Bundle(rels), Api(down=True), OWNER, Reader(), FakeWizard())


async def test_many_refusals_in_a_row_mean_the_server_is_broken(tmp_path: Path,
                                                               monkeypatch: Any) -> None:
    monkeypatch.setattr(content, "MAX_REFUSED_IN_A_ROW", 3)
    res, rels = world(tmp_path, n=5)
    with pytest.raises(UploadRefused, match="last 3 items in a row"):
        await upload_files(res, Bundle(rels), Api(refuse={".md"}), OWNER, Reader(),
                           FakeWizard())


async def test_memory_files_stay_home_unless_the_owner_chose_them(tmp_path: Path) -> None:
    """The scan screen says memory is off by default; a scan made by older code (or a
    stale choices file) must still not send it."""
    res, rels = world(tmp_path, n=1, memory=2)
    api = Api()
    _files, refused = await upload_files(res, Bundle(rels), api, OWNER, Reader(),
                                        FakeWizard(), include_memory=False)
    assert list(api.files) == ["vaults/Main/note 0.md"]
    assert sum("memory file" in why for _, why in refused) == 2
    api2 = Api()
    await upload_files(res, Bundle(rels), api2, OWNER, Reader(), FakeWizard(),
                       include_memory=True)
    assert len(api2.files) == 3


async def test_a_refused_vault_value_holds_back_its_files(tmp_path: Path) -> None:
    res, rels = world(tmp_path, n=2)
    items = [VaultItem("migration/password-1", "secret", "password", value="p" * 12,
                       sources=("vaults/Main/note 0.md",)),
             VaultItem("migration/password-2", "secret", "password", value="q" * 12,
                       sources=("vaults/Main/note 1.md",))]
    bundle = Bundle(rels, items)
    api, ui = Api(refuse={"migration/password-1"}), FakeWizard()
    rep = await store_vault_items(bundle, api, OWNER, Ledger(), Reader(), lambda: None, ui)
    assert rep.items == 1 and rep.held == {"vaults/Main/note 0.md"}
    assert ui.problems and "not saved to the vault" in ui.problems[0][1]
    assert ui.meters[0].failed == 1 and ui.meters[0].unit == "items"
    _, refused = await upload_files(res, bundle, api, OWNER, Reader(), ui, held=rep.held)
    assert list(api.files) == ["vaults/Main/note 1.md"]
    assert "did not reach the vault" in dict(refused)["vaults/Main/note 0.md"]
