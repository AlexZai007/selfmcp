"""WS-Approve: the human-only approval factor (ARCH §7.1; ADR 0040, 0045).

``register(ctx)`` (after ``auth``, ``devices``, ``connectors`` and ``modules.outbox``)
builds ``Passkeys``, ``Approvals`` (``contracts.approvals.ApprovalService``), the approve
page ``/i/<id>`` with its subjects, and the IMP-9 network watch around ``token_verifier``.
"""

from __future__ import annotations

import hmac
import uuid
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import pyotp
from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.clock import Clock
from selfmcp_server.auth.passkeys import (
    MemoryPasskeyStore,
    Passkeys,
    PasskeyStore,
    SqlPasskeyStore,
)
from selfmcp_server.modules.approvals.network import (
    MemoryNetworkStore,
    NetworkAwareVerifier,
    NetworkStore,
    NetworkWatch,
    SqlNetworkStore,
)
from selfmcp_server.modules.approvals.service import Approvals, TotpChecker
from selfmcp_server.modules.approvals.sessions import MemoryPanelSessions, SqlPanelSessions
from selfmcp_server.modules.approvals.store import (
    ApprovalStore,
    MemoryApprovalStore,
    SqlApprovalStore,
)
from selfmcp_server.modules.approvals.subjects import (
    ConnectorRemove,
    DeviceRegister,
    DraftSubject,
    InstallSubject,
    NotesDelete,
    NotifyEnable,
    RequestSubject,
    SubjectRegistry,
    UpdateSubject,
)

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext
    from selfmcp_server.auth.service import AuthService

__all__ = ["Approvals", "ApprovalsModule", "ApprovalsSettings", "OwnerTotp", "approve_url",
           "get_module", "make_register", "register"]


class ApprovalsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_APPROVALS_", extra="ignore",
                                      frozen=True)

    # auto = memory when SELFMCP_USE_FAKES=1, else sql. memory is refused in prod.
    store: Literal["auto", "sql", "memory"] = "auto"
    rp_id: str | None = None  # default: host of SELFMCP_PUBLIC_URL
    verify_per_ip_per_min: int = 20
    challenge_per_ip_per_min: int = 60
    network_alerts: bool = True
    # TOTP for vault.reveal / vault.totp / passkey.add: offered automatically once vaultd
    # holds the TOTP secret (``totp_set`` from the panel's Security screen, ADR 0095);
    # True forces it on (ADR 0045 #11)
    vault_totp: bool = False


class OwnerTotp:
    """The owner's authenticator (server-key encrypted secret of ``auth``)."""

    def __init__(self, auth: AuthService) -> None:
        self.auth = auth

    async def available(self) -> bool:
        owner = await self.auth.store.get_owner()
        return owner is not None and owner.totp_secret_enc is not None

    async def check(self, code: str, *, burn: bool) -> bool:
        owner = await self.auth.store.get_owner()
        if owner is None:
            return False
        if burn:
            return await self.auth.owner.verify_totp(owner, code)
        secret = self.auth.owner.totp_secret(owner)
        code = code.strip().replace(" ", "")
        if secret is None or not code.isdigit():
            return False
        totp = pyotp.TOTP(secret)
        step = int(self.auth.clock.now().timestamp()) // totp.interval
        return any(hmac.compare_digest(totp.generate_otp(s), code)
                   for s in (step - 1, step, step + 1))


NEW_NETWORK_KIND = "auth.new_network"


@dataclass
class ApprovalsModule:
    service: Approvals
    passkeys: Passkeys
    subjects: SubjectRegistry
    requests: RequestSubject
    watch: NetworkWatch
    public_url: str
    sessions: Any = None  # contracts.panel.PanelSessions

    def url(self, item_id: str) -> str:
        return approve_url(self.public_url, item_id)


def approve_url(public_url: str, item_id: str) -> str:
    return f"{public_url.rstrip('/')}/i/{item_id}"


_modules: weakref.WeakKeyDictionary[AppContext, ApprovalsModule] = weakref.WeakKeyDictionary()


def get_module(ctx: AppContext) -> ApprovalsModule:
    """The approvals module registered on ``ctx`` (KeyError when it is not)."""
    return _modules[ctx]


def _slot(ctx: AppContext, name: str) -> Any:
    """A service slot that may not exist yet in ``Services`` (``vault``, ``inbox``)."""
    return getattr(ctx.services, name, None)


def make_register(*, settings: ApprovalsSettings | None = None,
                  store: ApprovalStore | None = None,
                  passkey_store: PasskeyStore | None = None,
                  network_store: NetworkStore | None = None,
                  totp: TotpChecker | None = None, vault: Callable[[], Any] | None = None,
                  inbox: Callable[[], Any] | None = None,
                  clock: Clock | None = None) -> Callable[[AppContext], None]:
    def _register(ctx: AppContext) -> None:
        from selfmcp_server.auth import get_service
        from selfmcp_server.auth.clientip import current_client_ip
        from selfmcp_server.auth.guard import OriginGuardMiddleware
        from selfmcp_server.modules.approvals.login import build_login_router
        from selfmcp_server.modules.approvals.routes import build_router

        cfg = settings or ApprovalsSettings()
        try:
            auth = get_service(ctx)
        except KeyError:
            raise RuntimeError("selfmcp_server.modules.approvals needs selfmcp_server.auth "
                               "registered before it") from None
        kind = cfg.store
        if kind == "auto":
            kind = "memory" if ctx.settings.use_fakes else "sql"
        if kind == "memory" and ctx.settings.env == "prod":
            raise RuntimeError("SELFMCP_APPROVALS_STORE=memory is not allowed in prod")
        memory = kind == "memory"
        the_clock = clock or auth.clock

        def sessions() -> Any:
            return ctx.sessions

        vault_of = vault or (lambda: _slot(ctx, "vault"))
        inbox_of = inbox or (lambda: _slot(ctx, "inbox"))
        passkeys = Passkeys(
            passkey_store or (MemoryPasskeyStore() if memory else SqlPasskeyStore(sessions)),
            auth.key, public_url=ctx.settings.public_url, rp_id=cfg.rp_id, clock=the_clock,
            vault=vault_of)

        auth.passkeys = passkeys  # the MCP sign-in page offers them first (ADR 0108)

        async def owner_id() -> uuid.UUID | None:
            owner = await auth.store.get_owner()
            return owner.id if owner is not None else None

        async def audit(event: str, ok: bool, detail: str) -> None:
            await auth.store.log_event(event, ok=ok, ip=current_client_ip(), detail=detail)

        service = Approvals(
            store or (MemoryApprovalStore() if memory else SqlApprovalStore(sessions)),
            passkeys, owner_id=owner_id, totp=totp or OwnerTotp(auth), clock=the_clock,
            vault=vault_of, audit=audit, client_ip=current_client_ip,
            verify_per_ip_per_min=cfg.verify_per_ip_per_min,
            challenge_per_ip_per_min=cfg.challenge_per_ip_per_min,
            vault_totp=cfg.vault_totp)

        def connectors() -> Any:
            from selfmcp_server import connectors as conn

            try:
                return conn.get_module(ctx)
            except KeyError:
                return None

        def outbox() -> Any:
            return ctx.services.outbox

        subjects = SubjectRegistry()
        requests = RequestSubject(the_clock)
        requests.handle("notify.enable", NotifyEnable(
            lambda: getattr(connectors(), "notify", None)))
        requests.handle("device.register", DeviceRegister(lambda: ctx.services.devices))
        subjects.add(requests)
        subjects.add(DraftSubject(outbox, the_clock))
        subjects.add(InstallSubject(lambda: getattr(connectors(), "review", None)))
        subjects.add(UpdateSubject(lambda: getattr(connectors(), "registry", None)))
        requests.handle("connector.remove", ConnectorRemove(
            lambda: getattr(connectors(), "registry", None)))
        mod = connectors()
        if mod is not None:  # the model's connect(action="remove") files requests here
            mod.owner_requests = requests
        from selfmcp_server.modules.notes.provider import find_notes_provider

        notes = find_notes_provider(ctx.services.builtin_providers)
        if notes is not None:  # notes_delete when the owner set it to "ask"
            requests.handle("notes.delete", NotesDelete(notes.service))
            notes.owner_requests = lambda: requests
        try:  # vault_reveal / vault_totp requests (r_...), decided on this page
            from selfmcp_server.modules.vault import get as vault_module
            from selfmcp_server.modules.vault.service import VaultDelete, VaultEdit

            vm = vault_module(ctx)
            if vm is not None:
                subjects.add(vm.subject)
                svc = vm.service
                requests.handle("vault.edit", VaultEdit(lambda: svc))
                requests.handle("vault.delete", VaultDelete(lambda: svc))
                svc.owner_requests = lambda: requests
        except ImportError:
            pass

        async def notify_new_network(alert: Any, label: str) -> None:
            # Through the owner's notify sinks: core writes the title, the sink never
            # sees the network or the connection label (ADR 0035).
            svc = getattr(connectors(), "notify", None)
            if svc is not None:
                await svc.emit(NEW_NETWORK_KIND, "/")

        watch = NetworkWatch(
            network_store or (MemoryNetworkStore() if memory else SqlNetworkStore(sessions)),
            clock=the_clock, inbox=inbox_of, notify=notify_new_network)
        if cfg.network_alerts and ctx.services.token_verifier is not None:
            ctx.provide("token_verifier", NetworkAwareVerifier(
                ctx.services.token_verifier, watch, current_client_ip), override=True)

        panel_sessions = _slot(ctx, "panel_sessions") or (
            MemoryPanelSessions(the_clock) if memory else SqlPanelSessions(sessions, the_clock))
        _modules[ctx] = ApprovalsModule(service, passkeys, subjects, requests, watch,
                                        ctx.settings.public_url, panel_sessions)
        # slots added to ``Services`` at integration (the outbox and the panel read them)
        for name, impl in (("approvals", service), ("panel_sessions", panel_sessions)):
            if hasattr(ctx.services, name) and getattr(ctx.services, name) is None:
                ctx.provide(name, impl)
        # before the item route: "/i/login" must not be read as an item id
        ctx.include_router(build_login_router(
            passkeys, panel_sessions, auth.key, public_url=ctx.settings.public_url,
            owner_id=owner_id, vault=vault_of, client_ip=current_client_ip, audit=audit))
        ctx.include_router(build_router(service, subjects, auth.key,
                                        public_url=ctx.settings.public_url))
        ctx.add_middleware(OriginGuardMiddleware, public_url=ctx.settings.public_url,
                           protected=("/i",))

    return _register


register = make_register()
