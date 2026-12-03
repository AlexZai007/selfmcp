"""WS-Vault M3 acceptance (PLAN M3: ``-m "m3 and vault"``).

Two beds. The first is the real ``Engine`` behind the real socket server on Postgres with
an injected clock: relock by time travel and "service connectors keep running while
locked". The second is the vaultd image under ``packages/vaultd/compose.vaultd.yaml`` with
peers that really have different uids: ``SO_PEERCRED`` roles, reveal only with a valid
assertion, memory limits as Docker reports them. The Docker bed is skipped without Docker;
everything it creates lives in one random compose project that is removed at the end.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.approvals import ApprovalRejected, ApprovalTarget
from selfmcp_core.contracts.secrets import SecretNotAllowed, VaultLocked
from selfmcp_core.contracts.vault import VaultBadCredentials, VaultForbidden
from selfmcp_core.vault_secrets import VaultSecrets
from selfmcp_vaultd.store import PgStore
from selfmcp_vaultd.testing import SoftPasskey, make_engine, nonces, running_vaultd

pytestmark = [pytest.mark.m3, pytest.mark.vault, pytest.mark.integration]

ROOT = Path(__file__).resolve().parents[3]
DAY = timedelta(days=1)
VAULT_TABLES = "vault_slot, vault_blob, vault_item, vault_meta"
IMAGE = "selfmcp-vaultd:dev"
MIB = 1024 * 1024


def _pw() -> str:
    return "pw-" + secrets.token_urlsafe(12)


@pytest.fixture
def pg_store(migrated_db_url) -> Iterator[PgStore]:
    import psycopg

    with psycopg.connect(migrated_db_url, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {VAULT_TABLES}")
    store = PgStore(migrated_db_url)
    yield store
    store.close()


# ------------------------------------------------------------------ time travel, in process

async def test_vault_relocks_after_configured_inactivity_and_absolute_lifetime(
        pg_store, migrated_db_url):
    clock, password = FrozenClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC)), _pw()
    server_key = os.urandom(32)
    engine = make_engine(store=pg_store, clock=clock, server_key=server_key)
    async with running_vaultd(engine) as (app, _):
        await app.init(password)
        st = await app.status()
        assert (st.relock_after_s, st.max_unlock_s) == (7 * 86400, 30 * 86400)  # REQ, ADR 0002

        # Default: 7 days without a tool call lock it; a call (touch) starts the count again.
        clock.advance(6 * DAY)
        assert (await app.touch()).state == "unlocked"
        clock.advance(6 * DAY)
        assert (await app.status()).state == "unlocked"
        clock.advance(DAY + timedelta(seconds=1))
        st = await app.status()
        assert (st.state, st.locked_reason) == ("locked", "inactivity")
        assert engine._vk is None  # the key is gone, not just a flag

        # The owner's own setting is the one applied.
        await app.unlock(password=password)
        await app.set_policy(relock_after_s=3600)
        clock.advance(timedelta(minutes=59))
        assert (await app.status()).state == "unlocked"
        clock.advance(timedelta(minutes=2))
        assert (await app.status()).locked_reason == "inactivity"

        # Absolute lifetime: activity every day does not keep it open past 30 days.
        await app.unlock(password=password)
        with pytest.raises(VaultBadCredentials):  # longer needs the owner (ADR 0051)
            await app.set_policy(relock_after_s=7 * 86400)
        await app.set_policy(relock_after_s=7 * 86400, password=password)
        for _day in range(29):
            clock.advance(DAY)
            assert (await app.touch()).state == "unlocked"
        clock.advance(DAY)
        st = await app.touch()
        assert (st.state, st.locked_reason) == ("locked", "max_lifetime")

        # Lock-now and lost-device, then a restart: never unlocked by itself.
        await app.unlock(password=password)
        assert (await app.lock("lost_device")).locked_reason == "lost_device"
    again = make_engine(store=PgStore(migrated_db_url), clock=clock, server_key=server_key)
    try:
        st2 = again.handle("app", "status", {})
        assert (st2["state"], st2["service_ready"]) == ("locked", True)
    finally:
        again.close()


async def test_service_connectors_keep_running_while_locked(pg_store):
    """ADR 0002 Q1: connector slots and secret outputs are server-key class. A locked vault
    stops reveals and personal items, not a connector's own credentials."""
    clock, password = FrozenClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC)), _pw()
    token, personal = "tok-" + secrets.token_hex(8), "pp-" + secrets.token_hex(8)
    engine = make_engine(store=pg_store, clock=clock)
    async with running_vaultd(engine) as (app, _):
        await app.init(password)
        await app.declare_slots("up_mail", ["password", "app_password"], ["session"])
        await app.set_slot("up_mail", "password", token)
        mine = await app.add_item("login", "personal", "Mail", {"password": personal})
        with pytest.raises(VaultBadCredentials):  # a personal item: the owner decides
            await app.bind_slot("up_mail", "app_password", mine.id, "password")
        await app.bind_slot("up_mail", "app_password", mine.id, "password", password=password)
        clock.advance(8 * DAY)  # relocked by inactivity
        assert (await app.status()).locked_reason == "inactivity"

    async with running_vaultd(engine, role="worker") as (worker, _):
        runtime = VaultSecrets(worker)
        assert (await runtime.refresh()).state == "locked" and runtime.locked
        assert await runtime.resolve("password", upstream_id="up_mail",
                                     slot="password") == token
        with pytest.raises(VaultLocked):  # an owner item stays behind the lock
            await runtime.resolve("app_password", upstream_id="up_mail", slot="app_password")
        with pytest.raises(SecretNotAllowed):  # another instance's slot
            await runtime.resolve("password", upstream_id="up_other", slot="password")
        with pytest.raises(VaultForbidden):  # the worker reads slots, it never writes them
            await runtime.write_output("up_mail", "session", "s-" + token)

    async with running_vaultd(engine) as (app, _):
        gateway = VaultSecrets(app)
        # A refreshed session cookie is stored while locked, in vaultd's own fresh item.
        assert await gateway.write_output("up_mail", "session", "s-" + token) == "session"
        metas = {m.title: m for m in await app.list_meta(upstream_id="up_mail")}
        assert metas["up_mail: session"].cls == "service"
        assert metas["up_mail: session"].origin == "output:up_mail/session"
        with pytest.raises(SecretNotAllowed):  # ADR 0020 #19: never into an owner item
            await app.bind_slot("up_mail", "session", mine.id, "password")
        with pytest.raises(SecretNotAllowed):
            await gateway.write_output("up_mail", "password", "x")  # an input slot


async def test_reveal_needs_a_valid_assertion_and_the_app_role(pg_store):
    clock, password, secret = FrozenClock(), _pw(), "s-" + secrets.token_hex(8)
    engine = make_engine(store=pg_store, clock=clock)
    issue = nonces(engine)
    passkey, stranger = SoftPasskey(issuer=issue), SoftPasskey(issuer=issue)
    async with running_vaultd(engine) as (app, _):
        await app.init(password)
        await app.passkey_pin(passkey.credential_id, passkey.public_key, 0, "Phone",
                              password=password)
        item = await app.add_item("login", "personal", "Bank", {"password": secret})
        target = ApprovalTarget(item.id, "password")
        good = passkey.approve("vault.reveal", target, clock=clock)
        forged = SoftPasskey(credential_id=passkey.credential_id,  # right id, another key
                             issuer=issue)
        homemade = SoftPasskey(credential_id=passkey.credential_id, _key=passkey._key)
        for bad in (replace(good, proof=None),  # the app's word alone
                    homemade.approve("vault.reveal", target, clock=clock),  # app-made nonce
                    stranger.approve("vault.reveal", target, clock=clock),
                    forged.approve("vault.reveal", target, clock=clock),
                    passkey.approve("vault.reveal", target, clock=clock, uv=False),
                    passkey.approve("vault.reveal", target, clock=clock,
                                    origin="https://evil.test")):
            with pytest.raises(ApprovalRejected):
                await app.decrypt_for_reveal(item.id, "password", bad)
    async with running_vaultd(engine, role="worker") as (worker, _):
        with pytest.raises(VaultForbidden):
            await worker.decrypt_for_reveal(item.id, "password", good)
    assert not engine.audit_log  # nothing was decrypted so far
    async with running_vaultd(engine) as (app, _):
        assert await app.decrypt_for_reveal(item.id, "password", good) == secret


# ------------------------------------------------------------------ the image, real uids

PEER = r"""
import asyncio, json, sys
from dataclasses import replace
from selfmcp_core.contracts.approvals import ApprovalTarget
from selfmcp_vaultd.client import VaultdClient
from selfmcp_vaultd.testing import SoftPasskey

A = json.loads(sys.stdin.readline())
out = {}

async def attempt(name, coro):
    try:
        out[name] = await coro
    except Exception as e:
        out[name] = "!" + type(e).__name__

async def app(c):
    out["words"] = len((await c.init(A["password"])).split())
    pk = SoftPasskey()
    await c.passkey_pin(pk.credential_id, pk.public_key, 0, "Phone", password=A["password"])
    item = await c.add_item("login", "personal", "Bank", {"password": A["secret"]})
    t = ApprovalTarget(item.id, "password")

    async def nonce(action="vault.reveal", target=t):  # vaultd issues every nonce
        return (await c.approval_challenge(action, target))[0]

    await attempt("no_proof", c.decrypt_for_reveal(item.id, "password", replace(
        pk.approve("vault.reveal", t, nonce=await nonce()), proof=None)))
    await attempt("forged", c.decrypt_for_reveal(
        item.id, "password", SoftPasskey(credential_id=pk.credential_id).approve(
            "vault.reveal", t, nonce=await nonce())))
    await attempt("own_nonce", c.decrypt_for_reveal(
        item.id, "password", pk.approve("vault.reveal", t)))
    good = pk.approve("vault.reveal", t, nonce=await nonce())
    out["revealed"] = await c.decrypt_for_reveal(item.id, "password", good) == A["secret"]
    await attempt("replay", c.decrypt_for_reveal(item.id, "password", good))
    # what a compromised app would try next: its own TOTP secret, its own way in, a slot
    await attempt("totp_set", c.totp_set("JBSWY3DPEHPK3PXP" * 2, "000000"))
    await attempt("prf", c.prf_enroll(pk.credential_id, b"x" * 32))
    await attempt("unpin", c.passkey_unpin(pk.credential_id))
    await c.declare_slots("up_evil", ["tok"], [])
    await attempt("bind", c.bind_slot("up_evil", "tok", item.id, "password"))
    await c.declare_slots("up_x", ["token"], [])
    await c.set_slot("up_x", "token", A["token"])
    out["item"] = item.id
    out["locked"] = (await c.lock()).state

async def worker(c):
    st = await c.status()
    out["state"], out["reason"] = st.state, st.locked_reason
    out["slot_ok"] = (await c.resolve_slots("up_x", {"token": "token"})) == {
        "token": A["token"]}
    await attempt("touch", c.call("touch"))
    await attempt("evil_slot", c.resolve_slots("up_evil", {"tok": "tok"}))
    await attempt("reveal", c.call("decrypt_for_reveal", item=A["item"], field="password",
                                   approval={}))
    await attempt("unlock", c.call("unlock", password=A["password"]))
    await attempt("add", c.call("add_item", type="note", cls="service", title="x",
                                fields={"a": "b"}))
    await attempt("set_slot", c.call("set_slot", upstream_id="up_x", slot="token", value="x"))

async def stranger(c):
    await attempt("status", c.call("status"))

async def main():
    c = VaultdClient(timeout=20)
    try:
        await {"app": app, "worker": worker, "stranger": stranger}[A["as"]](c)
    finally:
        await c.close()
    print("RESULT " + json.dumps(out))

asyncio.run(main())
"""


def _sh(*args: str, env: dict[str, str] | None = None, input: str | None = None,
        check: bool = True) -> str:
    r = subprocess.run(list(args), capture_output=True, text=True, input=input,
                       env={**os.environ, **(env or {})}, cwd=ROOT)
    if check and r.returncode != 0:
        raise RuntimeError(f"{args[:5]} failed: {r.stderr[-1500:]}")
    return r.stdout


@dataclass
class Bed:
    project: str
    env: dict[str, str]

    def compose(self, *args: str, check: bool = True) -> str:
        return _sh("docker", "compose", "-p", self.project,
                   "-f", "packages/vaultd/compose.vaultd.yaml",
                   "-f", "tests/integration/vault/compose.db.yaml", *args,
                   env=self.env, check=check)

    def container(self) -> str:
        return self.compose("ps", "-q", "vaultd").strip()

    def inspect(self) -> dict[str, Any]:
        return dict(json.loads(_sh("docker", "inspect", self.container()))[0])

    def wait_healthy(self, timeout: float = 90) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.inspect()["State"]
            if state.get("Health", {}).get("Status") == "healthy":
                return
            if not state["Running"] and not state["Restarting"]:
                break
            time.sleep(0.5)
        raise AssertionError("vaultd did not become healthy:\n" + self.compose("logs", "vaultd"))

    def peer(self, who: str, uid: int, *, group: bool = True, **args: Any) -> dict[str, Any]:
        """Run the peer script in its own container as ``uid``, sharing only the socket."""
        cmd = ["docker", "run", "--rm", "-i", "--network", "none", "--read-only",
               "--cap-drop", "ALL", "--user", f"{uid}:{uid}",
               "-v", f"{self.project}_vault-sock:/run/selfmcp"]
        if group:
            cmd += ["--group-add", "10010"]
        out = _sh(*cmd, "--entrypoint", "python", IMAGE, "-c", PEER,
                  input=json.dumps({"as": who, **args}) + "\n")
        line = next(ln for ln in out.splitlines() if ln.startswith("RESULT "))
        return dict(json.loads(line[len("RESULT "):]))


@pytest.fixture(scope="module")
def bed() -> Iterator[Bed]:
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        if os.environ.get("SELFMCP_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is required (SELFMCP_REQUIRE_DOCKER=1) but does not answer")
        pytest.skip("Docker is not available")
    have = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
    if have.returncode != 0 or os.environ.get("SELFMCP_TEST_REBUILD") == "1":
        _sh("docker", "build", "-q", "-f", "packages/vaultd/Dockerfile", "-t", IMAGE, ".")
    b = Bed("selfmcp-vt" + secrets.token_hex(3), {
        "POSTGRES_PASSWORD": secrets.token_hex(12), "SELFMCP_PUBLIC_URL": "https://hub.test",
        "SELFMCP_VAULTD_IMAGE": IMAGE,
        "SELFMCP_VAULTD_PEERS": "app=10001,worker=10002,orchestrator=0"})
    try:
        b.compose("up", "-d", "--wait", "postgres")
        port = b.compose("port", "postgres", "5432").strip().rsplit(":", 1)[1]
        from selfmcp_core.db import migrate
        from selfmcp_core.settings import Settings

        migrate.upgrade(Settings(database_url=(  # type: ignore[arg-type]
            f"postgresql://selfmcp:{b.env['POSTGRES_PASSWORD']}@127.0.0.1:{port}/selfmcp")))
        b.compose("up", "-d", "vaultd")
        b.wait_healthy()
        yield b
    finally:
        b.compose("down", "-v", "--remove-orphans", check=False)


@pytest.mark.timeout(600)
def test_vaultd_container_roles_reveal_and_memory_limits(bed: Bed):
    # ---- limits as Docker reports them (PLAN M3: `docker inspect`)
    info = bed.inspect()
    host = info["HostConfig"]
    assert host["Memory"] == 320 * MIB and host["MemorySwap"] == host["Memory"]  # no swap
    assert host["ReadonlyRootfs"] is True and host["CapDrop"] == ["ALL"]
    assert "no-new-privileges:true" in host["SecurityOpt"]
    assert host["PidsLimit"] == 64
    assert {u["Name"]: (u["Soft"], u["Hard"]) for u in host["Ulimits"]}["core"] == (0, 0)
    assert info["Config"]["User"] == "10010:10010"
    assert not host["PortBindings"]  # the socket is the only way in
    # ... and as the daemon itself saw them from inside
    log = bed.compose("logs", "--no-log-prefix", "vaultd")
    report = next(ln for ln in log.splitlines() if "hardening:" in ln)
    assert "'core_limit_zero': True" in report and "'not_dumpable': True" in report
    assert f"'memory_max': {320 * MIB}" in report
    if "'swap_max'" in report:  # cgroup v2
        assert "'swap_max': 0" in report

    # ---- the app role, with the production KDF (Argon2id 256 MiB inside 320 MiB)
    password, secret, token = _pw(), "s-" + secrets.token_hex(8), "tok-" + secrets.token_hex(8)
    app = bed.peer("app", 10001, password=password, secret=secret, token=token)
    assert app["words"] == 24
    assert (app["no_proof"], app["forged"], app["own_nonce"]) == ("!ApprovalRejected",) * 3
    for refused in ("totp_set", "prf", "unpin", "bind"):  # no owner proof, no change
        assert app[refused] == "!VaultBadCredentials", refused
    assert app["revealed"] is True and app["replay"] == "!ApprovalUsed"
    assert app["locked"] == "locked"
    state = bed.inspect()["State"]
    assert state["Running"] and not state["OOMKilled"]

    # ---- the worker: its uid decides, whatever it sends
    worker = bed.peer("worker", 10002, password=password, token=token, item=app["item"])
    assert (worker["state"], worker["reason"]) == ("locked", "manual")
    assert worker["slot_ok"] is True  # service class while locked
    for denied in ("reveal", "unlock", "add", "set_slot", "touch"):
        assert worker[denied] == "!VaultForbidden", denied
    assert worker["evil_slot"] == "!SecretNotFound"  # the refused bind left nothing behind

    # ---- a uid with no role is cut off; without the socket group there is no way in at all
    assert bed.peer("stranger", 12345)["status"] == "!VaultUnavailable"
    assert bed.peer("stranger", 10002, group=False)["status"] == "!VaultUnavailable"

    # ---- nothing secret reached the log; after a restart slots are still served
    log = bed.compose("logs", "--no-log-prefix", "vaultd")
    assert not any(s in log for s in (password, secret, token))
    bed.compose("restart", "vaultd")
    bed.wait_healthy()
    again = bed.peer("worker", 10002, password=password, token=token, item=app["item"])
    # (the reason stays "manual": "restart" is recorded only when a restart did the locking)
    assert (again["state"], again["reason"], again["slot_ok"]) == ("locked", "manual", True)
