"""``make e2e-install-release``: a fresh fake VPS installed from the signed release
(ADR 0106 note), exactly as a prod install with no image settings does it.

The installer reads the release feed (default: the project's published feed on GHCR;
``SELFMCP_E2E_RELEASE_FEED`` overrides), verifies it with the shipped release key, and the
bed pulls every image by digest. Then: the stack runs exactly the release's digests with
the connector profile, the updater is on the feed and initialised at the release's seq
and channel, a check against the live feed says "up to date", and a re-run changes
nothing.

Needs Docker (privileged containers), the internet (the registry) and
SELFMCP_E2E_INSTALL_RELEASE=1 (set by the make target). Own bed project
(``selfmcp-e2erelease``), removed by ``make e2e-install-release-down``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m6,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_INSTALL_RELEASE") != "1",
                       reason="set by `make e2e-install-release` (needs Docker, internet)"),
]

sys.path.insert(0, str(Path(__file__).resolve().parent))

COMPONENT_ENV = {
    "app": "SELFMCP_APP_IMAGE", "vaultd": "SELFMCP_VAULTD_IMAGE",
    "updater": "SELFMCP_UPDATER_IMAGE", "backup": "SELFMCP_BACKUP_IMAGE",
    "postgres": "SELFMCP_POSTGRES_IMAGE", "caddy": "SELFMCP_CADDY_IMAGE",
    "orchestrator": "SELFMCP_ORCHESTRATOR_IMAGE",
    "runner-python": "SELFMCP_RUNNER_PYTHON_IMAGE",
    "runner-node": "SELFMCP_RUNNER_NODE_IMAGE",
    "egress-proxy": "SELFMCP_EGRESS_PROXY_IMAGE"}
# compose service -> release component
SERVICE_IMAGE = {"app": "app", "worker": "app", "vaultd": "vaultd", "updater": "updater",
                 "postgres": "postgres", "caddy": "caddy", "orchestrator": "orchestrator"}


@pytest.fixture(scope="module")
def h() -> Any:
    import harness_install

    harness_install.up()
    return harness_install


def feed() -> str:
    from selfmcp_installer.provision.release import DEFAULT_FEED

    return os.environ.get("SELFMCP_E2E_RELEASE_FEED") or DEFAULT_FEED


def extra(h: Any) -> dict[str, Any]:
    # every image from the release: no local archives
    return dict(h.provision_extra(local_images=False, release_feed=feed(),
                                  release_channel="alpha", healthz_timeout=600,
                                  tls_timeout=300))


def run_phases(h: Any, *, rerun: bool = False) -> tuple[Any, Any]:
    from pydantic import SecretStr
    from test_install_provision import flow, new_state

    from selfmcp_installer.contracts.phase import step
    from selfmcp_installer.provision import phase_set
    from selfmcp_installer.testing.fakes import FakeWizard

    ctx = flow(h, extra(h))
    state = ctx.home.load() if rerun else new_state(h)
    ctx.home.save(state)
    phases = {p.id: p for p in phase_set.phases(ctx)}
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "cannot_check",
                                      "password": SecretStr(h.root_password())}})

    async def go() -> Any:
        s = state
        for pid in ("preflight", "ssh", "provision"):
            s = await step(phases[pid], s, wiz)
            print(pid, s.phases[pid].status, s.phases[pid].message or "")
            assert s.phases[pid].status == "done", s.phases[pid].message
        ctx.home.save(s)
        return s

    return asyncio.run(go()), wiz


@pytest.fixture(scope="module")
def installed(h: Any) -> Any:
    state, wiz = run_phases(h)
    print("\n".join(wiz.lines))
    return state, wiz


@pytest.fixture(scope="module")
def release(installed: Any) -> dict[str, Any]:
    from selfmcp_installer.provision import release as rel

    key = rel.shipped_key(Path(__file__).resolve().parents[3] / "deploy")
    assert key is not None
    got = asyncio.run(rel.resolve(feed(), "alpha", key))
    return {"seq": got.release.seq, "version": got.release.version,
            "images": dict(got.release.images)}


def on_bed(h: Any, command: str) -> str:
    from test_install_provision import on_bed as run

    return str(run(h, command))


def test_installed_from_the_verified_release(installed: Any, release: dict[str, Any]
                                             ) -> None:
    state, wiz = installed
    assert state.phases["preflight"].detail["release_seq"] == release["seq"]
    assert state.phases["provision"].detail["release"] == release["version"]
    assert any("signature verified" in line for line in wiz.lines)


def test_env_pins_every_release_digest(installed: Any, release: dict[str, Any],
                                       h: Any) -> None:
    env = dict(line.split("=", 1) for line in on_bed(
        h, "sudo cat /opt/selfmcp/.env").splitlines() if "=" in line and
        not line.startswith("#"))
    for comp, var in COMPONENT_ENV.items():
        assert env[var] == release["images"][comp], var
    assert env["SELFMCP_UPDATER_FEED"] == feed()
    assert env["COMPOSE_PROFILES"] == "cloud,connectors"


def test_containers_run_the_release_digests(installed: Any, release: dict[str, Any],
                                            h: Any) -> None:
    out = on_bed(h, "cd /opt/selfmcp && sudo docker compose ps --format json")
    seen = {}
    for line in out.splitlines():
        if line.startswith("{"):
            item = json.loads(line)
            seen[item["Service"]] = item["Image"]
    for service, comp in SERVICE_IMAGE.items():
        assert seen.get(service) == release["images"][comp], (service, seen)
    # runners and the egress proxy are started by the orchestrator on demand: their
    # images are on the server already, by the release's digest
    for comp in ("runner-python", "runner-node", "egress-proxy", "backup"):
        ref = release["images"][comp]
        assert on_bed(h, f"sudo docker image inspect -f ok {ref}").strip() == "ok", comp


def test_updater_on_the_release_channel(installed: Any, release: dict[str, Any],
                                        h: Any) -> None:
    status = json.loads(on_bed(h, "cd /opt/selfmcp && sudo docker compose exec -T updater "
                                  "selfmcp-updater status"))
    assert status["installed"]["seq"] == release["seq"]
    assert status["channel"] == "alpha" and status["installed"]["channel"] == "alpha"
    check = on_bed(h, "cd /opt/selfmcp && sudo docker compose exec -T updater "
                      "selfmcp-updater check")
    out = json.loads(check[check.index("{"):])
    assert out["outcome"] == "up_to_date", out


def test_rerun_changes_nothing(installed: Any, h: Any) -> None:
    state, _ = run_phases(h, rerun=True)
    facts = json.loads(on_bed(h, "sudo cat /opt/selfmcp/provision.json"))
    assert facts["steps"]["updater_init"] == "ok"
    assert facts["steps"]["images"] == "ok"
    assert state.phases["provision"].status == "done"
