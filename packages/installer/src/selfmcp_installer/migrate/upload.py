"""Phase 8, migration part (ARCH §13.3 row 8): secrets -> vault, connector drafts, and this
computer registered as a device with the scanned facts.

``migrate_and_register`` is called by the upload phase (WS-Flow composes phase 8 from the
notes upload and this). Order: every secret value goes to the vault first, then each draft
is created with ``secret_refs`` (slot -> vault ref) so no draft ever holds a value; then the
device is registered (owner act) with the facts. The ledger makes every step resumable.
"""

from __future__ import annotations

import json
import os
import platform
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from selfmcp_installer.clients.system import CommandRunner
from selfmcp_installer.contracts.findings import Finding
from selfmcp_installer.contracts.phase import PhaseFailed
from selfmcp_installer.contracts.state import InstallState, UploadSummary
from selfmcp_installer.contracts.ui import Form, FormField, WizardBridge
from selfmcp_installer.device.facts import collect_facts
from selfmcp_installer.device.hub import HubApi, HubError, HubUnavailable, OwnerSession
from selfmcp_installer.migrate.ledger import LANDED, LEDGER_NAME, Ledger
from selfmcp_installer.migrate.placement import CLIENT_NAMES, local_entries
from selfmcp_installer.migrate.plan import DraftPlan, MigrationPlan, PlannedSecret, item_key
from selfmcp_installer.migrate.unwrap import unwrap_cmd
from selfmcp_installer.progress import RETRY_LATER, report_problem

_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")
CONFIG_EXT = (".json", ".toml", ".yaml", ".yml", ".ini", ".env", ".conf", ".cfg")
MAX_CONFIG_FILE = 64 * 1024  # the server's limit per mounted file (ADR 0100)
CONNECT_TEXT = {"connected": "running on the server", "installed": "installed on the server",
                "setup": "installed; finish its setup in the panel",
                "review": "waiting in the panel (it needs something only you can add)",
                "failed": "saved in the panel, but it did not start",
                "unsupported": "the server cannot run it; it stays in your AI app",
                "refused": "refused by the server; it stays in your AI app",
                "error": "the server did not answer; it stays in your AI app for now "
                         "(Retry moves it)"}


def default_device_name(node: str | None = None) -> str:
    raw = (node if node is not None else platform.node()).split(".")[0]
    name = re.sub(r"[^A-Za-z0-9 ._-]+", "-", raw).strip(" .-_")[:40]
    return name if name and _NAME_OK.match(name) else "my-computer"


def device_form(default: str) -> Form:
    return Form(id="upload.device", phase="upload", title="Name this computer",
                intro="SelfMCP registers this computer as a device so your AI knows which "
                      "apps and local tools are here. Only names are sent (apps, local "
                      "tools, OS), never files or passwords.",
                fields=(FormField(name="name", kind="text", label="Device name",
                                  default=default,
                                  help="1-40 letters, digits, spaces, dots, dashes"),))


@dataclass
class MigrationContext:
    hub: HubApi
    owner: OwnerSession
    ledger: Ledger
    runner: CommandRunner
    shell: str | None = None
    os_version: str | None = None


def local_files(body: Mapping[str, Any]) -> list[dict[str, str]]:
    """Config files an entry names by a local path (args, ``--flag=path``, env values),
    read here so the server mounts them (ADR 0100). Only small config-like files."""
    vals: list[str] = []
    cmd = body.get("command")
    for a in [*(cmd if isinstance(cmd, list) else []), *(body.get("args") or [])]:
        a = str(a)
        vals.append(a.partition("=")[2] if a.startswith("-") and "=" in a else a)
    for group in ("env", "environment"):
        env = body.get(group)
        if isinstance(env, Mapping):
            vals += [str(v) for v in env.values()]
    out: list[dict[str, str]] = []
    for v in dict.fromkeys(vals):
        p = Path(os.path.expanduser(v))
        if not p.is_absolute() or p.suffix.lower() not in CONFIG_EXT:
            continue
        try:
            if not p.is_file() or p.stat().st_size > MAX_CONFIG_FILE:
                continue
            out.append({"path": v, "content": p.read_text(encoding="utf-8")})
        except (OSError, UnicodeDecodeError):
            continue
    return out[:8]


def entry_text(d: DraftPlan, plan: MigrationPlan,
               by_key: Mapping[str, Finding]) -> tuple[str, list[dict[str, str]], str]:
    """The client entry of a draft as the owner wrote it (values included, sent only to
    the owner's server over HTTPS), its config files and the client's name."""
    key = d.sources[0]
    it = plan.item(key)
    f = by_key[key]
    body: Mapping[str, Any] = f.payload["entry"]
    if it.unwrapped:
        body = unwrap_cmd(body)[0]
    text = json.dumps({"mcpServers": {str(f.payload["name"]): dict(body)}},
                      ensure_ascii=False, sort_keys=True)
    return text, local_files(body), CLIENT_NAMES.get(it.client, it.client)


async def connect_plan(plan: MigrationPlan, findings: Sequence[Finding],
                       ctx: MigrationContext, state: InstallState,
                       ui: WizardBridge) -> tuple[int, int]:
    """ADR 0103: every MCP that moves goes through the server's connect path, the same as
    pasting its client entry in the panel (ADR 0096, 0100): headers and env values go to
    the vault bound to it, its config files are mounted, and it is installed now. Values
    of superseded entries still go to the vault one by one (nothing is recreated)."""
    led = ctx.ledger
    led.plan = plan.public()
    connect = ctx.hub.connect_entry  # type: ignore[attr-defined]
    for s in (s for it in plan.items if it.action == "superseded" for s in it.secrets):
        await _store(s, ctx, state, ui)
    by_key = {item_key(f.payload): f for f in findings if f.kind == "mcp_entry"}
    landed = 0
    for d in plan.drafts:
        text, files, client = entry_text(d, plan, by_key)
        fp = led.fingerprint(text + json.dumps(files, sort_keys=True))
        done = led.connected.get(d.draft_id)
        if done is None or done.get("fp") != fp or done.get("status") not in LANDED:
            ui.progress(f"Moving MCP {d.name} to the server")
            try:
                res = await connect(ctx.owner, entry=text, files=files,
                                    origin=f"{client} ({d.name})")
            except HubUnavailable as e:
                raise PhaseFailed(f"moving MCP {d.name} failed: {e}") from None
            except HubError as e:  # unknown whether it landed: kept, retried on resume
                res = {"status": "error", "message": str(e)[:300]}
            done = {"fp": fp, "name": d.name, **{k: str(v)[:400] for k, v in res.items()
                                                 if k in ("status", "ns", "link",
                                                          "message")}}
            led.connected[d.draft_id] = done
            if done.get("status") in LANDED:
                for s in d.secrets:  # the server holds them now (bound to the MCP)
                    led.stored(s.title, s.value.get_secret_value(),
                               f"connect:{done.get('ns') or d.draft_id}")
            led.save(state.os, ctx.runner)
        st = done.get("status", "")
        landed += st in LANDED
        ui.progress(f"MCP {d.name}: {CONNECT_TEXT.get(st, st)}"
                    + (f" ({done['message']})" if done.get("message") else ""))
        if st not in LANDED and st not in ("setup", "review"):
            report_problem(ui, item=f"MCP {d.name}",
                           reason=f"not moved to the server ({done.get('message') or st})",
                           fix="It still works from your AI apps on this computer. Run: "
                               f"{RETRY_LATER}")
    return len(led.vault_refs), landed


async def _store(s: PlannedSecret, ctx: MigrationContext, state: InstallState,
                 ui: WizardBridge) -> None:
    led = ctx.ledger
    value = s.value.get_secret_value()
    if led.holds(s.title, value):
        return
    if s.title in led.vault_refs:  # the config value changed since the last run
        ui.progress(f"migration: {s.title} changed; stored as a new vault item")
    try:
        led.stored(s.title, value,
                   await ctx.hub.put_secret(ctx.owner, title=s.title, value=s.value,
                                            kind="connector"))
    except HubUnavailable as e:
        raise PhaseFailed(f"saving a migrated secret to the vault failed: {e}") from None
    except HubError as e:
        _secret_problem(ui, s.title, e)
        return
    led.save(state.os, ctx.runner)


def _secret_problem(ui: WizardBridge, title: str, e: HubError) -> None:
    """One MCP value the vault refused: recorded; its MCP keeps that entry in the AI apps
    (the client step never removes an entry whose value the vault does not hold)."""
    report_problem(ui, item=f"MCP value {title}", reason=f"not saved to the vault ({e})",
                   fix=f"Its MCP stays in your AI apps. Run: {RETRY_LATER}")


async def push_plan(plan: MigrationPlan, ctx: MigrationContext, state: InstallState,
                    ui: WizardBridge) -> tuple[int, int]:
    """Secrets to the vault, then drafts. Returns (vault items, drafts) for this plan.
    A server without the connect path (before ADR 0103) gets drafts for review."""
    led = ctx.ledger
    led.plan = plan.public()
    for s in plan.vault_secrets():
        value = s.value.get_secret_value()
        if led.holds(s.title, value):
            continue
        if s.title in led.vault_refs:  # the config value changed since the last run
            ui.progress(f"migration: {s.title} changed; stored as a new vault item")
        try:
            led.stored(s.title, value,
                       await ctx.hub.put_secret(ctx.owner, title=s.title, value=s.value,
                                                kind="connector"))
        except HubUnavailable as e:
            raise PhaseFailed(f"saving a migrated secret to the vault failed: {e}") from None
        except HubError as e:
            _secret_problem(ui, s.title, e)
            continue
        led.save(state.os, ctx.runner)
    ui.progress(f"migration: {len(led.vault_refs)} secrets in the vault")
    for d in plan.drafts:
        if d.draft_id in led.drafts:
            continue
        if any(s.title not in led.vault_refs for s in d.secrets):
            continue  # a value of it missed the vault (recorded above); retried later
        refs = {s.slot: led.vault_refs[s.title] for s in d.secrets}
        try:
            led.drafts[d.draft_id] = await ctx.hub.create_draft(
                ctx.owner, manifest=d.manifest, secret_refs=refs, origin=d.origin)
        except HubUnavailable as e:
            raise PhaseFailed(f"creating the connector draft {d.draft_id} failed: {e}") \
                from None
        except HubError as e:
            report_problem(ui, item=f"MCP {d.name}",
                           reason=f"no draft made in the panel ({e})",
                           fix=f"It stays in your AI apps. Run: {RETRY_LATER}")
            continue
        led.save(state.os, ctx.runner)
    ui.progress(f"migration: {len(plan.drafts)} connector drafts for review")
    return len(led.vault_refs), len(led.drafts)


async def register_device(plan: MigrationPlan, findings: Sequence[Finding],
                          ctx: MigrationContext, state: InstallState,
                          ui: WizardBridge) -> UUID:
    led = ctx.ledger
    if led.device_id is not None:
        return UUID(led.device_id)
    ans = await ui.ask(device_form(default_device_name()))
    name = ans.text("name").strip()
    if not _NAME_OK.match(name):
        name = default_device_name(name)
    facts = collect_facts(state.os, findings, plan.local_mcps, shell=ctx.shell,
                          os_version=ctx.os_version)
    try:
        dev = await ctx.hub.register_device(ctx.owner, name=name, os=state.os, facts=facts)
    except HubError as e:
        raise PhaseFailed(f"registering this computer failed: {e}") from None
    led.device_id, led.device_name = str(dev.id), dev.name
    led.save(state.os, ctx.runner)
    ui.progress(f"device: registered {dev.name!r} with {dev.accepted} facts")
    return dev.id


async def send_local_entries(plan: MigrationPlan, findings: Sequence[Finding],
                             ctx: MigrationContext, device_id: UUID,
                             ui: WizardBridge) -> None:
    """How the tools kept here run, without values, so the owner can move one to the
    server from the panel later (ADR 0085). Optional: a server without the endpoint, or a
    refusal, only costs that convenience."""
    put = getattr(ctx.hub, "put_local_entries", None)
    entries = local_entries(plan, findings)
    if put is None:
        return
    try:  # an empty set is sent too: it clears what an earlier install left there
        got = await put(ctx.owner, device_id=device_id, entries=entries)
    except HubError as e:
        ui.progress(f"device: the server did not keep the local tool details ({e}); "
                    "they can be pasted on the Connect page later")
        return
    if entries:
        ui.progress(f"device: {got} local tool(s) can be moved to the server from the "
                    "panel")


async def migrate_and_register(state: InstallState, ui: WizardBridge, *,
                               plan: MigrationPlan, findings: Sequence[Finding],
                               ctx: MigrationContext) -> InstallState:
    if callable(getattr(ctx.hub, "connect_entry", None)):
        vault_items, drafts = await connect_plan(plan, findings, ctx, state, ui)
        plan = plan.keeping(ctx.ledger.not_moved())
    else:
        vault_items, drafts = await push_plan(plan, ctx, state, ui)
    device_id = await register_device(plan, findings, ctx, state, ui)
    await send_local_entries(plan, findings, ctx, device_id, ui)
    up = state.upload or UploadSummary()
    return state.touch(upload=up.model_copy(update={
        "connector_drafts": drafts, "vault_items": vault_items, "device_id": device_id,
        "device_name": ctx.ledger.device_name}))


def ledger_path(selfmcp_dir: Path) -> Path:
    return selfmcp_dir / LEDGER_NAME
