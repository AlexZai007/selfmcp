"""Sign-up with an invite, the provisioning page, capacity, the console (password + TOTP,
CSRF), owner actions and the front's ``ask`` against a fake provisioner (ADR 0104)."""

from __future__ import annotations

import re
from typing import Any

import pyotp
import pytest
from starlette.testclient import TestClient

from selfmcp_cloud.config import CloudConfig
from selfmcp_cloud.control import Control
from selfmcp_cloud.store import Store
from selfmcp_cloud.web.app import create_app
from selfmcp_cloud.web.auth import AdminAuth
from selfmcp_cloud.web.client import ProvisionerError

SITE = "example.org"


class FakeProv:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.mem_available = 3000
        self.job_state = "done"
        self.fronts: list[str] = []

    async def call(self, path: str, body: dict[str, Any] | None = None, *,
                   wait_s: float = 30) -> dict[str, Any]:
        self.calls.append((path, body))
        if path == "/v1/front":
            assert body is not None
            self.fronts.append(body["caddyfile"])
            return {"ok": True}
        if path == "/v1/stats":
            return {"host": {"mem_available_mb": self.mem_available, "mem_total_mb": 4000,
                             "free_mb": 20000, "swap_free_mb": 0},
                    "projects": {"smt-beta1": {"mem_mb": 512.0, "cpu_pct": 1.5,
                                               "containers": 6, "running": 6,
                                               "runners": 0}}}
        if path.startswith("/v1/jobs/"):
            return {"state": self.job_state, "steps": [
                {"id": "files", "label": "Prepare", "state": "done", "detail": ""}],
                    "result": {"setup_token": "S" * 43, "version": "0.9.0"},
                    "error": "boom" if self.job_state == "failed" else ""}
        if path == "/v1/tenants/usage":
            return {"version": "0.9.0", "mcps": 2, "calls_24h": 7, "calls_10m": 1,
                    "last_call_at": None, "owner": True}
        if path == "/v1/tenants/delete":
            return {"trash": "beta1-20261206-000000"}
        if path == "/v1/tenants/setup-token":
            return {"setup_token": "N" * 43}
        if path in ("/v1/release",):
            return {"SELFMCP_APP_IMAGE": "selfmcp-app:t"}
        if path == "/v1/trash":
            return {"trash": []}
        if path == "/v1/disk":
            return {"smt-beta1": 300 * 2**20}
        return {"ok": True}


@pytest.fixture
def env() -> tuple[TestClient, Control, FakeProv]:
    cfg = CloudConfig(domains=(SITE,), secure_cookies=False, root="/opt/selfmcp-cloud")
    prov = FakeProv()
    control = Control(cfg, Store(":memory:"), prov)  # type: ignore[arg-type]
    app = create_app(control, run_loop=False)
    return TestClient(app, base_url=f"http://{SITE}"), control, prov


def test_signup_happy_path(env: tuple[TestClient, Control, FakeProv]) -> None:
    c, control, prov = env
    _, code = control.store.create_invite(note="for Max")
    r = c.get("/")
    assert r.status_code == 200 and "Join the beta" in r.text
    assert "not encrypted at rest" in r.text and "cannot read them" in r.text
    assert "script-src 'self'" in r.headers["content-security-policy"]
    r = c.post("/join", data={"code": "WRONG-CODE"})
    assert r.status_code == 400 and "not valid" in r.text
    r = c.post("/join", data={"code": code}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/join/name"
    r = c.post("/join/name", data={"name": "admin"})
    assert r.status_code == 400 and "reserved" in r.text
    r = c.post("/join/name", data={"name": "beta1"}, follow_redirects=False)
    assert r.headers["location"] == "/join/status"
    t = control.store.tenant("beta1")
    assert t is not None and t.port == 8101 and t.primary_host == f"beta1.{SITE}"
    assert t.dir == "/opt/selfmcp-cloud/tenants/beta1" and t.project == "smt-beta1"
    create = next(b for p, b in prov.calls if p == "/v1/tenants/create")
    assert create and create["public_url"] == f"https://beta1.{SITE}"
    assert f"beta1.{SITE}" in prov.fronts[-1]
    r = c.get("/join/status")
    assert "Your SelfMCP is ready" in r.text
    link = re.search(r'href="([^"]+_cloud/welcome[^"]+)"', r.text)
    assert link and link.group(1) == f"https://beta1.{SITE}/_cloud/welcome/#t={'S' * 43}"
    assert f"claude mcp add --transport http self https://beta1.{SITE}/mcp" in r.text
    # the same invite cannot make a second tenant
    assert not control.store.use_invite(control.store.invite_by_code(code).id)  # type: ignore[union-attr]


def test_failed_provisioning_and_retry(env: tuple[TestClient, Control, FakeProv]) -> None:
    c, control, prov = env
    _, code = control.store.create_invite()
    prov.job_state = "failed"
    c.post("/join", data={"code": code})
    c.post("/join/name", data={"name": "beta1"})
    r = c.get("/join/status")
    assert "Something went wrong" in r.text and "boom" in r.text
    prov.job_state = "done"
    c.post("/join/retry")
    assert sum(1 for p, _ in prov.calls if p == "/v1/tenants/create") == 2
    assert "ready" in c.get("/join/status").text


def test_capacity_refuses_new_tenant(env: tuple[TestClient, Control, FakeProv]) -> None:
    c, control, prov = env
    _, code = control.store.create_invite()
    prov.mem_available = 300
    r = c.get("/")
    assert "Sign-ups are paused" in r.text and "out of memory" in r.text
    c.post("/join", data={"code": code})
    r = c.post("/join/name", data={"name": "beta1"})
    assert r.status_code == 400 and "out of memory" in r.text
    assert control.store.tenant("beta1") is None
    inv = control.store.invite_by_code(code)
    assert inv is not None and inv.uses == 0  # not spent


def test_invite_tries_are_rate_limited(env: tuple[TestClient, Control, FakeProv]) -> None:
    c, _, _ = env
    codes = [c.post("/join", data={"code": f"X{i}"}).status_code for i in range(12)]
    assert codes[:10] == [400] * 10 and codes[-1] == 429


def test_tls_ask(env: tuple[TestClient, Control, FakeProv]) -> None:
    c, _control, _ = env
    assert c.get("/internal/tls-ask", params={"domain": f"admin.{SITE}"}).status_code == 200
    assert c.get("/internal/tls-ask", params={"domain": "evil.example.net"}).status_code == 403
    assert c.get("/internal/tls-ask", params={"domain": f"beta9.{SITE}"}).status_code == 403


def admin(control: Control, c: TestClient) -> tuple[TestClient, str]:
    auth = AdminAuth(control.store)
    token = auth.issue_setup()
    a = TestClient(c.app, base_url=f"http://admin.{SITE}")
    r = a.get(f"/setup?t={token}")
    assert "Set up the owner console" in r.text
    r = a.post(f"/setup?t={token}", data={"step": "password", "password": "p" * 14,
                                          "password2": "p" * 14})
    secret = re.search(r'id="totp-key">([A-Z2-7]+)<', r.text)
    assert secret
    r = a.post(f"/setup?t={token}", data={"step": "code", "code": "000000"})
    assert "wrong" in r.text
    r = a.post(f"/setup?t={token}", data={"step": "code",
                                          "code": pyotp.TOTP(secret.group(1)).now()})
    assert "Console ready" in r.text
    assert not auth.setup_valid(token)  # one time
    r = a.post("/login", data={"password": "p" * 14, "code": "123456"})
    assert r.status_code == 401
    r = a.post("/login", data={"password": "p" * 14,
                               "code": pyotp.TOTP(secret.group(1)).now()},
               follow_redirects=False)
    assert r.status_code == 303
    page = a.get("/").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page)
    assert csrf
    return a, csrf.group(1)


def test_console(env: tuple[TestClient, Control, FakeProv]) -> None:
    c, control, prov = env
    _, code = control.store.create_invite()
    c.post("/join", data={"code": code})
    c.post("/join/name", data={"name": "beta1"})
    c.get("/join/status")
    a, csrf = admin(control, c)
    # console is only on the admin host
    assert c.post("/invites", data={"csrf": csrf}).status_code == 404
    assert a.post("/invites", data={"csrf": "nope", "note": "x"}).status_code == 403
    r = a.post("/invites", data={"csrf": csrf, "note": "for Max", "uses": "3", "days": "7"},
               follow_redirects=False)
    new = re.search(r"new=([A-Z0-9-]+)", r.headers["location"])
    assert new and control.store.invite_by_code(new.group(1)).max_uses == 3  # type: ignore[union-attr]
    import asyncio
    asyncio.run(control.refresh_usage())
    page = a.get("/").text
    assert "beta1" in page and "512 MB" in page and "for Max" in page
    assert "Roll out to all" in page
    r = a.post("/tenants/beta1", data={"csrf": csrf, "action": "suspend"},
               follow_redirects=False)
    assert control.store.tenant("beta1").status == "suspended"  # type: ignore[union-attr]
    assert "paused by the host" in prov.fronts[-1]
    a.post("/tenants/beta1", data={"csrf": csrf, "action": "resume"})
    r = a.post("/tenants/beta1", data={"csrf": csrf, "action": "delete", "confirm": "nope"},
               follow_redirects=False)
    assert "confirm_name" in r.headers["location"]
    assert control.store.tenant("beta1") is not None
    a.post("/tenants/beta1", data={"csrf": csrf, "action": "delete", "confirm": "beta1"})
    assert control.store.tenant("beta1") is None  # name is free again
    assert "beta1" not in control.store.taken_names()
    assert f"beta1.{SITE}" not in prov.fronts[-1]
    # dashboard gate for the front's forward_auth
    assert a.get("/internal/admin-check", follow_redirects=False).status_code == 200
    assert c.get("/internal/admin-check", follow_redirects=False).status_code == 303


async def test_adopt_owner_stack() -> None:
    cfg = CloudConfig(domains=(SITE, "x.example.net"), secure_cookies=False)
    prov = FakeProv()
    control = Control(cfg, Store(":memory:"), prov)  # type: ignore[arg-type]
    t = await control.adopt(name="alex", dir="/opt/selfmcp", project="selfmcp", port=8000,
                            primary_host="x.example.net", aliases=["x.example.net"])
    assert t.adopted and t.setup_done
    text = prov.fronts[-1]
    # the bare domain is the owner's alias now, so the landing stays on cloud.<domain>
    site = text.split("# tenant")[0]
    assert "cloud.x.example.net" in site and "\nx.example.net" not in site
    assert "alex.x.example.net" in text and f"alex.{SITE}" in text
    with pytest.raises(Exception, match="cannot be deleted"):
        await control.delete(t)


async def test_rollout_stops_at_first_failure() -> None:
    cfg = CloudConfig(domains=(SITE,), secure_cookies=False)

    class P(FakeProv):
        async def call(self, path: str, body: dict[str, Any] | None = None, *,
                       wait_s: float = 30) -> dict[str, Any]:
            if path == "/v1/tenants/update":
                assert body is not None
                if body["name"] == "bad":
                    return {"changed": False, "error": "unhealthy", "state": "rolled back"}
                return {"changed": True, "version": "1.0"}
            return await super().call(path, body, wait_s=wait_s)

    from selfmcp_cloud.store import Tenant
    control = Control(cfg, Store(":memory:"), P())  # type: ignore[arg-type]
    for i, n in enumerate(["good", "bad", "later"]):
        control.store.add_tenant(Tenant(name=n, status="ready", project=f"smt-{n}",
                                        dir=f"/opt/selfmcp-cloud/tenants/{n}",
                                        port=8101 + i, primary_host=f"{n}.{SITE}",
                                        created_at=1000.0 + i))
    await control._rollout()
    assert control.rollout["state"] == "stopped"
    assert control.rollout["log"][0] == "good: updated to 1.0"
    assert "rolled back" in control.rollout["log"][1]
    assert control.store.tenant("later").version == ""  # type: ignore[union-attr]


def test_provisioner_down_is_said(env: tuple[TestClient, Control, FakeProv]) -> None:
    c, _control, prov = env

    async def down(*a: Any, **k: Any) -> dict[str, Any]:
        raise ProvisionerError("the provisioner is not reachable")

    prov.call = down  # type: ignore[method-assign]
    r = c.get("/")
    assert "not answering" in r.text
