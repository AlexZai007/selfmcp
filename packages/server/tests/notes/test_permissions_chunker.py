import os

import pytest

from selfmcp_core.testing.fakes import principal
from selfmcp_server.modules.notes.chunker import chunk_markdown
from selfmcp_server.modules.notes.permissions import (
    DEFAULT_TEMPLATE,
    Permissions,
    PermissionsError,
    PermissionsFile,
)

from .conftest import PERMS

CC = principal(family="claude-code", label="laptop")
CODEX = principal(family="codex", label="desk", client_verified=True)


def test_longest_prefix_field_by_field():
    p = Permissions.parse(PERMS)
    assert p.access("root.md", CC).write == "none"
    assert p.access("AI/x.md", CC).write == "all"
    assert p.access("AI", CC).write == "all"
    assert p.access("AIx.md", CC).write == "none"  # prefix is per component
    assert p.access("Inbox/x.md", CC).write == "append"
    a = p.access("Private/x.md", CC)
    assert not a.read and a.write == "none"
    h = p.access("Health/x.md", CC)
    assert h.read and h.sensitive and h.write == "all"
    assert p.access("Work/x.md", CC).write == "none"
    assert p.access("Work/x.md", CODEX).write == "all"


def test_deeper_rule_inherits_missing_fields():
    p = Permissions.parse("""
default: {read: all, write: none}
rules:
  - {path: "A/", write: all, sensitive: true}
  - {path: "A/B/", read: [codex]}
""")
    ab = p.access("A/B/n.md", CC)
    assert not ab.read and ab.write == "none"  # no read -> no write
    ab2 = p.access("A/B/n.md", CODEX)
    assert ab2.read and ab2.write == "all" and ab2.sensitive
    assert p.folder_visible("A", CC)
    assert not p.folder_visible("A/B", CC)


def test_folder_visible_via_deeper_grant():
    p = Permissions.parse("""
rules:
  - {path: "P/", read: none}
  - {path: "P/Shared/", read: all}
""")
    assert p.folder_visible("P", CC)
    assert p.folder_visible("P/Shared", CC)
    assert not p.access("P/x.md", CC).read


@pytest.mark.parametrize("bad", [
    "rules: 5", "default: {read: maybe}", "rules: [{path: '../x', read: all}]",
    "rules: [{read: all}]", "foo: 1", "rules: [{path: 'a', colour: red}]", "[1, 2",
])
def test_invalid_config_raises(bad):
    with pytest.raises(PermissionsError):
        Permissions.parse(bad)


def test_file_fails_closed_and_reloads(tmp_path):
    f = PermissionsFile(tmp_path / ".selfmcp" / "permissions.yaml")
    assert not f.get().access("x.md", CC).read  # missing -> deny all
    f.ensure_exists()
    assert f.path.read_text() == DEFAULT_TEMPLATE
    assert f.get().access("AI/x.md", CC).write == "all"
    f.path.write_text("default: {read: nonsense}")
    os.utime(f.path, ns=(1, 1))
    assert not f.get().access("x.md", CC).read
    f.path.write_text("default: {read: all, write: all}")
    os.utime(f.path, ns=(2, 2))
    assert f.get().access("x.md", CC).write == "all"


def test_writable_prefixes_hint():
    p = Permissions.parse(PERMS)
    hints = p.writable_prefixes(CC)
    assert "AI/ (all)" in hints and "Inbox/ (append)" in hints
    assert not any(h.startswith("Work/") for h in hints)


def test_chunker_headings_and_size():
    body = "intro line\n\n# One\ntext one\n\n```\n# not a heading\n```\n## Two\n" + (
        "word " * 600)
    chunks = chunk_markdown(body)
    assert chunks[0].heading == "" and "intro" in chunks[0].text
    assert chunks[1].heading == "One" and "# not a heading" in chunks[1].text
    assert all(len(c.text) <= 1200 for c in chunks)
    assert [c.chunk_no for c in chunks] == list(range(len(chunks)))
    assert sum(c.heading == "Two" for c in chunks) >= 2
    assert chunk_markdown("") == []
