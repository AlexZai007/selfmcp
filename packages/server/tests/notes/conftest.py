from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_server.modules.notes.index import MemoryNoteIndex
from selfmcp_server.modules.notes.service import NotesService

PERMS = """\
default: {read: all, write: none}
rules:
  - {path: "AI/", write: all}
  - {path: "Inbox/", write: append}
  - {path: "Private/", read: none, write: none}
  - {path: "Health/", sensitive: true, write: all}
  - {path: "Work/", write: [codex]}
"""


def write_perms(root: Path, text: str = PERMS) -> None:
    (root / ".selfmcp").mkdir(parents=True, exist_ok=True)
    (root / ".selfmcp" / "permissions.yaml").write_text(text, encoding="utf-8")


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", f"safe.directory={root}", *args], cwd=root,
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def notes_root(tmp_path: Path) -> Path:
    root = tmp_path / "notes"
    write_perms(root)
    return root


@pytest.fixture
async def svc(notes_root: Path) -> NotesService:
    s = NotesService(notes_root, MemoryNoteIndex())
    await s.start()
    return s


@pytest.fixture
def owner():
    return principal(family="claude-code", label="Laptop Claude")


@pytest.fixture
def ctx(owner):
    return call_context(owner, call_id="c_abc")
