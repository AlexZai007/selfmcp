"""The last screen and ``~/.selfmcp/summary.md`` (ADR 0103): what moved, what stayed,
where the backups are and how to undo. Names and counts only, never a value.

Built from the install state and the migration ledger (``migration.json``), both already
free of secrets, so it can be shown in the browser and kept on disk.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.migrate.ledger import LANDED, LEDGER_NAME
from selfmcp_installer.migrate.placement import CLIENT_NAMES

SUMMARY_NAME = "summary.md"
UNDO = ("selfmcp-install rollback-clients", "puts every MCP entry back into your AI apps "
        "and removes `self` (uses the backups above; your server is not touched)")


def _ledger(selfmcp_dir: Path) -> Mapping[str, Any]:
    try:
        data = json.loads((selfmcp_dir / LEDGER_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def summary_lines(state: InstallState, selfmcp_dir: Path) -> list[str]:
    """Markdown lines; every line is plain enough for the browser page too."""
    led = _ledger(selfmcp_dir)
    got = led.get("connected")
    conn: Mapping[str, Any] = got if isinstance(got, dict) else {}
    moved = sorted(str(r.get("name")) for r in conn.values()
                   if isinstance(r, dict) and r.get("status") in LANDED)
    finish = sorted(f"{r.get('name')} ({r.get('status')})" for r in conn.values()
                    if isinstance(r, dict) and r.get("status") in ("setup", "review",
                                                                   "failed"))
    stayed = sorted(f"{r.get('name')}: {r.get('message') or r.get('status')}"
                    for r in conn.values()
                    if isinstance(r, dict) and r.get("status") not in LANDED)
    up = state.upload
    out = ["# SelfMCP install summary", ""]
    url = state.target.canonical_url
    if url:
        out += ["## Next steps", "", f"- Open your panel: {url.removesuffix('/mcp')}/panel"]
        if state.target.mode == "cloud":
            out.append(("- On your phone: open the Claude app; `self` is already there"
                        if any(c.client == "claude_desktop" and c.verified
                                for c in state.clients) else
                        "- Connect your phone: in claude.ai open Settings > Connectors > "
                        f"Add custom connector and paste {url}") + ".")
        out.append("")
    if state.target.on_server:
        return [*out, *on_server_lines(state)]
    out += ["## Moved to your server", ""]
    if up is not None:
        out.append(f"- {up.files} file(s): notes, CLAUDE.md, skills and other content")
        out.append(f"- {up.vault_items} secret(s) from notes and settings to the vault")
    out.append(f"- {len(moved)} MCP server(s): {', '.join(moved) or 'none'}")
    if finish:
        out.append(f"- Open the panel to finish: {', '.join(finish)}")
    out += ["", "## Stayed on this computer", ""]
    for c in state.clients:
        title = CLIENT_NAMES.get(c.client, c.client)
        kept = ", ".join(c.kept) or "nothing else"
        out.append(f"- {title}: `self` added{' and verified' if c.verified else ''}; "
                   f"kept: {kept}")
    out += [f"- Not moved (the server could not take it): {s}" for s in stayed]
    out.append("- Nothing was deleted. Files moved away by the cleanup step are in the "
               "Trash; transcripts were never uploaded.")
    folders = sorted({c.backup_dir for c in state.clients if c.backup_dir})
    out += ["", "## Backups", ""]
    out += [f"- AI app configs before the change: {f}" for f in folders] or ["- none"]
    out.append("  (`*.orig` = each file exactly as it was; owner-only)")
    out += ["", "## How to undo", "", f"- `{UNDO[0]}`: {UNDO[1]}",
            "- To go back by hand: copy a `*.orig` file over the config it names in "
            "`*.full.json` (`config_path`).", ""]
    return out


def on_server_lines(state: InstallState) -> list[str]:
    """The installer ran on the server itself (ADR 0107): nothing moved from a laptop."""
    ip = state.target.public_ip or "<server IP>"
    return ["## Your notes, skills and AI apps", "",
            "- Nothing was moved: this install ran on the server itself, so there was no "
            "computer of yours to move notes, CLAUDE.md, skills or MCP servers from.",
            "- To move them and connect your AI apps, run the installer later on your own "
            f"computer and point it at this server: `selfmcp-install start --host {ip} "
            "--ssh-key <your SSH key>` (the key you log in to this server with). It finds "
            "SelfMCP already running and continues with the moving steps.",
            "- Or add MCP servers and notes in the panel.", "",
            "## SSH access", "",
            "- Password login over SSH is off. Log in with your SSH key; the recovery kit "
            "also holds the installer's key for the `selfmcp` admin user.", ""]


def write_summary(state: InstallState, selfmcp_dir: Path) -> list[str]:
    from selfmcp_installer.scan.phase import write_own_file

    lines = summary_lines(state, selfmcp_dir)
    write_own_file(selfmcp_dir / SUMMARY_NAME, "\n".join(lines) + "\n")
    return lines
