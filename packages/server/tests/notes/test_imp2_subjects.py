"""F9 / IMP-2 (ARCH §5.6, ADR 0020 #28): note permission subjects are verified families,
connection ids and principal ids. Labels, self-chosen DCR names and devices never match."""

from __future__ import annotations

import uuid

import pytest

from selfmcp_core.testing.fakes import guest, principal
from selfmcp_server.modules.notes.permissions import Permissions, PermissionsError

pytestmark = [pytest.mark.m2a, pytest.mark.security]

CONN = uuid.uuid4()
GUEST = uuid.uuid4()
RULES = f"""
default: {{read: all, write: none}}
rules:
  - {{path: "Work/", write: [claude-code]}}
  - {{path: "Desk/", write: ["connection:{CONN}"]}}
  - {{path: "Shared/", read: ["guest:{GUEST}", owner], write: [owner]}}
"""


def test_unverified_client_claiming_a_family_cannot_write() -> None:
    p = Permissions.parse(RULES)
    # an unverified DCR client that called itself "Claude Code"
    impostor = principal(family="claude-code", label="Claude Code", client_verified=False)
    assert p.access("Work/x.md", impostor).write == "none"
    real = principal(family="claude-code", label="anything", client_verified=True)
    assert p.access("Work/x.md", real).write == "all"


def test_label_is_never_a_subject() -> None:
    with pytest.raises(PermissionsError, match="labels never match"):
        Permissions.parse('rules:\n  - {path: "Work/", write: [laptop]}\n')
    p = Permissions.parse(RULES)
    labelled = principal(family="codex", label="claude-code", client_verified=False)
    assert p.access("Work/x.md", labelled).write == "none"


@pytest.mark.parametrize("bad", ["device:laptop", f"device:{uuid.uuid4()}", "other",
                                 "connection:not-a-uuid", "guest:nope"])
def test_bad_subjects_rejected_at_load(bad: str) -> None:
    with pytest.raises(PermissionsError):
        Permissions.parse(f'rules:\n  - {{path: "X/", write: ["{bad}"]}}\n')


def test_connection_and_principal_subjects() -> None:
    p = Permissions.parse(RULES)
    mine = principal(connection_id=CONN)
    assert p.access("Desk/x.md", mine).write == "all"
    assert p.access("Desk/x.md", principal()).write == "none"
    g = guest(guest_id=GUEST)
    assert p.access("Shared/x.md", g).read
    assert p.access("Shared/x.md", g).write == "none"
    assert not p.access("Shared/x.md", guest()).read
    assert p.access("Shared/x.md", principal()).write == "all"


def test_guest_never_matches_a_family_even_if_verified() -> None:
    p = Permissions.parse(RULES)
    g = guest(family="claude-code", client_verified=True)
    assert p.access("Work/x.md", g).write == "none"


# ---------------------------------------------------------------- M1 file upgrade (review #8)

M1_FILE = """\
# my own notes about who may write where
default: {read: all, write: none}
rules:
  - {path: "AI/", write: all}
  - {path: "Work/", write: [claude-code, laptop-claude]}
  - {path: "Desk/", write: [other, "My Laptop"]}
  - {path: "Private/", read: none, write: none}
"""


def test_m1_permissions_file_is_migrated_not_failed_closed(tmp_path) -> None:
    from selfmcp_server.modules.notes.permissions import PermissionsFile

    path = tmp_path / "permissions.yaml"
    path.write_text(M1_FILE)
    perms = PermissionsFile(path).get()
    assert not perms.fingerprint.startswith("deny-all")
    owner = principal(family="claude-code", client_verified=True)
    assert perms.access("AI/x.md", owner).write == "all"          # untouched rule kept
    assert perms.access("Notes/x.md", owner).read                  # default kept
    assert perms.access("Work/x.md", owner).write == "all"         # valid subject kept
    assert perms.access("Desk/x.md", owner).write == "none"        # only labels -> none
    assert not perms.access("Private/x.md", owner).read
    # labels and "other" never widen: an unverified client named like the label gets nothing
    labelled = principal(family="other", label="laptop-claude")
    assert perms.access("Work/x.md", labelled).write == "none"
    new = path.read_text()
    assert new.startswith("# SelfMCP note permissions") and "\nversion: 2\n" in new
    assert "# dropped: rule 'Work/' write: 'laptop-claude'" in new
    assert "# dropped: rule 'Desk/' write: 'other'" in new
    assert (tmp_path / "permissions.yaml.m1").read_text() == M1_FILE  # original kept
    # second load: already version 2, nothing rewritten, backup not overwritten
    (tmp_path / "permissions.yaml.m1").write_text("kept")
    again = PermissionsFile(path).get()
    assert again.fingerprint == perms.fingerprint
    assert (tmp_path / "permissions.yaml.m1").read_text() == "kept"


def test_versioned_file_with_bad_subject_still_fails_closed(tmp_path) -> None:
    from selfmcp_server.modules.notes.permissions import PermissionsFile

    path = tmp_path / "permissions.yaml"
    path.write_text('version: 2\nrules:\n  - {path: "W/", write: [laptop]}\n')
    assert PermissionsFile(path).get().fingerprint.startswith("deny-all")
    with pytest.raises(PermissionsError, match="unsupported version"):
        Permissions.parse("version: 3\n")


def test_default_template_is_current_version() -> None:
    from selfmcp_server.modules.notes.permissions import DEFAULT_TEMPLATE

    assert Permissions.parse(DEFAULT_TEMPLATE).default.write == "none"
    assert "\nversion: 2\n" in DEFAULT_TEMPLATE
