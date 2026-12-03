"""Windows checkouts must get LF: deploy scripts are mounted into Linux containers (ADR 0043)."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_root_gitattributes_forces_lf():
    lines = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "* text=auto eol=lf" in lines


def test_no_tracked_text_file_has_crlf_in_the_index():
    try:
        out = subprocess.run(["git", "ls-files", "--eol"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    bad = [ln.split("\t")[-1] for ln in out.splitlines()
           if ln.split()[0] in ("i/crlf", "i/mixed")]
    assert not bad, f"CRLF committed: {bad}"
