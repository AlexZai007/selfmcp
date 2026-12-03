"""Web Push sink: RFC 8291 encryption, RFC 8292 VAPID, the endpoint allow-list, delivery
bookkeeping and the routes."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import uuid
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from selfmcp_server.panel.push import (
    MAX_FAILURES,
    MAX_SUBSCRIPTIONS,
    PushError,
    Vapid,
    WebPushSink,
    attach,
    encrypt_payload,
)

from .conftest import ORIGIN, OWNER_ID, SAME_ORIGIN, Env, flash_of, push_subscription

pytestmark = [pytest.mark.m3, pytest.mark.panel]


def unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hkdf(salt: bytes, ikm: bytes, info: bytes, n: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=n, salt=salt, info=info).derive(ikm)


def decrypt(body: bytes, key: ec.EllipticCurvePrivateKey, auth: bytes) -> bytes:
    """The browser's side of RFC 8291, written independently of the sender."""
    salt, (rs, idlen) = body[:16], struct.unpack(">IB", body[16:21])
    assert rs == 4096 and idlen == 65
    as_public, cipher = body[21:86], body[86:]
    ua_public = key.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), as_public))
    ikm = hkdf(auth, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    cek = hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plain = AESGCM(cek).decrypt(nonce, cipher, None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


def test_rfc8291_example_vector() -> None:
    # RFC 8291 section 5 / appendix A (public test values from the RFC text)
    plaintext = b"When I grow up, I want to be a watermelon"
    as_private = unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw")
    ua_public = unb64("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4"
                      "bjyPjs7Vd8pZGH6SRpkNtoIAiw4")
    auth = unb64("BTBZMqHH6r4Tts7J_aSIgg")
    salt = unb64("DGv6ra1nlYgDCS1FRnbzlw")
    want = ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIg"
            "Dll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVB"
            "St2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")
    sender = ec.derive_private_key(int.from_bytes(as_private, "big"), ec.SECP256R1())
    got = encrypt_payload(plaintext, ua_public, auth, sender=sender, salt=salt)
    assert got == unb64(want)


def test_encrypt_round_trip_and_bad_keys() -> None:
    sub, key, auth = push_subscription()
    p256dh = unb64(sub["keys"]["p256dh"])
    body = encrypt_payload(b'{"title":"x"}', p256dh, auth)
    assert decrypt(body, key, auth) == b'{"title":"x"}'
    assert encrypt_payload(b"a", p256dh, auth) != encrypt_payload(b"a", p256dh, auth)
    for bad in ((p256dh[:-1], auth), (p256dh, auth[:-1]), (b"\x04" + b"\x00" * 64, auth),
                (b"\x02" + p256dh[1:], auth)):
        with pytest.raises(PushError):
            encrypt_payload(b"a", *bad)
    with pytest.raises(PushError):
        encrypt_payload(b"x" * 3001, p256dh, auth)


def test_vapid_header_verifies_and_key_is_sealed(env: Env, tmp_path) -> None:
    from selfmcp_server.auth.crypto import ServerKey

    key = ServerKey(tmp_path / "k")
    path = tmp_path / "p" / "vapid.bin"
    v = Vapid.load_or_create(path, key)
    assert Vapid.load_or_create(path, key).public == v.public  # stable across restarts
    raw = path.read_bytes()
    assert b"PRIVATE" not in raw and (path.stat().st_mode & 0o077) == 0
    with pytest.raises(Exception):  # noqa: B017 - any failure: another server key
        Vapid.load_or_create(path, ServerKey(tmp_path / "other"))

    now = env.clock.now()
    header = v.authorization("https://fcm.googleapis.com/fcm/send/abc", ORIGIN, now)
    assert header.startswith("vapid t=") and header.endswith(f", k={v.public}")
    token = header[len("vapid t="):].split(",")[0]
    head, claims, sig = token.split(".")
    assert json.loads(unb64(head)) == {"typ": "JWT", "alg": "ES256"}
    c = json.loads(unb64(claims))
    assert c["aud"] == "https://fcm.googleapis.com" and c["sub"] == ORIGIN
    assert 0 < c["exp"] - int(now.timestamp()) <= 24 * 3600
    s = unb64(sig)
    der = encode_dss_signature(int.from_bytes(s[:32], "big"), int.from_bytes(s[32:], "big"))
    v.key.public_key().verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert len(unb64(v.public)) == 65


async def test_subscribe_checks_the_endpoint(env: Env) -> None:
    push = env.deps.push
    assert push is not None
    good, _, _ = push_subscription()
    sub = await push.subscribe(OWNER_ID, good, label="x" * 200)
    assert len(sub.label or "") == 80 and sub.previews is False
    assert good["keys"]["auth"].encode() not in sub.keys_sealed  # sealed at rest
    again = await push.subscribe(OWNER_ID, good)
    assert again.id == sub.id and len(await push.subscriptions()) == 1
    for endpoint in ("http://fcm.googleapis.com/x", "https://evil.example.test/x",
                     "https://fcm.googleapis.com.evil.example.test/x",
                     "https://user:pw@fcm.googleapis.com/x", "https://169.254.169.254/x",
                     "https://localhost/x", "file:///etc/passwd", ""):
        with pytest.raises(PushError):
            await push.subscribe(OWNER_ID, {**good, "endpoint": endpoint})
    for broken in ({"endpoint": good["endpoint"]}, {**good, "keys": {"p256dh": "AA"}},
                   {**good, "keys": {"p256dh": "!!", "auth": "!!"}}, {"keys": good["keys"]}):
        with pytest.raises(PushError):
            await push.subscribe(OWNER_ID, broken)
    sub2, _, _ = push_subscription("web.push.apple.com")
    await push.subscribe(OWNER_ID, sub2)
    for _ in range(MAX_SUBSCRIPTIONS - 2):
        await push.subscribe(OWNER_ID, push_subscription()[0])
    with pytest.raises(PushError):
        await push.subscribe(OWNER_ID, push_subscription()[0])


async def test_send_encrypts_for_the_browser_and_never_sends_previews(env: Env) -> None:
    push = env.deps.push
    assert push is not None
    sub, key, auth = push_subscription()
    rec = await push.subscribe(OWNER_ID, sub)
    got = await push.send("New draft to approve", ORIGIN + "/i/d_1", preview="QzSecretBody")
    assert [r.ok for r in got] == [True]
    (endpoint, body, headers), = env.wire.sent
    assert endpoint == sub["endpoint"] and headers["Content-Encoding"] == "aes128gcm"
    assert headers["Authorization"].startswith("vapid t=") and headers["TTL"].isdigit()
    data = json.loads(decrypt(body, key, auth))
    assert data == {"title": "New draft to approve", "url": ORIGIN + "/i/d_1"}
    assert b"QzSecretBody" not in body and b"New draft" not in body
    assert (await push.store.get(rec.id)).last_ok_at == env.clock.now()


async def test_failures_drop_a_subscription(env: Env) -> None:
    push = env.deps.push
    assert push is not None
    gone = await push.subscribe(OWNER_ID, push_subscription()[0])
    env.wire.status = 410  # the browser unsubscribed
    (r,) = await push.send("t", ORIGIN + "/panel/")
    assert not r.ok and r.dropped and not await push.subscriptions()
    assert (await push.store.get(gone.id)).revoked_at is not None

    flaky = await push.subscribe(OWNER_ID, push_subscription()[0])
    env.wire.status = 500
    for i in range(MAX_FAILURES):
        (r,) = await push.send("t", ORIGIN + "/panel/")
        assert r.dropped == (i == MAX_FAILURES - 1)
    assert not await push.subscriptions()

    async def boom(*a: Any) -> int:
        raise OSError("network down")

    await push.subscribe(OWNER_ID, push_subscription()[0])
    push.transport = boom
    (r,) = await push.send("t", ORIGIN + "/panel/")  # never raises into the notifier
    assert not r.ok and r.status is None
    assert not await push.unsubscribe(flaky.id) and not await push.unsubscribe(uuid.uuid4())


async def test_core_notifications_reach_web_push(full: Env) -> None:
    sink = attach(full.mod.notify, full.deps.push)
    assert isinstance(sink, WebPushSink)
    assert attach(full.mod.notify, full.deps.push) is not sink  # replaced, not stacked
    await full.mod.notify.draft_created("d_qz1", preview="QzSecretBody")
    assert len(full.wire.sent) == 1  # one subscribed browser, one push
    full.wire.status = 500
    await full.mod.notify.vault_locked()  # a failing push never breaks notify
    assert len(full.wire.sent) == 2


async def test_push_routes(owner: Env) -> None:
    sub, key, auth = push_subscription()
    headers = {**SAME_ORIGIN, "X-CSRF-Token": owner.csrf, "User-Agent": "QzBrowser/1"}
    r = await owner.client.post("/panel/push/subscribe", json={"subscription": sub},
                                headers=headers)
    assert r.status_code == 200 and r.json()["ok"] is True
    # a session, a CSRF token and the right origin store nothing: the factor comes first
    assert not await owner.deps.push.subscriptions() and not owner.approvals.consumed
    loc = r.json()["confirm"]
    ch = owner.approvals.challenges[loc.rsplit("/", 1)[1]]
    assert ch.action == "notify.enable" and ch.target.id == "webpush:" + hashlib.sha256(
        sub["endpoint"].encode()).hexdigest()[:16]
    page = (await owner.get(loc)).text
    assert "Send your SelfMCP notifications to this browser" in page
    assert "fcm.googleapis.com" in page and "QzBrowser/1" in page
    assert (await owner.post(loc, {})).status_code == 400  # pressing the button
    assert not await owner.deps.push.subscriptions()
    done = await owner.post(loc, {"credential": json.dumps(
        dict(owner.passkey.sign(ch).credential))})
    assert flash_of(done) == "push_added"
    (stored,) = await owner.deps.push.subscriptions()
    assert stored.endpoint == sub["endpoint"]
    before = len(owner.approvals.challenges)
    for bad in ({"subscription": {**sub, "endpoint": "https://evil.example.test/x"}},
                {"subscription": "x"}, {}, [1]):
        r2 = await owner.client.post("/panel/push/subscribe", json=bad, headers=headers)
        assert r2.status_code == 400, bad
    assert len(owner.approvals.challenges) == before  # a bad one is refused before parking
    r2 = await owner.client.post("/panel/push/subscribe", json={"subscription": sub},
                                 headers={**SAME_ORIGIN, "X-CSRF-Token": "0" * 64})
    assert r2.status_code == 403
    assert "QzBrowser/1" in (await owner.get("/panel/advanced/settings")).text
    assert flash_of(await owner.post("/panel/push/test")) == "push_test_ok"
    data = json.loads(decrypt(owner.wire.sent[0][1], key, auth))
    assert data == {"title": "SelfMCP test notification", "url": ORIGIN + "/panel/"}
    owner.wire.status = 500
    assert flash_of(await owner.post("/panel/push/test")) == "push_test_failed"
    assert flash_of(await owner.post(f"/panel/push/{stored.id}/remove")) == "push_removed"
    assert flash_of(await owner.post("/panel/push/zzz/remove")) == "settings_bad"
    assert flash_of(await owner.post("/panel/push/test")) == "push_test_failed"  # nobody left
    owner.deps.push, service = None, owner.deps.push
    r = await owner.client.post("/panel/push/subscribe", json={"subscription": sub},
                                headers=headers)
    assert r.status_code == 503
    owner.deps.push, owner.deps.approvals = service, None  # no factor, no destination
    r = await owner.client.post("/panel/push/subscribe", json={"subscription": sub},
                                headers=headers)
    assert r.status_code == 503 and r.json()["ok"] is False
    assert not await service.subscriptions()
    owner.deps.push = None
    assert "Browser notifications are not available" in (await owner.get(
        "/panel/advanced/settings")).text


def test_service_worker_only_opens_own_pages() -> None:
    from pathlib import Path

    import selfmcp_server.panel as pkg

    sw = (Path(pkg.__file__).parent / "static" / "sw.js").read_text(encoding="utf-8")
    assert "u.origin === self.location.origin" in sw and "openWindow" in sw
    assert "fetch(" not in sw and "postMessage" not in sw  # it performs no action
