"""The installer's backup form and the M6 backup contract agree (ADR 0074 #4)."""

import pytest

from selfmcp_core.contracts import backups
from selfmcp_server.setup_api import service

pytestmark = pytest.mark.m6


def test_backup_kinds_and_fields_match():
    assert tuple(service.BACKUP_KINDS) == backups.BACKUP_KINDS
    assert dict(service.BACKUP_FIELDS) == dict(backups.BACKUP_FIELDS)
    for kind, (need, _) in backups.BACKUP_FIELDS.items():
        settings = {k: "x" for k in need}
        assert backups.BackupTarget(kind, settings).repository()  # type: ignore[arg-type]
