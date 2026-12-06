"""Phases 8 "upload", 9 "verify" and 12 "connectors" for the daemon (ADR 0067).

- **upload**: the reviewed filter plan → vault items + redaction map → redacted files up
  (``content.py``); then "keep on this computer / move to the server" per MCP
  (``migrate.placement``, ADR 0085), then the MCP migration (secrets to the vault,
  connector drafts) and this computer registered as a device
  (``migrate.upload.migrate_and_register``). If a reviewed file changed, the review runs
  again once inside this phase.
- **verify**: the server manifest is compared with what was sent (``manifest_ok``) and
  the backup check is read (``restic_verified``); both land in ``phases.verify.detail``
  for the cleanup gates. A mismatch is recorded, never hidden; the gates then keep every
  file.
- **connectors**: points the owner at the drafts and offered first-party connectors in
  the panel. Nothing is approved here: approval needs the owner's passkey in the panel.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from selfmcp_installer.contracts.phase import NeedsUser, Phase, PhaseFailed
from selfmcp_installer.contracts.state import InstallState, UploadSummary
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Form, FormField, WizardBridge
from selfmcp_installer.device.hub import HubError
from selfmcp_installer.filter.phase import FilterPhase
from selfmcp_installer.filter.plan import PLAN_FILE as FILTER_PLAN_FILE
from selfmcp_installer.filter.plan import FilterPlan
from selfmcp_installer.migrate.placement import (
    choosable,
    load_choices,
    placement_form,
    read_choices,
    save_choices,
)
from selfmcp_installer.migrate.plan import plan_migration
from selfmcp_installer.migrate.upload import MigrationContext, migrate_and_register
from selfmcp_installer.redaction.build import FileChanged, RedactionBundle, build
from selfmcp_installer.scan.options import load_options
from selfmcp_installer.trash.gates import MANIFEST_OK, RESTIC_VERIFIED
from selfmcp_installer.trash.groups import load_upload_manifest
from selfmcp_installer.upload.content import (
    MANIFEST_NAME,
    UploadRefused,
    store_vault_items,
    upload_files,
    write_manifest,
)
from selfmcp_installer.upload.runtime import Runtime

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext


def _origin(state: InstallState) -> str:
    url = state.target.canonical_url or ""
    return url[: -len("/mcp")] if url.endswith("/mcp") else url


@dataclass
class UploadPhase:
    ctx: FlowContext
    review: FilterPhase | None = None  # re-run when a reviewed file changed
    id: PhaseId = "upload"

    def check(self, state: InstallState) -> bool:
        up = state.upload
        return up is not None and up.device_id is not None and up.manifest_sha256 is not None

    def _bundle(self, rt: Runtime, state: InstallState) -> RedactionBundle:
        path = rt.selfmcp_dir / FILTER_PLAN_FILE
        if not path.is_file():
            raise PhaseFailed("the password check (phase 7) has not run; run: "
                              "selfmcp-install resume")
        return build(FilterPlan.from_json(path.read_text("utf-8")), rt.reader(state.os))

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        rt = Runtime.of(self.ctx)
        api, owner = await rt.server()
        result = rt.scan(state.os, fresh=True)
        ledger = rt.ledger(state)
        runner = rt.runner

        def save() -> None:
            ledger.save(state.os, runner)

        for attempt in (1, 2):
            try:
                bundle = self._bundle(rt, state)
                ui.progress("Saving found passwords and documents to your vault")
                vault = await store_vault_items(bundle, api, owner, ledger,
                                                rt.reader(state.os), save, ui)
                ui.progress("Uploading notes, skills and instructions (passwords "
                            "replaced)")
                opts = load_options(rt.selfmcp_dir)
                files, refused = await upload_files(
                    result, bundle, api, owner, rt.reader(state.os), ui,
                    held=vault.held, include_memory=bool(opts and opts.include_memory))
                break
            except FileChanged as e:
                if attempt == 2 or self.review is None:
                    raise NeedsUser(f"{e}. Press Retry to check the files again") from None
                ui.progress(f"{e}; checking the changed files again")
                state = await self.review.run(state, ui)
                if self.ctx.checkpoint is not None:
                    self.ctx.checkpoint(state)
                result = rt.scan(state.os, fresh=True)
            except UploadRefused as e:
                raise PhaseFailed(str(e)) from None
        for rel, why in refused:
            ui.progress(f"not uploaded: {rel} ({why})")
        digest = write_manifest(rt.selfmcp_dir, files)
        await ask_placement(rt, state, ui)
        mctx = MigrationContext(hub=api, owner=owner, ledger=ledger, runner=runner)
        state = await migrate_and_register(state, ui, plan=rt.full_plan(state.os),
                                           findings=result.findings, ctx=mctx)
        rt.forget_plan()  # what the server did not take stays in the clients
        up = state.upload or UploadSummary()
        return state.touch(upload=up.model_copy(update={
            "files": len(files), "manifest_sha256": digest,
            "vault_items": len(ledger.vault_refs)}))  # content + MCP values, one ledger


async def ask_placement(rt: Runtime, state: InstallState, ui: WizardBridge) -> None:
    """Keep on this computer / move to the server (ADR 0085): asked before anything is
    pushed. Saved answers are kept; only MCPs not answered yet (added to a client config
    since, e.g. before a resumed install or a reinstall) are asked about."""
    saved = load_choices(rt.selfmcp_dir)
    base = plan_migration(rt.scan(state.os).findings, rt.catalog)
    known = set(saved or {})
    form = placement_form(base, skip=known)
    if form is None:
        if saved is not None:
            return
        save_choices(rt.selfmcp_dir, {})
    else:
        new = read_choices(form, await ui.ask(form), base, skip=known)
        save_choices(rt.selfmcp_dir, {**(saved or {}), **new})
    rt.forget_plan()
    plan = rt.plan(state.os)
    here = sum(1 for it in choosable(plan) if it.action == "device_capability")
    ui.progress(f"AI tools: {here} stay on this computer, "
                f"{len(choosable(plan)) - here} move to the server")


@dataclass
class VerifyPhase:
    ctx: FlowContext
    id: PhaseId = "verify"

    def check(self, state: InstallState) -> bool:
        return False  # cheap; the server copy may have changed since

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        rt = Runtime.of(self.ctx)
        api, owner = await rt.server()
        path = rt.selfmcp_dir / MANIFEST_NAME
        sent = load_upload_manifest(path)
        try:
            server = await api.manifest(owner)
            backup = await api.backup_status(owner)
        except HubError as e:
            raise NeedsUser(f"the server did not answer the check ({e}); press Retry") \
                from None
        checked = [replace(u, server_sha256=server.get(u.server_path)) for u in sent]
        write_manifest(rt.selfmcp_dir, checked)
        bad = [u.server_path for u in checked if u.server_sha256 != u.sent_sha256]
        manifest_ok = bool(state.upload) and not bad
        if bad:
            ui.progress(f"{len(bad)} uploaded file(s) differ on the server; they will not "
                        "be offered for the Trash")
        else:
            ui.progress(f"the server holds all {len(checked)} uploaded files unchanged")
        ui.progress("backup: " + ("a verified off-site copy exists" if backup.verified
                                  else "no verified off-site copy yet"))
        return state.with_phase("verify", detail={
            MANIFEST_OK: manifest_ok, RESTIC_VERIFIED: backup.verified,
            "files": len(checked), "differ": len(bad)})


def connectors_form(state: InstallState, drafts: int, offered: tuple[str, ...],
                    connected: Mapping[str, Mapping[str, str]] | None = None) -> Form:
    if connected:  # the connect path (ADR 0103): most MCPs already run
        running = sorted(r.get("name", "") for r in connected.values()
                         if r.get("status") in ("connected", "installed"))
        todo = sorted(f"{r.get('name')} ({r.get('link') or _origin(state) + '/panel'})"
                      for r in connected.values()
                      if r.get("status") in ("setup", "review", "failed"))
        lines = [f"Running on your server now: {', '.join(running) or 'none'}."]
        if todo:
            lines.append("Finish in the panel (a sign-in or a missing value): "
                         + "; ".join(todo) + ".")
    else:
        lines = [f"{drafts} connector draft(s) from your old MCP settings wait for your "
                 f"review at {_origin(state)}/panel/connect (each one needs your approval "
                 "there).", "You can do this now or later; nothing runs until you approve "
                 "it."]
    if offered:
        lines.append("Built-in connectors that replace old entries: " + ", ".join(offered)
                     + f" (set them up at {_origin(state)}/panel/connect).")
    return Form(id="connectors.review", phase="connectors", title="Your MCP servers",
                intro=" ".join(lines),
                fields=(FormField(name="done", kind="confirm", label="Got it"),))


@dataclass
class ConnectorsPhase:
    ctx: FlowContext
    id: PhaseId = "connectors"

    def check(self, state: InstallState) -> bool:
        return False

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        rt = Runtime.of(self.ctx)
        drafts = state.upload.connector_drafts if state.upload else 0
        offered = rt.plan(state.os).offered
        if drafts or offered:
            connected = rt.ledger(state).connected
            await ui.ask(connectors_form(state, drafts, offered, connected))
        return state.with_phase("connectors", detail={"drafts": drafts,
                                                      "offered": len(offered)})


def phases(ctx: FlowContext) -> list[Phase]:
    from selfmcp_installer.filter.phase_set import filter_phase

    return [UploadPhase(ctx, filter_phase(ctx)), VerifyPhase(ctx), ConnectorsPhase(ctx)]
