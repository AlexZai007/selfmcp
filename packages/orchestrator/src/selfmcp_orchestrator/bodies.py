"""Container create bodies. Pure functions: validated model + settings in, Docker JSON out.

The security options here are fixed (ARCH §4.8): a caller cannot add capabilities, mounts,
devices, host namespaces, privileged mode or a different seccomp profile, because nothing
in the API models maps to them.
"""

from __future__ import annotations

import json
from typing import Any

from selfmcp_orchestrator.config import Settings
from selfmcp_orchestrator.models import FILES_DIR, RunSpec

CONNECTOR_UID = 10001
BRIDGE_UID = 10002
BRIDGE_DIR = "/run/bridge"
BRIDGE_SOCKET = f"{BRIDGE_DIR}/bridge.sock"
BRIDGE_LOOPBACK = "127.0.0.1:8081"
PROXY_PORT = 3128
TMP = "/tmp"  # noqa: S108  (inside the container, a private tmpfs)
HOME = f"{TMP}/home"
RUN_PATH = ("/app/venv/bin:/app/pkg/node_modules/.bin:/app/src/node_modules/.bin:"
            "/usr/local/bin:/usr/bin:/bin")
LOG_CONFIG = {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "2"}}
BASE_SECURITY = ["no-new-privileges:true"]

ROLE = "selfmcp.role"
INSTANCE = "selfmcp.instance"
CONNECTOR = "selfmcp.connector"
MODE = "selfmcp.mode"
MEMORY = "selfmcp.memory_mb"
PREFIX = "selfmcp.prefix"
RUNNER_BASE_LABEL = "io.selfmcp.runner-base"  # set by deploy/images/runner-*.Dockerfile
SPEC = "selfmcp.spec"  # non-secret spec, for adoption after an orchestrator restart
SECRET_KEYS = "selfmcp.secret_env_keys"  # noqa: S105  names only: adopt() re-registers their values


def labels(s: Settings, role: str, **extra: str) -> dict[str, str]:
    return {ROLE: role, PREFIX: s.prefix, **extra}


def runtime_image(s: Settings, runtime: str) -> str:
    return s.runner_node_image if runtime == "node" else s.runner_python_image


def proxy_env(proxy_ip: str) -> dict[str, str]:
    url = f"http://{proxy_ip}:{PROXY_PORT}"
    return {"HTTP_PROXY": url, "HTTPS_PROXY": url, "http_proxy": url, "https_proxy": url,
            "NODE_USE_ENV_PROXY": "1", "NO_PROXY": "", "no_proxy": ""}


def tmpfs(mb: int) -> dict[str, str]:
    return {TMP: f"rw,nosuid,nodev,size={mb}m,mode=1777",
            HOME: f"rw,nosuid,nodev,size={mb}m,uid={CONNECTOR_UID},gid={CONNECTOR_UID},"
                  "mode=0700"}


def bridge_mount(s: Settings, instance: str, *, subpath: bool) -> dict[str, Any]:
    if subpath:
        return {"Type": "volume", "Source": s.sockets_volume, "Target": BRIDGE_DIR,
                "VolumeOptions": {"Subpath": instance, "NoCopy": True}}
    # NoCopy: Docker would otherwise copy the image's /run/bridge (and its owner) into the
    # empty volume on first mount and undo the helper's chown.
    return {"Type": "volume", "Source": s.name("bridge", instance), "Target": BRIDGE_DIR,
            "VolumeOptions": {"NoCopy": True}}


def conn_volume(s: Settings, instance: str, name: str) -> str:
    return s.name("conn", instance, name)


def artifact_volume(s: Settings, key: str) -> str:
    return s.name("art", key)


def file_env(spec: RunSpec) -> dict[str, str]:
    """``SELFMCP_BRIDGE_FILE_<n>`` = JSON {path, b64}: the bridge writes each file before it
    starts the MCP and never passes these to it (ADR 0100). One variable per file keeps
    every env string under the kernel's 128 KB limit."""
    return {f"SELFMCP_BRIDGE_FILE_{n}": json.dumps({"p": f.path, "b": f.content_b64})
            for n, f in enumerate(spec.files)}


def run_body(s: Settings, spec: RunSpec, *, image: str, network: str, subpath: bool,
             app_token: str, connector_token: str, proxy_ip: str | None) -> dict[str, Any]:
    env: dict[str, str] = {**spec.env, **spec.secret_env}
    env.update(file_env(spec))
    env.update({
        "HOME": spec.home or HOME, "PATH": RUN_PATH, "PYTHONPATH": "/app/src",
        "SELFMCP_BRIDGE_SOCKET": BRIDGE_SOCKET,
        "SELFMCP_BRIDGE_LISTEN": BRIDGE_LOOPBACK,
        "SELFMCP_BRIDGE_APP_TOKEN": app_token,
        "SELFMCP_BRIDGE_TOKEN": connector_token,
        "SELFMCP_BRIDGE_EVENT_TYPES": ",".join(spec.event_types),
        "SELFMCP_BRIDGE_OUTPUT_SLOTS": ",".join(spec.output_slots),
        "SELFMCP_BRIDGE_CHILD_UID": str(CONNECTOR_UID),
        "SELFMCP_BRIDGE_UID": str(BRIDGE_UID),
        "SELFMCP_INSTANCE": spec.instance,
    })
    if spec.home:
        env["SELFMCP_DATA_DIR"] = spec.home
    if spec.network.egress == "allow" and proxy_ip:
        env.update(proxy_env(proxy_ip))
    mounts: list[dict[str, Any]] = [bridge_mount(s, spec.instance, subpath=subpath)]
    if spec.artifact:
        mounts.append({"Type": "volume", "Source": artifact_volume(s, spec.artifact),
                       "Target": "/app", "ReadOnly": True})
    for v in spec.volumes:
        mounts.append({"Type": "volume", "Source": conn_volume(s, spec.instance, v.name),
                       "Target": v.path, "VolumeOptions": {"NoCopy": True}})
    mem = spec.limits.memory_mb * 1024 * 1024
    host: dict[str, Any] = {
        "NetworkMode": network,
        "ReadonlyRootfs": True,
        "CapDrop": ["ALL"],
        # The bridge starts as root only to spawn the connector as 10001 and then drops
        # itself to 10002; no other capability is ever granted (ADR 0020 #10).
        "CapAdd": ["SETUID", "SETGID"],
        "SecurityOpt": list(BASE_SECURITY),
        "Init": True,
        "PidsLimit": spec.limits.pids,
        "Memory": mem,
        "MemorySwap": mem,
        "NanoCpus": int(spec.limits.cpus * 1e9),
        "Tmpfs": {**tmpfs(spec.tmpfs_mb), **(
            # root-owned, connector group, setgid: the bridge (still root, no CAP_CHOWN)
            # writes the files 0440 and they land in the connector's group (ADR 0100)
            {FILES_DIR: f"rw,nosuid,nodev,noexec,size=2m,uid=0,gid={CONNECTOR_UID},"
                        "mode=2750"} if spec.files else {})},
        "Mounts": mounts,
        "RestartPolicy": {"Name": "no"},
        "LogConfig": LOG_CONFIG,
    }
    if spec.network.egress in ("none", "allow"):
        host["Dns"] = [s.unreachable_dns]
    if s.runtime:
        host["Runtime"] = s.runtime
    lab = labels(s, "runner", **{INSTANCE: spec.instance, CONNECTOR: spec.connector,
                                 MODE: spec.mode, MEMORY: str(spec.limits.memory_mb),
                                 SPEC: spec.model_dump_json(exclude={"secret_env", "env", "files"}),
                                 SECRET_KEYS: ",".join(sorted(spec.secret_env))})
    return {"Image": image, "User": "0:0", "WorkingDir": "/app",
            "Entrypoint": ["selfmcp-bridge", "--"], "Cmd": list(spec.command),
            "Env": [f"{k}={v}" for k, v in env.items()], "Labels": lab,
            "OpenStdin": False, "Tty": False, "NetworkDisabled": False, "HostConfig": host}


def install_body(s: Settings, *, image: str, artifact: str, network: str,
                 proxy_ip: str | None, install_id: str, connector: str) -> dict[str, Any]:
    env = {"HOME": TMP, "SELFMCP_INSTALL_ROOT": "/app",
           "SELFMCP_INSTALL_SPEC_FILE": "/src/spec.json"}
    if proxy_ip:
        env.update(proxy_env(proxy_ip))
    mem = s.install_memory_mb * 1024 * 1024
    host: dict[str, Any] = {
        "NetworkMode": network,
        "ReadonlyRootfs": False,  # one-shot build sandbox (ARCH §4.8)
        "CapDrop": ["ALL"],
        "SecurityOpt": list(BASE_SECURITY),
        "Init": True,
        "PidsLimit": 512,
        "Memory": mem,
        "MemorySwap": mem,
        "NanoCpus": int(1e9),
        "Tmpfs": {TMP: "rw,nosuid,nodev,size=512m,mode=1777"},
        "Mounts": [{"Type": "volume", "Source": artifact_volume(s, artifact), "Target": "/app"}],
        "Dns": [s.unreachable_dns],
        "RestartPolicy": {"Name": "no"},
        "LogConfig": LOG_CONFIG,
    }
    if s.runtime:
        host["Runtime"] = s.runtime
    return {"Image": image, "User": f"{CONNECTOR_UID}:{CONNECTOR_UID}", "WorkingDir": TMP,
            "Entrypoint": ["python3", "-m", "selfmcp_bridge.install"], "Cmd": [],
            "Env": [f"{k}={v}" for k, v in env.items()],
            "Labels": labels(s, "install", **{CONNECTOR: connector,
                                              "selfmcp.install": install_id}),
            "HostConfig": host}


def helper_body(s: Settings, args: list[str], mounts: list[dict[str, Any]],
                env: dict[str, str] | None = None) -> dict[str, Any]:
    """Short-lived volume helper (prep, copy-verify, usage, put); no network at all."""
    return {"Image": s.runner_python_image, "User": "0:0",
            "Entrypoint": ["python3", "-m", "selfmcp_bridge.volume_tools"], "Cmd": args,
            "Env": [f"{k}={v}" for k, v in (env or {}).items()],
            "Labels": labels(s, "helper"),
            "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True,
                           "CapDrop": ["ALL"], "CapAdd": ["CHOWN", "DAC_OVERRIDE", "FOWNER"],
                           "SecurityOpt": list(BASE_SECURITY), "PidsLimit": 64,
                           "Memory": 128 * 1024 * 1024, "MemorySwap": 128 * 1024 * 1024,
                           "Mounts": mounts, "RestartPolicy": {"Name": "no"},
                           "LogConfig": LOG_CONFIG}}


def proxy_body(s: Settings, network: str) -> dict[str, Any]:
    mem = 48 * 1024 * 1024
    return {"Image": s.egress_image, "User": "65534:65534",
            "Env": ["SELFMCP_EGRESS_POLICY=/run/egress/policy.json",
                    f"SELFMCP_EGRESS_LISTEN=0.0.0.0:{PROXY_PORT}"],
            "Labels": labels(s, "egress-proxy"),
            "HostConfig": {"NetworkMode": network, "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                           "SecurityOpt": list(BASE_SECURITY), "Init": True,
                           "PidsLimit": 128, "Memory": mem, "MemorySwap": mem,
                           "NanoCpus": int(0.25e9),
                           "Mounts": [{"Type": "volume", "Source": s.policy_volume,
                                       "Target": "/run/egress", "ReadOnly": True}],
                           "RestartPolicy": {"Name": "unless-stopped"},
                           "LogConfig": LOG_CONFIG}}
