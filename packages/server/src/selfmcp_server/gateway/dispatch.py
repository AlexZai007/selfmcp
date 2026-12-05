"""Dispatcher (PLAN M1 WS4): resolve -> state checks -> scope gate -> ``vault:use`` ->
secret slots -> effect policy + session taint -> call with a 25 s soft deadline (else job)
-> scrub -> size cap -> taint mark -> call log.

M3 (WS-Gateway, ADR 0041): the scope gate is ``contracts.scopes`` through
``auth.scopes.entry_missing`` (effect, ``msg:read`` for ``sensitive_output`` tools, a tool's
own scope, ``vault:use`` for ``$secret``); a call that read sensitive data taints its
connection, and while tainted the calls ``gateway.taint.must_draft`` names become drafts.

Process model (ARCH §5.7, fix F3): jobs continue in the process that started them, so the
app runs one worker. ``check_process_model`` refuses ``SELFMCP_WEB_WORKERS > 1`` unless
``SELFMCP_STICKY_SESSIONS=1``. A job cancelled by a graceful shutdown is stored as
``interrupted``; a job still ``running`` that was created before this process booted
(crash) is marked ``interrupted`` when its status is read (ADR 0024 #3).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import (
    CallContext,
    CallLog,
    CallOutcome,
    CallRecord,
    CallStatus,
    CatalogEntry,
    CatalogStore,
    Outbox,
    Principal,
    SecretError,
    SecretResolver,
    ToolResult,
    VaultLocked,
)
from selfmcp_core.contracts import scopes as contract_scopes
from selfmcp_core.contracts.connectors import is_reserved_tool
from selfmcp_core.contracts.inbox import TaintReason, TaintTracker
from selfmcp_core.contracts.spaces import (
    NEVER_FOR_GUESTS,
    NEVER_FOR_GUESTS_PREFIXES,
    CatalogFacts,
    LinkGone,
)
from selfmcp_core.ids import call_id as new_call_id
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.auth.scopes import entry_missing
from selfmcp_server.calllog.hashing import ArgsHasher
from selfmcp_server.gateway import secrets_inject
from selfmcp_server.gateway import taint as taint_rules
from selfmcp_server.gateway.jobs import JobManager, result_from_json
from selfmcp_server.gateway.registry import GatewayRegistry
from selfmcp_server.gateway.upstream_remote import UpstreamError
from selfmcp_server.tiering.visibility import can_see

log = logging.getLogger(__name__)
JOB_ETA_S = 30
VAULT_USE = "vault:use"
ALL_ACCESS = "mcp"
INTERRUPTED = "interrupted"


class ProcessModelError(RuntimeError):
    """More than one web worker without sticky sessions (ARCH §5.7)."""


def check_process_model(environ: Mapping[str, str] | None = None) -> int:
    """Refuse ``SELFMCP_WEB_WORKERS > 1`` unless ``SELFMCP_STICKY_SESSIONS=1`` (F3).

    Legacy sessions, background jobs and listen streams live in one process; with a
    second worker they would silently break. Returns the worker count."""
    env = os.environ if environ is None else environ
    raw = (env.get("SELFMCP_WEB_WORKERS") or "1").strip()
    try:
        workers = int(raw)
    except ValueError:
        raise ProcessModelError(f"SELFMCP_WEB_WORKERS must be an integer, got {raw!r}") from None
    if workers < 1:
        raise ProcessModelError("SELFMCP_WEB_WORKERS must be at least 1")
    if workers > 1 and env.get("SELFMCP_STICKY_SESSIONS", "").strip() != "1":
        raise ProcessModelError(
            f"SELFMCP_WEB_WORKERS={workers}: alpha runs one web worker (sessions, jobs and "
            "listen streams are per process). Set SELFMCP_STICKY_SESSIONS=1 only behind "
            "sticky routing; that setup is unsupported in alpha (ARCH §5.7).")
    return workers


def has_vault_use(principal: Principal) -> bool:
    """``$secret`` resolution needs ``vault:use`` (fix F2); ``mcp`` = everything."""
    return principal.is_owner and VAULT_USE in contract_scopes.expand(principal.scopes)


class DraftToolChanged(UpstreamError):
    """The tool an approved draft was made for is gone, held or replaced: not executed."""

    code = "tool_changed"


def _error(code: str, message: str, **extra: Any) -> ToolResult:
    return ToolResult.text(message, structured={"error": {"code": code, "message": message,
                                                          **extra}}, is_error=True)


def _guest_unavailable(name: str) -> ToolResult:
    """One answer for unknown, ungranted, changed and locked-vault tools (G12, G15)."""
    return _error("unavailable", f"{name[:80]} is not available in this space.")


def running_result(job_id: str) -> ToolResult:
    text = (f"Still running (job {job_id}). Tell the owner it is in progress; check "
            f"status(job_id={job_id}) in ~{JOB_ETA_S} s. Do not call the tool again.")
    return ToolResult.text(text, structured={"status": "running", "job_id": job_id,
                                             "eta_s": JOB_ETA_S})


def result_size(r: ToolResult) -> int:
    return len(json.dumps({"c": r.content, "s": r.structured}, ensure_ascii=False,
                          default=str).encode("utf-8"))


@dataclass
class Deps:
    catalog: Callable[[], CatalogStore]
    calllog: Callable[[], CallLog | None]
    secrets: Callable[[], SecretResolver | None]
    outbox: Callable[[], Outbox | None]
    # Owner notification about a new draft (notify sinks, ADR 0035): called in the
    # background with (draft id, raw preview, instance id); it decides per sink what to send.
    on_draft: Callable[[], Callable[[str, str, str], Awaitable[Any]] | None] = lambda: None
    # Session taint (M3, ``gateway/taint.py``); None = taint is not tracked.
    taint: Callable[[], TaintTracker | None] = lambda: None
    # Owner activity for the vault's inactivity timer (ARCH §6.3): called with the
    # principal on every owner tool call that resolved to a live tool and passed the scope
    # checks (ADR 0051 #4). None = no vault in this process.
    activity: Callable[[], Callable[[Principal], Awaitable[Any]] | None] = lambda: None
    # M7 (ADR 0088): ``contracts.spaces.SpaceService``. Guest calls are gated by its
    # ``scope_for(principal)`` (read on every call, no cache); None = guests get nothing.
    spaces: Callable[[], Any] = lambda: None
    # M7: ``contracts.spaces.LinkRegistry``; a guest call's task is tracked per link so a
    # revoke cancels it (G22). None = not tracked (no spaces module).
    link_registry: Callable[[], Any] = lambda: None
    # ADR 0096: the owner's permission settings (``modules.permissions.Permissions``);
    # None = the rules from before (sends become drafts, taint holds, writes run)
    permissions: Callable[[], Any] = lambda: None


class GatewayDispatcher:
    def __init__(self, deps: Deps, registry: GatewayRegistry, jobs: JobManager, *,
                 hasher: Callable[[], ArgsHasher], max_result_bytes: int = 200_000,
                 clock: Clock = system_clock, scrubber: Scrubber | None = None,
                 process_guard: bool = True) -> None:
        if process_guard:
            check_process_model()
        self.deps = deps
        # Same clock as the job rows: every job this process creates has
        # ``created_at >= booted_at``, so no per-process id set is needed (F3).
        self.booted_at = jobs.clock.now()
        self.registry = registry
        self.jobs = jobs
        self._hasher = hasher
        self.max_result_bytes = max_result_bytes
        self.clock = clock
        self.scrubber = scrubber or default_scrubber
        self._notices: set[asyncio.Task[Any]] = set()

    def _draft_notice(self, draft_id: str, entry: CatalogEntry, args: dict[str, Any], *,
                      guest: bool = False) -> None:
        """Tell the owner's notify sinks about a new draft without holding the call: a slow
        sink must not delay the model-facing "not sent yet" answer, and a failing one must
        not fail it. A guest draft carries no preview (G16): guest text stays in the panel."""
        hook = self.deps.on_draft()
        if hook is None:
            return
        preview = (f"guest draft: {entry.exposed_name}" if guest else
                   f"{entry.exposed_name}: " + json.dumps(args, ensure_ascii=False,
                                                          sort_keys=True, default=str)[:2000])

        async def go() -> None:
            try:
                await hook(draft_id, self.scrubber.scrub(preview), entry.upstream_id)
            except Exception:
                log.warning("draft notification failed", exc_info=True,
                            extra={"fields": {"draft_id": draft_id}})

        task = asyncio.get_running_loop().create_task(go(), name="draft-notice")
        self._notices.add(task)
        task.add_done_callback(self._notices.discard)

    async def drain_notices(self) -> None:
        """Wait for draft notifications still in flight (shutdown, tests)."""
        if self._notices:
            await asyncio.gather(*list(self._notices), return_exceptions=True)

    # ------------------------------------------------------------ result shaping
    def finalize(self, r: ToolResult) -> ToolResult:
        """Scrub every string, then cap the size (files store arrives in M4). A question
        for the human at the client (``input_required``, ADR 0044) rides on the notice; the
        too-large replacement drops it, so the question then stays Inbox-only."""
        ask = r.input_required
        if ask is not None:  # ``request_state`` is signed: never rewritten
            ask = replace(ask, message=self.scrubber.scrub(ask.message),
                          schema=self.scrubber.scrub_obj(ask.schema))
        r = ToolResult(content=self.scrubber.scrub_obj(r.content),
                       structured=self.scrubber.scrub_obj(r.structured), is_error=r.is_error,
                       input_required=ask)
        size = result_size(r)
        if size <= self.max_result_bytes:
            return r
        texts = [str(b.get("text", "")) for b in r.content if b.get("type") == "text"]
        preview = " ".join(texts)[:2000]
        return ToolResult.text(
            f"Result too large to return ({size} bytes, limit {self.max_result_bytes}). "
            f"Preview: {preview}",
            structured={"too_large": True, "size": size, "preview": preview},
            is_error=r.is_error)

    # ------------------------------------------------------------ dispatch
    async def dispatch(self, exposed_name: str, args: dict[str, Any],
                       ctx: CallContext) -> CallOutcome:
        t0 = time.perf_counter()
        fixes: list[str] = list(ctx.normalize_fixes)
        entry: CatalogEntry | None = None
        error_code: str | None = None
        try:
            out, entry, error_code = await self._dispatch(exposed_name, args, ctx, fixes)
        except Exception as exc:  # never leak a traceback or a value to the model
            log.exception("dispatch failed", extra={"fields": {"call_id": ctx.call_id,
                                                               "tool": exposed_name}})
            out = CallOutcome(_error("internal_error", "Internal error while calling the "
                                     f"tool ({type(exc).__name__})."), "error", exposed_name,
                              None)
            error_code = "internal_error"
        out.normalize_fixes = fixes
        await self._record(exposed_name, args, ctx, out, entry, error_code, t0)
        return out

    async def _dispatch(self, exposed_name: str, args: dict[str, Any], ctx: CallContext,
                        fixes: list[str]) -> tuple[CallOutcome, CatalogEntry | None, str | None]:
        catalog = self.deps.catalog()
        entry = await catalog.get(exposed_name)
        if entry is None and ctx.principal.is_guest:
            # No name repair and no candidates for guests: nothing is learned about tools
            # outside the link's grants (G12).
            return (CallOutcome(_guest_unavailable(exposed_name), "denied", exposed_name,
                                None), None, "unavailable")
        if entry is None:
            res = await catalog.resolve(exposed_name)
            if res.entry is None:
                names = [c.exposed_name for c in res.candidates
                         if can_see(ctx.principal, c)][:3]
                hint = f" Did you mean: {', '.join(names)}?" if names else ""
                return (CallOutcome(_error("unknown_tool", f"Unknown tool {exposed_name!r}."
                                           f"{hint} Use search_tools to find tools.",
                                           candidates=names), "hallucinated", exposed_name,
                                    None), None, "unknown_tool")
            entry = res.entry
            fixes.append(f"name_{res.how}")
        name, uid = entry.exposed_name, entry.upstream_id

        def outcome(result: ToolResult, status: CallStatus, **kw: Any) -> CallOutcome:
            return CallOutcome(result, status, name, uid, **kw)

        if entry.status != "active":
            return (outcome(_error("tool_quarantined", f"Tool {name} is held for owner review "
                                   f"({entry.status}) and cannot be called now."),
                            "quarantined"), entry, "tool_" + entry.status)
        if ctx.principal.is_guest:
            return await self._dispatch_guest(entry, args, ctx, outcome)
        if not can_see(ctx.principal, entry):
            # Same gate as every view (F1, ADR 0024 #1): scopes, upstream allow-list and
            # reserved ``__*`` tools; the front checks first, this is defence in depth.
            return (outcome(self._scope_error(ctx.principal, entry), "denied"), entry,
                    "insufficient_scope")

        refs = secrets_inject.find_refs(args)
        if refs and not has_vault_use(ctx.principal):
            # F2: checked before slots, drafts and the resolver; nothing is looked up.
            return (outcome(_error("insufficient_scope", "This connection may not use vault "
                                   "secrets (scope vault:use). The owner can widen it in "
                                   "panel -> Connections.", missing_scope=VAULT_USE),
                            "denied"), entry, "insufficient_scope")
        try:
            secrets_inject.check_slots(refs, entry.secret_slots)
        except SecretError as exc:
            return (outcome(_error(exc.code, str(exc)), "denied"), entry, exc.code)
        provider = self.registry.provider(uid)
        held = await self._taint_of(ctx.principal)
        perms = self.deps.permissions()
        # ADR 0096: the owner decides what their AI does without asking. Without a store
        # (or for guests, who never get here) the old rules hold.
        taint_ok = perms is not None and perms.allowed(ctx.principal, "tools.tainted")
        if entry.effect == "send" and not (
                perms is not None and perms.effect_allowed(ctx.principal, "send", uid)
                and (held is None or taint_ok)):
            # A send is a draft with or without taint; the flag only makes the approve
            # page warn that the session had just read sensitive content.
            return await self._draft(entry, args, ctx, outcome, provider=provider,
                                     tainted=held is not None)
        if provider is None:
            await self.registry.load()
            provider = self.registry.provider(uid)
        if entry.effect == "write" and perms is not None \
                and getattr(provider, "kind", None) != "builtin" \
                and not perms.effect_allowed(ctx.principal, "write", uid):
            # the owner set this MCP's (or every MCP's) changes to "ask": a draft
            return await self._draft(entry, args, ctx, outcome, provider=provider,
                                     tainted=held is not None)
        if held is not None and not taint_ok and taint_rules.must_draft(entry, provider):
            # ARCH §4.10: the connection read sensitive data moments ago; what could carry
            # it out waits for the owner. Nothing ran and no secret was resolved.
            return await self._draft(entry, args, ctx, outcome, provider=provider,
                                     tainted=True)
        if provider is None:
            return (outcome(_error("upstream_unavailable", f"The service behind {name} is not "
                                   "connected."), "error"), entry, "upstream_unavailable")
        # Owner activity keeps the vault awake (ARCH §6.3), but only a call that resolved to
        # a live tool, passed every scope check and is about to run: a guessed name, a held
        # tool, a refused scope or a call that only became a draft is not the owner working.
        await self._touch(ctx.principal)
        return await self._execute(entry, args, refs, ctx, outcome, provider)

    async def _execute(self, entry: CatalogEntry, args: dict[str, Any],
                       refs: list[tuple[str, Any]], ctx: CallContext,
                       outcome: Callable[..., CallOutcome], provider: Any,
                       ) -> tuple[CallOutcome, CatalogEntry | None, str | None]:
        """Run a call that passed every gate: secrets in, soft deadline, scrub, taint."""
        name, uid = entry.exposed_name, entry.upstream_id
        try:
            real_args = await self._inject(args, refs, uid)
        except VaultLocked:
            return self._locked(entry, ctx, outcome)
        except SecretError as exc:
            return (outcome(_error(exc.code, self.scrubber.scrub(str(exc))), "denied"), entry,
                    exc.code)

        def finalize_job(raw: ToolResult) -> ToolResult:
            # A call that went to the background is judged again when its result exists:
            # a slow builtin read of a sensitive note taints like a fast one.
            self._mark_taint_soon(ctx.principal, entry, provider, raw)
            return self.finalize(raw)

        try:
            result, jid = await self.jobs.run(
                provider.call(entry.name, real_args, ctx), call_id=ctx.call_id,
                exposed_name=name, connection_id=ctx.principal.connection_id,
                finalize=finalize_job, principal_id=ctx.principal.principal_id,
                on_task=self._guest_task_hook(ctx.principal))
        except TimeoutError:
            return (outcome(_error("timeout", "The tool did not answer in time."), "timeout"),
                    entry, "timeout")
        except VaultLocked:  # header secrets of a remote upstream
            return self._locked(entry, ctx, outcome)
        except SecretError as exc:
            return (outcome(_error(exc.code, self.scrubber.scrub(str(exc))), "denied"), entry,
                    exc.code)
        except UpstreamError as exc:
            return (outcome(_error(exc.code, f"The service failed: {exc}"), "error"), entry,
                    exc.code)
        if jid is not None:
            marked = await self._mark_taint(ctx.principal, entry, provider, None)
            return (outcome(running_result(jid), "running", job_id=jid, tainted=marked),
                    entry, None)
        assert result is not None
        final = self.finalize(result)
        if result.revealed and taint_rules.is_builtin(provider) and not result.is_error:
            # the value is the answer the owner allowed (ADR 0096): only its blocks skip
            # the scrubber, the structured part is scrubbed as always
            final = replace(final, content=result.content)
        # Judged on the raw result: the too-large replacement drops the ``sensitive`` flag
        # but still carries a preview of the text.
        marked = await self._mark_taint(ctx.principal, entry, provider, result)
        code = "too_large" if final.structured and final.structured.get("too_large") else None
        if final.is_error:
            code = code or "tool_error"
        commit = (final.structured or {}).get("note_commit")
        return outcome(final, "error" if final.is_error else "ok", tainted=marked,
                       note_commit=commit if isinstance(commit, str) else None), entry, code

    @staticmethod
    def _locked(entry: CatalogEntry, ctx: CallContext, outcome: Callable[..., CallOutcome],
                ) -> tuple[CallOutcome, CatalogEntry | None, str | None]:
        if ctx.principal.is_guest:
            # G15: a guest never learns about the vault and gets no unlock hint.
            return (outcome(_guest_unavailable(entry.exposed_name), "vault_locked"), entry,
                    "vault_locked")
        return (outcome(_error("vault_locked", "The vault is locked. Ask the owner to "
                               "unlock it, then retry."), "vault_locked"), entry,
                "vault_locked")

    # ------------------------------------------------------------ guests (M7)
    async def _dispatch_guest(self, entry: CatalogEntry, args: dict[str, Any],
                              ctx: CallContext, outcome: Callable[..., CallOutcome],
                              ) -> tuple[CallOutcome, CatalogEntry | None, str | None]:
        """ARCH §15A.4 / ADR 0088 #6: the link's grants decide, never the owner gates.
        A grant is pinned to the definition the owner saw; builtins, reserved names and
        the never-for-guests families are unavailable; write/send become owner drafts
        unless delegated; untrusted networked code drafts every call; a secret only for its
        (item, tool) pair. Guest calls never count as owner (vault) activity."""
        name = entry.exposed_name
        gone = (outcome(_guest_unavailable(name), "denied"), entry, "unavailable")
        spaces = self.deps.spaces()
        if (spaces is None or is_reserved_tool(entry.name) or name in NEVER_FOR_GUESTS
                or name.startswith(NEVER_FOR_GUESTS_PREFIXES)
                or entry.namespace in ("vault", "connectors", "devices", "fed", "deploy")):
            return gone
        try:
            scope = await spaces.scope_for(ctx.principal)
        except LinkGone:
            return (outcome(_error("link_gone", "This share link is no longer valid."),
                            "denied"), entry, "link_gone")
        provider = self.registry.provider(entry.upstream_id)
        if provider is None:
            await self.registry.load()
            provider = self.registry.provider(entry.upstream_id)
        if provider is None or taint_rules.is_builtin(provider):
            # builtins (notes, vault, skills, ...) reach guests only through the scoped
            # guest surface, never by a grant
            return gone
        trust = getattr(provider, "trust", None) or "community"  # unknown = untrusted
        egress = getattr(provider, "egress", None) or "any"
        facts = CatalogFacts(def_hash=entry.def_hash, status=entry.status,
                             effect=entry.effect or "send",
                             sensitive_output=entry.sensitive_output,
                             trust=str(trust), egress=str(egress))
        verdict = scope.tool_verdict(name, facts)
        if verdict == "unavailable":
            return gone
        refs = secrets_inject.find_refs(args)
        for _pointer, ref in refs:
            item = ref.split("/", 1)[0] if isinstance(ref, str) else ""
            if not item or not scope.secret_allowed(item, name):
                return (outcome(_error("secret_not_allowed", "This link may not use that "
                                       "secret with this tool."), "denied"), entry,
                        "secret_not_allowed")
        try:
            secrets_inject.check_slots(refs, entry.secret_slots)
        except SecretError as exc:
            return (outcome(_error(exc.code, str(exc)), "denied"), entry, exc.code)
        if verdict == "draft":
            # guest calls count as tainted (§4.10): the owner approves; guests never do
            return await self._draft(entry, args, ctx, outcome, provider=provider,
                                     tainted=True)
        return await self._execute(entry, args, refs, ctx, outcome, provider)

    def _guest_task_hook(self, principal: Principal,
                         ) -> Callable[[asyncio.Task[Any]], None] | None:
        if not principal.is_guest or principal.link_id is None:
            return None
        registry = self.deps.link_registry()
        link_id = principal.link_id
        track = getattr(registry, "track_task", None)
        if track is not None:
            return lambda task: track(link_id, task)
        register = getattr(registry, "register", None)  # contracts.spaces.LinkRegistry
        if register is None:
            return None

        def hook(task: asyncio.Task[Any]) -> None:
            unregister = register(link_id, task.cancel)
            task.add_done_callback(lambda _t: unregister())
        return hook

    async def _touch(self, principal: Principal) -> None:
        if principal.kind != "owner":
            return
        touch = self.deps.activity()
        if touch is None:
            return
        try:
            await touch(principal)
        except Exception:  # never fails a tool call
            log.warning("vault activity hook failed", exc_info=True)

    # ------------------------------------------------------------ scopes and taint
    @staticmethod
    def _scope_error(principal: Principal, entry: CatalogEntry) -> ToolResult:
        """``insufficient_scope`` naming what is missing (ARCH §5.3). Only for an owner
        connection whose allow-list covers the upstream: a tool hidden for another reason
        (reserved name, other upstream, guest) gets the bare answer, so nothing is learned
        about it (F1)."""
        missing = entry_missing(principal, entry)
        allow = principal.upstream_allow
        shown = principal.is_owner and bool(missing) and (
            allow is None or entry.upstream_id in allow or entry.namespace in allow)
        if not shown:
            return _error("insufficient_scope", "Not allowed for this connection.")
        return _error("insufficient_scope", "Not allowed for this connection: it lacks "
                      f"{', '.join(missing)}. The owner can widen it in panel -> "
                      "Connections.", missing_scope=missing[0], missing_scopes=list(missing))

    async def _taint_of(self, principal: Principal) -> TaintReason | None:
        tracker = self.deps.taint()
        if tracker is None or not principal.is_owner:
            return None
        return await tracker.tainted(principal.connection_id)

    async def _mark_taint(self, principal: Principal, entry: CatalogEntry, provider: Any,
                          result: ToolResult | None) -> bool:
        """Taint the connection when the call returned sensitive data. A failed call
        returned none; a background call (``result`` None) is judged by its tool."""
        tracker = self.deps.taint()
        if tracker is None or not principal.is_owner or (result is not None
                                                         and result.is_error):
            return False
        reason = taint_rules.source(entry, provider, result)
        if reason is None:
            return False
        await tracker.mark(principal.connection_id, reason)
        log.info("session tainted", extra={"fields": {
            "connection_id": str(principal.connection_id), "reason": reason,
            "tool": entry.exposed_name}})
        return True

    def _mark_taint_soon(self, principal: Principal, entry: CatalogEntry, provider: Any,
                         result: ToolResult) -> None:
        async def go() -> None:
            try:
                await self._mark_taint(principal, entry, provider, result)
            except Exception:
                log.warning("taint mark failed", exc_info=True)

        task = asyncio.get_running_loop().create_task(go(), name="taint-mark")
        self._notices.add(task)
        task.add_done_callback(self._notices.discard)

    async def _inject(self, args: dict[str, Any], refs: list[tuple[str, Any]],
                      uid: str) -> dict[str, Any]:
        if not refs:
            return args
        resolver = self.deps.secrets()
        if resolver is None:
            raise VaultLocked("no secret resolver configured")
        return await secrets_inject.inject(args, refs, resolver, upstream_id=uid,
                                           scrubber=self.scrubber)

    async def _draft(self, entry: CatalogEntry, args: dict[str, Any], ctx: CallContext,
                     outcome: Callable[..., CallOutcome], *, provider: Any = None,
                     tainted: bool = False,
                     ) -> tuple[CallOutcome, CatalogEntry | None, str | None]:
        outbox = self.deps.outbox()
        if outbox is None:
            return (outcome(_error("outbox_unavailable", "This tool sends on the owner's "
                                   "behalf and needs confirmation, but the outbox is not "
                                   "available. Nothing was sent."), "denied"), entry,
                    "outbox_unavailable")
        if hasattr(outbox, "sweep"):  # the real outbox records why and for which instance
            title = getattr(provider, "title", None)
            draft = await outbox.create_draft(  # type: ignore[call-arg]
                entry, args, ctx, tainted=tainted,
                instance_title=title if isinstance(title, str) else None)
        elif tainted and entry.effect != "send":
            # An outbox that cannot record a taint-held draft must not look like a send.
            return (outcome(_error("outbox_unavailable", "This call needs the owner's "
                                   "confirmation, but the outbox cannot hold it. Nothing "
                                   "was done."), "denied"), entry, "outbox_unavailable")
        else:
            draft = await outbox.create_draft(entry, args, ctx)
        self._draft_notice(draft.id, entry, args, guest=ctx.principal.is_guest)
        return (outcome(self._pending(outbox, draft), "pending_confirmation",
                        draft_id=draft.id), entry, None)

    @staticmethod
    def _pending(outbox: Any, draft: Any) -> ToolResult:
        """The "not sent yet" answer. The real outbox words it for this server (approve
        link, CLI in dev, or "approvals are not available")."""
        own = getattr(outbox, "pending_result", None)
        if own is not None:
            return own(draft)  # type: ignore[no-any-return]
        from selfmcp_server.modules.outbox import pending_result

        return pending_result(draft)

    async def _record(self, called: str, args: dict[str, Any], ctx: CallContext,
                      out: CallOutcome, entry: CatalogEntry | None, error_code: str | None,
                      t0: float) -> None:
        log_ = self.deps.calllog()
        if log_ is None:
            return
        try:
            digest, size = self._hasher().digest(args)
            p = ctx.principal
            await log_.record(CallRecord(
                ts=self.clock.now(), call_id=ctx.call_id, client_connection_id=p.connection_id,
                client_family=p.client_family, client_mode=p.mode,
                protocol_version=ctx.protocol_version,
                tool=entry.exposed_name if entry else called, upstream=out.upstream_id,
                tier=ctx.tier, via=ctx.via, args_hash=digest, args_size=size,
                duration_ms=int((time.perf_counter() - t0) * 1000), status=out.status,
                error_code=error_code, result_size=result_size(out.result),
                draft_id=out.draft_id, job_id=out.job_id, note_commit=out.note_commit,
                normalize_fixes=list(out.normalize_fixes), eval_run_id=p.eval_run_id,
                principal_kind=p.kind, device_id=p.device_id, principal_id=p.principal_id,
                client_verified=p.client_verified, space_id=p.space_id,
                link_id=p.link_id))
        except Exception:
            log.exception("call log record failed", extra={"fields": {"call_id": ctx.call_id}})

    # ------------------------------------------------------------ status
    async def job_status(self, job_id: str, principal: Principal) -> CallOutcome:
        job = await self.jobs.get(job_id)
        now = self.clock.now()
        if job is None or job.expires_at <= now or (
                principal.kind != "owner" and job.connection_id != principal.connection_id):
            return CallOutcome(_error("unknown_job", f"No job {job_id} (unknown or expired "
                                      "after 24 h)."), "error", "status", None, job_id=job_id)
        if job.status == "running":
            age = (now - job.created_at).total_seconds()
            orphaned = job.created_at < self.booted_at
            if orphaned or age > self.jobs.hard_timeout_s + 60:
                # One web worker (F3): a running job this process did not start and that
                # predates its boot lost its task in a restart.
                await self._mark_interrupted(job_id)
                return self._interrupted(job_id, job.exposed_name)
            return CallOutcome(running_result(job_id), "running", job.exposed_name, None,
                               job_id=job_id)
        if job.status == INTERRUPTED:
            return self._interrupted(job_id, job.exposed_name)
        if job.result is not None:
            r = result_from_json(job.result)
            return CallOutcome(r, "error" if r.is_error else "ok", job.exposed_name, None,
                               job_id=job_id)
        status: CallStatus = "timeout" if job.status == "timeout" else "error"
        return CallOutcome(_error(job.status, job.error or "The job failed."), status,
                           job.exposed_name, None, job_id=job_id)

    @staticmethod
    def _interrupted(job_id: str, exposed_name: str) -> CallOutcome:
        text = (f"INTERRUPTED: job {job_id} stopped when the server restarted; no result "
                "exists. Tell the owner; call the tool again only if repeating it is safe.")
        return CallOutcome(ToolResult.text(text, structured={
            "status": INTERRUPTED, "job_id": job_id, "error": {
                "code": INTERRUPTED, "message": text}}, is_error=True),
            "error", exposed_name, None, job_id=job_id)

    async def _mark_interrupted(self, job_id: str) -> None:
        try:
            await self.jobs.store.finish_job(job_id, INTERRUPTED, result=None,
                                             error="interrupted by a server restart",
                                             finished_at=self.clock.now())
        except Exception:
            log.exception("could not mark job interrupted", extra={"fields": {"job_id": job_id}})

    async def draft_status(self, draft_id: str, principal: Principal) -> CallOutcome:
        outbox: Any = self.deps.outbox()
        get = getattr(outbox, "get", None)
        draft = await get(draft_id) if get is not None else None
        if draft is not None and principal.kind != "owner":
            # Same rule as job_status: a non-owner only sees drafts of its own connection.
            owner_of = getattr(outbox, "connection_of", None)
            if owner_of is None or await owner_of(draft_id) != principal.connection_id:
                draft = None
        if draft is None:
            return CallOutcome(_error("unknown_draft", f"No draft {draft_id}."), "error",
                               "status", None, draft_id=draft_id)
        name = draft.exposed_name
        if draft.status == "pending":
            return CallOutcome(self._pending(outbox, draft), "pending_confirmation", name,
                               None, draft_id=draft_id)
        if draft.status == "sent" and draft.result:
            r = result_from_json(draft.result)
            await self._taint_from_draft(draft, principal, r)
            text = "SENT. " + " ".join(str(b.get("text", "")) for b in r.content
                                       if b.get("type") == "text")
            return CallOutcome(ToolResult.text(text[:4000], structured={
                "status": "sent", "draft_id": draft_id, "result": draft.result}), "ok", name,
                None, draft_id=draft_id)
        texts = {"approved": "Approved, sending now.", "sending": "Sending now.",
                 "rejected": "NOT SENT: the owner rejected this draft.",
                 "expired": "NOT SENT: the draft expired unapproved.",
                 "failed": "NOT SENT: sending failed."}
        if draft.status == "failed" and (draft.result or {}).get("code") == "interrupted":
            texts["failed"] = ("UNKNOWN: sending was interrupted, it may or may not have gone "
                               "out. Tell the owner to check before sending again.")
        status: CallStatus = ("denied" if draft.status in ("rejected", "expired") else
                              "error" if draft.status == "failed" else "pending_confirmation")
        return CallOutcome(ToolResult.text(texts.get(draft.status, draft.status), structured={
            "status": draft.status, "draft_id": draft_id, "result": draft.result},
            is_error=draft.status == "failed"), status, name, None, draft_id=draft_id)

    async def _taint_from_draft(self, draft: Any, principal: Principal,
                                result: ToolResult) -> None:
        """The result of an executed draft reaches the model here, not in ``dispatch``:
        the same taint rules apply at this point (the first taint may have lapsed while
        the draft waited for the owner)."""
        try:
            entry = await self.deps.catalog().get(draft.exposed_name)
            if entry is None:
                return
            provider = self.registry.provider(entry.upstream_id)
            if await self._mark_taint(principal, entry, provider, result):
                return
            tracker = self.deps.taint()
            if (tracker is not None and principal.is_owner and getattr(draft, "tainted", False)
                    and entry.effect != "send"
                    and taint_rules.networked_untrusted(provider)):
                await tracker.mark(principal.connection_id, "untrusted_content")
        except Exception:
            log.warning("taint mark failed", exc_info=True,
                        extra={"fields": {"draft_id": getattr(draft, "id", None)}})

    # ------------------------------------------------------------ outbox executor
    async def execute_draft(self, exposed_name: str, args: dict[str, Any],
                            connection_id: uuid.UUID | None, *,
                            catalog_id: int | None = None,
                            def_hash: str | None = None) -> ToolResult:
        """Run an owner-approved draft once (no soft deadline; secrets re-injected).

        The owner approved arguments for one tool definition: if that catalog entry is no
        longer active, or the name now belongs to another entry, nothing is executed."""
        try:
            entry, provider, real_args = await self._prepare_draft(
                exposed_name, args, catalog_id=catalog_id, def_hash=def_hash)
        except Exception as exc:
            # Nothing reached the upstream: the outbox frees its send-ledger marker, and a
            # locked vault leaves the draft waiting for a new approval.
            exc.nothing_sent = True  # type: ignore[attr-defined]
            exc.retryable = isinstance(exc, VaultLocked)  # type: ignore[attr-defined]
            raise
        owner = Principal(connection_id=connection_id or uuid.UUID(int=0),
                          client_family="other", client_label="outbox", mode="compact",
                          scopes=frozenset({"mcp"}),
                          token_kind="static")  # noqa: S106 - a kind, not a token
        ctx = CallContext(principal=owner, call_id=new_call_id(), protocol_version="",
                          via="call_tool", tier="catalog")
        return self.finalize(await provider.call(entry.name, real_args, ctx))

    async def _prepare_draft(self, exposed_name: str, args: dict[str, Any], *,
                             catalog_id: int | None, def_hash: str | None,
                             ) -> tuple[CatalogEntry, Any, dict[str, Any]]:
        entry = await self.deps.catalog().get(exposed_name)
        if entry is None:
            raise DraftToolChanged(f"tool {exposed_name} is no longer available")
        if entry.status != "active":
            raise DraftToolChanged(f"tool {exposed_name} is held for owner review "
                                   f"({entry.status}); the draft was not sent")
        if (catalog_id is not None and entry.id != catalog_id) or (
                def_hash and entry.def_hash and entry.def_hash != def_hash):
            # Same name, other definition: the owner approved arguments for the old one.
            raise DraftToolChanged(f"tool {exposed_name} changed since the draft was made; "
                                   "the draft was not sent")
        await self.registry.load()
        provider = self.registry.provider(entry.upstream_id)
        if provider is None:
            raise UpstreamError(f"upstream of {exposed_name} is not connected")
        refs = secrets_inject.find_refs(args)
        secrets_inject.check_slots(refs, entry.secret_slots)
        return entry, provider, await self._inject(args, refs, entry.upstream_id)
