"""The vault engine: every RPC method and every rule callers cannot relax (ARCH §6,
docs/schemas/vaultd-rpc.md). Transport-free and synchronous; ``server.py`` runs it on one
thread, so KDF and decrypt work is serialized by construction.

Order of checks for every call: role -> parameters -> relock clock -> ``needs`` -> method.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, get_args

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import (
    ApprovalRejected,
    ApprovalTarget,
    b64url,
    b64url_decode,
)
from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound, VaultLocked
from selfmcp_core.contracts.vault import (
    BLOB_CHUNK_BYTES,
    MAX_BLOB_BYTES,
    MAX_RELOCK_S,
    MIN_RELOCK_S,
    REVEAL_TARGET,
    ItemType,
    LockReason,
    SealPurpose,
    SecretClass,
    VaultBadCredentials,
    VaultConflict,
    VaultError,
    VaultInvalidParams,
    VaultRateLimited,
    VaultUninitialized,
    bind_target,
    check_role,
    policy_target,
    policy_widens,
)
from selfmcp_vaultd import crypto
from selfmcp_vaultd.crypto import CryptoError, KdfParams, Key
from selfmcp_vaultd.factors import (
    ApprovalVerifier,
    Factors,
    Pin,
    RelyingParty,
    Verified,
    normalize_totp_secret,
)
from selfmcp_vaultd.store import ChunkRow, ItemRow, Meta, SlotRow, Store, StoreError

audit = logging.getLogger("selfmcp_vaultd.audit")

ITEM_TYPES = frozenset(get_args(ItemType))
CLASSES = frozenset(get_args(SecretClass))
LOCK_REASONS = frozenset(get_args(LockReason))
SEAL_PURPOSES = frozenset(get_args(SealPurpose))
MIN_PASSWORD_CHARS = 8
MAX_FIELD_BYTES = 256 * 1024
MAX_FIELDS = 64
UNLOCK_FAILURES, UNLOCK_WINDOW_S = 5, 300
REVEALS_PER_MIN, RESOLVES_PER_MIN = 30, 600
TOUCH_PERSIST_S = 60
BLOB_GRANT_S = 60
_SEAL_MAGIC = b"sv1"
_SKW_MAGIC = b"skw1"  # server keys wrapped by VK for a backup (ADR 0078)
_SKW_AAD = b"server_key_backup|v1"
_APP_KEY_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MAX_APP_KEYS, MAX_APP_KEY_BYTES = 16, 4096


class _Window:
    """Sliding window counter on the injected clock."""

    def __init__(self, limit: int, per_s: int) -> None:
        self.limit, self.per, self.hits = limit, timedelta(seconds=per_s), deque[datetime]()

    def _prune(self, now: datetime) -> None:
        while self.hits and now - self.hits[0] >= self.per:
            self.hits.popleft()

    def full(self, now: datetime) -> bool:
        self._prune(now)
        return len(self.hits) >= self.limit

    def hit(self, now: datetime) -> None:
        self._prune(now)
        self.hits.append(now)


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat()


class Engine:
    def __init__(self, store: Store, server_key: bytes | None, *, clock: Clock = system_clock,
                 kdf: KdfParams | None = None, rp: RelyingParty | None = None,
                 own_hosts: tuple[str, ...] = (),
                 key_writer: Callable[[bytes], None] | None = None) -> None:
        self.store, self.clock = store, clock
        # persists a server.key restored from a backup (``unwrap_server_key``); the daemon
        # moves the old file aside, never deletes it
        self._key_writer = key_writer
        self._server_key: Key | None = None
        self.kdf = kdf or KdfParams()
        self.rp = rp or RelyingParty()
        self.own_hosts = tuple(h.lower() for h in (*own_hosts, self.rp.rp_id))
        self._lock = threading.RLock()
        self._vk: Key | None = None
        self._sk: Key | None = None
        self.factors = Factors()
        self.verifier = ApprovalVerifier(self.factors, self.rp)
        self._unlock_fail = _Window(UNLOCK_FAILURES, UNLOCK_WINDOW_S)
        self._reveals = _Window(REVEALS_PER_MIN, 60)
        self._resolves = _Window(RESOLVES_PER_MIN, 60)
        self._uploads: dict[str, tuple[str, int, int]] = {}  # item -> blob id, next seq, bytes
        self._grants: dict[tuple[str, str], tuple[int, datetime]] = {}
        self._touch_saved: datetime | None = None
        self.audit_log: deque[dict[str, Any]] = deque(maxlen=1000)
        self.meta = Meta()
        self._boot(server_key)

    # ------------------------------------------------------------- boot and keys
    def _boot(self, server_key: bytes | None) -> None:
        meta = self.store.load_meta()
        self.meta = meta or Meta()
        if server_key is not None:
            self._server_key = Key(server_key)
            if self.meta.wrapped_sk is None:
                sk = Key.random()
                self.meta.wrapped_sk = crypto.seal(server_key, sk.raw(), b"sk_class")
                self._sk = sk
            else:
                try:
                    self._sk = Key(crypto.open_(server_key, self.meta.wrapped_sk, b"sk_class"))
                except CryptoError:
                    # Another server.key than the one that made this vault. Service class
                    # stays off; nothing is overwritten, so the right key still works later.
                    self._sk = None
        self._load_factors()
        if self.meta.unlocked_at is not None:  # keys never survive a restart
            self.meta.unlocked_at, self.meta.locked_reason = None, "restart"
        if meta is None or self.meta != meta:
            self.store.save_meta(self.meta)

    def _load_factors(self) -> None:
        if self._sk is None:
            return
        try:
            if self.meta.passkey_pin:
                self.factors.load_pins(crypto.open_(self._factor_key(), self.meta.passkey_pin,
                                                    b"vault_meta.passkey_pin"))
            if self.meta.totp_sealed:
                self.factors.load_totp(crypto.open_(self._factor_key(), self.meta.totp_sealed,
                                                    b"vault_meta.totp_sealed"))
        except (CryptoError, ValueError, KeyError):
            # Tampered pins: no factor verifies until the owner pins again by password.
            self.factors.passkeys.clear()
            self.factors.totp_secret = None

    def _factor_key(self) -> bytes:
        return crypto.hkdf(self._service().raw(), "selfmcp-vault-factors-v1")

    def _service(self) -> Key:
        if self._sk is None:
            raise VaultError("service key class is not available")
        return self._sk

    def _wrap_key(self, cls: str) -> bytes:
        if cls == "service":
            return crypto.hkdf(self._service().raw(), "selfmcp-vault-item-wrap-v1")
        if self._vk is None:
            raise VaultLocked("vault is locked")
        return self._vk.raw()

    def _save_factors(self) -> None:
        self.meta.passkey_pin = crypto.seal(self._factor_key(), self.factors.pins_json(),
                                            b"vault_meta.passkey_pin")
        self.meta.totp_sealed = (None if self.factors.totp_secret is None else crypto.seal(
            self._factor_key(), self.factors.totp_json(), b"vault_meta.totp_sealed"))
        self.store.save_meta(self.meta)

    # ------------------------------------------------------------- state
    @property
    def initialized(self) -> bool:
        return self.meta.wrapped_vk is not None

    @property
    def unlocked(self) -> bool:
        return self._vk is not None

    def _do_lock(self, reason: str) -> None:
        if self._vk is not None:
            self._vk.wipe()
            self._vk = None
        self._grants.clear()
        self._uploads.clear()
        if self.meta.unlocked_at is not None or self.meta.locked_reason != reason:
            self.meta.unlocked_at, self.meta.locked_reason = None, reason
            self.store.save_meta(self.meta)

    def tick(self) -> None:
        """Apply the relock rule now (also called by the daemon's timer, so keys are zeroed
        even when nobody calls)."""
        with self._lock:
            m = self.meta
            if self._vk is None or m.unlocked_at is None:
                return
            now = self.clock.now()
            if now - (m.last_activity or m.unlocked_at) >= timedelta(seconds=m.relock_after_s):
                self._do_lock("inactivity")
            elif m.max_unlock_s and now - m.unlocked_at >= timedelta(seconds=m.max_unlock_s):
                self._do_lock("max_lifetime")

    def _status(self) -> dict[str, Any]:
        m = self.meta
        state = ("uninitialized" if not self.initialized
                 else "unlocked" if self.unlocked else "locked")
        relock_at = None
        if state == "unlocked" and m.unlocked_at is not None:
            relock_at = (m.last_activity or m.unlocked_at) + timedelta(seconds=m.relock_after_s)
            if m.max_unlock_s:
                relock_at = min(relock_at, m.unlocked_at + timedelta(seconds=m.max_unlock_s))
        return {
            "state": state, "service_ready": self._sk is not None,
            "unlocked_at": _iso(m.unlocked_at) if state == "unlocked" else None,
            "last_activity": _iso(m.last_activity), "relock_at": _iso(relock_at),
            "relock_after_s": m.relock_after_s, "max_unlock_s": m.max_unlock_s,
            "locked_reason": None if state == "unlocked" else m.locked_reason,
            "passkeys": len(self.factors.passkeys),
            "prf_passkeys": sum(1 for p in self.factors.passkeys.values() if p.prf_wrapped_vk),
            "totp": self.factors.totp_secret is not None,
            "reveal_open": bool(m.reveal_open)}

    def _set_unlocked(self, vk: bytes) -> None:
        if self._vk is not None:
            self._vk.wipe()
        self._vk = Key(vk)
        now = self.clock.now()
        self.meta.unlocked_at = self.meta.last_activity = self._touch_saved = now
        self.meta.locked_reason = None
        self.store.save_meta(self.meta)

    # ------------------------------------------------------------- entry point
    def handle(self, role: str, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """One RPC. Returns the JSON result or raises an exception of ``ERROR_CODES``."""
        with self._lock:
            m = check_role(method, role)  # rule 1: before anything else
            if not isinstance(params, Mapping):
                raise VaultInvalidParams("params must be an object")
            known = {p.rstrip("?") for p in m.params}
            if set(params) - known or {p for p in m.params if not p.endswith("?")} - set(params):
                raise VaultInvalidParams(f"{method}: bad parameter names")
            try:
                self.tick()
                if m.needs in ("initialized", "unlocked") and not self.initialized:
                    raise VaultUninitialized("vault is not initialized")
                if m.needs == "unlocked" and not self.unlocked:
                    raise VaultLocked("vault is locked")
                fn: Callable[..., dict[str, Any]] = getattr(self, f"rpc_{method}")
                optional = {p[:-1] for p in m.params if p.endswith("?")}
                return fn(role, **{k: v for k, v in params.items()
                                   if v is not None or k not in optional})
            except StoreError as e:
                raise VaultError("storage error") from e
            except CryptoError as e:
                raise VaultError("crypto error") from e

    def _log(self, method: str, role: str, item: str | None = None, **extra: Any) -> None:
        rec = {"method": method, "role": role, "item": item, **extra}
        self.audit_log.append(rec)
        audit.info("decrypt method=%s role=%s item=%s", method, role, item)

    def _need_class(self, cls: str) -> None:
        if cls == "personal" and not self.unlocked:
            if not self.initialized:
                raise VaultUninitialized("vault is not initialized")
            raise VaultLocked("vault is locked")
        if cls == "service":
            self._service()

    # ------------------------------------------------------------- password and unlock
    def _throttle(self) -> None:
        if self._unlock_fail.full(self.clock.now()):
            raise VaultRateLimited("too many attempts")

    def _vk_from_password(self, password: str) -> bytes:
        """Rate limit first, hash second (rule 7). Wrong password -> ``bad_credentials``."""
        self._throttle()
        kp, wrapped = self.meta.kdf_params, self.meta.wrapped_vk
        if wrapped is None:
            raise VaultUninitialized("vault is not initialized")
        try:
            kek = crypto.password_kek(password, b64url_decode(kp["salt"]),
                                      KdfParams.from_json(kp))
            return crypto.open_(kek, wrapped, b"vk|password")
        except CryptoError as e:
            self._unlock_fail.hit(self.clock.now())
            raise VaultBadCredentials("bad credentials") from e

    def _wrap_password(self, password: str, vk: bytes) -> None:
        if len(password) < MIN_PASSWORD_CHARS:
            raise VaultInvalidParams("password too short")
        salt = os.urandom(crypto.SALT_BYTES)
        kek = crypto.password_kek(password, salt, self.kdf)
        self.meta.kdf_params = {**self.kdf.to_json(), "salt": b64url(salt)}
        self.meta.wrapped_vk = crypto.seal(kek, vk, b"vk|password")

    def rpc_status(self, role: str) -> dict[str, Any]:
        return self._status()

    def rpc_init(self, role: str, password: str, recovery: bool = True) -> dict[str, Any]:
        _str(password, "password")
        if self.initialized:
            raise VaultConflict("already initialized")
        vk = os.urandom(crypto.KEY_BYTES)
        self._wrap_password(password, vk)
        phrase = ""
        if recovery is not False:
            phrase = crypto.new_recovery_phrase()
            self.meta.wrapped_vk_recovery = crypto.seal(crypto.recovery_key(phrase), vk,
                                                        b"vk|recovery")
        self._set_unlocked(vk)
        return {"recovery_phrase": phrase}

    def rpc_unlock(self, role: str, password: str | None = None, prf: str | None = None,
                   credential_id: str | None = None,
                   recovery_phrase: str | None = None) -> dict[str, Any]:
        if password is not None:
            vk = self._vk_from_password(_str(password, "password"))
        elif recovery_phrase is not None:
            self._throttle()
            try:
                if self.meta.wrapped_vk_recovery is None:
                    raise CryptoError("no recovery wrap")
                vk = crypto.open_(crypto.recovery_key(_str(recovery_phrase, "recovery_phrase")),
                                  self.meta.wrapped_vk_recovery, b"vk|recovery")
            except CryptoError as e:
                self._unlock_fail.hit(self.clock.now())
                raise VaultBadCredentials("bad credentials") from e
        elif prf is not None and credential_id is not None:
            self._throttle()
            pin = self.factors.passkeys.get(_str(credential_id, "credential_id"))
            try:
                if pin is None or pin.prf_wrapped_vk is None or pin.prf_salt is None:
                    raise CryptoError("no PRF wrap")
                vk = crypto.open_(crypto.prf_kek(_bin(prf, "prf"), pin.prf_salt),
                                  pin.prf_wrapped_vk, b"vk|prf|" + credential_id.encode())
            except CryptoError as e:
                self._unlock_fail.hit(self.clock.now())
                raise VaultBadCredentials("bad credentials") from e
        else:
            raise VaultInvalidParams("unlock needs password, prf + credential_id or "
                                     "recovery_phrase")
        self._set_unlocked(vk)
        return self._status()

    def rpc_lock(self, role: str, reason: str) -> dict[str, Any]:
        if reason not in LOCK_REASONS:
            raise VaultInvalidParams("unknown lock reason")
        if self.unlocked:
            self._do_lock(reason)
        return self._status()

    def rpc_touch(self, role: str) -> dict[str, Any]:
        if self.unlocked:
            now = self.clock.now()
            self.meta.last_activity = now
            if self._touch_saved is None or now - self._touch_saved >= timedelta(
                    seconds=TOUCH_PERSIST_S):
                self._touch_saved = now
                self.store.save_meta(self.meta)
        return self._status()

    def rpc_set_policy(self, role: str, relock_after_s: int | None = None,
                       max_unlock_s: int | None = None, reveal_open: Any = None,
                       password: str | None = None, approval: Any = None) -> dict[str, Any]:
        if reveal_open is not None and not isinstance(reveal_open, bool):
            raise VaultInvalidParams("reveal_open must be a boolean")
        if reveal_open is True and not self.meta.reveal_open:
            # Showing values without a per-value approval is a widening (ADR 0096): the
            # owner's password or an approval for exactly this, never the app's say-so.
            v0 = self._owner_proof(password, approval, "vault.policy", REVEAL_TARGET)
            self._commit(v0)
            self.meta.reveal_open = True
            if relock_after_s is None and max_unlock_s is None:
                self.store.save_meta(self.meta)
                return self._status()
            password = approval = None
        elif reveal_open is False:
            self.meta.reveal_open = False
        # Everything is validated before anything is saved: a value the clock arithmetic
        # cannot carry must never reach ``vault_meta``.
        for name, value in (("relock_after_s", relock_after_s), ("max_unlock_s", max_unlock_s)):
            off = name == "max_unlock_s" and value == 0 and _is_int(value)
            if value is not None and not off and (
                    not _is_int(value) or not MIN_RELOCK_S <= value <= MAX_RELOCK_S):
                raise VaultInvalidParams(f"{name} out of range (1 h - 90 d)")
        v: Verified | None = None
        if max_unlock_s == 0 and self.meta.max_unlock_s != 0:
            # Switching the absolute limit off is the owner's call, not the app's.
            if password is None:
                raise VaultBadCredentials("switching the absolute limit off needs the password")
            self._vk_from_password(_str(password, "password"))
        elif policy_widens(relock_after_s, max_unlock_s,
                           current_relock_s=self.meta.relock_after_s,
                           current_max_s=self.meta.max_unlock_s):
            # Keeping secrets unlocked longer is a widening (ADR 0051): the app's say-so is
            # not enough, only the password or an approval for exactly these values.
            v = self._owner_proof(password, approval, "vault.policy",
                                  policy_target(relock_after_s, max_unlock_s))
        if v is not None:
            self._commit(v)
        if relock_after_s is not None:
            self.meta.relock_after_s = relock_after_s
        if max_unlock_s is not None:
            self.meta.max_unlock_s = max_unlock_s
        self.store.save_meta(self.meta)
        self.tick()
        return self._status()

    def rpc_change_password(self, role: str, old: str, new: str,
                            drop_wraps: bool = False) -> dict[str, Any]:
        """Rewrap VK (§6.2). The other wraps of VK (passkey PRF, recovery phrase) still open
        the vault afterwards; the reply counts them and ``drop_wraps`` removes them all."""
        if not isinstance(drop_wraps, bool):
            raise VaultInvalidParams("drop_wraps must be a boolean")
        vk = self._vk_from_password(_str(old, "old"))
        self._wrap_password(_str(new, "new"), vk)
        if drop_wraps:
            self.meta.wrapped_vk_recovery = None
            for pin in self.factors.passkeys.values():
                pin.prf_salt = pin.prf_wrapped_vk = None
            if self._sk is not None:
                self._save_factors()
        self.store.save_meta(self.meta)
        return {"prf_passkeys": sum(1 for p in self.factors.passkeys.values()
                                    if p.prf_wrapped_vk),
                "recovery": self.meta.wrapped_vk_recovery is not None}

    def rpc_rotate_recovery(self, role: str, password: str) -> dict[str, Any]:
        """A new 24-word phrase wraps the same VK (§6.2); the old wrap is replaced, so the
        old phrase stops opening the vault. VK itself does not change: items, passkey PRF
        wraps and the backup key wrap stay valid. The phrase is returned once."""
        vk = self._vk_from_password(_str(password, "password"))
        phrase = crypto.new_recovery_phrase()
        self.meta.wrapped_vk_recovery = crypto.seal(crypto.recovery_key(phrase), vk,
                                                    b"vk|recovery")
        self.store.save_meta(self.meta)
        audit.info("rotate_recovery role=%s", role)
        return {"recovery_phrase": phrase}

    # ------------------------------------------------------------- owner factors
    def _approval(self, wire: Any, action: str, target: ApprovalTarget) -> Verified:
        return self.verifier.verify(wire, action, target, self.clock.now())

    def _open_or(self, approval: Any, action: str, target: ApprovalTarget) -> Verified | None:
        """A reveal: the owner's approval, or none while ``reveal_open`` is on (ADR 0096).
        ``by_class`` already refused a locked vault for personal items."""
        if approval is None and self.meta.reveal_open:
            return None
        return self._approval(approval, action, target)

    def _commit(self, v: Verified | None) -> None:
        if v is not None:
            self.verifier.commit(v)
            self._save_factors()

    def _owner_proof(self, password: Any, approval: Any, action: str,
                     target: ApprovalTarget, *, credential: str | None = None
                     ) -> Verified | None:
        """The owner's own proof for a call that changes what proves the owner or hands a
        personal secret to a connector: the vault password, or an approval verified against
        the factors already pinned (``credential``: signed by that very passkey). With
        neither, or with nothing pinned to verify against, it is ``bad_credentials``."""
        if password is not None:
            self._vk_from_password(_str(password, "password"))
            return None
        if approval is None or not (self.factors.passkeys or self.factors.totp_secret):
            raise VaultBadCredentials("needs the password or an approval")
        v = self._approval(approval, action, target)
        if credential is not None and v.credential_id != credential:
            raise ApprovalRejected("approval rejected")
        return v

    def rpc_passkey_pin(self, role: str, credential_id: str, public_key: str, sign_count: int,
                        label: str, password: str | None = None,
                        approval: Any = None) -> dict[str, Any]:
        cid, key = _str(credential_id, "credential_id"), _bin(public_key, "public_key")
        if not _is_int(sign_count) or sign_count < 0:
            raise VaultInvalidParams("sign_count must be >= 0")
        try:
            from webauthn.helpers import decode_credential_public_key

            decode_credential_public_key(key)
        except Exception as e:
            raise VaultInvalidParams("public_key is not a COSE key") from e
        self._service()
        v: Verified | None = None
        if password is not None:
            self._vk_from_password(_str(password, "password"))
        elif not self.factors.passkeys:
            raise VaultBadCredentials("the first passkey needs the password")
        else:
            v = self._approval(approval, "passkey.add", ApprovalTarget(cid))
        old = self.factors.passkeys.get(cid)
        self.factors.passkeys[cid] = Pin(key, sign_count, _str(label, "label")[:200],
                                         old.prf_salt if old and old.public_key == key else None,
                                         old.prf_wrapped_vk if old and old.public_key == key
                                         else None)
        if v is not None:
            self.verifier.commit(v)
        self._save_factors()
        return {"pinned": len(self.factors.passkeys)}

    def rpc_passkey_unpin(self, role: str, credential_id: str, password: str | None = None,
                          approval: Any = None) -> dict[str, Any]:
        cid = _str(credential_id, "credential_id")
        self._service()
        v = self._owner_proof(password, approval, "passkey.remove", ApprovalTarget(cid))
        if v is not None:
            self.verifier.commit(v)
        self.factors.passkeys.pop(cid, None)
        self._save_factors()
        return {"pinned": len(self.factors.passkeys)}

    def rpc_passkey_list(self, role: str) -> dict[str, Any]:
        return {"passkeys": [{"credential_id": c, "label": p.label,
                              "prf": p.prf_wrapped_vk is not None}
                             for c, p in self.factors.passkeys.items()]}

    def rpc_prf_enroll(self, role: str, credential_id: str, prf: str,
                       password: str | None = None, approval: Any = None) -> dict[str, Any]:
        """A new way to open the vault, so the bytes alone are not enough: the password, or
        a ``passkey.prf`` approval signed by this very passkey (the same WebAuthn ceremony
        that produced the PRF output)."""
        pin = self.factors.passkeys.get(_str(credential_id, "credential_id"))
        if pin is None or self._vk is None:
            raise SecretNotFound("passkey is not pinned")
        v = self._owner_proof(password, approval, "passkey.prf", ApprovalTarget(credential_id),
                              credential=credential_id)
        try:
            salt = os.urandom(crypto.SALT_BYTES)
            wrapped = crypto.seal(crypto.prf_kek(_bin(prf, "prf"), salt), self._vk.raw(),
                                  b"vk|prf|" + credential_id.encode())
        except CryptoError as e:
            raise VaultInvalidParams("bad PRF output") from e
        pin.prf_salt, pin.prf_wrapped_vk = salt, wrapped
        if v is not None:
            self.verifier.commit(v)
        self._save_factors()
        return {}

    def rpc_totp_set(self, role: str, secret: str, code: str, password: str | None = None,
                     approval: Any = None) -> dict[str, Any]:
        """Pin (or replace) the approval TOTP secret. Whoever sets it can approve from then
        on, so it takes the password or a ``totp.set`` approval by a factor already pinned;
        ``code`` is a current code of the new secret, so a typo cannot lock the owner out."""
        import pyotp

        try:
            new = normalize_totp_secret(_str(secret, "secret"))
        except Exception as e:
            raise VaultInvalidParams("bad TOTP secret") from e
        self._service()
        v = self._owner_proof(password, approval, "totp.set", ApprovalTarget("totp"))
        typed = _str(code, "code").strip().replace(" ", "")
        if not pyotp.TOTP(new).verify(typed, for_time=self.clock.now(), valid_window=1):
            raise VaultInvalidParams("the code does not belong to the new secret")
        if v is not None:
            self.verifier.commit(v)
        self.factors.totp_secret = new
        self.factors.totp_used.clear()
        self._save_factors()
        return {}

    def rpc_approval_challenge(self, role: str, action: str, target: Any) -> dict[str, Any]:
        """The nonce of a new approval challenge. vaultd verifies only nonces it issued, for
        the action and target named here, once, and not after ``expires_at``."""
        try:
            t = ApprovalTarget(_str(target["id"], "target.id"), target.get("field"),
                               target.get("draft_id"))
            nonce, until = self.verifier.issue(_str(action, "action"), t, self.clock.now())
        except (TypeError, KeyError, AttributeError, ValueError) as e:
            raise VaultInvalidParams("bad action or target") from e
        return {"nonce": b64url(nonce), "expires_at": _iso(until)}

    def rpc_approval_verify(self, role: str, approval: Any) -> dict[str, Any]:
        """For the app's approvals component, for the actions the app is the authority for.
        The factor use is burned here (challenge nonce, TOTP step, signature counter), so one
        proof never serves twice; the app still owns single use of its own token."""
        v = self.verifier.verify(approval, "", ApprovalTarget(""), self.clock.now(),
                                 match_target=False)
        self.verifier.commit(v)
        if self._sk is not None:
            self._save_factors()
        out: dict[str, Any] = {}
        if v.credential_id is not None:
            out = {"credential_id": v.credential_id, "sign_count": v.sign_count}
        return out

    # ------------------------------------------------------------- items
    @staticmethod
    def _aad(row: ItemRow) -> bytes:
        return (f"item|{row.id}|{row.version}|{row.cls}|{int(row.core_created)}|"
                f"{row.origin}").encode()

    def _item_key(self, row: ItemRow) -> bytes:
        return crypto.open_(self._wrap_key(row.cls), row.wrapped_key,
                            f"ik|{row.id}|{row.cls}".encode())

    def _open(self, row: ItemRow) -> tuple[dict[str, str], list[list[str]]]:
        """The item's fields and its slot bindings ``[upstream_id, slot, field]``. Both sit
        inside the ciphertext: the rows of ``vault_slot`` only point here, so a row written
        behind vaultd's back authorizes nothing (it has no key to add a binding with)."""
        raw = json.loads(crypto.open_(self._item_key(row), row.ciphertext, self._aad(row)))
        return dict(raw["fields"]), [list(b) for b in raw.get("slots", [])]

    def _fields(self, row: ItemRow) -> dict[str, str]:
        return self._open(row)[0]

    def _encrypt(self, row: ItemRow, ik: bytes, fields: Mapping[str, str],
                 slots: list[list[str]]) -> ItemRow:
        row = replace(row, field_names=tuple(fields))
        return replace(row, ciphertext=crypto.seal(
            ik, json.dumps({"fields": dict(fields), "slots": slots}).encode(), self._aad(row)))

    def _reseal(self, row: ItemRow, fields: Mapping[str, str],
                slots: list[list[str]], **changes: Any) -> ItemRow:
        """``row`` as its next version with this content; the caller stores it."""
        new = replace(row, version=row.version + 1, updated_at=self.clock.now(), **changes)
        return self._encrypt(new, self._item_key(row), fields, slots)

    def _new_item(self, type_: str, cls: str, title: str, fields: Mapping[str, str], *,
                  tags: tuple[str, ...] = (), bound: tuple[str, ...] = (),
                  origin: str = "manual", core_created: bool = False,
                  slots: list[list[str]] | None = None) -> ItemRow:
        now, item_id, ik = self.clock.now(), ids.vault_item_id(), os.urandom(crypto.KEY_BYTES)
        row = ItemRow(item_id, type_, cls, title, tags, tuple(fields), bound,
                      crypto.seal(self._wrap_key(cls), ik, f"ik|{item_id}|{cls}".encode()),
                      b"", 1, origin, core_created, now, now)
        row = self._encrypt(row, ik, fields, slots or [])
        self.store.insert_item(row)
        return row

    def _get(self, item: Any) -> ItemRow:
        row = self.store.get_item(_str(item, "item"))
        if row is None or row.trashed_at is not None:
            raise SecretNotFound("no such item")
        return row

    def _meta_json(self, row: ItemRow, blobs: tuple[str, ...] | list[str] = ()) -> dict[str, Any]:
        return {"id": row.id, "type": row.type, "cls": row.cls, "title": row.title,
                "tags": list(row.tags), "bound_upstreams": list(row.bound_upstreams),
                "fields": list(row.field_names), "version": row.version, "origin": row.origin,
                "blobs": len(blobs), "blob_ids": list(blobs), "created_at": _iso(row.created_at),
                "updated_at": _iso(row.updated_at)}

    def _check_fields(self, type_: str, fields: Any) -> dict[str, str]:
        if not isinstance(fields, Mapping) or not fields or len(fields) > MAX_FIELDS:
            raise VaultInvalidParams("fields must be a non-empty object")
        for k, v in fields.items():
            if not isinstance(k, str) or not k or "#" in k or not isinstance(v, str) \
                    or len(v.encode()) > MAX_FIELD_BYTES:
                raise VaultInvalidParams("field names and values must be strings")
        if type_ == "totp":
            self._check_totp_seed(str(fields.get("seed", "")))
        return dict(fields)

    def _check_totp_seed(self, seed: str) -> None:
        """A totp item needs a usable seed, and never the hub's own second factor (§6.5)."""
        try:
            secret = normalize_totp_secret(seed)
        except Exception as e:
            raise VaultInvalidParams("a totp item needs a base32 or otpauth:// 'seed'") from e
        own = secret == self.factors.totp_secret
        if seed.strip().lower().startswith("otpauth://"):
            import pyotp

            uri = pyotp.parse_uri(seed.strip())
            label = f"{uri.issuer or ''} {uri.name or ''}".lower()
            own = own or any(h and h in label for h in self.own_hosts)
        if own:
            raise SecretNotAllowed("the hub's own approval code is never stored in the vault")

    def rpc_list_meta(self, role: str, query: str | None = None, type: str | None = None,
                      cls: str | None = None, upstream_id: str | None = None,
                      trashed: bool = False) -> dict[str, Any]:
        blobs, out = self.store.blob_ids(), []
        q = query.lower() if isinstance(query, str) else None
        for r in self.store.list_items():
            if (r.trashed_at is not None) != bool(trashed) or (type and r.type != type) \
                    or (cls and r.cls != cls):
                continue
            if upstream_id and upstream_id not in r.bound_upstreams:
                continue
            if q and q not in (r.title + " " + " ".join(r.tags)).lower():
                continue
            meta = self._meta_json(r, blobs.get(r.id, ()))
            if trashed:
                meta["trashed_at"] = _iso(r.trashed_at)
            out.append(meta)
        return {"items": out}

    def rpc_add_item(self, role: str, type: str, cls: str, title: str, fields: Any,
                     tags: Any = (), bound_upstreams: Any = ()) -> dict[str, Any]:
        if type not in ITEM_TYPES or cls not in CLASSES:
            raise VaultInvalidParams("unknown item type or class")
        self._need_class(cls)
        row = self._new_item(type, cls, _str(title, "title")[:300],
                             self._check_fields(type, fields), tags=_strs(tags, "tags"),
                             bound=_strs(bound_upstreams, "bound_upstreams"))
        return self._meta_json(row)

    def rpc_update_item(self, role: str, item: str, version: int, title: str | None = None,
                        tags: Any = None, fields: Any = None,
                        bound_upstreams: Any = None, merge: Any = False,
                        remove_fields: Any = ()) -> dict[str, Any]:
        row = self._get(item)
        self._need_class(row.cls)
        if row.core_created:
            raise SecretNotAllowed("core-created slot items are not edited by hand")
        if row.version != version:
            raise VaultConflict("item changed")
        old_fields, slots = self._open(row)
        if not isinstance(merge, bool):
            raise VaultInvalidParams("merge must be a boolean")
        drop = set(_strs(remove_fields, "remove_fields"))
        if merge or drop:
            merged = {**old_fields, **(fields or {})} if merge else dict(
                fields if fields is not None else old_fields)
            fields = {k: v for k, v in merged.items() if k not in drop}
        new_fields = self._check_fields(row.type, fields) if fields is not None else old_fields
        new = self._reseal(
            row, new_fields, slots,
            title=_str(title, "title")[:300] if title is not None else row.title,
            tags=_strs(tags, "tags") if tags is not None else row.tags,
            bound_upstreams=(_strs(bound_upstreams, "bound_upstreams")
                             if bound_upstreams is not None else row.bound_upstreams))
        if not self.store.update_item(new, version):
            raise VaultConflict("item changed")
        return self._meta_json(new, self.store.blob_ids().get(new.id, ()))

    def rpc_trash_item(self, role: str, item: str) -> dict[str, Any]:
        row = self._get(item)
        self._need_class(row.cls)
        # Trash = a timestamp. Nothing is erased; the aad does not cover it on purpose.
        self.store.update_item(replace(row, trashed_at=self.clock.now()), row.version)
        return {}

    def rpc_restore_item(self, role: str, item: str) -> dict[str, Any]:
        """Out of the trash (ADR 0096): the timestamp goes, the item is as it was."""
        row = self.store.get_item(_str(item, "item"))
        if row is None or row.trashed_at is None:
            raise SecretNotFound("no such item in the trash")
        self._need_class(row.cls)
        new = replace(row, trashed_at=None)
        self.store.update_item(new, row.version)
        return self._meta_json(new, self.store.blob_ids().get(new.id, ()))

    def _reveal_gate(self, now: datetime) -> None:
        if self._reveals.full(now):
            raise VaultRateLimited("too many reveals")
        self._reveals.hit(now)

    def rpc_decrypt_for_reveal(self, role: str, item: str, field: str,
                               approval: Any = None) -> dict[str, Any]:
        row = self._get(item)
        self._need_class(row.cls)
        v = self._open_or(approval, "vault.reveal", ApprovalTarget(row.id, _str(field, "field")))
        self._reveal_gate(self.clock.now())
        fields = self._fields(row)
        if field not in fields:
            raise SecretNotFound("no such field")
        self._commit(v)
        self._log("decrypt_for_reveal", role, row.id, field=field)
        return {"value": fields[field]}

    def rpc_totp_code(self, role: str, item: str, approval: Any = None) -> dict[str, Any]:
        row = self._get(item)
        self._need_class(row.cls)
        v = self._open_or(approval, "vault.totp", ApprovalTarget(row.id))
        now = self.clock.now()
        self._reveal_gate(now)
        fields = self._fields(row)
        if row.type != "totp" or "seed" not in fields:
            raise SecretNotFound("not a totp item")
        import pyotp

        code = pyotp.TOTP(normalize_totp_secret(fields["seed"])).at(now)
        self._commit(v)
        self._log("totp_code", role, row.id)
        until = now + timedelta(seconds=30 - int(now.timestamp()) % 30)
        return {"code": code, "valid_until": _iso(until)}

    # ------------------------------------------------------------- blobs (§6.6)
    def rpc_blob_put(self, role: str, item: str, seq: int, data: str,
                     last: bool) -> dict[str, Any]:
        row = self._get(item)
        self._need_class(row.cls)
        chunk = _bin(data, "data")
        if not _is_int(seq) or not isinstance(last, bool) or len(chunk) > BLOB_CHUNK_BYTES \
                or (not chunk and not last):
            raise VaultInvalidParams("bad chunk")
        if seq == 0:
            old = self._uploads.pop(row.id, None)
            if old is not None:
                self.store.drop_blob(old[0])  # an upload that never finished
            state = ("b_" + ids.vault_item_id()[2:], 0, 0)
        else:
            state = self._uploads.get(row.id, ("", -1, 0))
        blob_id, expect, total = state
        if seq != expect or total + len(chunk) > MAX_BLOB_BYTES:
            raise VaultInvalidParams("chunk out of order or blob too large")
        ct = crypto.seal(self._item_key(row), chunk,
                         f"blob|{row.id}|{blob_id}|{seq}|{int(last)}".encode())
        self.store.put_chunk(ChunkRow(blob_id, seq, row.id, ct, len(chunk), last))
        if last:
            self._uploads.pop(row.id, None)
        else:
            self._uploads[row.id] = (blob_id, seq + 1, total + len(chunk))
        return {"blob_id": blob_id}

    def rpc_blob_get(self, role: str, item: str, blob_id: str, seq: int,
                     approval: Any = None) -> dict[str, Any]:
        row = self._get(item)
        self._need_class(row.cls)
        now, key = self.clock.now(), (row.id, _str(blob_id, "blob_id"))
        if not _is_int(seq) or seq < 0:
            raise VaultInvalidParams("bad seq")
        v: Verified | None = None
        if seq == 0:
            # One approval opens one in-order read of this blob for a minute.
            v = self._approval(approval, "vault.reveal", ApprovalTarget(row.id, blob_id))
            self._reveal_gate(now)
        else:
            grant = self._grants.get(key)
            if grant is None or grant[0] != seq or now >= grant[1]:
                self._grants.pop(key, None)  # a later chunk has no approval of its own
                raise ApprovalRejected("approval rejected")
        chunk = self.store.get_chunk(blob_id, seq)
        if chunk is None or chunk.item_id != row.id:
            raise SecretNotFound("no such blob chunk")
        data = crypto.open_(self._item_key(row), chunk.ciphertext,
                            f"blob|{row.id}|{blob_id}|{seq}|{int(chunk.last)}".encode())
        if v is not None:
            self._commit(v)
            self._log("blob_get", role, row.id, blob=blob_id)
        if chunk.last:
            self._grants.pop(key, None)
        else:
            expires = now + timedelta(seconds=BLOB_GRANT_S) if seq == 0 else self._grants[key][1]
            self._grants[key] = (seq + 1, expires)
        return {"data": b64url(data), "last": chunk.last}

    # ------------------------------------------------------------- connector slots
    def _slot_map(self, upstream_id: Any) -> dict[str, SlotRow]:
        return {s.slot: s for s in self.store.slots(_str(upstream_id, "upstream_id"))}

    def _release(self, slot: SlotRow) -> None:
        """Forget what a slot pointed at: a core-created item goes to the trash (never
        erased), an owner item only loses the instance from its ``bound_upstreams``. The
        binding inside the item is removed when its key is at hand; a personal item
        released while locked keeps a dead entry until it is bound or edited again."""
        if slot.item_id is None:
            return
        row = self.store.get_item(slot.item_id)
        if row is None:
            return
        others = [s for s in self.store.slots_of_item(row.id)
                  if (s.upstream_id, s.slot) != (slot.upstream_id, slot.slot)]
        new = row
        try:
            fields, slots = self._open(row)
            kept = [b for b in slots if b[:2] != [slot.upstream_id, slot.slot]]
            if kept != slots:
                new = self._reseal(row, fields, kept)
        except (VaultLocked, VaultError, CryptoError):
            pass
        if row.core_created:
            if not others and row.trashed_at is None:
                new = replace(new, trashed_at=self.clock.now())
        elif not any(s.upstream_id == slot.upstream_id for s in others):
            new = replace(new, bound_upstreams=tuple(
                u for u in row.bound_upstreams if u != slot.upstream_id))
        if new is not row:
            self.store.update_item(new, row.version)

    def rpc_declare_slots(self, role: str, upstream_id: str, inputs: Any,
                          outputs: Any) -> dict[str, Any]:
        ins, outs = _strs(inputs, "inputs"), _strs(outputs, "outputs")
        if set(ins) & set(outs):
            raise VaultInvalidParams("a slot is either input or output")
        want = {**dict.fromkeys(ins, "input"), **dict.fromkeys(outs, "output")}
        have = self._slot_map(upstream_id)
        for name, old in have.items():
            if want.get(name) != old.direction:  # gone, or changed direction: binding dies
                self._release(old)
                self.store.delete_slot(upstream_id, name)
        for name, direction in want.items():
            if name not in have or have[name].direction != direction:
                self.store.put_slot(SlotRow(upstream_id, name, direction))
        return {}

    def rpc_bind_slot(self, role: str, upstream_id: str, slot: str, item: str,
                      field: str | None = None, password: str | None = None,
                      approval: Any = None) -> dict[str, Any]:
        """Bind an item's field to an input slot. From then on ``resolve_slots`` hands that
        value to the connector with no human in the loop, so binding a ``personal`` owner
        item is the owner's decision: the password or a ``vault.bind`` approval for exactly
        this (item, field, instance, slot). The binding is recorded inside the item."""
        decl = self._slot_map(upstream_id).get(_str(slot, "slot"))
        if decl is not None and decl.direction == "output":
            raise SecretNotAllowed("an owner item is never bound to an output slot")
        if decl is None:
            raise SecretNotAllowed("not a declared slot of this instance")
        row = self._get(item)
        self._need_class(row.cls)
        fields, slots = self._open(row)
        if row.core_created and not any(b[0] == upstream_id for b in slots):
            raise SecretNotAllowed("a value core stored for one instance is not shared")
        name = field or (row.field_names[0] if row.field_names else "")
        if name not in fields:
            raise SecretNotFound("no such field")
        entry, v = [upstream_id, slot, name], None
        live = entry in slots and (decl.item_id, decl.field) == (row.id, name)
        if not live and row.cls == "personal" and not row.core_created:
            v = self._owner_proof(password, approval, "vault.bind",
                                  bind_target(upstream_id, slot, row.id, name))
        if decl.item_id is not None and decl.item_id != row.id:
            self._release(decl)
        slots = [b for b in slots if b[:2] != [upstream_id, slot]] + [entry]
        bound = row.bound_upstreams if upstream_id in row.bound_upstreams \
            else (*row.bound_upstreams, upstream_id)
        if not self.store.update_item(self._reseal(row, fields, slots, bound_upstreams=bound),
                                      row.version):
            raise VaultConflict("item changed")
        self.store.put_slot(replace(decl, item_id=row.id, field=name))
        self._commit(v)
        return {}

    def _fresh(self, upstream_id: str, decl: SlotRow, value: Any, origin: str) -> dict[str, Any]:
        """ADR 0020 #19: a value core stores for a slot lands only in an item vaultd itself
        created for exactly that (instance, slot) — never in an item the owner made."""
        if not isinstance(value, str) or len(value.encode()) > MAX_FIELD_BYTES:
            raise VaultInvalidParams("value must be a string")
        self._service()
        row = self.store.get_item(decl.item_id) if decl.item_id else None
        if row is not None and row.core_created and row.trashed_at is None \
                and row.origin == origin and row.cls == "service":
            # opening it authenticates ``core_created``/``origin`` before any write
            keep = [b for b in self._open(row)[1] if b[:2] != [upstream_id, decl.slot]]
            new = self._reseal(row, {"value": value}, [*keep, [upstream_id, decl.slot, "value"]])
            if not self.store.update_item(new, row.version):
                raise VaultConflict("item changed")
        else:
            if decl.item_id is not None:
                self._release(decl)
            new = self._new_item("token", "service", f"{upstream_id}: {decl.slot}",
                                 {"value": value}, bound=(upstream_id,), origin=origin,
                                 core_created=True,
                                 slots=[[upstream_id, decl.slot, "value"]])
            self.store.put_slot(replace(decl, item_id=new.id, field="value"))
        return {"ref": decl.slot}

    def rpc_set_slot(self, role: str, upstream_id: str, slot: str, value: Any) -> dict[str, Any]:
        decl = self._slot_map(upstream_id).get(_str(slot, "slot"))
        if decl is None or decl.direction != "input":
            raise SecretNotAllowed("not a declared input slot of this instance")
        return self._fresh(upstream_id, decl, value, f"setup:{upstream_id}/{slot}")

    def rpc_write_output(self, role: str, upstream_id: str, slot: str,
                         value: Any) -> dict[str, Any]:
        decl = self._slot_map(upstream_id).get(_str(slot, "slot"))
        if decl is None or decl.direction != "output":
            raise SecretNotAllowed("not an output slot of this instance")
        return self._fresh(upstream_id, decl, value, f"output:{upstream_id}/{slot}")

    def rpc_resolve_slots(self, role: str, upstream_id: str, refs: Any) -> dict[str, Any]:
        if not isinstance(refs, Mapping):
            raise VaultInvalidParams("refs must be an object")
        declared, now = self._slot_map(upstream_id), self.clock.now()
        if self._resolves.full(now):
            raise VaultRateLimited("too many resolves")
        self._resolves.hit(now)
        plan: list[tuple[str, ItemRow, str]] = []
        for slot, ref in refs.items():
            decl = declared.get(slot)
            if decl is None:
                raise SecretNotAllowed("not a declared slot of this instance")
            if decl.item_id is None or decl.field is None:
                raise SecretNotFound("slot has no value")
            if ref not in (slot, decl.item_id, f"{decl.item_id}#{decl.field}"):
                raise SecretNotAllowed("ref is not bound to this slot")
            row = self._get(decl.item_id)
            self._need_class(row.cls)
            plan.append((slot, row, decl.field))
        values: dict[str, str] = {}
        for slot, row, name in plan:
            fields, slots = self._open(row)
            if [upstream_id, slot, name] not in slots:  # a row vaultd did not write
                raise SecretNotAllowed("this binding was not made through vaultd")
            if name not in fields:
                raise SecretNotFound("no such field")
            values[slot] = fields[name]
            self._log("resolve_slots", role, row.id, upstream=upstream_id, slot=slot)
        return {"values": values}

    def rpc_resolve_bound(self, role: str, upstream_id: str, item: str,
                          field: str) -> dict[str, Any]:
        """One field of an owner item for a tool argument (ADR 0093). Deny by default: the
        instance must be in the item's ``bound_upstreams``; core-created slot items are
        reached only through their slots. Not vault activity (no touch)."""
        uid, name = _str(upstream_id, "upstream_id"), _str(field, "field")
        row = self._get(item)
        if row.core_created or uid not in row.bound_upstreams:
            raise SecretNotAllowed("this item is not bound to this service")
        self._need_class(row.cls)
        now = self.clock.now()
        if self._resolves.full(now):
            raise VaultRateLimited("too many resolves")
        self._resolves.hit(now)
        fields, _slots = self._open(row)
        if name not in fields:
            raise SecretNotFound("no such field")
        self._log("resolve_bound", role, row.id, upstream=uid, field=name)
        return {"value": fields[name]}

    def rpc_unbind(self, role: str, upstream_id: str) -> dict[str, Any]:
        count = 0
        for decl in self._slot_map(upstream_id).values():
            if decl.item_id is not None:
                count += 1
                self._release(decl)
            self.store.delete_slot(upstream_id, decl.slot)
        return {"count": count}

    # ------------------------------------------------------------- sealing (§7.2, §4.9)
    def _seal_key(self, purpose: Any) -> bytes:
        if purpose not in SEAL_PURPOSES:
            raise VaultInvalidParams("unknown seal purpose")
        return crypto.hkdf(self._service().raw(), f"selfmcp-vault-seal-v1|{purpose}")

    def rpc_seal(self, role: str, purpose: str, aad: str, data: str) -> dict[str, Any]:
        key = self._seal_key(purpose)
        sealed = crypto.seal(key, _bin(data, "data"), purpose.encode() + b"|" + _bin(aad, "aad"))
        return {"data": b64url(_SEAL_MAGIC + sealed)}

    def rpc_unseal(self, role: str, purpose: str, aad: str, data: str) -> dict[str, Any]:
        key, blob = self._seal_key(purpose), _bin(data, "data")
        if not blob.startswith(_SEAL_MAGIC):
            raise VaultError("cannot unseal")
        try:
            plain = crypto.open_(key, blob[len(_SEAL_MAGIC):],
                                 purpose.encode() + b"|" + _bin(aad, "aad"))
        except CryptoError as e:
            raise VaultError("cannot unseal") from e
        return {"data": b64url(plain)}

    # ------------------------------------------------------------- backups (ADR 0078)
    def rpc_wrap_server_key(self, role: str, app_keys: Any) -> dict[str, Any]:
        """Seal vaultd's ``server.key`` and the app's key files under VK. VK is reachable
        from the password and the recovery phrase, so a restore to a fresh host opens it
        with either (ADR 0074 #4)."""
        if self._server_key is None:
            raise VaultError("no server key")
        if not isinstance(app_keys, Mapping) or len(app_keys) > MAX_APP_KEYS:
            raise VaultInvalidParams("app_keys must be an object of at most 16 keys")
        app: dict[str, str] = {}
        for name, value in app_keys.items():
            if not isinstance(name, str) or not _APP_KEY_NAME.match(name):
                raise VaultInvalidParams("bad app key name")
            raw = _bin(value, "app_keys")
            if not 0 < len(raw) <= MAX_APP_KEY_BYTES:
                raise VaultInvalidParams("bad app key size")
            app[name] = b64url(raw)
        assert self._vk is not None  # ``needs: unlocked``
        body = json.dumps({"v": 1, "vaultd": b64url(self._server_key.raw()), "app": app},
                          sort_keys=True).encode()
        audit.info("wrap_server_key role=%s app_keys=%d", role, len(app))
        return {"wrapped": b64url(_SKW_MAGIC + crypto.seal(self._vk.raw(), body, _SKW_AAD))}

    def rpc_unwrap_server_key(self, role: str, wrapped: str) -> dict[str, Any]:
        """Open a wrapped key set from a backup of *this* vault (same VK), install its
        vaultd key when it differs from the running one, hand the app keys back."""
        blob = _bin(wrapped, "wrapped")
        if not blob.startswith(_SKW_MAGIC):
            raise VaultInvalidParams("not a wrapped server key")
        assert self._vk is not None
        try:
            body = json.loads(crypto.open_(self._vk.raw(), blob[len(_SKW_MAGIC):], _SKW_AAD))
            key = b64url_decode(body["vaultd"])
            app = {str(k): b64url_decode(v) for k, v in dict(body["app"]).items()}
        except CryptoError as e:
            raise VaultBadCredentials("the wrapped key belongs to another vault") from e
        except (ValueError, KeyError, TypeError) as e:
            raise VaultInvalidParams("malformed wrapped server key") from e
        if len(key) != crypto.KEY_BYTES:
            raise VaultInvalidParams("malformed wrapped server key")
        if self.meta.wrapped_sk is not None:
            try:
                sk = Key(crypto.open_(key, self.meta.wrapped_sk, b"sk_class"))
            except CryptoError as e:
                raise VaultError("the wrapped key does not open this vault") from e
        else:
            sk = Key.random()
            self.meta.wrapped_sk = crypto.seal(key, sk.raw(), b"sk_class")
            self.store.save_meta(self.meta)
        current = self._server_key.raw() if self._server_key is not None else None
        if current != key:
            if self._key_writer is None:
                raise VaultError("this vaultd cannot store a server key")
            self._key_writer(key)
            if self._server_key is not None:
                self._server_key.wipe()
            self._server_key = Key(key)
        if self._sk is not None:
            self._sk.wipe()
        self._sk = sk
        self._load_factors()
        audit.info("unwrap_server_key role=%s replaced=%s app_keys=%d", role, current != key,
                   len(app))
        return {"app_keys": {k: b64url(v) for k, v in app.items()}, "service_ready": True}

    def close(self) -> None:
        with self._lock:
            for k in (self._vk, self._sk, self._server_key):
                if k is not None:
                    k.wipe()
            self._vk = self._sk = self._server_key = None
            self.store.close()


# ------------------------------------------------------------------ parameter helpers

def _str(v: Any, name: str) -> str:
    if not isinstance(v, str) or not v:
        raise VaultInvalidParams(f"{name} must be a non-empty string")
    return v


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _strs(v: Any, name: str) -> tuple[str, ...]:
    if isinstance(v, str) or not isinstance(v, list | tuple) \
            or not all(isinstance(x, str) and x for x in v):
        raise VaultInvalidParams(f"{name} must be a list of strings")
    return tuple(v)


def _bin(v: Any, name: str) -> bytes:
    if not isinstance(v, str):
        raise VaultInvalidParams(f"{name} must be base64url")
    try:
        return b64url_decode(v)
    except Exception as e:
        raise VaultInvalidParams(f"{name} must be base64url") from e
