"""``--from <restic repository>`` back into a backup target (the inverse of
``BackupTarget.repository()``, ADR 0074 #4)."""

from __future__ import annotations

import re

from selfmcp_core.contracts.backups import BackupTarget, TargetError

_S3 = re.compile(r"^s3:(https://[^/]+)/([^/]+)/selfmcp/?$")
_R2 = re.compile(r"^s3:https://([a-z0-9]+)\.r2\.cloudflarestorage\.com/([^/]+)/selfmcp/?$")
_B2 = re.compile(r"^b2:([^:]+):selfmcp/?$")
_SFTP = re.compile(r"^sftp:([^@/:]+)@([^:/]+):(/.*?)/selfmcp/?$")


def parse_repository(repo: str) -> tuple[str, dict[str, str]]:
    """``(kind, settings)``; credentials (key ids) are added from the owner's answers."""
    repo = repo.strip()
    if m := _R2.match(repo):
        return "r2", {"account_id": m[1], "bucket": m[2]}
    if m := _S3.match(repo):
        return "s3", {"endpoint": m[1], "bucket": m[2]}
    if m := _B2.match(repo):
        return "b2", {"bucket": m[1]}
    if m := _SFTP.match(repo):
        return "sftp", {"user": m[1], "host": m[2], "path": m[3]}
    raise TargetError("not a SelfMCP backup repository (s3:https://<endpoint>/<bucket>/"
                      "selfmcp, b2:<bucket>:selfmcp, sftp:<user>@<host>:/<path>/selfmcp)")


def round_trips(repo: str, extra: dict[str, str]) -> bool:
    kind, settings = parse_repository(repo)
    return BackupTarget(kind, {**settings, **extra}).repository() == repo  # type: ignore[arg-type]
