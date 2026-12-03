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
