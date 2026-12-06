"""The repository README's "For AI agents" section (ARCH §13.1, ADR 0070): at most 30
lines, three labelled shell blocks (macOS, Windows PowerShell, Windows Git Bash), uv by
absolute path, the same `start`/`status` commands in each, no password in a command,
and the commands it names exist in the installer CLI."""

from __future__ import annotations

import re
from pathlib import Path

from typer.testing import CliRunner

from selfmcp_installer.cli import app

README = Path(__file__).resolve().parents[3] / "README.md"
FULL = README.read_text(encoding="utf-8")
# the section runs from its heading to the next "## " heading (or the end of the file)
_START = FULL.find("## For AI agents")
_END = FULL.find("\n## ", _START + 1) if _START >= 0 else -1
TEXT = FULL[_START:_END if _END >= 0 else None] if _START >= 0 else ""
BLOCKS = re.findall(r"^([^\n]+):\n```(\w+)\n(.*?)\n```", TEXT, flags=re.M | re.S)


def test_short_and_has_the_section() -> None:
    assert len(TEXT.splitlines()) <= 30
    assert "## For AI agents" in TEXT


def test_three_labelled_blocks_with_uv_by_absolute_path() -> None:
    labels = [label for label, _, _ in BLOCKS]
    assert [lang for _, lang, _ in BLOCKS] == ["sh", "powershell", "bash"]
    assert labels[0].startswith("macOS")
    assert labels[1].startswith("Windows PowerShell")
    assert labels[2].startswith("Windows Git Bash")
    uvx = {"sh": "~/.local/bin/uvx ", "powershell": '& "$env:USERPROFILE\\.local\\bin\\uvx.exe" ',
           "bash": '"$USERPROFILE/.local/bin/uvx.exe" '}
    tails = []
    for _, lang, body in BLOCKS:
        lines = body.splitlines()
        assert "install" in lines[0] and "astral.sh/uv/install" in lines[0]  # uv if missing
        runs = [ln for ln in lines[1:]]
        assert runs and all(ln.startswith(uvx[lang]) for ln in runs), (lang, runs)
        tails.append([ln.removeprefix(uvx[lang]) for ln in runs])
        assert not re.search(r"(?i)pip install|python -m pip|--password[ =](?!stdin)", body)
    assert tails[0] == tails[1] == tails[2]  # identical in all shells
    assert [t.split()[3] for t in tails[0]] == ["start", "status"]
    # PyPI (a pinned version) or, until it is published there, this repository by git URL
    sources = ("--from selfmcp-installer==<X.Y.Z> selfmcp-install ",
               '--from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/'
               'installer" selfmcp-install ')
    assert all(t.startswith(sources) for t in tails[0])


def test_named_options_exist() -> None:
    # rich colours the help on CI (GITHUB_ACTIONS forces a terminal): compare plain text
    runner = CliRunner()

    def plain(*args: str) -> str:
        out = runner.invoke(app, [*args, "--help"], terminal_width=200).output
        return re.sub(r"\x1b\[[0-9;]*m", "", out)

    start = plain("start")
    for opt in ("--host", "--user", "--password-stdin", "--local"):
        assert opt in start
    assert "--wait" in plain("status")
    assert "--password-stdin" in TEXT and "NEEDS_USER" in TEXT and "DONE" in TEXT
