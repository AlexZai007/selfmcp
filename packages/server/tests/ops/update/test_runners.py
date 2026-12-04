"""Runners around an update: all stopped through the orchestrator (so its backoff does not
restart them), service instances started again afterwards (ADR 0076)."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from selfmcp_server.ops.update.runners import resume_services, runner_state, stop_all

pytestmark = pytest.mark.m6


@dataclass
class Api:
    states: dict[str, str]

    async def runners(self) -> list[Any]:
        return [SimpleNamespace(instance=i, state=s) for i, s in self.states.items()]

    async def status(self, instance: str) -> Any:
        from selfmcp_orchestrator.client import OrchestratorError

        if instance not in self.states:
            raise OrchestratorError(404, "not_found", "no such runner")
        return SimpleNamespace(state=self.states[instance])


@dataclass
class Runner:
    api: Api
    fail: set[str] = field(default_factory=set)

    async def stop(self, instance: str) -> None:
        self.api.states[instance] = "stopped"

    async def start(self, instance: str, *, run_mode: str) -> None:
        assert run_mode == "service"
        if instance in self.fail:
            raise RuntimeError("no memory")
        self.api.states[instance] = "running"


def module(states: dict[str, str], instances: list[tuple[str, str, str]]) -> Any:
    modes = {iid: mode for iid, _, mode in instances}

    async def all_instances() -> list[Any]:
        return [SimpleNamespace(id=iid, state=st) for iid, st, _ in instances]

    async def run_mode(iid: str) -> str:
        return modes[iid]

    reg = SimpleNamespace(instances=all_instances, store=SimpleNamespace(run_mode=run_mode))
    return SimpleNamespace(registry=reg, runner=Runner(Api(states)))


async def test_stop_all_then_resume_services_only() -> None:
    mod = module({"u_echo": "running", "u_burst": "running", "u_mail": "backoff",
                  "u_old": "stopped"},
                 [("u_echo", "ready", "on_demand"), ("u_burst", "running", "service"),
                  ("u_mail", "running", "service"), ("u_off", "stopped", "service")])
    assert await stop_all(mod) == ["u_burst", "u_echo", "u_mail"]
    assert set(mod.runner.api.states.values()) == {"stopped"}
    started, failed = await resume_services(mod)
    assert started == ["u_burst", "u_mail"] and failed == {}
    assert mod.runner.api.states["u_echo"] == "stopped"  # on-demand: started by a call
    assert await runner_state(mod, "u_off") == "absent"


async def test_one_failing_service_does_not_stop_the_others() -> None:
    mod = module({}, [("u_a", "running", "service"), ("u_b", "running", "service")])
    mod.runner.fail = {"u_a"}
    started, failed = await resume_services(mod)
    assert started == ["u_b"] and failed == {"u_a": "RuntimeError"}


async def test_without_connectors_nothing_happens() -> None:
    assert await stop_all(None) == []
    assert await resume_services(SimpleNamespace(runner=None)) == ([], {})
