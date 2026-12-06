"""Keep on this computer / move to the server: the owner's choice per MCP (ADR 0085).

Phase 8 shows one form before anything is pushed: every MCP entry the migration found
(user scope; project entries always stay) with a choice and a smart default from
inference (``MigrationItem.placement``) and its reason. "Move to the server" is disabled,
with the reason, for an entry that cannot run there (local paths, own scripts, a server
on this computer, a catalog local-only package). The answers are saved in
``~/.selfmcp/placement.json`` (item keys and choices only, no values) so a resumed install
and phase 10 build the same plan.

``local_entries`` is what the server keeps per device for a later "move to the server"
from the panel: for every MCP kept on this computer, either how it runs **without
values** (command, arguments, env and header names, URL without credentials) or only
``{"fixed": true}`` when it cannot run on a server. An entry with a secret-shaped argument
or URL is not described at all (the panel then asks the owner to paste it).
"""

from __future__ import annotations

import json
import os
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from selfmcp_core.connectors.secretscan import is_secret, secret_value_reason, split_url
from selfmcp_core.contracts.types import Placement
from selfmcp_installer.contracts.findings import Finding
from selfmcp_installer.contracts.ui import Answers, Choice, Form, FormField
from selfmcp_installer.migrate.describe import describe
from selfmcp_installer.migrate.plan import MigrationItem, MigrationPlan, fact_name, item_key
from selfmcp_installer.migrate.unwrap import unwrap_cmd

CHOICES_FILE = "placement.json"
FORM_ID = "upload.placement"
CLIENT_NAMES = {"claude_code": "Claude Code", "claude_desktop": "Claude Desktop",
                "cursor": "Cursor", "codex": "Codex", "opencode": "OpenCode"}
KEEP = "This computer"
MOVE = "Server"


# ------------------------------------------------------------------ choices file

def load_choices(selfmcp_dir: Path) -> dict[str, Placement] | None:
    """The saved choices, or ``None`` if the owner was not asked yet."""
    try:
        data = json.loads((selfmcp_dir / CHOICES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return None
    return {str(k): v for k, v in raw.items() if v in ("device", "server")}


def save_choices(selfmcp_dir: Path, choices: Mapping[str, Placement]) -> None:
    selfmcp_dir.mkdir(parents=True, exist_ok=True)
    path = selfmcp_dir / CHOICES_FILE
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"choices": dict(sorted(choices.items()))}, fh, indent=1)
    os.replace(tmp, path)


# ------------------------------------------------------------------ the form

def choosable(plan: MigrationPlan, skip: Collection[str] = ()) -> list[MigrationItem]:
    """Entries the owner decides: server drafts (and duplicates) and local ones; never
    project entries (they belong to that project and always stay). ``skip``: item keys
    already answered (a saved choice), not asked again."""
    return [it for it in plan.items
            if it.scope != "project" and it.key not in skip
            and it.action in ("draft", "duplicate", "device_capability")]


def _reason(it: MigrationItem) -> str:
    reasons = (it.placement or {}).get("reasons") or []
    text = "; ".join(str(r) for r in reasons) or (it.reason or "")
    return text[:380]


def placement_form(plan: MigrationPlan, skip: Collection[str] = ()) -> Form | None:
    items = choosable(plan, skip)
    if not items:
        return None
    fields = []
    on_server = 0
    for i, it in enumerate(items):
        why = _reason(it)
        what = describe(it.name, it.inference)
        where = MOVE if it.default_placement == "server" else KEEP
        if it.movable:
            because = (f"Suggested: {where.lower()}. Because {why}." if why
                       else f"Suggested: {where.lower()}.")
        else:
            because = ("Suggested: this computer. It cannot run on a server"
                       + (f": {why}." if why else "."))
        on_server += it.default_placement == "server" and it.movable
        stuck = f"cannot run on a server: {why}" if why else "cannot run on a server"
        fields.append(FormField(
            name=f"e{i}", kind="choice", required=False, default=it.default_placement,
            view="pick",
            label=f"{it.name[:120]} ({CLIENT_NAMES.get(it.client, it.client)})",
            help=f"{what}\n{because}"[:1000],
            choices=(Choice(value="device", label=KEEP,
                            hint="stays in this AI app next to self"),
                     Choice(value="server", label=MOVE, disabled=not it.movable,
                            hint="runs on your server, keys in your vault" if it.movable
                            else stuck[:400]))))
    return Form(id=FORM_ID, phase="upload", title="Where should each AI tool run?",
                intro=f"We suggest {on_server} of {len(items)} for your server: they then "
                      "work from every device, with their keys in your vault. Tools that "
                      "drive this computer (its browser with your sign-ins, desktop apps, "
                      "your files) only work here, so they stay in the AI app next to "
                      "self. Each row starts at the suggestion; switch any you like.",
                fields=tuple(fields), submit="Save choices", layout="rows")


def read_choices(form: Form, answers: Answers, plan: MigrationPlan,
                 skip: Collection[str] = ()) -> dict[str, Placement]:
    """Item key -> choice; an unanswered field keeps the suggestion. ``skip`` must be the
    same as for ``placement_form``."""
    out: dict[str, Placement] = {}
    for i, it in enumerate(choosable(plan, skip)):
        f = form.field(f"e{i}")
        v = answers.values.get(f.name, f.default)
        if v == "server" and it.movable:
            out[it.key] = "server"
        elif v in ("device", "server"):
            out[it.key] = "device"
    return out


# ------------------------------------------------------------------ device entries

def _describe(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """How an entry runs, without values; ``None`` if anything in it is secret-shaped."""
    out: dict[str, Any] = {}
    url = entry.get("url") or entry.get("serverUrl")
    if isinstance(url, str) and url:
        if split_url(url)[1] or secret_value_reason(url) is not None:
            return None
        out["url"] = url
        t = entry.get("type") or entry.get("transport")
        if t in ("http", "sse", "streamable-http"):
            out["type"] = t
        headers = entry.get("headers") or entry.get("http_headers") or {}
        out["headers"] = sorted(str(h) for h in headers) if isinstance(headers, Mapping) \
            else []
    else:
        cmd = entry.get("command")
        if not isinstance(cmd, str) or not cmd or secret_value_reason(cmd) is not None:
            return None
        out["command"] = cmd
    args = [str(a) for a in entry.get("args") or []]
    prev: str | None = None
    for a in args:
        flag, eq, val = a.partition("=")
        if secret_value_reason(a) is not None or (
                a.startswith("-") and eq and is_secret(flag.lstrip("-"), val)) or (
                prev is not None and is_secret(prev, a)):
            return None
        prev = a.lstrip("-") if a.startswith("-") and not eq else None
    out["args"] = args
    env = entry.get("env") or {}
    out["env"] = sorted(str(k) for k in env) if isinstance(env, Mapping) else []
    return out


def local_entries(plan: MigrationPlan, findings: Sequence[Finding]) -> dict[str, Any]:
    """Fact name -> description (movable) or ``{"fixed": true}``, for every MCP kept on
    this computer that is a ``local_mcps`` fact."""
    by_key = {item_key(f.payload): f for f in findings if f.kind == "mcp_entry"}
    out: dict[str, Any] = {}
    for it in plan.items:
        fn = fact_name(it.name)
        if it.action != "device_capability" or fn is None or fn in out \
                or fn not in plan.local_mcps:
            continue
        f = by_key.get(it.key)
        if not it.movable or f is None:
            out[fn] = {"fixed": True}
            continue
        entry: Mapping[str, Any] = f.payload["entry"]
        if it.unwrapped:
            entry = unwrap_cmd(entry)[0]
        described = _describe(entry)
        if described is not None:
            out[fn] = described
    return out
