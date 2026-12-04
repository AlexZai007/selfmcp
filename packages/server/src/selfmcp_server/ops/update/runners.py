"""Connector runners around an update (ARCH §14.1: worker and **all** connector runners
stopped; ADR 0076). Through the orchestrator's API, so it records them as stopped and its
backoff does not restart a service behind the updater's back; after ``up`` every service
instance whose state is still ``running`` is started again with its secrets."""

from __future__ import annotations

from typing import Any

from selfmcp_server.ops.update.health import service_instances

ACTIVE = ("running", "starting", "needs_start", "backoff")


async def runner_state(mod: Any, instance: str) -> str:
    from selfmcp_orchestrator.client import OrchestratorError

    try:
        return str((await mod.runner.api.status(instance)).state)
    except OrchestratorError as exc:
        if exc.status == 404:
            return "absent"
        raise


async def stop_all(mod: Any) -> list[str]:
    if mod is None or mod.runner is None:
        return []
    stopped: list[str] = []
    for r in await mod.runner.api.runners():
        if r.state in ACTIVE:
            await mod.runner.stop(r.instance)
            stopped.append(r.instance)
    return sorted(stopped)


async def resume_services(mod: Any) -> tuple[list[str], dict[str, str]]:
    """``(started, failed)``; one instance failing does not stop the others."""
    if mod is None or mod.runner is None:
        return [], {}
    started: list[str] = []
    failed: dict[str, str] = {}
    for iid in await service_instances(mod):
        try:
            if await runner_state(mod, iid) == "running":
                continue
            await mod.runner.start(iid, run_mode="service")
            started.append(iid)
        except Exception as exc:
            failed[iid] = type(exc).__name__
    return started, failed
