"""Dispatcher (PLAN M1 WS4): resolve -> state checks -> scope gate -> ``vault:use`` ->
secret slots -> effect policy -> call with a 25 s soft deadline (else job) -> scrub ->
size cap -> call log.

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
from dataclasses import dataclass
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
from selfmcp_core.ids import call_id as new_call_id
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.calllog.hashing import ArgsHasher
from selfmcp_server.gateway import secrets_inject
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
    return principal.is_owner and bool(principal.scopes & {ALL_ACCESS, VAULT_USE})


class DraftToolChanged(UpstreamError):
    """The tool an approved draft was made for is gone, held or replaced: not executed."""

    code = "tool_changed"


def _error(code: str, message: str, **extra: Any) -> ToolResult:
    return ToolResult.text(message, structured={"error": {"code": code, "message": message,
                                                          **extra}}, is_error=True)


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

    def _draft_notice(self, draft_id: str, entry: CatalogEntry, args: dict[str, Any]) -> None:
        """Tell the owner's notify sinks about a new draft without holding the call: a slow
        sink must not delay the model-facing "not sent yet" answer, and a failing one must
        not fail it."""
        hook = self.deps.on_draft()
        if hook is None:
            return
        preview = f"{entry.exposed_name}: " + json.dumps(args, ensure_ascii=False,
                                                         sort_keys=True, default=str)[:2000]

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
        """Scrub every string, then cap the size (files store arrives in M4)."""
        r = ToolResult(content=self.scrubber.scrub_obj(r.content),
                       structured=self.scrubber.scrub_obj(r.structured), is_error=r.is_error)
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
        if not can_see(ctx.principal, entry):
            # Same gate as every view (F1, ADR 0024 #1): scopes, upstream allow-list and
            # reserved ``__*`` tools; the front checks first, this is defence in depth.
            return (outcome(_error("insufficient_scope", "Not allowed for this connection."),
                            "denied"), entry, "insufficient_scope")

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

        if entry.effect == "send":
            return await self._draft(entry, args, ctx, outcome)

        provider = self.registry.provider(uid)
        if provider is None:
            await self.registry.load()
            provider = self.registry.provider(uid)
        if provider is None:
            return (outcome(_error("upstream_unavailable", f"The service behind {name} is not "
                                   "connected."), "error"), entry, "upstream_unavailable")

        try:
            real_args = await self._inject(args, refs, uid)
        except VaultLocked:
            return (outcome(_error("vault_locked", "The vault is locked. Ask the owner to "
                                   "unlock it, then retry."), "vault_locked"), entry,
                    "vault_locked")
        except SecretError as exc:
            return (outcome(_error(exc.code, self.scrubber.scrub(str(exc))), "denied"), entry,
                    exc.code)

        try:
            result, jid = await self.jobs.run(
                provider.call(entry.name, real_args, ctx), call_id=ctx.call_id,
                exposed_name=name, connection_id=ctx.principal.connection_id,
                finalize=self.finalize)
        except TimeoutError:
            return (outcome(_error("timeout", "The tool did not answer in time."), "timeout"),
                    entry, "timeout")
        except VaultLocked:  # header secrets of a remote upstream
            return (outcome(_error("vault_locked", "The vault is locked. Ask the owner to "
                                   "unlock it, then retry."), "vault_locked"), entry,
                    "vault_locked")
        except SecretError as exc:
            return (outcome(_error(exc.code, self.scrubber.scrub(str(exc))), "denied"), entry,
                    exc.code)
        except UpstreamError as exc:
            return (outcome(_error(exc.code, f"The service failed: {exc}"), "error"), entry,
                    exc.code)
        if jid is not None:
            return outcome(running_result(jid), "running", job_id=jid), entry, None
        assert result is not None
        final = self.finalize(result)
        code = "too_large" if final.structured and final.structured.get("too_large") else None
        if final.is_error:
            code = code or "tool_error"
        commit = (final.structured or {}).get("note_commit")
        return outcome(final, "error" if final.is_error else "ok",
                       note_commit=commit if isinstance(commit, str) else None), entry, code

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
                     outcome: Callable[..., CallOutcome],
                     ) -> tuple[CallOutcome, CatalogEntry | None, str | None]:
        from selfmcp_server.modules.outbox import pending_result

        outbox = self.deps.outbox()
        if outbox is None:
            return (outcome(_error("outbox_unavailable", "This tool sends on the owner's "
                                   "behalf and needs confirmation, but the outbox is not "
                                   "available. Nothing was sent."), "denied"), entry,
                    "outbox_unavailable")
        draft = await outbox.create_draft(entry, args, ctx)
        self._draft_notice(draft.id, entry, args)
        return (outcome(pending_result(draft), "pending_confirmation", draft_id=draft.id),
                entry, None)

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
                client_verified=p.client_verified))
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
            from selfmcp_server.modules.outbox import pending_result

            return CallOutcome(pending_result(draft), "pending_confirmation", name, None,
                               draft_id=draft_id)
        if draft.status == "sent" and draft.result:
            r = result_from_json(draft.result)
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

    # ------------------------------------------------------------ outbox executor
    async def execute_draft(self, exposed_name: str, args: dict[str, Any],
                            connection_id: uuid.UUID | None, *,
                            catalog_id: int | None = None) -> ToolResult:
        """Run an owner-approved draft once (no soft deadline; secrets re-injected).

        The owner approved arguments for one tool definition: if that catalog entry is no
        longer active, or the name now belongs to another entry, nothing is executed."""
        entry = await self.deps.catalog().get(exposed_name)
        if entry is None:
            raise DraftToolChanged(f"tool {exposed_name} is no longer available")
        if entry.status != "active":
            raise DraftToolChanged(f"tool {exposed_name} is held for owner review "
                                   f"({entry.status}); the draft was not sent")
        if catalog_id is not None and entry.id != catalog_id:
            raise DraftToolChanged(f"tool {exposed_name} changed since the draft was made; "
                                   "the draft was not sent")
        await self.registry.load()
        provider = self.registry.provider(entry.upstream_id)
        if provider is None:
            raise UpstreamError(f"upstream of {exposed_name} is not connected")
        refs = secrets_inject.find_refs(args)
        secrets_inject.check_slots(refs, entry.secret_slots)
        real_args = await self._inject(args, refs, entry.upstream_id)
        owner = Principal(connection_id=connection_id or uuid.UUID(int=0),
                          client_family="other", client_label="outbox", mode="compact",
                          scopes=frozenset({"mcp"}),
                          token_kind="static")  # noqa: S106 - a kind, not a token
        ctx = CallContext(principal=owner, call_id=new_call_id(), protocol_version="",
                          via="call_tool", tier="catalog")
        return self.finalize(await provider.call(entry.name, real_args, ctx))
