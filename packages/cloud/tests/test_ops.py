"""The provisioner's host actions over a fake ``docker`` (ADR 0104): create, delete to the
trash (archive read back before a volume goes), update with rollback, adopted-folder rule,
the token API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from selfmcp_cloud.provisioner import files as F
from selfmcp_cloud.provisioner.ops import Ops, OpError, Target
from selfmcp_cloud.provisioner.service import create_app
from selfmcp_cloud.provisioner.shell import Result

PKG = Path(__file__).resolve().parents[1] / "src" / "selfmcp_cloud"


class FakeDocker:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.health = ["healthy"]
        self.volumes = ["smt-beta1_data", "smt-beta1_pgdata", "smt-beta1-conn-u_x-mcpdata"]

    async def __call__(self, argv: Sequence[str], *, env: Mapping[str, str] | None = None,
                       cwd: str | None = None, wait_s: float = 600,
                       stdin: bytes | None = None) -> Result:
        a = list(argv)
        self.calls.append(a)
        if a[:2] == ["docker", "inspect"] and "{{.State.Health.Status}}" in a:
            return Result(0, (self.health.pop(0) if len(self.health) > 1 else
                              self.health[0]) + "\n", "")
        if a[:2] == ["docker", "inspect"]:
            return Result(0, "false\n", "")
        if "psql" in a:
            return Result(0, "selfmcp\n", "")
        if a[-2:] == ["admin", "setup-token"]:
            return Result(0, "T" * 43 + "\n", "")
        if a[:3] == ["docker", "volume", "ls"]:
            if "--filter" in a:
                lab = a[-1]
                if "com.docker.compose.project=smt-beta1" in lab:
                    return Result(0, "smt-beta1_data\nsmt-beta1_pgdata\n", "")
                return Result(0, "", "")
            return Result(0, "\n".join(self.volumes + ["selfmcp_data"]) + "\n", "")
        if a[:2] == ["docker", "exec"] and "selfmcp_core" in a[-1]:
            return Result(0, "0.9.0\n", "")
        return Result(0, "", "")


@pytest.fixture
def ops(tmp_path: Path) -> tuple[Ops, FakeDocker, Path]:
    root = tmp_path / "cloud"
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for f in F.BUNDLE_FILES:
        (bundle / f).write_text(f"# {f}\n")
    (root).mkdir()
    (root / "release.env").write_text("SELFMCP_APP_IMAGE=selfmcp-app:t\n"
                                      "SELFMCP_VAULTD_IMAGE=selfmcp-vaultd:t\n")
    d = FakeDocker()

    async def probe(host: str, ip: str, verify: bool) -> int:
        return 200

    o = Ops(root=str(root), bundle_dir=bundle, welcome_dir=PKG / "welcome",
            helper_image="selfmcp-cloud:t", run=d, fw_dir=str(tmp_path / "fw"),
            https_probe=probe, health_limit_s=5)
    return o, d, root


def target(root: Path) -> Target:
    return Target("beta1", "smt-beta1", f"{root}/tenants/beta1")


def tspec(fw: str) -> F.TenantSpec:
    return F.TenantSpec(name="beta1", project="smt-beta1", port=8101,
                        public_url="https://beta1.example.org", fw_dir=fw)


async def test_create_runs_the_steps(ops: tuple[Ops, FakeDocker, Path], tmp_path: Path) -> None:
    o, d, root = ops
    d.health = ["starting", "healthy"]
    job = o.start_create(target(root), tspec(str(tmp_path / "fw")), "beta1.example.org")
    for _ in range(200):
        if job.state != "running":
            break
        await asyncio.sleep(0.05)
    assert job.state == "done", job.as_dict()
    assert job.result["setup_token"] == "T" * 43
    tdir = root / "tenants" / "beta1"
    assert (tdir / "compose.yaml").exists() and (tdir / ".env").stat().st_mode & 0o777 == 0o600
    env = F.parse_env((tdir / ".env").read_text())
    assert env["SELFMCP_APP_IMAGE"] == "selfmcp-app:t"
    assert "SELFMCP_VAULTD_DATABASE_URL" in env  # vault role step ran
    assert (tmp_path / "fw" / "t-beta1").is_dir()
    flat = [" ".join(c) for c in d.calls]
    assert any("-p smt-beta1 up -d" in c for c in flat)
    assert any("vaultd db-role" in c for c in flat)
    # the admin URL with the owner password never reaches argv
    assert not any(env["POSTGRES_PASSWORD"] in c for c in flat)


async def test_create_failure_is_reported(ops: tuple[Ops, FakeDocker, Path],
                                          tmp_path: Path) -> None:
    o, d, root = ops
    d.health = ["unhealthy"]
    job = o.start_create(target(root), tspec(str(tmp_path / "fw")), "beta1.example.org")
    for _ in range(400):
        if job.state != "running":
            break
        await asyncio.sleep(0.05)
    assert job.state == "failed" and "did not become healthy" in job.error
    assert job.step("health").state == "failed"


async def test_delete_archives_before_removing(ops: tuple[Ops, FakeDocker, Path],
                                               tmp_path: Path) -> None:
    o, d, root = ops
    t = target(root)
    o.write_files(t, tspec(str(tmp_path / "fw")), {"SELFMCP_APP_IMAGE": "a:b"})
    trash = await o.delete_to_trash(t)
    flat = [" ".join(c) for c in d.calls]
    for vol in ("smt-beta1_data", "smt-beta1_pgdata", "smt-beta1-conn-u_x-mcpdata"):
        tar = next(i for i, c in enumerate(flat) if f"czf /out/{vol}.tar.gz" in c)
        check = next(i for i, c in enumerate(flat) if f"tzf /out/{vol}.tar.gz" in c)
        rm = flat.index(f"docker volume rm {vol}")
        assert tar < check < rm
    assert "docker volume rm selfmcp_data" not in flat   # another stack's volume
    entry = root / "trash" / trash
    assert (entry / "stack" / ".env").exists() and not (root / "tenants" / "beta1").exists()
    assert json.loads((entry / "manifest.json").read_text())["tenant"] == "beta1"
    assert o.trash_list()[0]["id"] == trash
    await o.purge(trash)
    assert not entry.exists()
    with pytest.raises(OpError):
        await o.purge("../etc")


async def test_update_rolls_back(ops: tuple[Ops, FakeDocker, Path], tmp_path: Path) -> None:
    o, d, root = ops
    t = target(root)
    o.write_files(t, tspec(str(tmp_path / "fw")), {"SELFMCP_APP_IMAGE": "selfmcp-app:old"})
    d.health = ["unhealthy"] * 100 + ["healthy"]
    o.health_limit_s = 0.2
    res = await o.update(t, {"SELFMCP_APP_IMAGE": "selfmcp-app:new"}, limit_s=0.2)
    assert res["changed"] is False and "rolled back" in res["state"]
    env = F.parse_env((Path(t.dir) / ".env").read_text())
    assert env["SELFMCP_APP_IMAGE"] == "selfmcp-app:old"
    d.health = ["healthy"]
    res = await o.update(t, {"SELFMCP_APP_IMAGE": "selfmcp-app:new"})
    assert res == {"changed": True, "version": "0.9.0"}


def test_target_rules(tmp_path: Path) -> None:
    root = str(tmp_path)
    with pytest.raises(OpError):
        Target("x", "smt-x", "/etc").check(root, adopted=False)
    with pytest.raises(OpError):
        Target("x", "smt-x", f"{root}/tenants/../x").check(root, adopted=False)
    with pytest.raises(OpError):
        Target("x", "bad name!", f"{root}/tenants/x").check(root, adopted=False)
    Target("alex", "selfmcp", "/opt/selfmcp").check(root, adopted=True)


def test_api_token_and_adopt_rule(ops: tuple[Ops, FakeDocker, Path]) -> None:
    o, _, root = ops
    tok = "k" * 40
    c = TestClient(create_app(o, tok, adopt_dirs=("/opt/selfmcp",)))
    assert c.get("/v1/stats").status_code == 401
    h = {"Authorization": f"Bearer {tok}"}
    r = c.post("/v1/tenants/suspend", headers=h,
               json={"name": "alex", "project": "selfmcp", "dir": "/srv/other",
                     "adopted": True})
    assert r.status_code == 400 and "may adopt" in r.json()["error"]
    r = c.post("/v1/tenants/delete", headers=h,
               json={"name": "alex", "project": "selfmcp", "dir": "/opt/selfmcp",
                     "adopted": True})
    assert r.status_code == 400 and "cannot be deleted" in r.json()["error"]
    r = c.post("/v1/tenants/create", headers=h,
               json={"name": "beta1", "project": "smt-beta1", "dir": f"{root}/tenants/beta1",
                     "port": 8101, "public_url": "https://x$(id)", "host": "b"})
    assert r.status_code == 400 and "public URL" in r.json()["error"]
    assert c.get("/v1/release", headers=h).json()["SELFMCP_APP_IMAGE"] == "selfmcp-app:t"
