"""Web Push: the core notify sink for the installed panel PWA (ARCH §7.3, ADR 0040 #11).

RFC 8291 (``aes128gcm`` message encryption) and RFC 8292 (VAPID) on ``cryptography`` +
``httpx``; no push library. A push carries a core-written title and a link to one of
core's own pages, never a preview unless the owner turned previews on for that browser,
and never an action: the link opens a page that still asks for the passkey.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import struct
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import b64url, b64url_decode

log = logging.getLogger(__name__)

RECORD_SIZE = 4096
MAX_PAYLOAD = 3000  # plaintext bytes; push services cap the body near 4 KiB
VAPID_TTL_S = 12 * 3600
PUSH_TTL_S = 12 * 3600  # how long the push service keeps an undelivered message
SEND_TIMEOUT_S = 10.0
MAX_FAILURES = 5  # consecutive; then the subscription is dropped
MAX_SUBSCRIPTIONS = 20
# Push services of the browser vendors. An endpoint anywhere else is refused, so the
# subscribe form cannot be used to make the server POST to an arbitrary host.
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com",
              "push.services.mozilla.com", "notify.windows.com", "push.apple.com")
SINK_NAME = "webpush"


class PushError(ValueError):
    code = "push_error"


class Cipher(Protocol):
    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> bytes: ...
    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes: ...


# ------------------------------------------------------------------ RFC 8291

def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962,
                            serialization.PublicFormat.UncompressedPoint)


def encrypt_payload(plaintext: bytes, p256dh: bytes, auth: bytes, *,
                    sender: ec.EllipticCurvePrivateKey | None = None,
                    salt: bytes | None = None) -> bytes:
    """One ``aes128gcm`` record for the subscription keys (``sender`` and ``salt`` are
    fixed only by the RFC test vector)."""
    if len(plaintext) > MAX_PAYLOAD:
        raise PushError("push payload too large")
    if len(auth) != 16 or len(p256dh) != 65 or p256dh[0] != 4:
        raise PushError("bad subscription keys")
    try:
        receiver = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
    except ValueError:
        raise PushError("bad subscription keys") from None
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    as_public = _point(sender.public_key())
    shared = sender.exchange(ec.ECDH(), receiver)
    ikm = _hkdf(auth, shared, b"WebPush: info\x00" + p256dh + as_public, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)  # 0x02 = last record
    return salt + struct.pack(">IB", RECORD_SIZE, len(as_public)) + as_public + body


# ------------------------------------------------------------------ RFC 8292

class Vapid:
    """The server's application key pair, sealed with the server key on disk."""

    def __init__(self, key: ec.EllipticCurvePrivateKey) -> None:
        self.key = key
        self.public = b64url(_point(key.public_key()))

    @classmethod
    def load_or_create(cls, path: Path, cipher: Cipher) -> Vapid:
        aad = b"selfmcp-webpush-vapid"
        if path.exists():
            raw = cipher.decrypt(path.read_bytes(), aad)
            key = serialization.load_der_private_key(raw, password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey):
                raise PushError("stored VAPID key is not an EC key")
            return cls(key)
        key = ec.generate_private_key(ec.SECP256R1())
        raw = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(cipher.encrypt(raw, aad))
        os.replace(tmp, path)
        return cls(key)

    def authorization(self, endpoint: str, subject: str, now: datetime) -> str:
        u = urlsplit(endpoint)
        claims = {"aud": f"{u.scheme}://{u.netloc}", "exp": int(now.timestamp()) + VAPID_TTL_S,
                  "sub": subject}
        head = b64url(json.dumps({"typ": "JWT", "alg": "ES256"},
                                 separators=(",", ":")).encode())
        signing = f"{head}.{b64url(json.dumps(claims, separators=(',', ':')).encode())}"
        r, s = decode_dss_signature(self.key.sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
        sig = b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={signing}.{sig}, k={self.public}"


# ------------------------------------------------------------------ subscriptions

@dataclass(frozen=True)
class Subscription:
    id: uuid.UUID
    owner_id: uuid.UUID
    endpoint: str
    keys_sealed: bytes
    label: str | None = None
    previews: bool = False
    created_at: datetime | None = None
    last_ok_at: datetime | None = None
    failures: int = 0
    revoked_at: datetime | None = None

    @property
    def host(self) -> str:
        return urlsplit(self.endpoint).hostname or ""


class PushStore(Protocol):
    async def upsert(self, sub: Subscription) -> Subscription: ...  # by endpoint
    async def active(self) -> Sequence[Subscription]: ...
    async def get(self, sub_id: uuid.UUID) -> Subscription | None: ...
    async def mark(self, sub_id: uuid.UUID, *, ok: bool, now: datetime,
                   revoke: bool = False) -> None: ...
    async def revoke(self, sub_id: uuid.UUID, now: datetime) -> bool: ...


class MemoryPushStore:
    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, Subscription] = {}

    async def upsert(self, sub: Subscription) -> Subscription:
        for old in self.rows.values():
            if old.endpoint == sub.endpoint:
                sub = replace(sub, id=old.id, created_at=old.created_at)
        self.rows[sub.id] = sub
        return sub

    async def active(self) -> Sequence[Subscription]:
        return [s for s in self.rows.values() if s.revoked_at is None]

    async def get(self, sub_id: uuid.UUID) -> Subscription | None:
        return self.rows.get(sub_id)

    async def mark(self, sub_id: uuid.UUID, *, ok: bool, now: datetime,
                   revoke: bool = False) -> None:
        s = self.rows.get(sub_id)
        if s is None:
            return
        self.rows[sub_id] = replace(
            s, last_ok_at=now if ok else s.last_ok_at, failures=0 if ok else s.failures + 1,
            revoked_at=now if revoke else s.revoked_at)

    async def revoke(self, sub_id: uuid.UUID, now: datetime) -> bool:
        s = self.rows.get(sub_id)
        if s is None or s.revoked_at is not None:
            return False
        self.rows[sub_id] = replace(s, revoked_at=now)
        return True


class SqlPushStore:
    """``push_subscription`` rows (migration 0005)."""

    def __init__(self, sessions: Callable[[], Any]) -> None:
        self._sessions = sessions  # -> async_sessionmaker

    @staticmethod
    def _sub(row: Any) -> Subscription:
        return Subscription(id=row.id, owner_id=row.owner_id, endpoint=row.endpoint,
                            keys_sealed=bytes(row.keys_sealed), label=row.label,
                            previews=bool(row.previews), created_at=row.created_at,
                            last_ok_at=row.last_ok_at, failures=int(row.failures or 0),
                            revoked_at=row.revoked_at)

    async def upsert(self, sub: Subscription) -> Subscription:
        from sqlalchemy import select

        from selfmcp_core.db.models.panel import PushSubscription

        async with self._sessions()() as s, s.begin():
            row = (await s.execute(select(PushSubscription).where(
                PushSubscription.endpoint == sub.endpoint))).scalar_one_or_none()
            if row is None:
                row = PushSubscription(id=sub.id, owner_id=sub.owner_id, endpoint=sub.endpoint,
                                       keys_sealed=sub.keys_sealed, label=sub.label,
                                       previews=sub.previews, failures=0)
                s.add(row)
            else:
                row.owner_id, row.keys_sealed = sub.owner_id, sub.keys_sealed
                row.label, row.previews = sub.label, sub.previews
                row.failures, row.revoked_at = 0, None
            await s.flush()
            await s.refresh(row)
            return self._sub(row)

    async def active(self) -> Sequence[Subscription]:
        from sqlalchemy import select

        from selfmcp_core.db.models.panel import PushSubscription

        async with self._sessions()() as s:
            rows = (await s.execute(select(PushSubscription).where(
                PushSubscription.revoked_at.is_(None)).order_by(
                    PushSubscription.created_at))).scalars().all()
            return [self._sub(r) for r in rows]

    async def get(self, sub_id: uuid.UUID) -> Subscription | None:
        from selfmcp_core.db.models.panel import PushSubscription

        async with self._sessions()() as s:
            row = await s.get(PushSubscription, sub_id)
            return self._sub(row) if row is not None else None

    async def mark(self, sub_id: uuid.UUID, *, ok: bool, now: datetime,
                   revoke: bool = False) -> None:
        from selfmcp_core.db.models.panel import PushSubscription

        async with self._sessions()() as s, s.begin():
            row = await s.get(PushSubscription, sub_id)
            if row is None:
                return
            if ok:
                row.last_ok_at, row.failures = now, 0
            else:
                row.failures = int(row.failures or 0) + 1
            if revoke:
                row.revoked_at = now

    async def revoke(self, sub_id: uuid.UUID, now: datetime) -> bool:
        from selfmcp_core.db.models.panel import PushSubscription

        async with self._sessions()() as s, s.begin():
            row = await s.get(PushSubscription, sub_id)
            if row is None or row.revoked_at is not None:
                return False
            row.revoked_at = now
            return True


# ------------------------------------------------------------------ service + sink

# (endpoint, body, headers) -> HTTP status
Transport = Callable[[str, bytes, Mapping[str, str]], Awaitable[int]]


async def http_transport(endpoint: str, body: bytes, headers: Mapping[str, str]) -> int:
    import httpx

    async with httpx.AsyncClient(timeout=SEND_TIMEOUT_S, follow_redirects=False) as client:
        return (await client.post(endpoint, content=body, headers=dict(headers))).status_code


@dataclass(frozen=True)
class PushResult:
    subscription: uuid.UUID
    ok: bool
    status: int | None = None
    dropped: bool = False


class PushService:
    def __init__(self, store: PushStore, cipher: Cipher, vapid: Vapid, *, subject: str,
                 transport: Transport = http_transport, clock: Clock = system_clock,
                 extra_hosts: Sequence[str] = ()) -> None:
        self.store = store
        self.cipher = cipher
        self.vapid = vapid
        self.subject = subject
        self.transport = transport
        self.clock = clock
        self.hosts = tuple(PUSH_HOSTS) + tuple(h.strip().lower() for h in extra_hosts
                                               if h.strip())

    @property
    def public_key(self) -> str:
        return self.vapid.public

    def check_endpoint(self, endpoint: str) -> str:
        u = urlsplit(endpoint)
        host = (u.hostname or "").lower()
        if u.scheme != "https" or u.username or u.password or len(endpoint) > 2000 \
                or not any(host == h or host.endswith("." + h) for h in self.hosts):
            raise PushError("this push service is not supported")
        return endpoint

    @staticmethod
    def host_of(endpoint: str) -> str:
        return (urlsplit(endpoint).hostname or "").lower()

    def _parse(self, subscription: Mapping[str, Any]) -> tuple[str, bytes, bytes]:
        if not isinstance(subscription, Mapping):
            raise PushError("bad subscription")
        keys = subscription.get("keys")
        endpoint = subscription.get("endpoint")
        if not isinstance(endpoint, str) or not isinstance(keys, Mapping):
            raise PushError("bad subscription")
        endpoint = self.check_endpoint(endpoint)
        try:
            p256dh, auth = b64url_decode(str(keys["p256dh"])), b64url_decode(str(keys["auth"]))
        except (KeyError, ValueError):
            raise PushError("bad subscription keys") from None
        encrypt_payload(b"", p256dh, auth)  # validates the key material
        return endpoint, p256dh, auth

    def validate(self, subscription: Mapping[str, Any]) -> str:
        """Check a browser subscription without storing it; returns its endpoint."""
        return self._parse(subscription)[0]

    async def subscribe(self, owner_id: uuid.UUID, subscription: Mapping[str, Any], *,
                        label: str | None = None) -> Subscription:
        """Store a browser ``PushSubscription.toJSON()``; keys are sealed at rest. Routes
        call this only after the human factor (``notify.enable``)."""
        endpoint, p256dh, auth = self._parse(subscription)
        active = await self.store.active()
        if len(active) >= MAX_SUBSCRIPTIONS and all(s.endpoint != endpoint for s in active):
            raise PushError("too many browsers are subscribed; remove one first")
        sealed = self.cipher.encrypt(
            json.dumps({"p256dh": b64url(p256dh), "auth": b64url(auth)}).encode(),
            endpoint.encode())
        return await self.store.upsert(Subscription(
            id=uuid.uuid4(), owner_id=owner_id, endpoint=endpoint, keys_sealed=sealed,
            label=(label or "")[:80] or None, created_at=self.clock.now()))

    async def unsubscribe(self, sub_id: uuid.UUID) -> bool:
        return await self.store.revoke(sub_id, self.clock.now())

    async def unsubscribe_endpoint(self, endpoint: str) -> bool:
        for s in await self.store.active():
            if s.endpoint == endpoint:
                return await self.store.revoke(s.id, self.clock.now())
        return False

    async def subscriptions(self) -> Sequence[Subscription]:
        return await self.store.active()

    async def _send(self, sub: Subscription, payload: bytes) -> PushResult:
        now = self.clock.now()
        try:
            keys = json.loads(self.cipher.decrypt(sub.keys_sealed, sub.endpoint.encode()))
            body = encrypt_payload(payload, b64url_decode(keys["p256dh"]),
                                   b64url_decode(keys["auth"]))
            status = await asyncio.wait_for(self.transport(sub.endpoint, body, {
                "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                "TTL": str(PUSH_TTL_S), "Urgency": "normal",
                "Authorization": self.vapid.authorization(sub.endpoint, self.subject, now),
            }), SEND_TIMEOUT_S + 1)
        except Exception as exc:  # a sink never raises into the notifier
            log.warning("web push failed", extra={"fields": {
                "event": "notify_failed", "module": "panel", "error": type(exc).__name__}})
            drop = sub.failures + 1 >= MAX_FAILURES
            await self.store.mark(sub.id, ok=False, now=now, revoke=drop)
            return PushResult(sub.id, False, None, drop)
        if 200 <= status < 300:
            await self.store.mark(sub.id, ok=True, now=now)
            return PushResult(sub.id, True, status)
        gone = status in (404, 410)  # the browser unsubscribed
        drop = gone or sub.failures + 1 >= MAX_FAILURES
        await self.store.mark(sub.id, ok=False, now=now, revoke=drop)
        return PushResult(sub.id, False, status, drop)

    async def send(self, title: str, url: str, *, preview: str | None = None,
                   only: uuid.UUID | None = None) -> list[PushResult]:
        subs = [s for s in await self.store.active() if only is None or s.id == only]
        out: list[PushResult] = []
        for sub in subs:
            data: dict[str, str] = {"title": title, "url": url}
            if preview and sub.previews:
                data["body"] = preview[:280]
            out.append(await self._send(sub, json.dumps(data).encode()))
        return out


class WebPushSink:
    """Sink object with the ``deliver(SinkMessage)`` shape of ``connectors.notify``."""

    name = SINK_NAME

    def __init__(self, service: PushService) -> None:
        self.service = service

    async def deliver(self, msg: Any) -> None:
        await self.service.send(str(msg.title), str(msg.deep_link),
                                preview=getattr(msg, "preview", None))


def attach(notify: Any, service: PushService) -> WebPushSink:
    """Make every core notification also go to Web Push: through ``notify.core_sinks``
    when ``NotifyService`` has that list, otherwise (today) by extending the always-on
    log sink's ``deliver``. It gets the core title and deep link only (never a preview)."""
    sink = WebPushSink(service)
    core = getattr(notify, "core_sinks", None)
    if isinstance(core, list):
        core[:] = [s for s in core if getattr(s, "name", None) != SINK_NAME] + [sink]
        return sink
    log_sink = notify.log_sink
    if getattr(log_sink, "_webpush", None) is not None:
        log_sink._webpush = sink
        return sink
    inner = log_sink.deliver

    async def deliver(msg: Any) -> None:
        await inner(msg)
        try:
            await log_sink._webpush.deliver(msg)
        except Exception:
            log.warning("web push sink failed", extra={"fields": {
                "event": "notify_failed", "module": "panel"}})

    log_sink._webpush = sink
    log_sink.deliver = deliver
    return sink
