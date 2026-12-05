"""Approved manifest (ARCH §4.2, as a plain dict) + instance data -> ``RunSpec``.

App-side helper for WS-C3's orchestrator adapter. It only translates; every value is then
validated again by ``RunSpec`` (and by the orchestrator API). ``{config.x}`` templates in
entrypoint args, env-free network hosts and CIDRs are filled from the instance config;
``{secret.x}`` in args is filled from the resolved secret values (flagged on review as
visible in the runner's process list, ARCH §4.3).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from selfmcp_core.netdeny import host_problem
from selfmcp_orchestrator.models import RunSpec

TEMPLATE = re.compile(r"\{(config|secret)\.([A-Za-z_][A-Za-z0-9_]*)\}")
ON_DEMAND_LIMITS = {"memory_mb": 160, "cpus": 0.5, "pids": 128}


class MappingError(ValueError):
    pass


def fill(text: str, config: Mapping[str, Any], secrets: Mapping[str, str]) -> str:
    def sub(m: re.Match[str]) -> str:
        src = config if m.group(1) == "config" else secrets
        if m.group(2) not in src:
            raise MappingError(f"{m.group(0)} has no value")
        return str(src[m.group(2)])
    return TEMPLATE.sub(sub, text)


def runtime_of(manifest: Mapping[str, Any]) -> str:
    source = manifest.get("source") or {}
    kind = source.get("kind")
    if kind == "oci" or source.get("build") == "dockerfile":
        return "oci"  # pulled, or built here from an approved Dockerfile (image id)
    if kind == "npm" or source.get("build") == "node":
        return "node"
    if kind == "pypi" or source.get("build") == "python":
        return "python"
    raise MappingError(f"no runner for source kind {kind!r}")


def run_spec(manifest: Mapping[str, Any], *, instance: str, artifact: str | None,
             image: str | None = None, config: Mapping[str, Any] | None = None,
             secrets: Mapping[str, str] | None = None, launcher: str | None = None,
             approved_registries: tuple[str, ...] | list[str] = (),
             run: Any = None) -> RunSpec:
    """``launcher``: what the install found as the package's default program (its single
    bin / console script, the npx/uvx rule), used when ``entrypoint.command`` is empty.
    ``approved_registries``: owner-approved third-party OCI hosts (ADR 0057).
    ``run``: this copy's ``selfmcp_core.connectors.runconf.RunConf`` (ADR 0100): its own
    args, env, vault env and config files; every runner also gets a data folder (HOME)."""
    import base64

    from selfmcp_core.connectors import runconf as RC

    run = run if run is not None else RC.RunConf()
    config, secrets = dict(config or {}), dict(secrets or {})
    if manifest.get("transport", "stdio") != "stdio":
        raise MappingError("only stdio connectors run behind the bridge in M2a")
    ep = manifest.get("entrypoint") or {}
    program = fill(str(ep.get("command") or ""), config, {}) or (launcher or "")
    if not program:
        raise MappingError("no entrypoint.command and the install found no single "
                           "launcher in the package")
    command = [program]
    args = (ep.get("args") or []) if run.args is None else run.args
    command += [fill(str(a), config, secrets) for a in args]
    # entrypoint.env: plain values (config templates allowed, secrets go through slots)
    env: dict[str, str] = {str(k): fill(str(v), config, {})
                           for k, v in (ep.get("env") or {}).items()}
    env.update(run.env)
    secret_env: dict[str, str] = {}
    for slot in manifest.get("secrets") or []:
        name = slot.get("name")
        if slot.get("inject", "env") == "env" and slot.get("env") and name in secrets:
            secret_env[str(slot["env"])] = secrets[name]
    for var, slot_name in run.secret_env.items():
        if slot_name not in secrets:
            raise MappingError(f"{var} has no value yet: set it on the MCP page")
        secret_env[var] = secrets[slot_name]
    for var in secret_env:
        env.pop(var, None)  # a vault value wins over a plain one of the same name
    files = []
    for f in run.files:
        text = secrets.get(f.slot or RC.file_slot(f.path)) if f.secret else f.content
        if text is None:
            raise MappingError(f"the file {f.path} has no content yet: add it on the MCP "
                               "page")
        files.append({"path": f.path, "content_b64": base64.b64encode(
            text.encode()).decode()})
    run = manifest.get("run") or {}
    mode = run.get("mode", "on_demand")
    limits = {**ON_DEMAND_LIMITS, **(run.get("limits") or {})}
    net = manifest.get("network") or {}
    egress = net.get("egress", "none")
    hosts: list[str] = []
    cidrs: list[str] = []
    for entry in net.get("hosts") or []:
        value = fill(str(entry), config, {}).strip().lower().rstrip(".")
        if "/" in value:
            cidrs.append(value)
            continue
        # A ``{config.x}`` value is owner/model input: it must name a public host, not
        # ``localhost``, a Docker service name, an internal suffix, an integer IPv4 or a
        # whole TLD (the orchestrator itself still lets service names through for tests).
        name = value.rsplit(":", 1)[0] if value.count(":") == 1 else value
        problem = host_problem(name)
        if problem:
            raise MappingError(f"network host {entry!r} = {value!r}: {problem}")
        hosts.append(value)
    volumes = [{"name": v["name"], "path": v["path"], "size_mb": v.get("size_mb", 200)}
               for v in manifest.get("volumes") or []]
    home = None
    if len(volumes) < 8 and not any(v["name"] == RC.DATA_VOLUME or v["path"] == RC.DATA_DIR
                                    for v in volumes):
        volumes.append({"name": RC.DATA_VOLUME, "path": RC.DATA_DIR,
                        "size_mb": RC.DATA_VOLUME_MB})
        home = RC.DATA_DIR
    return RunSpec.model_validate({
        "instance": instance, "connector": manifest["id"], "mode": mode,
        "runtime": runtime_of(manifest), "artifact": artifact, "image": image,
        "approved_registries": list(approved_registries),
        "command": command, "env": env, "secret_env": secret_env,
        "limits": limits, "tmpfs_mb": run.get("tmpfs_mb", 64),
        "idle_stop_min": run.get("idle_stop_min") or 15,
        "volumes": volumes, "home": home, "files": files,
        "network": {"egress": egress, "hosts": hosts if egress == "allow" else [],
                    "cidrs": cidrs if egress == "allow" else []},
        "event_types": [e["type"] for e in manifest.get("events") or []] if mode == "service"
        else [],
        "output_slots": [s["name"] for s in manifest.get("secrets") or [] if s.get("output")],
    })
