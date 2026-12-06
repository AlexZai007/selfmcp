"""The signed release a prod install deploys (``provision.release``, ADR 0106 note): read
from an OCI registry (anonymous token, index, redirected blob), an https or a file feed;
verified with a throwaway key made here; expired, tampered, foreign-key and unreachable
feeds refused with plain text; the phase turns it into digests, connectors, the updater
feed and the updater's init files."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provision_fakes import BUNDLE, FakeRemote, res
from test_phase_set import flow_ctx

from selfmcp_core.contracts.releases import (
    PublicKey,
    Release,
    signature_text,
    signed_digest,
)
from selfmcp_installer.contracts.phase import step
from selfmcp_installer.provision import ProvisionReport, StepResult
from selfmcp_installer.provision import phase_set as ps
from selfmcp_installer.provision import release as rel
from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision.config import ProvisionConfig
from selfmcp_installer.testing.fakes import FakeWizard, new_state

pytestmark = pytest.mark.m6
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
REPO = "ghcr.example.org/owner/selfmcp-feed"
GH = "ghcr.example.org/owner"


def digest(n: int) -> str:
    return "sha256:" + f"{n:02x}" * 32


IMAGES = {k: f"{GH}/selfmcp-{k}@{digest(i)}" for i, k in enumerate(
    ("app", "vaultd", "updater", "backup", "runner-python", "runner-node", "egress-proxy",
     "cloud"), start=1)}
IMAGES |= {"orchestrator": IMAGES["app"], "postgres": f"{GH}/mirror/pgvector@{digest(20)}",
           "caddy": f"{GH}/mirror/caddy@{digest(21)}"}


class Key:
    def __init__(self) -> None:
        self.sk = Ed25519PrivateKey.generate()
        self.key_id = os.urandom(8)
        raw = self.sk.public_key().public_bytes_raw()
        self.text = PublicKey(key_id=self.key_id, key=raw).to_text()

    def sign(self, payload: bytes) -> str:
        sig = self.sk.sign(signed_digest(payload))
        comment = "timestamp:1 file:release.json"
        glob = self.sk.sign(sig + comment.encode())
        return signature_text(self.key_id, sig, comment, glob)


def release_bytes(*, seq: int = 1, published: datetime = NOW - timedelta(days=1),
                  channel: str = "alpha", images: dict[str, str] | None = None) -> bytes:
    return Release(version="0.1.0b1", seq=seq, channel=channel,  # type: ignore[arg-type]
                   published_at=published, expires_at=published + timedelta(days=14),
                   migration_head="0012_vault_reveal_open", min_from=0,
                   images=images or IMAGES).to_bytes()


@pytest.fixture
def key() -> Key:
    return Key()


def layer(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue())


class Registry:
    """ghcr-like: 401 + bearer challenge, an index of two platforms, the blob behind a
    redirect to another host (which must not get the token)."""

    def __init__(self, raw: bytes, sig: str, *, corrupt_blob: bool = False) -> None:
        self.blob = layer({"release.json": raw, "release.json.minisig": sig.encode()})
        self.blob_digest = "sha256:" + hashlib.sha256(self.blob).hexdigest()
        if corrupt_blob:
            self.blob = self.blob[:-4] + b"xxxx"
        self.manifest = json.dumps({
            "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"digest": digest(9), "size": 2},
            "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                        "digest": self.blob_digest, "size": len(self.blob)}]}).encode()
        self.manifest_digest = "sha256:" + hashlib.sha256(self.manifest).hexdigest()
        self.index = json.dumps({"schemaVersion": 2, "manifests": [
            {"digest": digest(30), "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": self.manifest_digest,
             "platform": {"os": "linux", "architecture": "amd64"}}]}).encode()
        self.leaked: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "blobs.example.net":
            if "authorization" in request.headers:
                self.leaked.append(str(url))
            return httpx.Response(200, content=self.blob)
        if url.path == "/token":
            assert url.params["scope"] == "repository:owner/selfmcp-feed:pull"
            return httpx.Response(200, json={"token": "anon"})
        if request.headers.get("authorization") != "Bearer anon":
            return httpx.Response(401, headers={"www-authenticate": (
                'Bearer realm="https://ghcr.example.org/token",service="ghcr.example.org",'
                'scope="repository:owner/selfmcp-feed:pull"')})
        base = "/v2/owner/selfmcp-feed"
        if url.path == f"{base}/manifests/alpha":
            return httpx.Response(200, content=self.index, headers={
                "content-type": "application/vnd.oci.image.index.v1+json"})
        if url.path == f"{base}/manifests/{self.manifest_digest}":
            return httpx.Response(200, content=self.manifest)
        if url.path == f"{base}/blobs/{self.blob_digest}":
            return httpx.Response(307, headers={
                "location": "https://blobs.example.net/b?sig=x"})
        return httpx.Response(404)


async def resolve_oci(reg: Registry, key: Key) -> rel.ResolvedRelease:
    return await rel.resolve(f"oci://{REPO}", "alpha", key.text, now=NOW,
                             transport=httpx.MockTransport(reg.handler))


# ------------------------------------------------------------------ the feed
async def test_oci_feed_good_release(key: Key) -> None:
    raw = release_bytes()
    reg = Registry(raw, key.sign(raw))
    got = await resolve_oci(reg, key)
    assert got.raw == raw and got.release.seq == 1 and got.channel == "alpha"
    assert got.release.images["vaultd"] == IMAGES["vaultd"]
    assert reg.leaked == []  # the registry token never went to the blob host


async def test_https_and_file_feeds(key: Key, tmp_path: Path) -> None:
    raw = release_bytes()
    sig = key.sign(raw)
    (tmp_path / "alpha").mkdir()
    (tmp_path / "alpha" / "release.json").write_bytes(raw)
    (tmp_path / "alpha" / "release.json.minisig").write_text(sig)
    got = await rel.resolve(f"file://{tmp_path}", "alpha", key.text, now=NOW)
    assert got.release.seq == 1

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, content=raw if name == "release.json" else sig.encode())

    got = await rel.resolve("https://feed.example.org", "alpha", key.text, now=NOW,
                            transport=httpx.MockTransport(handler))
    assert got.release.version == "0.1.0b1"


async def test_bad_signature_is_refused(key: Key) -> None:
    raw = release_bytes()
    sig = key.sign(raw)
    tampered = raw.replace(IMAGES["app"].encode(), IMAGES["vaultd"].encode())
    with pytest.raises(rel.ReleaseRejected, match="not signed by the SelfMCP release key"):
        await resolve_oci(Registry(tampered, sig), key)
    other = Key()
    with pytest.raises(rel.ReleaseRejected, match="does not trust"):
        await resolve_oci(Registry(raw, other.sign(raw)), key)
    with pytest.raises(rel.ReleaseRejected, match="does not match its digest"):
        await resolve_oci(Registry(raw, sig, corrupt_blob=True), key)


async def test_expired_and_wrong_channel_are_refused(key: Key) -> None:
    old = release_bytes(published=NOW - timedelta(days=20))
    with pytest.raises(rel.ReleaseRejected, match="expired"):
        await resolve_oci(Registry(old, key.sign(old)), key)
    raw = release_bytes()
    with pytest.raises(rel.ReleaseRejected, match="stable channel"):
        rel.verify(raw, key.sign(raw), key.text, channel="stable", now=NOW)


async def test_unreachable_feed(key: Key, tmp_path: Path) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(rel.ReleaseUnavailable, match="ConnectError"):
        await rel.resolve(f"oci://{REPO}", "alpha", key.text,
                          transport=httpx.MockTransport(down))
    with pytest.raises(rel.ReleaseUnavailable, match="not found"):
        await rel.resolve(f"oci://{REPO}", "stable", key.text,
                          transport=httpx.MockTransport(Registry(b"", "").handler))
    with pytest.raises(rel.ReleaseUnavailable, match="no release published"):
        await rel.resolve(f"file://{tmp_path}", "alpha", key.text)
    text = rel.unreachable_text(rel.DEFAULT_FEED, "alpha", "ConnectError talking to x")
    assert "network access" in text and "then resume" in text


def test_shipped_key_is_the_committed_release_key() -> None:
    text = rel.shipped_key(BUNDLE)
    assert text is not None and text.startswith("untrusted comment:")


async def test_the_published_feed_verifies_with_the_shipped_key() -> None:
    """Live check of the real feed (opt-in: SELFMCP_LIVE_FEED=1, needs the internet)."""
    if os.environ.get("SELFMCP_LIVE_FEED") != "1":
        pytest.skip("set SELFMCP_LIVE_FEED=1 to read the published feed")
    key_text = rel.shipped_key(BUNDLE)
    assert key_text is not None
    got = await rel.resolve(rel.DEFAULT_FEED, "alpha", key_text)
    assert set(rel.IMAGE_NAMES) <= set(got.release.images)


# ------------------------------------------------------------------ settings + phase
def resolved(key: Key) -> rel.ResolvedRelease:
    raw = release_bytes()
    sig = key.sign(raw)
    return rel.ResolvedRelease(feed=rel.DEFAULT_FEED, channel="alpha", raw=raw,
                               signature=sig, key_text=key.text,
                               release=rel.verify(raw, sig, key.text, channel="alpha",
                                                  now=NOW))


def test_release_becomes_digests_connectors_and_updater(key: Key, tmp_path: Path) -> None:
    ctx = flow_ctx(tmp_path, bundle_dir=BUNDLE)
    s = ps.Settings.of(ctx)
    assert s.release_feed == rel.DEFAULT_FEED and s.release_channel == "alpha"
    cfg = s.config(new_state(), release=resolved(key))
    want = {"app": "app", "vaultd": "vaultd", "updater": "updater", "backup": "backup",
            "orchestrator": "orchestrator", "postgres": "postgres", "caddy": "caddy",
            "runner_python": "runner-python", "runner_node": "runner-node",
            "egress_proxy": "egress-proxy"}
    assert {n: spec.ref for n, spec in cfg.images.items()} == \
        {n: IMAGES[k] for n, k in want.items()}
    assert cfg.connectors and cfg.updater_feed == rel.DEFAULT_FEED
    assert cfg.release is not None and cfg.release.seq == 1
    assert cfg.release.release_json.encode() == release_bytes()
    ps.release_check(cfg)  # nothing local left


def test_explicit_images_and_fakevps_deploy_what_they_are_given(tmp_path: Path) -> None:
    ctx = flow_ctx(tmp_path, bundle_dir=BUNDLE, app_image="selfmcp-app:test")
    assert ps.Settings.of(ctx).release_feed == ""
    ctx = flow_ctx(tmp_path, bundle_dir=BUNDLE)
    ctx.extra["provision"] = {"images": {"app": {"ref": "registry.example.org/app:1"}}}
    assert ps.Settings.of(ctx).release_feed == ""
    ctx.extra["provision"] = {"env": "fakevps"}
    assert ps.Settings.of(ctx).release_feed == ""
    ctx.extra["provision"] = {"env": "fakevps", "release_feed": "oci://reg.example.org/f",
                              "release_channel": "stable"}
    s = ps.Settings.of(ctx)
    assert s.release_feed == "oci://reg.example.org/f" and s.release_channel == "stable"


def test_settings_images_win_over_the_release(key: Key, tmp_path: Path) -> None:
    ctx = flow_ctx(tmp_path, bundle_dir=BUNDLE)
    ctx.extra["provision"] = {"release_feed": rel.DEFAULT_FEED,
                              "images": {"app": {"ref": "registry.example.org/app:1"}}}
    cfg = ps.Settings.of(ctx).config(new_state(), release=resolved(key))
    assert cfg.images["app"].ref == "registry.example.org/app:1"
    assert cfg.images["vaultd"].ref == IMAGES["vaultd"]


async def test_provision_phase_uses_the_release(
        key: Key, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_resolve(feed: str, channel: str, key_text: str) -> rel.ResolvedRelease:
        seen["feed"], seen["key"] = (feed, channel), key_text
        return resolved(key)

    async def fake(cfg: ProvisionConfig, **_: Any) -> ProvisionReport:
        seen["cfg"] = cfg
        rep = ProvisionReport(env=cfg.env, url="https://192-0-2-10.sslip.io")
        rep.add(StepResult("updater_init", "changed"))
        return rep

    monkeypatch.setattr(ps, "resolve_release", fake_resolve)
    monkeypatch.setattr(ps, "provision", fake)
    ctx = flow_ctx(tmp_path, bundle_dir=BUNDLE)
    out = await step(ps.ProvisionPhase(ctx, ps.Settings.of(ctx)),
                     new_state(host="192.0.2.10"), FakeWizard())
    assert out.phases["provision"].status == "done"
    assert out.phases["provision"].detail["release_seq"] == 1
    assert seen["feed"] == (rel.DEFAULT_FEED, "alpha")
    assert seen["key"] == rel.shipped_key(BUNDLE)  # the shipped key, not the feed's
    assert seen["cfg"].images["app"].ref == IMAGES["app"]


@pytest.mark.parametrize(("error", "status", "text"), [
    (rel.ReleaseUnavailable("ConnectError talking to ghcr.io"), "needs_user",
     "network access"),
    (rel.ReleaseRejected("release signature does not match"), "failed",
     "Nothing was installed"),
])
async def test_feed_problems_are_plain_and_stop_before_the_server(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, status: str,
        text: str) -> None:
    async def fail(*_: Any) -> rel.ResolvedRelease:
        raise error

    async def never(*_: Any, **__: Any) -> ProvisionReport:
        raise AssertionError("provisioning must not start")

    monkeypatch.setattr(ps, "resolve_release", fail)
    monkeypatch.setattr(ps, "provision", never)
    ctx = flow_ctx(tmp_path, bundle_dir=BUNDLE)
    out = await step(ps.ProvisionPhase(ctx, ps.Settings.of(ctx)), new_state(), FakeWizard())
    assert out.phases["provision"].status == status
    assert text in (out.phases["provision"].message or "")


# ------------------------------------------------------------------ updater_init step
def release_cfg(key: Key) -> ProvisionConfig:
    data = resolved(key).provision_settings()
    return ProvisionConfig.model_validate({"host": "192.0.2.10", "bundle_dir": BUNDLE,
                                           **data})


async def test_updater_init_records_the_release_once(key: Key) -> None:
    cfg = release_cfg(key)
    remote = FakeRemote()
    remote.on(r"selfmcp-updater status", lambda c: res(c, 2, '{"error": "not_initialised"}'))
    remote.on(r"selfmcp-updater init", '{"installed": {"seq": 1}, "channel": "alpha"}')
    out = await st.updater_init(st.StepContext(cfg, remote))
    assert out.status == "changed" and "release 1" in out.detail
    init = next(c for c in remote.commands if "selfmcp-updater init" in c)
    assert "--channel alpha" in init and "/opt/selfmcp/release/release.pub" in init
    assert remote.files["/opt/selfmcp/release/release.json"] == release_bytes()
    assert remote.files["/opt/selfmcp/release/release.pub"].decode() == key.text
    # a later run keeps the updater's own state
    again = FakeRemote().on(r"selfmcp-updater status",
                            'log line\n{"installed": {"seq": 3}, "channel": "alpha"}')
    out = await st.updater_init(st.StepContext(cfg, again))
    assert out.status == "ok" and "release 3" in out.detail
    assert not again.ran("selfmcp-updater init")


async def test_updater_init_refusal_fails_the_run(key: Key) -> None:
    remote = FakeRemote()
    remote.on(r"selfmcp-updater status", lambda c: res(c, 2, "{}"))
    remote.on(r"selfmcp-updater init",
              lambda c: res(c, 1, '{"error": "bad_release", "message": "expired"}'))
    with pytest.raises(st.ProvisionError, match="expired"):
        await st.updater_init(st.StepContext(release_cfg(key), remote))


async def test_updater_init_without_release_does_nothing() -> None:
    cfg = ProvisionConfig.model_validate({"host": "192.0.2.10", "bundle_dir": BUNDLE})
    remote = FakeRemote()
    out = await st.updater_init(st.StepContext(cfg, remote))
    assert out.status == "ok" and remote.commands == []


def test_start_refuses_a_bad_channel_or_feed() -> None:
    from typer.testing import CliRunner

    from selfmcp_installer.cli import app

    runner = CliRunner()
    out = runner.invoke(app, ["start", "--host", "192.0.2.10", "--release-channel", "beta"])
    assert out.exit_code == 1 and "alpha or stable" in out.output
    out = runner.invoke(app, ["start", "--host", "192.0.2.10", "--release-feed", "ftp://x"])
    assert out.exit_code == 1 and "oci://" in out.output
