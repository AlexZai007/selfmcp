"""Volume helper commands on a real temp tree (no Docker)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from selfmcp_bridge import volume_tools as vt


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_copy_verify_skips_fifo(tmp_path: Path):
    src, dst = tmp_path / "src", tmp_path / "t" / "vol"
    (src / "sub").mkdir(parents=True)
    (src / "state").write_text("pts=42")
    (src / "sub" / "a").write_bytes(b"x" * 10)
    os.symlink("state", src / "link")
    os.mkfifo(src / "sub" / "pipe")  # opening it would block for ever
    res = vt.copy_verify(str(src), str(dst))
    assert res["verified"] is True and res["files"] == 4 and res["special"] == 1
    assert (dst / "state").read_text() == "pts=42" and not (dst / "sub" / "pipe").exists()
    assert vt.manifest(src)["sub/pipe"] == "special:fifo"
    assert vt.usage(str(src))["bytes"] == 16


def test_usage_stops_at_file_cap(tmp_path: Path):
    for i in range(5):
        (tmp_path / f"f{i}").write_bytes(b"ab")
    res = vt.usage(str(tmp_path), max_files=3)
    assert res["truncated"] is True and res["files"] == 3 and res["bytes"] == 6
