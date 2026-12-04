"""Phase 8, migration part (ARCH §13.3 row 8): secrets -> vault, connector drafts, and this
computer registered as a device with the scanned facts.

``migrate_and_register`` is called by the upload phase (WS-Flow composes phase 8 from the
notes upload and this). Order: every secret value goes to the vault first, then each draft
is created with ``secret_refs`` (slot -> vault ref) so no draft ever holds a value; then the
device is registered (owner act) with the facts. The ledger makes every step resumable.
"""

from __future__ import annotations

import platform
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from selfmcp_installer.clients.system import CommandRunner
from selfmcp_installer.contracts.findings import Finding
from selfmcp_installer.contracts.phase import PhaseFailed
from selfmcp_installer.contracts.state import InstallState, UploadSummary
from selfmcp_installer.contracts.ui import Form, FormField, WizardBridge
from selfmcp_installer.device.facts import collect_facts
from selfmcp_installer.device.hub import HubApi, HubError, OwnerSession
from selfmcp_installer.migrate.ledger import LEDGER_NAME, Ledger
from selfmcp_installer.migrate.placement import local_entries
from selfmcp_installer.migrate.plan import MigrationPlan

_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")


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


async def push_plan(plan: MigrationPlan, ctx: MigrationContext, state: InstallState,
                    ui: WizardBridge) -> tuple[int, int]:
    """Secrets to the vault, then drafts. Returns (vault items, drafts) for this plan."""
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
        except HubError as e:
            raise PhaseFailed(f"saving a migrated secret to the vault failed: {e}") from None
        led.save(state.os, ctx.runner)
    ui.progress(f"migration: {len(led.vault_refs)} secrets in the vault")
    for d in plan.drafts:
        if d.draft_id in led.drafts:
            continue
        refs = {s.slot: led.vault_refs[s.title] for s in d.secrets}
        try:
            led.drafts[d.draft_id] = await ctx.hub.create_draft(
                ctx.owner, manifest=d.manifest, secret_refs=refs, origin=d.origin)
        except HubError as e:
            raise PhaseFailed(f"creating the connector draft {d.draft_id} failed: {e}") \
                from None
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
    vault_items, drafts = await push_plan(plan, ctx, state, ui)
    device_id = await register_device(plan, findings, ctx, state, ui)
    await send_local_entries(plan, findings, ctx, device_id, ui)
    up = state.upload or UploadSummary()
    return state.touch(upload=up.model_copy(update={
        "connector_drafts": drafts, "vault_items": vault_items, "device_id": device_id,
        "device_name": ctx.ledger.device_name}))


def ledger_path(selfmcp_dir: Path) -> Path:
    return selfmcp_dir / LEDGER_NAME
