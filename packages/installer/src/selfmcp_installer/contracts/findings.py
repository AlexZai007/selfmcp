"""Scanner output (ARCH §13.5, PLAN M5 "Interfaces").

``Finding(kind, source_path, os, payload, sensitivity)``: one thing a scanner found on
this computer. ``mcp_entry`` findings go to ``selfmcp_core.connectors.infer`` on the
**owner** channel (``infer_entry``), so secret values come back in ``owner_values`` for
the vault and never sit in a draft. Payloads may hold raw config text and secrets, so
``repr`` hides them and ``public()`` is what may be logged, stored in the findings file or
shown to the installing agent.

Read-only and excluded findings are facts about the scan, not content: a project
``.mcp.json`` is reported and never modified or trashed (O22); hard excludes (transcripts,
Codex sessions, ``~/.selfmcp``) are never read, so their payload is empty.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from selfmcp_core.connectors.infer import (
    EMPTY_CATALOG,
    InferCatalog,
    InferResult,
    PlacementPref,
    infer,
)
from selfmcp_installer.contracts.types import CLIENT_IDS, ClientId, OsName

FindingKind = Literal[
    "obsidian_registry",   # obsidian.json: list of vault paths
    "obsidian_vault",      # a vault root; payload: files, bytes, sync_root
    "note_file",           # one Markdown/canvas file inside a vault (filter input)
    "image_file",          # an image inside a vault or memory folder (document check)
    "claude_md",           # ~/.claude/CLAUDE.md
    "claude_skill",        # ~/.claude/skills/<name>/ (and Codex skills/)
    "claude_agent",
    "claude_command",
    "claude_memory",       # ~/.claude/projects/*/memory/*.md
    "codex_agents_md",     # ~/.codex/AGENTS.md
    "mcp_entry",           # one MCP server entry in a client config
    "client_env",          # ~/.claude/settings.json ``env`` (filter input, never migrated)
    "project_mcp_config",  # a project .mcp.json: report only (O22)
    "permission_denied",   # TCC / ACL; payload.fix = instruction, then Rescan (O7)
    "cloud_placeholder",   # OneDrive/iCloud file not on disk; skipped with a warning
    "excluded",            # hard exclude; never read
]
Sensitivity = Literal[
    "none",                 # nothing sensitive expected
    "may_contain_secrets",  # free text or config: goes through the filter
    "secret",               # carries a secret by construction (e.g. an env with a token)
    "identity_document",    # an image that may be an ID scan
]
MCP_SCOPES = ("user", "project", "desktop", "cursor", "codex", "opencode")
READ_ONLY_KINDS: frozenset[FindingKind] = frozenset({
    "project_mcp_config", "excluded", "permission_denied", "cloud_placeholder",
    "obsidian_registry"})
# Payload keys required per kind (the scanner may add more).
REQUIRED_PAYLOAD: Mapping[str, tuple[str, ...]] = {
    "mcp_entry": ("client", "name", "scope", "entry"),
    "obsidian_vault": ("name",),
    "permission_denied": ("fix",),
    "excluded": ("reason",),
    "project_mcp_config": ("servers",),
}


class FindingInvalid(ValueError):
    pass


@dataclass(frozen=True)
class Finding:
    kind: FindingKind
    source_path: Path  # absolute path on this computer (resolved from the env map)
    os: OsName
    payload: Mapping[str, Any] = field(default_factory=dict, repr=False)
    sensitivity: Sensitivity = "none"

    def __post_init__(self) -> None:
        for key in REQUIRED_PAYLOAD.get(self.kind, ()):
            if key not in self.payload:
                raise FindingInvalid(f"{self.kind} finding needs payload.{key}")
        if self.kind == "excluded" and set(self.payload) - {"reason"}:
            raise FindingInvalid("an excluded finding carries no content")
        if self.kind == "mcp_entry":
            if self.payload["client"] not in CLIENT_IDS:
                raise FindingInvalid(f"unknown client {self.payload['client']!r}")
            if self.payload["scope"] not in MCP_SCOPES:
                raise FindingInvalid(f"unknown scope {self.payload['scope']!r}")
            if not isinstance(self.payload["entry"], Mapping):
                raise FindingInvalid("payload.entry must be the config entry object")
            if self.sensitivity == "none":
                raise FindingInvalid("an MCP entry may carry secrets; sensitivity is not none")
        try:
            json.dumps(self.payload)
        except (TypeError, ValueError) as e:
            raise FindingInvalid(f"payload must be JSON: {e}") from None

    @property
    def read_only(self) -> bool:
        return self.kind in READ_ONLY_KINDS

    @property
    def client(self) -> ClientId | None:
        c = self.payload.get("client")
        return c if c in CLIENT_IDS else None

    def public(self) -> dict[str, Any]:
        """Safe to log and store: no entry values, no file text."""
        out: dict[str, Any] = {"kind": self.kind, "source_path": str(self.source_path),
                               "os": self.os, "sensitivity": self.sensitivity}
        if self.kind == "mcp_entry":
            out.update(client=self.payload["client"], name=self.payload["name"],
                       scope=self.payload["scope"])
        elif self.kind in ("permission_denied", "excluded"):
            out.update({k: self.payload[k] for k in ("fix", "reason") if k in self.payload})
        elif self.kind == "obsidian_vault":
            out["name"] = self.payload["name"]
        if self.payload.get("upload_only"):
            out["upload_only"] = True
        return out


def infer_entry(f: Finding, catalog: InferCatalog = EMPTY_CATALOG, *,
                existing_ids: tuple[str, ...] = (),
                placement: PlacementPref = "auto") -> InferResult:
    """Run the shared inference on one ``mcp_entry`` finding (owner channel).
    ``placement="server"``: the owner chose "move to the server" (ADR 0085)."""
    if f.kind != "mcp_entry":
        raise FindingInvalid("only mcp_entry findings are inferred")
    text = json.dumps({"mcpServers": {f.payload["name"]: dict(f.payload["entry"])}})
    return infer(text, "owner", catalog=catalog, origin=f"config file {f.source_path}",
                 existing_ids=existing_ids, placement=placement)
