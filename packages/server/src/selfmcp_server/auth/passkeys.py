"""Owner passkeys: registration, assertion and PRF (ARCH §5.4, §6.2, §6.4; ADR 0040, 0045).

``Passkeys`` wraps py_webauthn with the rules every caller must share:

* user verification is always required (a touch without Face ID / PIN approves nothing);
* the relying party is this server's own origin (``public_url``), nothing else;
* registration and login ceremonies are stateless (challenge inside a server-key-signed
  blob) and single use; approval ceremonies get their challenge from
  ``contracts.approvals.challenge_digest`` and are single use in the ``approval`` table;
* the ``passkey`` table is the app's view; when a vault client is given every new key is
  also pinned in vaultd (first key with the vault password, later keys with a
  ``passkey.add`` approval made by an already pinned key).

PRF (one-tap vault unlock): each passkey gets a random salt; an assertion made with
``prf=True`` returns 32 secret bytes that only vaultd turns into a key (``prf_enroll``,
``unlock(prf=...)``). The bytes are registered with the scrubber and never stored here.
"""

from __future__ import annotations

import dataclasses
import json
import secrets
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlsplit

import webauthn
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from webauthn.helpers import options_to_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import ApprovalToken, b64url, b64url_decode
from selfmcp_core.contracts.vault import VaultClient, VaultStatus
from selfmcp_core.db.models.vault import Passkey
from selfmcp_core.scrub import default_scrubber

CEREMONY_TTL = timedelta(minutes=5)
PRF_SALT_BYTES = 32
MAX_LABEL = 60
MAX_PASSKEYS = 10
DEFAULT_LABEL = "Passkey"


class PasskeyError(Exception):
    """Registration or assertion refused. The message never says which check failed."""

    code = "passkey_rejected"


class Signer(Protocol):
    """``auth.crypto.ServerKey``: signed blobs for stateless ceremonies."""

    def sign(self, payload: dict[str, Any]) -> str: ...
    def unsign(self, blob: str) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class PasskeyRec:
    credential_id: bytes
    owner_id: uuid.UUID
    public_key: bytes = field(repr=False)  # COSE
    sign_count: int
    label: str
    created_at: datetime
    transports: tuple[str, ...] = ()
    aaguid: str | None = None
    backup_eligible: bool = False
    backup_state: bool = False
    prf_salt: bytes | None = field(default=None, repr=False)
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    @property
    def id(self) -> str:
        """Unpadded base64url credential id: the form vaultd and approval tokens use."""
        return b64url(self.credential_id)


@dataclass(frozen=True)
class NewPasskey:
    """A verified registration that is not stored yet (``Passkeys.add`` stores and pins it).
    Between the two steps it travels as ``to_state`` (signed, public data only)."""

    credential_id: bytes
    owner_id: uuid.UUID
    public_key: bytes = field(repr=False)
    sign_count: int
    transports: tuple[str, ...] = ()
    aaguid: str | None = None
    backup_eligible: bool = False
    backup_state: bool = False
    prf_capable: bool = False

    @property
    def id(self) -> str:
        return b64url(self.credential_id)


@dataclass(frozen=True)
class Assertion:
    passkey: PasskeyRec
    sign_count: int
    user_verified: bool
    prf: bytes | None = field(default=None, repr=False)  # secret; only vaultd may use it


class PasskeyStore(Protocol):
    async def add(self, rec: PasskeyRec) -> bool: ...  # False: credential id already known
    async def get(self, credential_id: bytes) -> PasskeyRec | None: ...
    async def list(self, owner_id: uuid.UUID, *,
                   include_revoked: bool = False) -> Sequence[PasskeyRec]: ...
    async def used(self, credential_id: bytes, *, expect_count: int, sign_count: int,
                   now: datetime) -> bool: ...  # compare-and-set on the counter
    async def set_prf_salt(self, credential_id: bytes, salt: bytes) -> bytes: ...  # keeps old
    async def rename(self, credential_id: bytes, label: str) -> bool: ...
    async def revoke(self, credential_id: bytes, now: datetime) -> bool: ...


class MemoryPasskeyStore:
    def __init__(self) -> None:
        self.rows: dict[bytes, PasskeyRec] = {}

    async def add(self, rec: PasskeyRec) -> bool:
        if rec.credential_id in self.rows:
            return False
        self.rows[rec.credential_id] = rec
        return True

    async def get(self, credential_id: bytes) -> PasskeyRec | None:
        return self.rows.get(credential_id)

    async def list(self, owner_id: uuid.UUID, *,
                   include_revoked: bool = False) -> Sequence[PasskeyRec]:
        return sorted((r for r in self.rows.values() if r.owner_id == owner_id
                       and (include_revoked or r.revoked_at is None)),
                      key=lambda r: r.created_at)

    async def used(self, credential_id: bytes, *, expect_count: int, sign_count: int,
                   now: datetime) -> bool:
        r = self.rows.get(credential_id)
        if r is None or r.revoked_at is not None or r.sign_count != expect_count:
            return False
        self.rows[credential_id] = dataclasses.replace(r, sign_count=sign_count,
                                                       last_used_at=now)
        return True

    async def set_prf_salt(self, credential_id: bytes, salt: bytes) -> bytes:
        r = self.rows[credential_id]
        if r.prf_salt is None:
            r = self.rows[credential_id] = dataclasses.replace(r, prf_salt=salt)
        assert r.prf_salt is not None
        return r.prf_salt

    async def rename(self, credential_id: bytes, label: str) -> bool:
        r = self.rows.get(credential_id)
        if r is None:
            return False
        self.rows[credential_id] = dataclasses.replace(r, label=label)
        return True

    async def revoke(self, credential_id: bytes, now: datetime) -> bool:
        r = self.rows.get(credential_id)
        if r is None or r.revoked_at is not None:
            return False
        self.rows[credential_id] = dataclasses.replace(r, revoked_at=now)
        return True


def _rec(p: Passkey) -> PasskeyRec:
    return PasskeyRec(credential_id=bytes(p.credential_id), owner_id=p.owner_id,
                      public_key=bytes(p.public_key), sign_count=int(p.sign_count),
                      label=p.label, created_at=p.created_at,
                      transports=tuple(p.transports or ()), aaguid=p.aaguid,
                      backup_eligible=p.backup_eligible, backup_state=p.backup_state,
                      prf_salt=bytes(p.prf_salt) if p.prf_salt is not None else None,
                      last_used_at=p.last_used_at, revoked_at=p.revoked_at)


class SqlPasskeyStore:
    """The ``passkey`` table (migration 0005)."""

    def __init__(self, sessions: Callable[[], async_sessionmaker[AsyncSession]]) -> None:
        self._sessions = sessions

    def _s(self) -> AsyncSession:
        return self._sessions()()

    async def add(self, rec: PasskeyRec) -> bool:
        from sqlalchemy.dialects.postgresql import insert

        stmt = insert(Passkey).values(
            owner_id=rec.owner_id, credential_id=rec.credential_id,
            public_key=rec.public_key, sign_count=rec.sign_count, label=rec.label,
            transports=list(rec.transports), aaguid=rec.aaguid,
            backup_eligible=rec.backup_eligible, backup_state=rec.backup_state,
            prf_salt=rec.prf_salt, created_at=rec.created_at,
        ).on_conflict_do_nothing(index_elements=[Passkey.credential_id]).returning(Passkey.id)
        async with self._s() as s:
            row = (await s.execute(stmt)).first()
            await s.commit()
            return row is not None

    async def get(self, credential_id: bytes) -> PasskeyRec | None:
        async with self._s() as s:
            p = (await s.execute(select(Passkey).where(
                Passkey.credential_id == credential_id))).scalar_one_or_none()
            return _rec(p) if p is not None else None

    async def list(self, owner_id: uuid.UUID, *,
                   include_revoked: bool = False) -> Sequence[PasskeyRec]:
        stmt = select(Passkey).where(Passkey.owner_id == owner_id).order_by(Passkey.created_at)
        if not include_revoked:
            stmt = stmt.where(Passkey.revoked_at.is_(None))
        async with self._s() as s:
            return [_rec(p) for p in (await s.execute(stmt)).scalars()]

    async def used(self, credential_id: bytes, *, expect_count: int, sign_count: int,
                   now: datetime) -> bool:
        stmt = (update(Passkey)
                .where(Passkey.credential_id == credential_id, Passkey.revoked_at.is_(None),
                       Passkey.sign_count == expect_count)
                .values(sign_count=sign_count, last_used_at=now).returning(Passkey.id))
        async with self._s() as s:
            row = (await s.execute(stmt)).first()
            await s.commit()
            return row is not None

    async def set_prf_salt(self, credential_id: bytes, salt: bytes) -> bytes:
        async with self._s() as s:
            await s.execute(update(Passkey).where(Passkey.credential_id == credential_id,
                                                  Passkey.prf_salt.is_(None))
                            .values(prf_salt=salt))
            got = (await s.execute(select(Passkey.prf_salt).where(
                Passkey.credential_id == credential_id))).scalar_one()
            await s.commit()
            return bytes(got or salt)

    async def _set(self, credential_id: bytes, *conds: Any, **values: Any) -> bool:
        stmt = (update(Passkey).where(Passkey.credential_id == credential_id, *conds)
                .values(**values).returning(Passkey.id))
        async with self._s() as s:
            row = (await s.execute(stmt)).first()
            await s.commit()
            return row is not None

    async def rename(self, credential_id: bytes, label: str) -> bool:
        return await self._set(credential_id, label=label)

    async def revoke(self, credential_id: bytes, now: datetime) -> bool:
        return await self._set(credential_id, Passkey.revoked_at.is_(None), revoked_at=now)


def clean_label(label: str | None) -> str:
    text = " ".join("".join(ch for ch in (label or "") if ch.isprintable()).split())
    return text[:MAX_LABEL] or DEFAULT_LABEL


def rp_id_of(public_url: str) -> str:
    host = urlsplit(public_url).hostname
    if not host:
        raise ValueError("public_url has no host; passkeys need one")
    return host.lower()


def _origin(public_url: str) -> str:
    u = urlsplit(public_url)
    host = (u.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    default = {"http": 80, "https": 443}.get(u.scheme)
    return f"{u.scheme}://{host}" + (f":{u.port}" if u.port and u.port != default else "")


def prf_result(credential: Mapping[str, Any]) -> bytes | None:
    """``clientExtensionResults.prf.results.first`` of an assertion, or None."""
    try:
        first = credential["clientExtensionResults"]["prf"]["results"]["first"]
        raw = b64url_decode(str(first))
    except (KeyError, TypeError, ValueError):
        return None
    return raw if len(raw) == 32 else None


def prf_enabled(credential: Mapping[str, Any]) -> bool:
    """Whether a freshly created credential reported the PRF extension as available."""
    try:
        return credential["clientExtensionResults"]["prf"]["enabled"] is True
    except (KeyError, TypeError):
        return False


class Passkeys:
    """Owner passkey ceremonies. ``vault`` returns the vaultd client or None (no vault in
    this deployment, or not wired yet): without it keys live only in the app table."""

    def __init__(self, store: PasskeyStore, signer: Signer, *, public_url: str,
                 rp_id: str | None = None, rp_name: str = "SelfMCP",
                 clock: Clock = system_clock,
                 vault: Callable[[], VaultClient | None] | None = None) -> None:
        self.store, self.signer, self.clock = store, signer, clock
        self.rp_id = rp_id or rp_id_of(public_url)
        self.origin = _origin(public_url)
        self.rp_name = rp_name
        self._vault = vault or (lambda: None)
        self._spent: dict[str, datetime] = {}  # ceremony challenges already used

    # ---- stateless ceremony state
    def _state(self, kind: str, challenge: bytes, owner_id: uuid.UUID | None,
               extra: Mapping[str, str] | None = None) -> str:
        exp = self.clock.now() + CEREMONY_TTL
        return self.signer.sign({"t": kind, "c": b64url(challenge), "exp": exp.timestamp(),
                                 "o": str(owner_id) if owner_id else "",
                                 "x": dict(extra or {})})

    def state_extra(self, state: str) -> dict[str, str]:
        """What ``login_options`` was asked to carry in the signed state (may be empty)."""
        data = self.signer.unsign(state) if state else None
        extra = data.get("x") if data is not None else None
        return {str(k): str(v) for k, v in extra.items()} if isinstance(extra, dict) else {}

    def _open(self, kind: str, state: str) -> tuple[bytes, str]:
        data = self.signer.unsign(state) if state else None
        now = self.clock.now()
        if (data is None or data.get("t") != kind or not isinstance(data.get("c"), str)
                or not isinstance(data.get("exp"), int | float)
                or now.timestamp() >= float(data["exp"])):
            raise PasskeyError("passkey rejected")
        for key in [k for k, exp in self._spent.items() if exp <= now]:
            del self._spent[key]
        if data["c"] in self._spent:
            raise PasskeyError("passkey rejected")
        return b64url_decode(data["c"]), str(data.get("o") or "")

    def _spend(self, challenge: bytes) -> None:
        self._spent[b64url(challenge)] = self.clock.now() + CEREMONY_TTL

    # ---- registration
    async def registration_options(self, owner_id: uuid.UUID,
                                   login: str) -> tuple[dict[str, Any], str]:
        """``PublicKeyCredentialCreationOptions`` JSON for the page, and the state blob the
        page sends back with the new credential."""
        have = await self.store.list(owner_id)
        if len(have) >= MAX_PASSKEYS:
            raise PasskeyError(f"at most {MAX_PASSKEYS} passkeys; remove one first")
        opts = webauthn.generate_registration_options(
            rp_id=self.rp_id, rp_name=self.rp_name, user_name=login,
            user_id=owner_id.bytes, user_display_name=login,
            exclude_credentials=[PublicKeyCredentialDescriptor(id=r.credential_id)
                                 for r in have],
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED))
        body: dict[str, Any] = json.loads(options_to_json(opts))
        body["extensions"] = {"prf": {}}
        return body, self._state("pk-reg", opts.challenge, owner_id)

    async def verify_registration(self, credential: Mapping[str, Any],
                                  state: str) -> NewPasskey:
        challenge, owner = self._open("pk-reg", state)
        try:
            got = webauthn.verify_registration_response(
                credential=dict(credential), expected_challenge=challenge,
                expected_rp_id=self.rp_id, expected_origin=self.origin,
                require_user_verification=True)
            owner_id = uuid.UUID(owner)
        except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
            raise PasskeyError("passkey rejected") from exc
        self._spend(challenge)
        resp = credential.get("response")
        transports = resp.get("transports") if isinstance(resp, Mapping) else None
        return NewPasskey(
            credential_id=got.credential_id, owner_id=owner_id,
            public_key=got.credential_public_key, sign_count=got.sign_count,
            transports=tuple(str(t)[:20] for t in (transports or ())[:8]),
            aaguid=got.aaguid, backup_eligible=got.credential_device_type.value == "multi_device",
            backup_state=bool(got.credential_backed_up), prf_capable=prf_enabled(credential))

    def new_state(self, new: NewPasskey) -> str:
        """Signed carrier for a verified, not yet stored passkey (public data only)."""
        exp = self.clock.now() + CEREMONY_TTL
        return self.signer.sign({
            "t": "pk-new", "exp": exp.timestamp(), "id": new.id, "o": str(new.owner_id),
            "k": b64url(new.public_key), "n": new.sign_count, "tr": list(new.transports),
            "a": new.aaguid, "be": new.backup_eligible, "bs": new.backup_state,
            "prf": new.prf_capable})

    def new_from_state(self, state: str) -> NewPasskey:
        d = self.signer.unsign(state) if state else None
        if d is None or d.get("t") != "pk-new" or self.clock.now().timestamp() >= float(
                d.get("exp") or 0):
            raise PasskeyError("passkey rejected")
        return NewPasskey(
            credential_id=b64url_decode(d["id"]), owner_id=uuid.UUID(d["o"]),
            public_key=b64url_decode(d["k"]), sign_count=int(d["n"]),
            transports=tuple(d.get("tr") or ()), aaguid=d.get("a"),
            backup_eligible=bool(d.get("be")), backup_state=bool(d.get("bs")),
            prf_capable=bool(d.get("prf")))

    async def add(self, new: NewPasskey, *, label: str | None = None,
                  password: str | None = None,
                  approval: ApprovalToken | None = None) -> PasskeyRec:
        """Store a verified passkey and pin it in vaultd.

        vaultd decides whether the pin is allowed: the first key needs the vault password,
        every later key a ``passkey.add`` approval for exactly this credential id made with
        a key that is already pinned. A refused pin stores nothing. Without a vault client
        the caller is responsible for gating a second key (panel: fresh passkey session)."""
        text = clean_label(label)
        vault = self._vault()
        if vault is not None:
            await vault.passkey_pin(new.id, new.public_key, new.sign_count, text,
                                    password=password, approval=approval)
        rec = PasskeyRec(
            credential_id=new.credential_id, owner_id=new.owner_id,
            public_key=new.public_key, sign_count=new.sign_count, label=text,
            created_at=self.clock.now(), transports=new.transports, aaguid=new.aaguid,
            backup_eligible=new.backup_eligible, backup_state=new.backup_state,
            prf_salt=secrets.token_bytes(PRF_SALT_BYTES) if new.prf_capable else None)
        if not await self.store.add(rec):
            raise PasskeyError("this passkey is already registered")
        return rec

    async def list(self, owner_id: uuid.UUID) -> Sequence[PasskeyRec]:
        return await self.store.list(owner_id)

    async def rename(self, credential_id: bytes, label: str) -> bool:
        return await self.store.rename(credential_id, clean_label(label))

    async def revoke(self, credential_id: bytes, *, password: str | None = None,
                     approval: ApprovalToken | None = None) -> bool:
        """Remove a passkey: unpinned in vaultd, then revoked in the app table. vaultd asks
        for the vault password or a ``passkey.remove`` approval (ADR 0048 #1); a refused
        unpin revokes nothing."""
        vault = self._vault()
        if vault is not None:
            await vault.passkey_unpin(b64url(credential_id), password=password,
                                      approval=approval)
        return await self.store.revoke(credential_id, self.clock.now())

    # ---- assertion
    async def assertion_options(self, challenge: bytes, owner_id: uuid.UUID | None, *,
                                prf: bool = False) -> dict[str, Any]:
        """``PublicKeyCredentialRequestOptions`` JSON over a caller-supplied challenge
        (approvals: ``challenge_digest``). With ``prf`` each key's salt is requested."""
        recs = list(await self.store.list(owner_id)) if owner_id is not None else []
        opts = webauthn.generate_authentication_options(
            rp_id=self.rp_id, challenge=challenge,
            allow_credentials=[PublicKeyCredentialDescriptor(id=r.credential_id)
                               for r in recs] or None,
            user_verification=UserVerificationRequirement.REQUIRED)
        body: dict[str, Any] = json.loads(options_to_json(opts))
        for desc, rec in zip(body.get("allowCredentials") or [], recs, strict=False):
            if rec.transports:
                desc["transports"] = list(rec.transports)
        if prf:
            by_cred: dict[str, dict[str, str]] = {}
            for rec in recs:
                salt = rec.prf_salt or await self.store.set_prf_salt(
                    rec.credential_id, secrets.token_bytes(PRF_SALT_BYTES))
                by_cred[rec.id] = {"first": b64url(salt)}
            if by_cred:
                body["extensions"] = {"prf": {"evalByCredential": by_cred}}
        return body

    async def verify_assertion(self, credential: Mapping[str, Any],
                               challenge: bytes) -> Assertion:
        """Check one assertion against a stored, non-revoked key with user verification.
        The signature counter moves by compare-and-set, so a cloned or replayed assertion
        from a counting authenticator fails; single use of the challenge is the caller's
        job (approvals) or ``verify_login``'s."""
        try:
            cid = b64url_decode(str(credential.get("rawId") or credential.get("id") or ""))
        except ValueError as exc:
            raise PasskeyError("passkey rejected") from exc
        rec = await self.store.get(cid) if cid else None
        if rec is None or rec.revoked_at is not None:
            raise PasskeyError("passkey rejected")
        try:
            got = webauthn.verify_authentication_response(
                credential=dict(credential), expected_challenge=challenge,
                expected_rp_id=self.rp_id, expected_origin=self.origin,
                credential_public_key=rec.public_key,
                credential_current_sign_count=rec.sign_count,
                require_user_verification=True)
        except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
            raise PasskeyError("passkey rejected") from exc
        if not got.user_verified:
            raise PasskeyError("passkey rejected")
        if not await self.store.used(cid, expect_count=rec.sign_count,
                                     sign_count=got.new_sign_count, now=self.clock.now()):
            raise PasskeyError("passkey rejected")
        prf = prf_result(credential)
        if prf is not None:
            default_scrubber.add_secret(b64url(prf))
        return Assertion(passkey=dataclasses.replace(rec, sign_count=got.new_sign_count),
                         sign_count=got.new_sign_count, user_verified=True, prf=prf)

    # ---- login (panel) and vault unlock
    async def login_options(self, owner_id: uuid.UUID, *, prf: bool = False,
                            challenge: bytes | None = None,
                            extra: Mapping[str, str] | None = None
                            ) -> tuple[dict[str, Any], str]:
        """``challenge``: 32 bytes the caller wants signed instead of random ones (the
        sign-in page uses a vaultd ``passkey.prf`` challenge so one tap also enrols the
        key); ``extra`` rides in the signed state (``state_extra``)."""
        challenge = challenge or secrets.token_bytes(32)
        return (await self.assertion_options(challenge, owner_id, prf=prf),
                self._state("pk-login", challenge, owner_id, extra))

    async def verify_login(self, credential: Mapping[str, Any], state: str) -> Assertion:
        challenge, owner = self._open("pk-login", state)
        # Claimed before the first await: two requests carrying the same assertion cannot
        # both pass (a synced passkey's counter stays 0, so the counter would not stop it).
        self._spend(challenge)
        try:
            got = await self.verify_assertion(credential, challenge)
            if str(got.passkey.owner_id) != owner:
                raise PasskeyError("passkey rejected")
        except PasskeyError:
            # a failed attempt is not a use: the page may try again with the same options
            self._spent.pop(b64url(challenge), None)
            raise
        return got

    async def enroll_prf(self, assertion: Assertion, *, password: str | None = None,
                         approval: ApprovalToken | None = None) -> bool:
        """Let this passkey unlock the vault from now on (vault must be unlocked). vaultd
        wants the vault password or a ``passkey.prf`` approval signed by this very passkey
        over a nonce it issued (ADR 0048 #1, #3)."""
        vault = self._vault()
        if vault is None or assertion.prf is None:
            return False
        await vault.prf_enroll(assertion.passkey.id, assertion.prf, password=password,
                               approval=approval)
        return True

    async def unlock_vault(self, assertion: Assertion) -> VaultStatus:
        """One-tap unlock with the PRF output of a verified assertion."""
        vault = self._vault()
        if vault is None or assertion.prf is None:
            raise PasskeyError("this passkey cannot unlock the vault")
        return await vault.unlock(prf=assertion.prf, credential_id=assertion.passkey.id)
