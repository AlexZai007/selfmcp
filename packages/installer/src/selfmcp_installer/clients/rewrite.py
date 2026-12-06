"""Phase 10: client config rewrite, **add ``self`` → login → verify → remove** (ARCH §13.8).

Per client (Claude Code, Claude Desktop, Cursor, Codex):

1. **backup**: the client's entries, redacted (``backup.py``), before anything changes;
2. **add** ``self``: Claude Code only through ``claude mcp add`` (user scope); without the
   CLI the client must be closed (process check) before ``~/.claude.json`` is edited
   atomically. Cursor: JSON edit. Codex: ``tomlkit`` edit (comments kept,
   ``tool_timeout_sec = 300``). Claude Desktop: a wizard screen to add ``self`` as a custom
   connector in claude.ai (account level); its local config only loses migrated entries;
3. **login**: a wizard screen with exact steps (Codex: ``codex mcp login self``). Local mode
   uses a static token bound to this device, so there is no login screen;
4. **verify**: the hub must show a real ``status`` call answered through a connection of
   that client family **bound to this device** (Claude Desktop: the claude.ai account
   surface) after the screen was shown. Not seen → retry or skip; a skipped client keeps
   every entry;
5. **remove**: only the plan's migrated entries (drafts, duplicates, superseded) at user
   level; local-only, unsupported and project entries stay.

``ClientRewrite`` (state) enforces the order; this module never sets a later flag before an
earlier one holds. Every token the installer issues is checked to be bound to the device.
"""

from __future__ import annotations

import asyncio
import functools
import shlex
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from selfmcp_installer.clients import configs as C
from selfmcp_installer.clients.backup import backup_folder, write_backup
from selfmcp_installer.clients.system import CommandRunner, ProcessProbe
from selfmcp_installer.contracts.phase import PhaseFailed
from selfmcp_installer.contracts.state import ClientRewrite, InstallState
from selfmcp_installer.contracts.types import ClientId, OsName
from selfmcp_installer.contracts.ui import Choice, Form, FormField, Item, WizardBridge
from selfmcp_installer.device.hub import (
    ConnectionInfo,
    HubApi,
    HubError,
    HubUnavailable,
    OwnerSession,
    check_binding,
)
from selfmcp_installer.migrate.ledger import Ledger
from selfmcp_installer.migrate.plan import MigrationPlan
from selfmcp_installer.progress import RETRY_LATER, report_problem

TITLES: Mapping[ClientId, str] = {"claude_code": "Claude Code",
                                  "claude_desktop": "Claude Desktop and claude.ai",
                                  "cursor": "Cursor", "codex": "Codex",
                                  "opencode": "OpenCode"}
# client_family the server records for each client's connection (ARCH §5.5)
FAMILIES: Mapping[ClientId, frozenset[str]] = {
    "claude_code": frozenset({"claude-code"}), "claude_desktop": frozenset({"claude-web"}),
    "cursor": frozenset({"cursor", "other"}), "codex": frozenset({"codex"}),
    "opencode": frozenset({"opencode", "other"})}
VERIFY_TOOL = "status"
Mode = Literal["cloud", "local"]


@dataclass
class ClientsContext:
    hub: HubApi
    owner: OwnerSession
    device_id: UUID
    device_name: str
    server_url: str  # canonical https://<host>/mcp (cloud) or http://127.0.0.1:<port>/mcp
    os_name: OsName
    env: Mapping[str, str]
    plan: MigrationPlan
    ledger: Ledger
    selfmcp_dir: Path
    runner: CommandRunner
    probe: ProcessProbe
    mode: Mode = "cloud"
    poll_attempts: int = 30
    poll_interval_s: float = 2.0
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    backup_dir: Path | None = None
    tokens: dict[ClientId, str] = field(default_factory=dict, repr=False)  # local mode
    token_conns: dict[ClientId, UUID] = field(default_factory=dict)  # local mode
    # connection ids that existed before ``self`` was added to a client (this run only)
    known_before: dict[ClientId, frozenset[UUID]] = field(default_factory=dict)
    # every app's sign-in status for the login screen: ok / now / next / later
    board: dict[ClientId, str] = field(default_factory=dict)

    def files(self, client: ClientId) -> list[C.ConfigFile]:
        return [cf for cf in C.config_files(self.os_name, self.env) if cf.client == client]


# ------------------------------------------------------------------ forms

def _confirm(form_id: str, title: str, intro: str, label: str) -> Form:
    return Form(id=form_id, phase="clients", title=title, intro=intro,
                fields=(FormField(name="done", kind="confirm", label=label),))


SIGNED_IN, LATER = "signed_in", "later"
BOARD_DETAIL = {"ok": "Connected to SelfMCP",
                "later": "Skipped for now; its old settings stay"}


def later_command(client: ClientId, server_url: str) -> str:
    """The exact way to sign in later, without the installer."""
    return {
        "claude_code": "run `claude` in a terminal, type /mcp, choose self, then "
                       "Authenticate",
        "cursor": "open Cursor Settings > MCP and click Login next to self",
        "codex": "run `codex mcp login self` in a terminal",
        "opencode": "run `opencode mcp auth self` in a terminal",
        "claude_desktop": "in claude.ai open Settings > Connectors > Add custom connector "
                          f"and paste {server_url}",
    }[client]


def _open_step(client: ClientId, ctx: ClientsContext, started: bool) -> str:
    return {
        "claude_code": "Quit Claude Code if it is open, then start it again (run claude in "
                       "a terminal). Type /mcp, choose self, then Authenticate.",
        "cursor": "Open Cursor Settings > MCP. Next to self, click Login.",
        "codex": "We started the sign-in for Codex." if started
                 else "In a terminal, run: codex mcp login self",
        "opencode": "We started the sign-in for OpenCode." if started
                    else "In a terminal, run: opencode mcp auth self",
        "claude_desktop": "In claude.ai open Settings > Connectors > Add custom connector. "
                          f"Paste {ctx.server_url}, name it self, then click Connect.",
    }[client]


def login_form(client: ClientId, ctx: ClientsContext, *, started: bool = False) -> Form:
    """Plain steps (a browser tab opens, approve, come back), every app's status, and
    an explicit answer: signed in, or skip this app for now (with the exact way later)."""
    app = TITLES[client]
    pick = (f' Choose this computer, "{ctx.device_name}", on that page.'
            if client != "claude_desktop" else "")
    intro = (f"SelfMCP needs your OK once per AI app. Here is what happens:\n"
             f"1. {_open_step(client, ctx, started)}\n"
             f"2. A browser tab opens and asks you to approve SelfMCP.{pick}\n"
             "3. Click Approve, then come back to this window.\n"
             f"Nothing in {app} is removed until it answers a real call, so skipping is "
             "safe.")
    if client == "claude_desktop":
        intro += (" After this, self is also in Claude Desktop and the Claude phone app. If a"
                  " connector there still uses an older SelfMCP address, remove it first"
                  " (the installer cannot change claude.ai for you).")
    board = ctx.board or {client: "now"}
    items = tuple(Item(label=TITLES[c], detail=BOARD_DETAIL.get(s),
                       state=s)  # type: ignore[arg-type]
                  for c, s in board.items())
    return Form(id=f"clients.{client}.login", phase="clients",
                title=f"Sign in to SelfMCP from {app}", intro=intro, fields=(
                    FormField(name="apps", kind="info", view="status",
                              label="Your AI apps", items=items),
                    FormField(name="signin", kind="choice", label="Did it work?",
                              help="To do it later: "
                              + later_command(client, ctx.server_url).replace("`", "") + ".",
                              choices=(
                                  Choice(value=SIGNED_IN, label="I signed in"),
                                  Choice(value=LATER,
                                         label=f"Skip {app} for now, I will do it later")))),
                submit="Continue")


def verify_form(client: ClientId) -> Form:
    return _confirm(f"clients.{client}.verify", f"Check {TITLES[client]}",
                    f'In {TITLES[client]}, start a new chat and ask: "Call the self status '
                    'tool." Tick the box when it answered.', "It answered")


def replace_self_form(client: ClientId, file_name: str) -> Form:
    return Form(id=f"clients.{client}.replace_self", phase="clients",
                title=f"{TITLES[client]} already has an entry named self",
                intro=f"{file_name} has a self entry with another address (an older "
                      "SelfMCP server, or your own). A full copy of the file was saved in "
                      "the backups first, and rollback-clients puts the old entry back.",
                fields=(FormField(name="next", kind="choice", label="What now?",
                                  default="replace", required=False, choices=(
                    Choice(value="replace", label="Point self at the new server"),
                    Choice(value="stop", label="Stop; I will rename it myself"))),))


def retry_form(client: ClientId) -> Form:
    return Form(id=f"clients.{client}.retry", phase="clients",
                title=f"{TITLES[client]} did not reach SelfMCP yet",
                intro="No status call from this client arrived at your server. Your old "
                      "entries stay in place until it does.",
                fields=(FormField(name="next", kind="choice", label="What now?", choices=(
                    Choice(value="retry", label="Check again"),
                    Choice(value="skip", label="Skip this client (keep its entries)"))),))


def close_form(client: ClientId) -> Form:
    return _confirm(f"clients.{client}.close", f"Close {TITLES[client]}",
                    f"{TITLES[client]} is running. Quit it completely (also from the menu "
                    "bar or tray) so the installer can edit its settings safely.",
                    "It is closed")


# ------------------------------------------------------------------ steps

async def _ensure_closed(client: ClientId, ctx: ClientsContext, ui: WizardBridge) -> None:
    for _ in range(3):
        if not ctx.probe.running(client):
            return
        await ui.ask(close_form(client))
    if ctx.probe.running(client):
        raise PhaseFailed(f"{TITLES[client]} is still running; close it and resume")


async def _local_token(client: ClientId, ctx: ClientsContext) -> str:
    if client not in ctx.tokens:
        tok = check_binding(await ctx.hub.issue_token(
            ctx.owner, device_id=ctx.device_id, purpose="local_client", client=client),
            ctx.device_id, "local_client")
        ctx.tokens[client] = tok.token.get_secret_value()
        ctx.token_conns[client] = tok.connection_id
    return ctx.tokens[client]


async def _replace_foreign(client: ClientId, ctx: ClientsContext, ui: WizardBridge,
                           files: Sequence[C.ConfigFile], foreign: C.ConfigFile,
                           url: str) -> None:
    """An older ``self`` (e.g. the server before a reinstall): replaced only when the
    owner says so; the backup written before this step holds it (ADR 0103)."""
    ans = await ui.ask(replace_self_form(client, foreign.path.name))
    if ans.values.get("next", "replace") not in ("replace", None, ""):
        raise PhaseFailed(f"{TITLES[client]} already has its own entry named self in "
                          f"{foreign.path.name} (another address). Rename that entry, then "
                          "resume.")
    exe = ctx.runner.which("claude") if client == "claude_code" else None
    if exe:
        r = ctx.runner.run([exe, "mcp", "remove", "--scope", "user", C.SELF])
        if not r.ok:
            raise PhaseFailed("claude mcp remove self failed: "
                              + (r.stderr.strip().splitlines() or ["no details"])[-1])
        return
    if client in ("claude_code", "claude_desktop"):
        await _ensure_closed(client, ctx, ui)
    for cf in files:
        if C.has_self(cf) and not C.has_self(cf, url):
            C.edit(cf, functools.partial(C.remove_self, cf=cf))


async def clean_stale_selfs(client: ClientId, ctx: ClientsContext, ui: WizardBridge,
                            files: Sequence[C.ConfigFile]) -> int:
    """Never leave a client pointing at an old SelfMCP address (first real install,
    2026-12-06: a project-level ``self`` in ``~/.claude.json`` kept the old address and
    won over the new user-level one). Claude Code: every project folder's ``self`` that
    is not the new address is removed. Claude Desktop: a local ``self`` that does not
    mention the new address is removed (its connector lives in claude.ai now). The
    client backup taken before this holds a full copy of each file. Returns how many
    entries were removed; a file that cannot be edited is recorded as a problem."""
    url = ctx.server_url
    removed = 0
    for cf in files:
        try:
            if client == "claude_code":
                stale = tuple(C.stale_project_selfs(cf, url))
                if not stale:
                    continue
                for _ in range(3):  # Claude Code may rewrite the file meanwhile
                    try:
                        C.edit(cf, functools.partial(C.drop_project_selfs, projects=stale))
                        break
                    except C.ConfigError:
                        await ctx.sleep(0.5)
                else:
                    raise C.ConfigError(f"{cf.path.name} kept changing")
                removed += len(stale)
                ui.progress(f"{TITLES[client]}: removed an old self entry from "
                            f"{len(stale)} project folder(s)")
            elif client == "claude_desktop" and C.self_mentions(cf, _origin(url)) is False:
                await _ensure_closed(client, ctx, ui)
                C.edit(cf, functools.partial(C.remove_self, cf=cf))
                removed += 1
                ui.progress(f"{TITLES[client]}: removed an old self entry from "
                            f"{cf.path.name}")
        except (C.ConfigError, OSError, PhaseFailed) as e:
            dirs = ", ".join(C.stale_project_selfs(cf, url)) if client == "claude_code" \
                else ""
            fix = (f"In each of these folders run `claude mcp remove self -s local`: {dirs}"
                   if dirs else f"Remove the entry named self from {cf.path}")
            report_problem(ui, item=f"{TITLES[client]}: old self entry",
                           reason=f"still points at an old address ({e})", fix=fix)
    return removed


def _origin(url: str) -> str:
    return url[: -len("/mcp")] if url.endswith("/mcp") else url


def _foreign_self(files: Sequence[C.ConfigFile], url: str) -> C.ConfigFile | None:
    """A user-level ``self`` entry the owner made (another URL): never overwritten."""
    for cf in files:
        if C.has_self(cf) and not C.has_self(cf, url):
            return cf
    return None


async def add_self(client: ClientId, ctx: ClientsContext, ui: WizardBridge,
                   files: Sequence[C.ConfigFile]) -> bool:
    url = ctx.server_url
    headers: dict[str, str] = {}
    if ctx.mode == "local":
        if client == "claude_desktop":
            return False  # not reached: ``applies`` keeps it out of local mode
        headers = {"Authorization": f"Bearer {await _local_token(client, ctx)}"}
    if client == "claude_desktop":
        return True  # the custom connector is added in claude.ai (login screen)
    foreign = _foreign_self(files, url)
    if foreign is not None:
        await _replace_foreign(client, ctx, ui, files, foreign, url)
    if client == "claude_code":
        exe = ctx.runner.which("claude")
        if exe:
            if files and C.has_self(files[0], url):
                return True
            argv = [exe, "mcp", "add", "--transport", "http", "--scope", "user", C.SELF, url]
            for k, v in headers.items():
                argv += ["--header", f"{k}: {v}"]
            r = ctx.runner.run(argv)
            if not r.ok and "already exists" not in (r.stderr + r.stdout):
                raise PhaseFailed("claude mcp add failed: "
                                  + (r.stderr.strip().splitlines() or ["no details"])[-1])
            return True
        await _ensure_closed(client, ctx, ui)
    if not files:
        raise PhaseFailed(f"{TITLES[client]}: no config file to add self to")
    cf = files[0]
    if cf.fmt == "toml":
        C.edit(cf, lambda d: C.add_self_toml(d, url, headers=headers))
    elif client == "opencode":
        C.edit(cf, lambda d: C.add_self_opencode(d, url, headers))
    else:
        C.edit(cf, lambda d: C.add_self_json(d, url, headers))
    return True


SIGNIN_CLI: Mapping[ClientId, tuple[str, str]] = {"codex": ("codex", "login"),
                                                  "opencode": ("opencode", "auth")}


def signin_command(client: ClientId) -> str | None:
    cli = SIGNIN_CLI.get(client)
    return f"{cli[0]} mcp {cli[1]} {C.SELF}" if cli else None


async def login(client: ClientId, ctx: ClientsContext, ui: WizardBridge) -> bool:
    """Codex and OpenCode sign in through their own CLI, which waits for the browser: it
    runs in a background thread, so the wizard stays live. Every app then needs the
    owner's explicit answer: signed in, or skip for now (recorded as a problem with the
    exact way to do it later; its old entries stay)."""
    if ctx.mode == "local":
        return True
    cli = SIGNIN_CLI.get(client)
    started = False
    if cli is not None and (exe := ctx.runner.which(cli[0])):
        # it waits for the browser sign-in: run it beside the screen, never in the
        # event loop (that froze the wizard window, 2026-12-06)
        argv = [exe, "mcp", cli[1], C.SELF]
        threading.Thread(target=_run_quietly, args=(ctx, argv), daemon=True,
                         name=f"{cli[0]}-login").start()
        started = True
    ans = await ui.ask(login_form(client, ctx, started=started))
    if ans.values.get("signin") != SIGNED_IN:
        report_problem(ui, item=f"{TITLES[client]}: sign in later",
                       reason="skipped on the sign-in screen",
                       fix=later_command(client, ctx.server_url)[:1].upper()
                       + later_command(client, ctx.server_url)[1:].replace("`", "")
                       + ". Your old MCP entries stay in place until then.")
        return False
    return True


def _run_quietly(ctx: ClientsContext, argv: list[str]) -> None:
    try:
        ctx.runner.run(argv, timeout=600)
    except Exception:  # the owner answers on the screen either way
        return


Baseline = Mapping[UUID, datetime | None]  # connection id -> last call, before the screen


def _answered(conns: Sequence[ConnectionInfo], client: ClientId, ctx: ClientsContext,
              baseline: Baseline) -> bool:
    """A ``status`` call made after the screen was shown, judged by the server's own
    timestamps (a connection that is new or whose last call changed), never the local
    clock. Cursor has no family of its own on the server (``other``), so a connection that
    existed before ``self`` was added to Cursor, or another local-mode client token, does
    not count. Claude Desktop is verified at account level (any claude.ai surface)."""
    for c in conns:
        if c.client_family not in FAMILIES[client]:
            continue
        if client == "claude_desktop":
            if c.device_kind != "account_surface":
                continue
        elif c.device_id != ctx.device_id:
            continue
        if client in ctx.token_conns and c.connection_id != ctx.token_conns[client]:
            continue  # local mode: exactly the token issued to this client
        if "other" in FAMILIES[client] and c.connection_id in ctx.known_before.get(
                client, frozenset()):
            continue
        if c.last_tool != VERIFY_TOOL or c.last_call_at is None:
            continue
        before = baseline.get(c.connection_id)
        if c.connection_id not in baseline or before is None or c.last_call_at > before:
            return True
    return False


async def _connections(client: ClientId, ctx: ClientsContext) -> Sequence[ConnectionInfo]:
    try:
        return await ctx.hub.connections(ctx.owner)
    except HubError as e:
        raise PhaseFailed(f"checking {TITLES[client]} failed: {e}") from None


async def verify(client: ClientId, ctx: ClientsContext, ui: WizardBridge) -> bool:
    """A real ``status`` call through this client, bound to this device (claude.ai: the
    account surface)."""
    baseline = {c.connection_id: c.last_call_at for c in await _connections(client, ctx)}
    await ui.ask(verify_form(client))
    while True:
        for _ in range(ctx.poll_attempts):
            conns = await _connections(client, ctx)
            if _answered(conns, client, ctx, baseline):
                return True
            await ctx.sleep(ctx.poll_interval_s)
        ans = await ui.ask(retry_form(client))
        if ans.text("next") == "skip":
            return False


async def remove(client: ClientId, ctx: ClientsContext, ui: WizardBridge,
                 rec: ClientRewrite) -> tuple[str, ...]:
    """Remove the migrated entries (idempotent: names already gone count as removed)."""
    removals = ctx.plan.removals(client)
    if not removals:
        return ()
    unsafe = _unsafe_removals(client, ctx)
    if unsafe:  # never remove an entry whose secret the vault does not hold
        raise PhaseFailed(f"{TITLES[client]}: {', '.join(sorted(set(unsafe)))} not saved in "
                          "the vault with its current value; rerun the upload phase")
    done: list[str] = list(rec.removed)
    exe = ctx.runner.which("claude") if client == "claude_code" else None
    if client == "claude_desktop" or (client == "claude_code" and not exe):
        await _ensure_closed(client, ctx, ui)  # these clients rewrite their own file
    for path, names in removals.items():
        cf = next((f for f in ctx.files(client) if f.path == path), None)
        if cf is None:
            continue
        present = {e.name for e in C.read_entries(cf) if e.project is None}
        todo = [n for n in names if n in present and n != C.SELF]
        if exe:
            for n in todo:
                r = ctx.runner.run([exe, "mcp", "remove", "--scope", "user", n])
                if not r.ok:
                    raise PhaseFailed(f"claude mcp remove {shlex.quote(n)} failed")
        elif todo:
            C.edit(cf, functools.partial(_drop, cf=cf, names=tuple(todo)))
        done += [n for n in names if n not in done]
    return tuple(done)


def _drop(data: Any, *, cf: C.ConfigFile, names: tuple[str, ...]) -> None:
    C.remove_entries(data, cf, names)


def _vault_values(client: ClientId, ctx: ClientsContext) -> dict[str, str]:
    """Secret value -> vault ref, only for refs stored with exactly that value."""
    out: dict[str, str] = {}
    for it in ctx.plan.items:
        if it.client != client:
            continue
        for s in ctx.plan.item_secrets(it):
            v = s.value.get_secret_value()
            if ctx.ledger.holds(s.title, v):
                out[v] = ctx.ledger.vault_refs[s.title]
    return out


def _unsafe_removals(client: ClientId, ctx: ClientsContext) -> list[str]:
    """Planned removals whose values are not all in the vault (with that exact value)."""
    bad: list[str] = []
    for it in ctx.plan.items:
        if it.client != client or it.kept:
            continue
        if not all(ctx.ledger.holds(s.title, s.value.get_secret_value())
                   for s in ctx.plan.item_secrets(it)):
            bad.append(it.name)
    return bad


async def rewrite_client(client: ClientId, rec: ClientRewrite | None, ctx: ClientsContext,
                         ui: WizardBridge) -> ClientRewrite:
    files = ctx.files(client)
    if rec is None:
        if not files:
            raise PhaseFailed(f"{TITLES[client]}: config file not found")
        folder = ctx.backup_dir or backup_folder(ctx.selfmcp_dir, ctx.now())
        ctx.backup_dir = folder
        vals = _vault_values(client, ctx)
        for n, cf in enumerate(files):
            write_backup(folder, n, cf, vals, ctx.os_name, ctx.runner)
        rec = ClientRewrite(client=client, config_path=str(files[0].path),
                            config_paths=tuple(str(f.path) for f in files),
                            backup_dir=str(folder), kept=ctx.plan.kept(client))
    if not rec.self_added:
        if "other" in FAMILIES[client] and client not in ctx.known_before:
            ctx.known_before[client] = frozenset(
                c.connection_id for c in await _connections(client, ctx))
        if not await add_self(client, ctx, ui, files):
            return rec
        rec = rec.model_copy(update={"self_added": True})
        ui.progress(f"{TITLES[client]}: self added")
    if ctx.mode == "cloud" or client != "claude_desktop":
        await clean_stale_selfs(client, ctx, ui, files)  # every run: resumes included
    if not rec.login_done:
        if not await login(client, ctx, ui):
            return rec
        rec = ClientRewrite.model_validate({**rec.model_dump(), "login_done": True})
    if not rec.verified:
        if not await verify(client, ctx, ui):
            ui.progress(f"{TITLES[client]}: not verified; its entries stay")
            return rec
        rec = ClientRewrite.model_validate({**rec.model_dump(), "verified": True})
        ui.progress(f"{TITLES[client]}: answered a real call")
    removed = await remove(client, ctx, ui, rec)
    rec = ClientRewrite.model_validate({**rec.model_dump(), "removed": removed})
    if removed:
        ui.progress(f"{TITLES[client]}: removed {len(removed)} migrated entries")
    return rec


def applies(client: ClientId, mode: str) -> bool:
    """Claude Desktop's connector lives in claude.ai, which cannot reach a local server:
    in local mode it is not rewritten at all (every entry stays) and no gate waits for it."""
    return not (mode == "local" and client == "claude_desktop")


def present_clients(ctx: ClientsContext) -> list[ClientId]:
    seen: list[ClientId] = []
    for cf in C.config_files(ctx.os_name, ctx.env):
        if cf.client not in seen:
            seen.append(cf.client)
    return seen


async def rewrite_all(state: InstallState, ui: WizardBridge,
                      ctx: ClientsContext) -> InstallState:
    """Rewrite every client present; save each record as it finishes (resume)."""
    recs: dict[ClientId, ClientRewrite] = {c.client: c for c in state.clients}
    todo = [c for c in present_clients(ctx) if applies(c, ctx.mode)]
    ctx.board = {c: "ok" if recs.get(c) is not None and recs[c].verified else "next"
                 for c in todo}
    for client in present_clients(ctx):
        if not applies(client, ctx.mode):
            ui.progress(f"{TITLES[client]}: claude.ai cannot reach a local server; its "
                        "entries stay")
            continue
        ctx.board[client] = "now"
        try:
            rec = await rewrite_client(client, recs.get(client), ctx, ui)
        except HubUnavailable as e:  # the server is gone: pause (Retry / Skip)
            raise PhaseFailed(f"{TITLES[client]}: {e}") from None
        except Exception as e:
            ctx.board[client] = "later"
            report_problem(ui, item=TITLES[client],
                           reason=f"not switched to SelfMCP ({_plain_error(e)})",
                           fix=f"Its old MCP entries stay and keep working. Run: "
                               f"{RETRY_LATER}")
            continue
        ctx.board[client] = "ok" if rec.verified else "later"
        recs[client] = rec
        state = state.touch(clients=tuple(recs.values()))
    return state


def _plain_error(e: Exception) -> str:
    text = " ".join(str(e).split())[:300]
    if isinstance(e, PhaseFailed | HubError | C.ConfigError):
        return text or type(e).__name__
    return f"unexpected error: {type(e).__name__}" + (f": {text}" if text else "")


def complete(state: InstallState, plan: MigrationPlan) -> bool:
    """Every client verified and every planned removal done."""
    by = {c.client: c for c in state.clients}
    for client in plan.clients():
        if not applies(client, state.target.mode):
            continue
        rec = by.get(client)
        want = {n for names in plan.removals(client).values() for n in names}
        if rec is None or not rec.verified or not want <= set(rec.removed):
            return False
    return bool(by)
