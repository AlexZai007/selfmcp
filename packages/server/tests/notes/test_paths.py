import os

import pytest

from selfmcp_server.modules.notes.paths import PathError, PathValidator, is_visible_name

V = PathValidator()


@pytest.mark.parametrize("raw", [
    "../x.md", "a/../../x.md", "..", ".", "a/./b.md", "/etc/passwd", "C:/x.md", "c:x.md",
    ".git/config", "a/.git/config", ".selfmcp/permissions.yaml", ".obsidian/app.json",
    "a/.hidden.md", "CON.md", "con", "nul.txt", "Aux", "COM1.md", "lpt9.md", "COM¹.md",
    "a:b.md", "note.md:stream", "a\\b.md", "a//b.md", "a\x00b.md", "a\nb.md", "tab\there.md",
    "trailing./x.md", "x /y.md", "x/trailing ./y.md", "a<b.md", "q?.md", "star*.md",
    'quote".md', "pipe|.md", "", "   ", "a" * 256 + ".md", "x/" * 600,
])
def test_rejects(raw):
    with pytest.raises(PathError):
        V.normalize(raw)


@pytest.mark.parametrize("raw,expected", [
    ("AI/ideas.md", "AI/ideas.md"),
    ("AI/ideas.md/", "AI/ideas.md"),
    ("Заметки/идея.md", "Заметки/идея.md"),
    ("console.md", "console.md"),
    ("COM10.md", "COM10.md"),
    ("a b/c-d_e (1).md", "a b/c-d_e (1).md"),
    ("Cafe\u0301.md", "Café.md"),  # NFD -> NFC
])
def test_accepts(raw, expected):
    assert V.normalize(raw) == expected


def test_root_only_when_allowed():
    assert V.normalize("", allow_root=True) == ""
    with pytest.raises(PathError):
        V.normalize("")


def test_visible_name():
    assert is_visible_name("note.md")
    assert not is_visible_name(".git")
    assert not is_visible_name("CON.md")


def _symlink(src, dst, **kw):
    try:
        os.symlink(src, dst, **kw)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")


def test_resolve_rejects_symlink_escape(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.md").write_text("x")
    _symlink(outside, root / "link", target_is_directory=True)
    v = PathValidator(root)
    with pytest.raises(PathError):
        v.resolve(v.normalize("link/secret.md"))
    _symlink(outside / "secret.md", root / "file.md")
    with pytest.raises(PathError):
        v.resolve("file.md")


def test_resolve_ok_and_missing(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "b.md").write_text("x")
    v = PathValidator(tmp_path)
    assert v.resolve("a/b.md") == tmp_path / "a" / "b.md"
    assert v.resolve("a/new/c.md") == tmp_path / "a" / "new" / "c.md"
    with pytest.raises(PathError):
        v.resolve("a/b.md/c.md")  # parent is a file
