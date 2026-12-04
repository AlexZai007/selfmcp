"""Host rules behind the path tables (ARCH §13.5, §13.9): long Windows paths, cloud
placeholders, permission fixes. Windows behaviour runs on every host via the OS name."""

import pytest

from selfmcp_installer.paths import host

pytestmark = pytest.mark.m5


def test_long_path_windows_drive_and_unc():
    short = "C:\\Users\\sam\\note.md"
    assert host.long_path(short, "windows") == short
    long = "C:\\Users\\sam\\" + "\\".join(["folder-name-long"] * 20) + "\\note.md"
    assert len(long) > host.MAX_PATH
    assert host.long_path(long, "windows") == "\\\\?\\" + long
    unc = "\\\\server\\share\\" + "\\".join(["folder-name-long"] * 20)
    assert host.long_path(unc, "windows") == "\\\\?\\UNC\\" + unc[2:]
    pre = "\\\\?\\" + long
    assert host.long_path(pre, "windows") == pre
    # forward slashes from pathlib on Windows are normalised
    assert host.long_path(long.replace("\\", "/"), "windows") == "\\\\?\\" + long
    assert host.long_path("relative\\" + "x" * 300, "windows") == "relative\\" + "x" * 300


def test_long_path_prefix_covers_folders_near_the_limit():
    # a folder of 250 characters: listing it appends "\\*", creating it allows only 248
    folder = "C:\\" + "d" * (250 - 3)
    assert len(folder) == 250 and host.long_path(folder, "windows") == "\\\\?\\" + folder
    edge = "C:\\" + "d" * (host.LONG_PATH_FROM - 4)
    assert len(edge) == host.LONG_PATH_FROM - 1 and host.long_path(edge, "windows") == edge


def test_long_path_is_a_no_op_on_macos():
    p = "/Users/sam/" + "a/" * 200
    assert host.long_path(p, "macos") == p


@pytest.mark.parametrize("bits", [host.FILE_ATTRIBUTE_OFFLINE,
                                  host.FILE_ATTRIBUTE_RECALL_ON_OPEN,
                                  host.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS])
def test_onedrive_placeholder_bits(bits):
    assert host.placeholder_by_bits("windows", attributes=bits | 0x20)
    assert not host.placeholder_by_bits("windows", attributes=0x20)  # ARCHIVE only
    assert not host.placeholder_by_bits("macos", attributes=bits)


def test_macos_dataless_and_icloud_stub(tmp_path):
    assert host.placeholder_by_bits("macos", flags=host.SF_DATALESS)
    assert not host.placeholder_by_bits("macos", flags=0)
    assert host.icloud_stub_target(".Journal entry.md.icloud") == "Journal entry.md"
    assert host.icloud_stub_target("Journal.md") is None
    stub = tmp_path / ".Note.md.icloud"
    stub.write_bytes(b"bplist")
    plain = tmp_path / "Note.md"
    plain.write_text("x")
    assert host.is_placeholder(stub, "macos")
    assert not host.is_placeholder(plain, "macos")
    assert not host.is_placeholder(tmp_path / "missing.md", "windows")


def test_permission_fix_is_plain_and_per_os(tmp_path):
    mac = host.permission_fix("macos", tmp_path)
    win = host.permission_fix("windows", tmp_path)
    assert "Full Disk Access" in mac and "Rescan" in mac
    assert "Properties > Security" in win and "Rescan" in win
