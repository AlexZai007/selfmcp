"""Runs INSIDE the fake VPS for ``test_install_here.py`` (ADR 0107): phases 1, 3 and 4
of an install made on the server itself (``Target.on_server``), exactly as the daemon
runs them, with the fake-VPS knobs (pebble ACME, fake DNS) the CLI does not take.

    uv run --package selfmcp-installer python here_inside.py <settings.json>

Prints one JSON line: the phase statuses and the provisioned URL.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any


async def main(s: dict[str, Any]) -> dict[str, Any]:
    from selfmcp_installer.contracts.phase import step
    from selfmcp_installer.contracts.state import InstallState, Target
    from selfmcp_installer.daemon import FlowContext, Host, SelfmcpHome
    from selfmcp_installer.provision import phase_set
    from selfmcp_installer.testing.fakes import FakeWizard

    run = Path(s.pop("run_dir"))
    host = Host.current()
    host = Host(kind=host.kind, env={**host.env, "HOME": str(run)})
    home = SelfmcpHome.of(host, run / ".selfmcp")
    home.root.mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(host=host, home=home, installer_version="0.1.0.dev0",
                      ssh_key_path=run / "id_ed25519",
                      bundle_dir=Path(s.pop("bundle_dir")))
    public_ip = s.pop("public_ip")
    ctx.extra["provision"] = s
    state = InstallState(installer_version="0.1.0.dev0", os="macos", target=Target(
        mode="cloud", host="127.0.0.1", ssh_port=22, on_server=True, public_ip=public_ip))
    home.save(state)
    phases = {p.id: p for p in phase_set.phases(ctx)}
    wiz = FakeWizard()  # no answers: the on-server path must ask nothing
    out: dict[str, Any] = {}
    for pid in ("preflight", "ssh", "provision"):
        state = await step(phases[pid], state, wiz)
        rec = state.phases[pid]
        out[pid] = {"status": rec.status, "message": rec.message,
                    "detail": {k: v for k, v in rec.detail.items()}}
        if rec.status != "done":
            break
    out["asked"] = [f.id for f in wiz.asked]
    out["url"] = state.target.canonical_url
    out["lines"] = wiz.lines[-20:]
    home.save(state)
    return out


if __name__ == "__main__":
    settings = json.loads(Path(sys.argv[1]).read_text())
    Path(settings["run_dir"]).mkdir(parents=True, exist_ok=True)
    print("RESULT " + json.dumps(asyncio.run(main(settings)), default=str))
