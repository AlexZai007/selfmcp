"""A one-character vault value ("1" from OAUTHLIB_INSECURE_TRANSPORT) matched the schema name
"client-backup/v1" and stopped the install with "backup would hold a secret value"
(2026-12-06). Short flag values are left as they are; real secrets are still replaced."""

from __future__ import annotations

import json
import sys

from wsmigrate_fakes import RecordingRunner

from selfmcp_installer.clients.backup import REDACTED, vault_marker, write_backup
from selfmcp_installer.clients.configs import ConfigFile


def test_short_vault_value_does_not_stop_the_backup(tmp_path) -> None:
    token = "ya29." + "x" * 40
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps({"mcpServers": {"google-workspace": {
        "command": "uvx", "args": ["workspace-mcp"],
        "env": {"OAUTHLIB_INSECURE_TRANSPORT": "1", "GOOGLE_TOKEN": token,
                "REGION": "us-central1"}}}}))
    cf = ConfigFile(client="claude_code", path=cfg, fmt="json", source="claude_code_user",
                    scope="user")
    os_name = "windows" if sys.platform == "win32" else "macos"
    b = write_backup(tmp_path / "backups", 0, cf, {"1": "vault:a", token: "vault:b"},
                     os_name, RecordingRunner())
    env = b.entries["google-workspace"]["env"]
    assert env["OAUTHLIB_INSECURE_TRANSPORT"] in {"1", REDACTED}  # key name looks secret
    assert env["REGION"] == "us-central1"
    assert env["GOOGLE_TOKEN"] == vault_marker(1) and b.refs == {"1": "vault:b"}
    assert token not in b.path.read_text()
