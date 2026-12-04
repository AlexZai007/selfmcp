"""``make e2e-install-local`` (PLAN M5 Local mode, ADR 0067).

``selfmcp-install start --local`` as the daemon runs it, on this machine's Docker: the
real Local preflight (Docker checks, free port) and Local provision (compose ``local``
profile up, ``/healthz``, canonical ``http://127.0.0.1:<port>/mcp``) under the own
project ``selfmcp-e2elocal``, then every later phase on the synthetic macOS home against
the in-memory installer API: each rewritten client gets a static token bound to the
registered device, ``ssh`` is skipped, the run reaches DONE.

Not proven here (PLAN M5 Status): the server's own ``/setup/api`` and device-bound token
issuing (WS-SetupAPI); Docker Desktop on macOS / Windows 11 + WSL 2 (manual, B7).

Needs Docker and SELFMCP_E2E_LOCAL=1 (set by the make target). Containers are stopped at
the end; volumes are never removed.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m5,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_LOCAL") != "1",
                       reason="set by `make e2e-install-local` (needs Docker)"),
]

ROOT = Path(__file__).resolve().parents[3]
TESTS = ROOT / "packages" / "installer" / "tests"
for p in (TESTS, TESTS / "wizard", TESTS / "flow"):
    sys.path.insert(0, str(p))

PROJECT = os.environ.get("E2E_LOCAL_PROJECT", "selfmcp-e2elocal")
# The project's Postgres volume is kept between runs, so its passwords must be too:
# local.env lives here and is copied into each run's synthetic home (ADR 0070).
ENV_KEEP = ROOT / "build" / "e2e-install-local" / PROJECT / "local.env"


def test_local_install_reaches_done_on_real_docker(tmp_path: Path) -> None:
    from test_whole_install import CLIENTS, World

    from selfmcp_installer.contracts import Answers, Form
    from selfmcp_installer.daemon import Daemon, Host, SelfmcpHome, collect_phases, current_kind
    from selfmcp_installer.localmode.stack import LocalStack, repo_bundle
    from selfmcp_installer.testing import new_state

    w = World("macos", tmp_path, backup_verified=True)
    # the real Docker runner; HOME is the synthetic home (never this machine's ~/.selfmcp)
    host = Host(kind=current_kind(), env={"HOME": str(w.fx.home)})
    w.ctx.host = host
    w.ctx.home = SelfmcpHome.of(host)
    w.ctx.home.ensure()
    w.ctx.app_image = os.environ["SELFMCP_APP_IMAGE"]
    w.ctx.extra["compose_project"] = PROJECT

    def verify_local(form: Form) -> Answers:
        client = form.id.split(".")[1]
        if client == "claude_desktop":
            w.hub.call(client, uuid4(), kind="account_surface")
        else:  # the client calls through the static token issued to it
            w.hub.call(client, next(iter(w.hub.devices)), via_token=True)
        return Answers(form.id, {"done": True})

    wiz = w.wizard()
    for c in CLIENTS:
        wiz.answers[f"clients.{c}.verify"] = verify_local
    phases = collect_phases(w.ctx, "local")
    st = new_state("macos", mode="local")
    w.ctx.home.save(st)
    local_env = w.ctx.home.root / "local" / "local.env"
    if ENV_KEEP.is_file():
        from selfmcp_installer.ssh.keys import write_private

        local_env.parent.mkdir(parents=True, exist_ok=True)
        write_private(local_env, ENV_KEEP.read_bytes())
    stack: LocalStack | None = None
    try:
        out = asyncio.run(asyncio.wait_for(
            Daemon(w.ctx, wiz, phases, poll=0.05, idle_limit=0.5).run(st), 900))
        assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()
                          if r.status != "done"}
        assert out.phases["ssh"].status == "skipped"
        url = out.target.canonical_url or ""
        assert url.startswith("http://127.0.0.1:") and url.endswith("/mcp")
        port = out.target.local_port
        assert port is not None
        bundle = repo_bundle()
        assert bundle is not None
        stack = LocalStack(host=host, state_dir=w.ctx.home.root / "local",
                           bundle_dir=bundle, port=port, app_image=w.ctx.app_image,
                           project=PROJECT)
        ps = host.runner(stack.compose("ps", "--format", "{{.Service}} {{.State}}"))
        assert "app running" in ps.text(), ps.text()

        # Local client rewrite: one static token per client, bound to this device;
        # claude.ai (Claude Desktop) cannot reach a local server and is left alone
        dev = next(iter(w.hub.devices))
        local = [t for t in w.hub.tokens if t.purpose == "local_client"]
        rewritten = {c.client for c in out.clients}
        assert "claude_desktop" not in rewritten
        assert local and len(local) == len(rewritten)
        assert all(t.device_id == dev for t in local)
        assert all(c.verified for c in out.clients)
    finally:
        if stack is None:
            bundle = repo_bundle()
            port = (w.ctx.home.load() or st).target.local_port or 0
            stack = LocalStack(host=host, state_dir=w.ctx.home.root / "local",
                               bundle_dir=bundle or ROOT / "deploy", port=port,
                               app_image=w.ctx.app_image, project=PROJECT)
        host.runner(stack.compose("stop"), timeout=300)  # containers only; volumes stay
        if local_env.is_file() and not ENV_KEEP.is_file():
            from selfmcp_installer.ssh.keys import write_private

            ENV_KEEP.parent.mkdir(parents=True, exist_ok=True)
            write_private(ENV_KEEP, local_env.read_bytes())

