"""The setup API's logic, apart from HTTP (ADR 0071).

Two callers with two credentials:

- **Owner setup** (``/setup/api/status`` ... ``/totp/recovery-codes``): bearer = the
  setup token from ``selfmcp admin setup-token``. It creates the owner and the vault
  once, enrols the authenticator, stores the statistics and backup choices, each once.
  When those steps are done the setup is *closed* (ADR 0072): the token is used up, and
  any later token answers only ``status`` and the calls that also need the owner
  password (restic password, new recovery codes). An owner made another way (admin CLI)
  closes the setup from the start.
- **Installer API** (``/setup/api/session`` and everything after it): bearer = an owner
  session from password + authenticator code. Registering a device and issuing a token
  bound to it are the owner acts of ADR 0004 #3: each spends a one-use approval of the
  sign-in (``sessions.py``); tokens are issued only for devices this installer
  registered.

Every dependency is read from the app context when a call arrives, so the module works
in any module set and says plainly what is missing (``SetupError(503, ...)``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.scrub import default_scrubber
from selfmcp_server.setup_api.content import ContentRefused, ContentStore, SkillFolder
from selfmcp_server.setup_api.sessions import InstallerSession, InstallerSessions
from selfmcp_server.setup_api.store import SetupStore
from selfmcp_server.setup_api.tokens import SetupTokens

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

log = logging.getLogger(__name__)

MIN_PASSWORD = 12
OWNER_LOGIN = "owner"
RECOVERY_CODES = 10
MAX_TITLE = 200
MAX_SECRET = 64 * 1024
MAX_DOCUMENT = 50_000_000
MAX_MANIFEST = 200_000
VERIFY_TTL = "1d"
BACKUP_KINDS = ("s3", "b2", "r2", "sftp", "none")
BACKUP_FIELDS: Mapping[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # kind: (required settings, required secrets) — mirrors the wizard's form
    "s3": (("bucket", "access_key_id"), ("secret_access_key",)),
    "b2": (("bucket", "key_id"), ("application_key",)),
    "r2": (("account_id", "bucket", "access_key_id"), ("secret_access_key",)),
    "sftp": (("host", "user", "path"), ()),
}
OPTIONAL_SETTINGS = {"s3": ("endpoint",)}
OPTIONAL_SECRETS = {"sftp": ("password",)}
FAMILY = {"claude_code": "claude-code", "codex": "codex", "cursor": "other",
          "claude_desktop": "claude-web", "opencode": "other"}
CLIENT_TITLE = {"claude_code": "Claude Code", "codex": "Codex", "cursor": "Cursor",
                "claude_desktop": "Claude Desktop", "opencode": "OpenCode"}
_PLAIN = re.compile(r"^[^\x00-\x1f\x7f]{0,300}$")
PASSKEY_LINK_TTL = timedelta(minutes=30)
MAX_PASSKEY_LINKS = 20
PASSKEY_DEVICES: Mapping[str, str] = {"laptop": "This computer", "phone": "Phone"}
_AAD_BACKUP = b"setup-backup"
_AAD_RESTIC = b"setup-restic"


class SetupError(Exception):
    """``status`` is the HTTP status; ``str(e)`` is plain text for the wizard."""

    def __init__(self, status: int, message: str, *, reauth: bool = False) -> None:
        super().__init__(message)
        self.status, self.reauth = status, reauth


class PasskeyRetry(SetupError):
    """The passkey was created but the password was wrong: ``pending`` (signed, public
    data only, 5 minutes) lets the page retry with another password without creating a
    second passkey on the device."""

    def __init__(self, message: str, pending: str) -> None:
        super().__init__(403, message)
        self.pending = pending


def _is_ip(host: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.replace("-", "").lower().encode()).hexdigest()


def _new_codes() -> list[str]:
    return [f"{secrets.token_hex(4)}-{secrets.token_hex(4)}" for _ in range(RECOVERY_CODES)]


@dataclass
class Deps:
    """What the module takes from the app context (resolved per call)."""

    ctx: AppContext | None = None
    auth: Any = None
    registry: Any = None
    vault: Any = None
    connectors: Any = None
    notes: Any = None
    skills_root: Any = None
    calllog: Any = None
    engine: Any = None
    passkeys: Any = None  # ``auth.passkeys.Passkeys`` of the approvals module
    overrides: dict[str, Any] = field(default_factory=dict)

    def refresh(self) -> Deps:
        ctx = self.ctx
        if ctx is None:
            return self
        if self.auth is None:
            try:
                from selfmcp_server.auth import get_service

                self.auth = get_service(ctx)
            except (KeyError, ImportError):
                pass
        self.registry = self.registry or ctx.services.devices
        if self.vault is None:
            try:
                from selfmcp_server.modules.vault import get as vault_of

                mod = vault_of(ctx)
                self.vault = mod.client if mod is not None else ctx.services.vault
            except ImportError:
                self.vault = ctx.services.vault
        if self.connectors is None:
            try:
                from selfmcp_server.connectors import get_module

                self.connectors = get_module(ctx)
            except (KeyError, ImportError):
                pass
        if self.notes is None:
            from selfmcp_server.modules.notes import find_notes_provider

            found = find_notes_provider(ctx.services.builtin_providers)  # may be wrapped
            if found is not None:
                self.notes = found.service
        if self.skills_root is None:
            try:
                from selfmcp_server.modules.skills import get_store

                store = get_store(ctx)
                self.skills_root = store.root if store is not None else None
            except ImportError:
                pass
        self.calllog = self.calllog or ctx.services.calllog
        if self.passkeys is None:
            try:
                from selfmcp_server.modules.approvals import get_module as approvals_of

                self.passkeys = approvals_of(ctx).passkeys
            except (KeyError, ImportError, AttributeError):
                pass
        if self.engine is None and not ctx.settings.use_fakes:
            try:
                self.engine = ctx.engine
            except Exception:  # no database configured: last-call times stay unknown
                self.engine = None
        return self


class SetupService:
    def __init__(self, deps: Deps, *, tokens: SetupTokens, store: SetupStore,
                 sessions: InstallerSessions | None = None,
                 clock: Clock = system_clock) -> None:
        self.deps, self.tokens, self.store = deps, tokens, store
        self.clock = clock
        self.sessions = sessions or InstallerSessions(clock)
        self._moved: set[str] = set()  # sessions already reported as used elsewhere

    # ------------------------------------------------------------------ helpers

    def _auth(self) -> Any:
        auth = self.deps.refresh().auth
        if auth is None:
            raise SetupError(503, "this server has no sign-in module")
        return auth

    async def _owner(self) -> Any:
        owner = await self._auth().store.get_owner()
        if owner is None:
            raise SetupError(409, "the owner is not set up yet")
        return owner

    def _throttle(self, ip: str) -> None:
        lim = self._auth().limits
        wait = max(lim.lockout.retry_after(ip), lim.login.retry_after(ip))
        if wait > 0 or not lim.login.hit(ip):
            raise SetupError(429, f"too many attempts; wait {int(wait) + 1} seconds")

    async def check_password(self, password: str, ip: str) -> Any:
        auth = self._auth()
        self._throttle(ip)
        owner = await auth.store.get_owner()
        async with auth.limits.login_slots:
            ok = await auth.owner.verify_password(owner, password or "")
        if not ok or owner is None:
            auth.limits.lockout.failure(ip)
            await auth.store.log_event("setup_password", ok=False, ip=ip)
            raise SetupError(403, "the owner password is wrong")
        auth.limits.lockout.success(ip)
        return owner

    def _seal(self, data: Mapping[str, Any] | str, aad: bytes) -> str:
        raw = data if isinstance(data, str) else json.dumps(dict(data), sort_keys=True)
        blob = self._auth().key.encrypt(raw.encode("utf-8"), aad)
        return base64.b64encode(blob).decode("ascii")

    def _unseal(self, blob: str, aad: bytes) -> str:
        raw: bytes = self._auth().key.decrypt(base64.b64decode(blob), aad)
        return raw.decode("utf-8")

    # ------------------------------------------------------------- owner setup

    @staticmethod
    def _totp_done(st: Mapping[str, Any]) -> bool:
        """Confirmed here, or the owner was made another way (admin CLI) with its own
        authenticator enrolment: then this API never shows the secret."""
        return bool(st.get("totp_confirmed") or not st.get("owner_via_setup"))

    def _finished(self, st: Mapping[str, Any]) -> bool:
        """Callers know the owner exists. An owner this API did not make (admin CLI, a
        server set up before M5) closes the owner setup from the start: otherwise any
        fresh setup token could still pick the statistics and backup target and receive
        the restic password (ADR 0072 #1, ADR 0073 #1)."""
        if not st.get("owner_via_setup"):
            return True
        return (self._totp_done(st) and st.get("statistics") is not None
                and st.get("backup") is not None)

    async def _open_setup(self, *, totp: bool = False) -> tuple[Any, dict[str, Any]]:
        """The owner and the setup state while the owner setup is open (ADR 0072)."""
        owner = await self._owner()
        st = self.store.load()
        if self._finished(st):
            raise SetupError(409, "the owner setup on this server is finished; change "
                             "these settings in your panel")
        if totp and self._totp_done(st):
            raise SetupError(409, "the authenticator app is already set up")
        return owner, st

    async def _maybe_close(self) -> None:
        """The last step just finished: use the setup token up."""
        if self._finished(self.store.load()):
            self.tokens.spend()
            await self._auth().store.log_event("setup_closed", ok=True)

    async def status(self) -> dict[str, Any]:
        auth = self._auth()
        st = self.store.load()
        owner = await auth.store.get_owner()
        passkeys = 0
        vault = self.deps.vault
        if vault is not None:
            try:
                passkeys = int((await vault.status()).passkeys)
            except Exception:
                passkeys = 0
        backup = st.get("backup") or {}
        return {"owner_exists": owner is not None, "password_kind": st.get("password_kind"),
                "passkeys": passkeys,
                "totp": owner is not None and self._totp_done(st),
                "statistics": st.get("statistics"), "backup": backup.get("kind")}

    async def create_owner(self, password: object, vault_password: str | None) -> str:
        auth = self._auth()
        if await auth.store.get_owner() is not None:
            raise SetupError(409, "the owner is already set up on this server")
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise SetupError(400, f"the password needs at least {MIN_PASSWORD} characters")
        if vault_password is not None and (not isinstance(vault_password, str)
                                           or len(vault_password) < MIN_PASSWORD):
            raise SetupError(400, f"the vault password needs at least {MIN_PASSWORD} "
                             "characters")
        vault = self.deps.vault
        if vault is None:
            raise SetupError(503, "this server runs without the vault service (vaultd), so "
                             "the installer cannot create your vault")
        default_scrubber.add_secret(password)
        if vault_password:
            default_scrubber.add_secret(vault_password)
        if (await vault.status()).state != "uninitialized":
            raise SetupError(409, "a vault already exists on this server; restore it or "
                             "start from an empty server")
        phrase = str(await vault.init(vault_password or password))
        default_scrubber.add_secret(phrase)
        await auth.owner.bootstrap(OWNER_LOGIN, password)
        kind = "advanced" if vault_password else "simple"

        def save(d: dict[str, Any]) -> None:
            d["password_kind"] = kind
            d["owner_via_setup"] = True

        await self.store.update(save)
        await auth.store.log_event("setup_owner", ok=True, detail=f"kind={kind}")
        return phrase

    def _passkeys(self) -> Any:
        pk = self.deps.refresh().passkeys
        if pk is None:
            raise SetupError(503, "this server has no passkey module; continue without a "
                             "passkey (your authenticator app signs you in)")
        return pk

    async def passkey_link(self, device: str) -> str:
        """A one-time link to ``/setup/passkey/<token>`` on the server's own origin, where
        the owner adds a passkey (ADR 0108). Valid 30 minutes, until one passkey is added
        with it. The wizard then sees the passkey in ``status``."""
        await self._open_setup()
        if device not in PASSKEY_DEVICES:
            raise SetupError(400, "device must be laptop or phone")
        pk = self._passkeys()
        host = urlsplit(pk.origin).hostname or ""
        if _is_ip(host):
            raise SetupError(409, "passkeys need a host name, and this server is reached by "
                             "its IP address; continue without a passkey (your "
                             "authenticator app signs you in) and add one later in the "
                             "panel once the server has a name")
        raw = secrets.token_urlsafe(24)
        now = self.clock.now().timestamp()
        exp = now + PASSKEY_LINK_TTL.total_seconds()

        def save(d: dict[str, Any]) -> None:
            links = {k: v for k, v in (d.get("passkey_links") or {}).items()
                     if isinstance(v, dict) and float(v.get("exp") or 0) > now}
            links[_code_hash(raw)] = {"device": device, "exp": exp}
            newest = sorted(links.items(), key=lambda kv: float(kv[1]["exp"]))
            d["passkey_links"] = dict(newest[-MAX_PASSKEY_LINKS:])

        await self.store.update(save)
        return f"{pk.origin}/setup/passkey/{raw}"

    def _passkey_link(self, raw: str) -> str:
        """The device a live link was made for, or 404."""
        rec = (self.store.load().get("passkey_links") or {}).get(_code_hash(raw or ""))
        if not isinstance(rec, dict) or float(rec.get("exp") or 0) <= \
                self.clock.now().timestamp():
            raise SetupError(404, "this passkey link has expired or was already used; go "
                             "back to the installer and open the new link it shows")
        return str(rec.get("device") or "laptop")

    async def passkey_page(self, raw: str) -> dict[str, Any]:
        """What the passkey page needs: the creation options for this owner (shaped for a
        built-in authenticator on ``laptop`` and for a phone over the browser's QR code on
        ``phone``), the signed ceremony state and which password the page asks for."""
        from selfmcp_server.auth.passkeys import PasskeyError

        device = self._passkey_link(raw)
        owner = await self._owner()
        try:
            opts, state = await self._passkeys().registration_options(owner.id, owner.login)
        except PasskeyError as e:
            raise SetupError(409, str(e)) from None
        sel = dict(opts.get("authenticatorSelection") or {})
        sel["authenticatorAttachment"] = "platform" if device == "laptop" else "cross-platform"
        opts["authenticatorSelection"] = sel
        opts["hints"] = ["client-device"] if device == "laptop" else ["hybrid"]
        return {"device": device, "options": opts, "state": state,
                "label": PASSKEY_DEVICES[device],
                "advanced": self.store.load().get("password_kind") == "advanced"}

    async def passkey_register(self, raw: str, credential: object, state: object,
                               password: object, label: object, ip: str,
                               pending: object = None) -> dict[str, Any]:
        """Verify the browser's new credential and pin it in vaultd with the vault password
        (vaultd's rule for adding a passkey). The link is used up when it worked."""
        from selfmcp_core.contracts.vault import (
            VaultBadCredentials,
            VaultError,
            VaultRateLimited,
            VaultUnavailable,
        )
        from selfmcp_server.auth.passkeys import PasskeyError

        device = self._passkey_link(raw)
        pk = self._passkeys()
        owner = await self._owner()
        advanced = self.store.load().get("password_kind") == "advanced"
        which = "vault password" if advanced else "owner password"
        if not isinstance(password, str) or not password:
            raise SetupError(400, f"type your {which} first")
        if not isinstance(pending, str) and (not isinstance(credential, Mapping)
                                             or not isinstance(state, str)):
            raise SetupError(400, "the browser sent no passkey; try again")
        self._throttle(ip)
        try:
            if isinstance(pending, str):
                new = pk.new_from_state(pending)
            else:
                assert isinstance(credential, Mapping) and isinstance(state, str)
                new = await pk.verify_registration(credential, state)
        except (PasskeyError, KeyError, ValueError, TypeError):
            raise SetupError(400, "your browser's passkey was not accepted (the page may be "
                             "older than 5 minutes); reload the page and try again") from None
        if new.owner_id != owner.id:
            raise SetupError(400, "this passkey is for another account; reload the page")
        vault = self.deps.vault
        if vault is None:  # no vaultd: the owner password is the proof
            await self.check_password(password, ip)
        default_scrubber.add_secret(password)
        name = label.strip()[:60] if isinstance(label, str) and label.strip() \
            else PASSKEY_DEVICES[device]
        try:
            rec = await pk.add(new, label=name, password=password if vault else None)
        except VaultBadCredentials:
            self._auth().limits.lockout.failure(ip)
            raise PasskeyRetry(f"the {which} is wrong; type it again",
                               pk.new_state(new)) from None
        except VaultRateLimited:
            raise PasskeyRetry("too many attempts; wait a minute and try again",
                               pk.new_state(new)) from None
        except VaultUnavailable:
            raise PasskeyRetry("the vault service is not answering; try again in a minute",
                               pk.new_state(new)) from None
        except VaultError as e:
            raise SetupError(409, f"the vault refused the passkey ({type(e).__name__})") \
                from None
        except PasskeyError:
            raise SetupError(409, "this passkey is already registered on your server") \
                from None
        self._auth().limits.lockout.success(ip)

        def used(d: dict[str, Any]) -> None:
            (d.get("passkey_links") or {}).pop(_code_hash(raw), None)

        await self.store.update(used)
        await self._auth().store.log_event("setup_passkey", ok=True, ip=ip,
                                           detail=f"device={device}")
        return {"ok": True, "label": rec.label, "passkeys": (await self.status())["passkeys"]}

    async def totp_begin(self) -> dict[str, str]:
        import pyotp

        owner, _ = await self._open_setup(totp=True)
        secret = self._auth().owner.totp_secret(owner)
        if secret is None:
            raise SetupError(409, "the owner has no authenticator secret")
        uri = pyotp.TOTP(secret).provisioning_uri(name=owner.login, issuer_name="SelfMCP")
        return {"secret": secret, "uri": uri}

    async def totp_confirm(self, code: object, ip: str) -> dict[str, Any]:
        auth = self._auth()
        owner, _ = await self._open_setup(totp=True)
        self._throttle(ip)
        if not isinstance(code, str) or not await auth.owner.verify_totp(owner, code):
            auth.limits.lockout.failure(ip)
            return {"ok": False, "recovery_codes": []}
        auth.limits.lockout.success(ip)
        codes = _new_codes()

        def save(d: dict[str, Any]) -> None:
            d["totp_confirmed"] = True
            d["recovery_codes"] = [_code_hash(c) for c in codes]

        await self.store.update(save)
        await auth.store.log_event("setup_totp", ok=True)
        await self._maybe_close()
        return {"ok": True, "recovery_codes": codes}

    async def set_statistics(self, enabled: object) -> None:
        if not isinstance(enabled, bool):
            raise SetupError(400, "statistics must be true or false")
        _, st = await self._open_setup()
        if st.get("statistics") is not None and st.get("statistics") != enabled:
            raise SetupError(409, "the statistics choice is already made; change it in "
                             "your panel")

        def save(d: dict[str, Any]) -> None:
            d["statistics"] = enabled

        await self.store.update(save)
        await self._maybe_close()

    async def set_backup(self, kind: object, settings: object,
                         secret_values: object) -> dict[str, Any]:
        """Chosen once. A target that is already set is never replaced here and its
        restic password is never handed out again without the owner password
        (``backup_password``): a leaked setup token must not redirect, switch off or
        read the backups (ADR 0072)."""
        _, st = await self._open_setup()
        if st.get("backup") is not None:
            raise SetupError(409, "a backup target is already set on this server; change "
                             "it in your panel")
        if kind not in BACKUP_KINDS:
            raise SetupError(400, f"backup target must be one of {', '.join(BACKUP_KINDS)}")
        if kind == "none":
            def none(d: dict[str, Any]) -> None:
                d["backup"] = {"kind": "none"}

            await self.store.update(none)
            await self._maybe_close()
            return {"ok": True, "message": "no backups", "restic_password": None}
        assert isinstance(kind, str)
        if not isinstance(settings, Mapping) or not isinstance(secret_values, Mapping):
            raise SetupError(400, "settings and secrets must be objects")
        need, need_secret = BACKUP_FIELDS[kind]
        allowed = set(need) | set(OPTIONAL_SETTINGS.get(kind, ()))
        allowed_secret = set(need_secret) | set(OPTIONAL_SECRETS.get(kind, ()))
        clean: dict[str, str] = {}
        for k, v in settings.items():
            if k not in allowed:
                return {"ok": False, "message": f"unknown setting {str(k)[:40]!r}"}
            if not isinstance(v, str) or not _PLAIN.match(v):
                return {"ok": False, "message": f"{k}: not a plain value"}
            if v.strip():
                clean[k] = v.strip()
        missing = [k for k in need if k not in clean]
        sec = {str(k): v for k, v in secret_values.items() if isinstance(v, str) and v}
        if set(sec) - allowed_secret:
            return {"ok": False, "message": "unknown secret field"}
        missing += [k for k in need_secret if k not in sec]
        if missing:
            return {"ok": False, "message": "missing: " + ", ".join(missing)}
        ep = clean.get("endpoint")
        if ep is not None and not ep.startswith("https://"):
            return {"ok": False, "message": "the endpoint must be an https:// address"}
        for v in sec.values():
            default_scrubber.add_secret(v)
        restic = secrets.token_urlsafe(32)
        default_scrubber.add_secret(restic)
        rec = {"kind": kind, "settings": clean, "secrets": self._seal(sec, _AAD_BACKUP),
               "restic": self._seal(restic, _AAD_RESTIC), "verified_at": None}

        def save(d: dict[str, Any]) -> bool:
            if d.get("backup") is not None:  # a concurrent call won
                return False
            d["backup"] = rec
            return True

        if not await self.store.update(save):
            raise SetupError(409, "a backup target is already set on this server; change "
                             "it in your panel")
        await self._maybe_close()
        return {"ok": True, "message": "saved; the nightly backup job sends the first "
                "backup, and local cleanup stays off until one has succeeded",
                "restic_password": restic}

    async def rotate_recovery(self, password: str, ip: str,
                              vault_password: str | None = None) -> str:
        """A new 24-word recovery phrase, returned once (ADR 0108). vaultd wraps the same
        vault key under it and drops the old wrap, so the old phrase stops working; the
        vault, its items and the passkeys are untouched. vaultd checks the vault password
        (the owner password in simple mode, ``vault_password`` in advanced mode)."""
        from selfmcp_core.contracts.vault import (
            VaultBadCredentials,
            VaultError,
            VaultInvalidParams,
            VaultRateLimited,
            VaultUnavailable,
            VaultUninitialized,
        )

        await self.check_password(password, ip)
        vault = self.deps.refresh().vault
        if vault is None:
            raise SetupError(503, "this server runs without the vault service (vaultd), so "
                             "there is no recovery phrase to replace")
        advanced = self.store.load().get("password_kind") == "advanced"
        if advanced and not vault_password:
            raise SetupError(400, "this server has a separate vault password (advanced "
                             "mode): type it too to make a new recovery phrase")
        try:
            phrase = str(await vault.rotate_recovery(vault_password or password))
        except VaultBadCredentials:
            self._auth().limits.lockout.failure(ip)
            raise SetupError(403, "the vault password is wrong" if advanced else
                             "the vault did not accept the owner password") from None
        except VaultRateLimited:
            raise SetupError(429, "too many attempts; wait a minute and try again") from None
        except VaultUninitialized:
            raise SetupError(409, "this server has no vault yet") from None
        except VaultUnavailable:
            raise SetupError(503, "the vault service (vaultd) is not answering; try again "
                             "in a minute") from None
        except VaultInvalidParams:  # a vaultd from before ADR 0108
            raise SetupError(409, "this server's vault cannot make a new recovery phrase; "
                             "update the server, or use the phrase you wrote down") from None
        except VaultError as e:
            raise SetupError(409, f"the vault refused ({type(e).__name__})") from None
        default_scrubber.add_secret(phrase)
        await self._auth().store.log_event("setup_recovery_rotated", ok=True, ip=ip)
        return phrase

    async def backup_password(self, password: str, ip: str) -> str:
        await self.check_password(password, ip)
        b = self.store.load().get("backup") or {}
        if not b.get("restic"):
            raise SetupError(404, "no backup target is set on this server")
        return self._unseal(b["restic"], _AAD_RESTIC)

    async def new_recovery_codes(self, password: str, ip: str) -> list[str]:
        await self.check_password(password, ip)
        if not self.store.load().get("totp_confirmed"):
            raise SetupError(409, "the authenticator app is not set up yet")
        codes = _new_codes()

        def save(d: dict[str, Any]) -> None:
            d["recovery_codes"] = [_code_hash(c) for c in codes]

        await self.store.update(save)
        return codes

    # ------------------------------------------------------------- sign-in

    async def sign_in(self, password: str, code: str, vault_password: str | None,
                      ip: str) -> tuple[str, InstallerSession]:
        auth = self._auth()
        self._throttle(ip)
        owner = await auth.store.get_owner()
        async with auth.limits.login_slots:
            pw_ok = await auth.owner.verify_password(owner, password or "")
        ok = bool(pw_ok and owner is not None and isinstance(code, str)
                  and await auth.owner.verify_totp(owner, code))
        await auth.store.log_event("login", ok=ok, ip=ip, detail="installer")
        if not ok or owner is None:
            auth.limits.lockout.failure(ip)
            raise SetupError(403, "the password or the authenticator code is wrong (a code "
                             "works once: wait for the next one)")
        auth.limits.lockout.success(ip)
        default_scrubber.add_secret(password)
        vault = self.deps.vault
        if vault is not None:
            st = await vault.status()
            if st.state == "locked":
                from selfmcp_core.contracts.vault import VaultError

                try:
                    await vault.unlock(password=vault_password or password)
                except VaultError:
                    raise SetupError(403, "your vault stayed locked: type the vault "
                                     "password (advanced mode)") from None
        raw, sess = self.sessions.create(owner.id, "totp", ip=ip)
        return raw, sess

    def session(self, raw: str | None, *, approve: bool = False,
                ip: str | None = None) -> InstallerSession:
        s = self.sessions.get(raw)
        if s is None:
            raise SetupError(401, "sign in to your server again", reauth=True)
        moved = ip is not None and s.ip is not None and ip != s.ip
        if moved and s.id not in self._moved:
            self._moved.add(s.id)
            log.warning("installer session %s is used from another address", s.id)
        if approve and (moved or not s.may_approve(self.clock.now())):
            raise SetupError(401, "this step needs a fresh sign-in (password and a new "
                             "authenticator code)", reauth=True)
        return s

    def sign_out(self, raw: str | None) -> bool:
        return self.sessions.revoke(raw)

    def _reserve(self, sess: InstallerSession | None, act: str) -> None:
        if sess is not None and not sess.reserve(act):
            raise SetupError(401, "each approval works once: sign in again (password and a "
                             "new authenticator code) to approve this step", reauth=True)

    # ------------------------------------------------------------- devices + tokens

    def _registry(self) -> Any:
        reg = self.deps.refresh().registry
        if reg is None:
            raise SetupError(503, "this server has no devices module")
        return reg

    async def register_device(self, name: object, os: object, facts: object,
                              sess: InstallerSession | None = None) -> dict[str, Any]:
        reg = self._registry()
        if not isinstance(name, str) or not isinstance(facts, Mapping):
            raise SetupError(400, "name and facts are required")
        self._reserve(sess, "device")
        done = False
        try:
            out = await self._register_device(reg, name, os, facts)
            done = True
            return out
        finally:
            if sess is not None:
                sess.settle("device", done=done)

    async def _register_device(self, reg: Any, name: str, os: object,
                               facts: Mapping[Any, Any]) -> dict[str, Any]:
        from selfmcp_server.devices.registry import DeviceError

        clean: dict[str, list[str] | str] = {}
        for k, v in facts.items():
            if isinstance(v, str):
                clean[str(k)] = v
            elif isinstance(v, list):
                clean[str(k)] = [x for x in v if isinstance(x, str)]
        try:
            dev = await reg.add(principal_id="owner", name=name, kind="computer",
                                os=os if isinstance(os, str) else None, approved_by="wizard")
            rep = await reg.report_facts(dev.id, clean, source="installer")
        except DeviceError as e:
            raise SetupError(409, str(e)) from None

        def save(d: dict[str, Any]) -> None:
            d["devices"] = [*d.get("devices", []), str(dev.id)]

        await self.store.update(save)
        await self._auth().store.log_event("installer_device", ok=True,
                                           detail=f"device={dev.id}")
        return {"id": str(dev.id), "name": dev.name, "accepted": len(rep.accepted),
                "dropped": rep.dropped}

    async def put_local_entries(self, device_id: str, entries: object) -> dict[str, Any]:
        """The local MCPs this computer kept that could run on a server, without values,
        so the owner can move one from the panel later (ADR 0085)."""
        from selfmcp_server.devices.local_entries import EntryRefused, LocalEntryStore

        try:
            did = UUID(device_id)
        except ValueError:
            raise SetupError(404, "unknown device") from None
        if str(did) not in self.store.load().get("devices", []):
            raise SetupError(403, "only for a computer this installer registered")
        if not isinstance(entries, Mapping):
            raise SetupError(400, "entries must be an object")
        ctx = self.deps.ctx
        if ctx is None:
            raise SetupError(503, "this server has no data folder")
        try:
            ok, refused = LocalEntryStore.for_data_dir(ctx.settings.data_dir).put(
                did, entries)
        except EntryRefused as e:
            raise SetupError(400, str(e)) from None
        return {"accepted": ok, "refused": refused}

    async def issue_token(self, device_id: str, purpose: object, client: object,
                          ttl_days: object,
                          sess: InstallerSession | None = None) -> dict[str, Any]:
        """One approval per kind of token and sign-in: helper, verify, and one per AI
        client (ADR 0072); the act key is taken before any work and given back if the
        token was not issued."""
        if purpose not in ("helper", "verify", "local_client"):
            raise SetupError(400, "purpose must be helper, verify or local_client")
        if purpose == "local_client" and client not in FAMILY:
            raise SetupError(400, "unknown client")
        act = f"token:{purpose}" + (f":{client}" if purpose == "local_client" else "")
        self._reserve(sess, act)
        done = False
        try:
            out = await self._issue_token(device_id, purpose, client, ttl_days)
            done = True
            return out
        finally:
            if sess is not None:
                sess.settle(act, done=done)

    async def _issue_token(self, device_id: str, purpose: object, client: object,
                           ttl_days: object) -> dict[str, Any]:
        from selfmcp_core.contracts.devices import DEVICE_FACTS_SCOPES
        from selfmcp_server.auth.crypto import new_token, token_hash
        from selfmcp_server.auth.records import ConnectionRec, TokenRec
        from selfmcp_server.auth.service import default_mode
        from selfmcp_server.devices.registry import ConnIdentity

        auth, reg = self._auth(), self._registry()
        try:
            did = UUID(device_id)
        except ValueError:
            raise SetupError(404, "unknown device") from None
        if str(did) not in self.store.load().get("devices", []):
            raise SetupError(403, "tokens are issued only for a computer this installer "
                             "registered")
        dev = await reg.get(did)
        if dev is None or dev.revoked:
            raise SetupError(404, "unknown or revoked device")
        days = ttl_days if isinstance(ttl_days, int) and not isinstance(ttl_days, bool) \
            else 365
        days = max(1, min(days, int(auth.config.static_max_days)))
        if purpose == "helper":
            now = auth.clock.now()
            conn = ConnectionRec(id=uuid4(),
                                 label=f"device helper ({dev.name})"[:80], family="other",
                                 mode="compact", scopes=sorted(DEVICE_FACTS_SCOPES),
                                 created_at=now, device_id=dev.id)
            raw = new_token("static")
            exp = now + timedelta(days=days)
            await auth.store.create_connection(conn)
            await auth.store.insert_token(TokenRec(
                hash=token_hash(raw), kind="static", connection_id=conn.id,
                resource=auth.resource, scopes=sorted(DEVICE_FACTS_SCOPES), created_at=now,
                expires_at=exp))
            await reg.bind_connection(conn.id, ConnIdentity(client_verified=True,
                                                            device_id=dev.id))
            scopes: Sequence[str] = sorted(DEVICE_FACTS_SCOPES)
            conn_id = conn.id
        elif purpose in ("verify", "local_client"):
            if purpose == "verify":
                label, family, preset, expires = (f"installer check ({dev.name})", "other",
                                                  "read-only", VERIFY_TTL)
            else:
                if client not in FAMILY:
                    raise SetupError(400, "unknown client")
                assert isinstance(client, str)
                family, preset, expires = FAMILY[client], "full", f"{days}d"
                label = f"{CLIENT_TITLE[client]} on {dev.name}"
            issued = await auth.create_static_token(
                label=label[:80], mode=default_mode(family), expires=expires, family=family,
                preset=preset, device_id=dev.id)
            raw, conn_id, exp = issued.token, issued.connection.id, issued.expires_at
            scopes = list(issued.connection.scopes)
        else:
            raise SetupError(400, "purpose must be helper, verify or local_client")
        await auth.store.log_event("installer_token", ok=True,
                                   detail=f"purpose={purpose} conn={conn_id}")
        return {"token": raw, "connection_id": str(conn_id), "device_id": str(dev.id),
                "scopes": sorted(scopes), "purpose": purpose, "expires_at": exp.isoformat()}

    # ------------------------------------------------------------- vault + drafts

    async def _record_item(self, ref: str, title: str, kind: str, where: str) -> None:
        def save(d: dict[str, Any]) -> None:
            d.setdefault("items", {})[ref] = {"title": title[:MAX_TITLE], "kind": kind,
                                              "store": where}

        await self.store.update(save)

    async def put_secret(self, title: object, value: object, kind: object) -> str:
        from selfmcp_core.contracts.secrets import VaultLocked
        from selfmcp_core.contracts.vault import VaultError

        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
            raise SetupError(400, "a vault item needs a title (at most 200 characters)")
        if not isinstance(value, str) or not value or len(value) > MAX_SECRET:
            raise SetupError(400, "a vault value must be non-empty text up to 64 KiB")
        kind = kind if kind in ("personal", "connector") else "personal"
        default_scrubber.add_secret(value)
        d = self.deps.refresh()
        try:
            if kind == "connector" or d.vault is None:
                store = getattr(d.connectors, "secrets", None)
                if store is None:
                    raise SetupError(503, "this server has nowhere to keep secrets")
                ref = str(await store.add_owner_item(value))
                where = "vault" if d.vault is not None else "file"
            else:
                meta = await d.vault.add_item("token", "personal", title.strip(),
                                              {"value": value}, tags=["migration"])
                ref, where = str(meta.id), "vault"
        except VaultLocked:
            raise SetupError(423, "your vault is locked; sign in again", reauth=True) \
                from None
        except VaultError as e:
            raise SetupError(409, f"the vault refused the item ({type(e).__name__})") \
                from None
        await self._record_item(ref, title, str(kind), where)
        return ref

    async def read_secret(self, ref: object) -> str:
        item = (self.store.load().get("items") or {}).get(ref) if isinstance(ref, str) \
            else None
        if item is None:
            raise SetupError(404, "not an item this installer created")
        if item.get("store") != "file":
            raise SetupError(409, "values in the vault are shown only in the panel, after "
                             "your approval; copy it from there")
        store = getattr(self.deps.refresh().connectors, "secrets", None)
        getter = getattr(store, "item_value", None)
        if getter is None:
            raise SetupError(404, "the item is gone")
        return str(await getter(ref))

    async def put_document(self, title: object, filename: object, data: bytes) -> str:
        from selfmcp_core.contracts.secrets import VaultLocked
        from selfmcp_core.contracts.vault import VaultError

        vault = self.deps.refresh().vault
        if vault is None:
            raise SetupError(503, "this server runs without the vault service (vaultd)")
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
            raise SetupError(400, "a document needs a title")
        name = filename if isinstance(filename, str) and _PLAIN.match(filename) else "image"
        if not data or len(data) > MAX_DOCUMENT:
            raise SetupError(400, "a document must be 1 byte to 50 MB")
        put = getattr(vault, "blob_put", None)
        fields = {"filename": name[:200]}
        if put is None:  # test fakes without blob storage keep the image in a field
            fields["content_b64"] = base64.b64encode(data).decode("ascii")
        try:
            meta = await vault.add_item("document", "personal", title.strip(), fields,
                                        tags=["migration"])
            if put is not None:
                await put(meta.id, data)
        except VaultLocked:
            raise SetupError(423, "your vault is locked; sign in again", reauth=True) \
                from None
        except VaultError as e:
            raise SetupError(409, f"the vault refused the document ({type(e).__name__})") \
                from None
        await self._record_item(str(meta.id), title, "document", "vault")
        return str(meta.id)

    async def create_draft(self, manifest: object, secret_refs: object,
                           origin: object) -> str:
        from selfmcp_core.connectors.secretscan import secret_value_reason
        from selfmcp_server.connectors.review import Draft

        review = getattr(self.deps.refresh().connectors, "review", None)
        if review is None:
            raise SetupError(503, "this server cannot hold connector drafts")
        if not isinstance(manifest, Mapping) or not isinstance(secret_refs, Mapping):
            raise SetupError(400, "manifest and secret_refs must be objects")
        if len(json.dumps(manifest)) > MAX_MANIFEST:
            raise SetupError(400, "the draft is too large")
        bad = _secret_shaped(manifest, secret_value_reason)
        if bad:
            raise SetupError(400, f"the draft holds a secret-looking value at {bad}; "
                             "secrets go to the vault and are named by secret_refs")
        items = self.store.load().get("items") or {}
        refs: dict[str, str] = {}
        for slot, ref in secret_refs.items():
            it = items.get(ref) if isinstance(ref, str) else None
            if it is None or it.get("kind") != "connector":
                raise SetupError(403, f"slot {str(slot)[:40]}: not a connector secret this "
                                 "installer stored")
            refs[str(slot)] = str(ref)
        label = str(origin)[:200] if isinstance(origin, str) else "installer"
        d = Draft(id=f"d_{secrets.token_urlsafe(9)}", created_at=self.clock.now().isoformat(),
                  channel="owner", principal_id="owner", connection_id=None,
                  outcome="draft",
                  inference={"draft": dict(manifest), "detected_as": "installer",
                             "reason": f"moved by the installer from {label}",
                             "secrets": [{"slot": s, "origin": "installer"} for s in refs]},
                  secret_refs=refs, secret_origin=f"installer: {label}")
        await review.drafts.put(d)
        await review.registry.store.audit(
            actor="owner", action="draft.created",
            detail={"draft": d.id, "outcome": d.outcome, "channel": "owner",
                    "detected_as": "installer", "slots": sorted(refs)})
        return d.id

    async def connect(self, entry: object, files: object, origin: object) -> dict[str, Any]:
        """One client MCP entry moved by the installer (ADR 0103) through the same path as
        a pasted config (ADR 0096, 0100): headers and env values go to the vault bound to
        the MCP, config files are mounted, pasted packages get public network, and it is
        installed at once (the installer session is the owner's password and code). An
        entry for an MCP that is already installed updates it in place. Anything that
        cannot be installed now answers with the review link instead of failing."""
        from selfmcp_core.contracts.connectors import ConnectorError
        from selfmcp_server.connectors.elicitation import setup_url
        from selfmcp_server.connectors.front import _OUTCOME_TEXT, _missing_files
        from selfmcp_server.connectors.registry import NO_RUNTIME_TEXT, NoRuntime
        from selfmcp_server.connectors.states import NEEDS_OWNER, SERVING

        mod = self.deps.refresh().connectors
        review = getattr(mod, "review", None)
        if review is None:
            raise SetupError(503, "this server cannot install MCPs (connectors are off)")
        if not isinstance(entry, str) or not entry.strip() or len(entry) > MAX_MANIFEST:
            raise SetupError(400, "entry must be the MCP's config entry as JSON text")
        given = [f for f in files if isinstance(f, Mapping)][:8] \
            if isinstance(files, list) else []
        label = str(origin)[:200] if isinstance(origin, str) else "installer"
        base = str(getattr(mod, "base_url", "")).rstrip("/")
        try:
            drafts = await review.paste(entry, channel="owner", origin_label=f"installer: "
                                        f"{label}", files=given)
        except ConnectorError as e:
            return {"status": "refused", "message": str(e)[:300]}
        made = [d for d in drafts if d.outcome == "draft"]
        if len(made) != 1:
            first = drafts[0] if drafts else None
            _kind, msg = _OUTCOME_TEXT.get(first.outcome if first else "unsupported",
                                           _OUTCOME_TEXT["unsupported"])
            return {"status": "unsupported", "message": msg}
        d = made[0]
        link = f"{base}/panel/connect/review/{d.id}"
        missing = _missing_files(d)
        if missing:
            return {"status": "review", "draft": d.id, "link": link,
                    "message": "it reads files that were not sent: " + ", ".join(missing)}
        mid = (d.manifest or {}).get("id")
        live = [i for i in await mod.registry.instances()
                if i.connector_id == mid and i.state != "removed"]
        try:
            inst = await review.approve(d.id, replace=bool(live))
        except NoRuntime:
            return {"status": "review", "draft": d.id, "link": link,
                    "message": NO_RUNTIME_TEXT}
        except ConnectorError as e:
            return {"status": "failed", "draft": d.id, "link": link,
                    "message": f"install failed: {str(e)[:200]}"}
        await mod.registry.store.audit(
            actor="owner", action="instance.installed_by_installer",
            connector_id=inst.connector_id, upstream_id=inst.id,
            detail={"draft": d.id, "origin": label[:80]})
        status = ("connected" if inst.state in SERVING else
                  "setup" if inst.state in NEEDS_OWNER else "installed")
        return {"status": status, "ns": inst.ns, "state": str(inst.state),
                "link": setup_url(base, inst.id),
                "message": (f"needs setup: {inst.last_error}"[:300] if status == "setup"
                            and inst.last_error else "")}

    # ------------------------------------------------------------- connections

    async def _last_calls(self, ids: Sequence[UUID]) -> dict[UUID, tuple[datetime, str]]:
        d = self.deps.refresh()
        out: dict[UUID, tuple[datetime, str]] = {}
        records = getattr(d.calllog, "records", None)
        if isinstance(records, list):
            for r in records:
                cid = getattr(r, "client_connection_id", None)
                if isinstance(cid, UUID) and cid in ids and (cid not in out or r.ts > out[cid][0]):
                    out[cid] = (r.ts, r.tool)
            return out
        if d.engine is None or not ids:
            return out
        from sqlalchemy import text

        since = self.clock.now() - timedelta(days=30)
        sql = text("SELECT DISTINCT ON (client_connection_id) client_connection_id, ts, tool "
                   "FROM tool_call WHERE client_connection_id = ANY(:ids) AND ts > :since "
                   "ORDER BY client_connection_id, ts DESC")
        async with d.engine.connect() as conn:
            rows = (await conn.execute(sql, {"ids": list(ids), "since": since})).all()
        for r in rows:
            out[r[0]] = (r[1], r[2])
        return out

    async def connections(self) -> list[dict[str, Any]]:
        auth, reg = self._auth(), self._registry()
        conns = [c for c in await auth.store.list_connections() if c.revoked_at is None]
        kinds: dict[UUID, str] = {}
        for c in conns:
            if c.device_id is not None and c.device_id not in kinds:
                dev = await reg.get(c.device_id)
                kinds[c.device_id] = dev.kind if dev is not None else "computer"
        last = await self._last_calls([c.id for c in conns])
        out = []
        for c in conns:
            lc = last.get(c.id)
            out.append({"connection_id": str(c.id),
                        "device_id": str(c.device_id) if c.device_id else None,
                        "client_family": c.family, "scopes": sorted(c.scopes),
                        "device_kind": kinds.get(c.device_id, "computer")
                        if c.device_id else "computer",
                        "last_call_at": lc[0].isoformat() if lc else None,
                        "last_tool": lc[1] if lc else None})
        return out

    # ------------------------------------------------------------- content

    def _content(self) -> ContentStore:
        d = self.deps.refresh()
        skills = SkillFolder(d.skills_root) if d.skills_root is not None else None
        return ContentStore(d.notes, skills)

    async def put_file(self, server_path: str, data: bytes) -> str:
        mine = self.store.load().get("uploads") or {}
        try:
            placement, digest = await self._content().put(server_path, data, mine)
        except ContentRefused as e:
            raise SetupError(400, str(e)) from None
        except OSError as e:  # last resort: one bad file is a reason, never a 500
            import errno

            status = 507 if e.errno == errno.ENOSPC else 400
            raise SetupError(status, f"{server_path[:120]}: the server could not store this "
                             f"file ({e.strerror or type(e).__name__})") from None

        def save(d: dict[str, Any]) -> None:
            d.setdefault("uploads", {})[server_path] = {"where": placement.where,
                                                        "path": placement.path,
                                                        "sha256": digest}

        await self.store.update(save)
        return digest

    async def manifest(self) -> dict[str, str]:
        content = self._content()
        out: dict[str, str] = {}
        for sp, rec in (self.store.load().get("uploads") or {}).items():
            got = await content.stored_sha256(rec)
            if got is not None:
                out[sp] = got
        return out

    async def backup_status(self) -> dict[str, Any]:
        b = self.store.load().get("backup") or {}
        return {"target": b.get("kind"), "verified_at": b.get("verified_at")}


_SENSITIVE = frozenset({"env", "headers", "http_headers", "args", "arguments"})
_DIGEST = re.compile(r"^(?:sha(?:1|256|384|512)[:-][A-Za-z0-9+/=_-]+|[^\s@]+@sha256:[0-9a-f]{64})$")
_SLOT = re.compile(r"\{(?:secret|config)\.[A-Za-z_][A-Za-z0-9_]*\}")


def _secret_shaped(obj: Any, reason: Any, path: str = "$", *, sensitive: bool = False,
                   key: str | None = None) -> str | None:
    """JSON path of the first string that looks like a credential. Known shapes anywhere;
    inside ``env``/``headers``/``args`` also any high-entropy value (except a labelled
    digest such as ``sha256:...`` or ``image@sha256:...``) and any plain value under a
    secret-looking name: such values must name a slot (``{secret.x}``, ``Bearer
    {secret.x}``)."""
    from selfmcp_core.connectors.secretscan import secret_name

    if isinstance(obj, str):
        r = reason(obj)
        if r is not None and r != "high-entropy string":
            return path
        if sensitive and not _SLOT.search(obj):
            if r == "high-entropy string" and not _DIGEST.match(obj.strip()):
                return path
            if key is not None and obj.strip() and secret_name(key):
                return path
        return None
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            got = _secret_shaped(v, reason, f"{path}.{k}",
                                 sensitive=sensitive or str(k) in _SENSITIVE, key=str(k))
            if got:
                return got
    if isinstance(obj, list):
        for i, v in enumerate(obj):
            got = _secret_shaped(v, reason, f"{path}[{i}]", sensitive=sensitive)
            if got:
                return got
    return None
