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
from selfmcp_installer.contracts.ui import Item
from selfmcp_installer.migrate.ledger import LANDED, LEDGER_NAME
from selfmcp_installer.migrate.placement import CLIENT_NAMES
from selfmcp_installer.wizard.views import Finale

SUMMARY_NAME = "summary.md"
UNDO = ("selfmcp-install rollback-clients", "puts every MCP entry back into your AI apps "
        "and removes `self`; it also restores CLAUDE.md or AGENTS.md if the installer "
        "rewrote them (uses the backups above; your server is not touched)")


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


PROMPTS = ("What do you know about me? Use self.",
           "Search my notes in self for what I am working on now and sum it up in 5 "
           "lines.",
           "Which tools do I have through self? Group them by what they do.")


class SummaryLines(list[str]):
    """``summary.md`` lines plus the ``Finale`` the last screen is drawn from."""

    finale: Finale | None = None


def finale(state: InstallState, selfmcp_dir: Path) -> Finale:
    """The last screen: the one link, the key numbers, prompts to try, what still
    needs the owner (calm, with the exact next step) and how to undo."""
    from selfmcp_installer.clients.rewrite import TITLES, applies, later_command

    url = state.target.canonical_url
    panel = f"{url.removesuffix('/mcp')}/panel" if url else None
    keys = "Ctrl+C" if state.os == "windows" else "Cmd+C"
    if state.target.on_server:
        return Finale(server_url=url, panel_url=panel, copy_keys=keys,
                      lead="SelfMCP runs on this server. Run the installer on your own "
                           "computer next to move your notes and connect your AI apps.")
    led = _ledger(selfmcp_dir)
    got = led.get("connected")
    conn: Mapping[str, Any] = got if isinstance(got, dict) else {}
    running = [r for r in conn.values()
               if isinstance(r, dict) and r.get("status") in ("connected", "installed")]
    attention: list[Item] = []
    for r in sorted((r for r in conn.values() if isinstance(r, dict)
                     and r.get("status") in ("setup", "review", "failed")),
                    key=lambda r: str(r.get("name"))):
        what = {"setup": "needs a sign-in or a value", "review": "waits for your OK",
                "failed": "did not start"}[str(r.get("status"))]
        attention.append(Item(label=f"{r.get('name')} {what}"[:200], state="later",
                              detail=f"Finish it in your panel: {r.get('link') or panel}"
                              if (r.get("link") or panel) else None))
    recs = [c for c in state.clients if applies(c.client, state.target.mode)]
    for c in recs:
        if not c.verified:
            attention.append(Item(
                label=f"{TITLES[c.client]} is not connected yet", state="later",
                detail=f"Its old settings stay as they were. To connect it, "
                       f"{later_command(c.client, url or '')}."[:400]))
    if state.owner.backup in (None, "none"):
        attention.append(Item(label="No off-site backup yet", state="later",
                              detail="Your server keeps your data, but a copy elsewhere "
                                     "protects it if the server is lost. Set one up in "
                                     "your panel."))
    up = state.upload
    nums = [(up.files if up else 0, "files moved (notes, skills, instructions)"),
            (up.vault_items if up else 0, "passwords and keys in your vault"),
            (len(running), "AI tools running on your server"),
            (sum(c.verified for c in recs), f"of {len(recs)} AI apps connected")]
    return Finale(server_url=url, panel_url=panel, numbers=tuple(nums), prompts=PROMPTS,
                  attention=tuple(attention), copy_keys=keys,
                  undo=(UNDO[0], "puts every MCP entry back into your AI apps, restores "
                                 "your old CLAUDE.md and removes self. Your server and "
                                 "its data are not touched."))


def write_summary(state: InstallState, selfmcp_dir: Path) -> list[str]:
    from selfmcp_installer.scan.phase import write_own_file

    lines = SummaryLines(summary_lines(state, selfmcp_dir))
    write_own_file(selfmcp_dir / SUMMARY_NAME, "\n".join(lines) + "\n")
    try:
        lines.finale = finale(state, selfmcp_dir)
    except Exception:  # the plain summary still shows; a finished install never fails
        lines.finale = None
    return lines
