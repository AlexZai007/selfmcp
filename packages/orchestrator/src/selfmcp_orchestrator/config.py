"""Orchestrator settings, all from environment variables (``SELFMCP_ORCH_*``)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

SocketMode = Literal["auto", "subpath", "instance-volume"]
FirewallMode = Literal["none", "host"]


def _csv(v: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in v.split(",") if x.strip())


@dataclass
class Settings:
    token: str = ""
    listen: str = "0.0.0.0:8090"  # core network only; bearer-authenticated
    docker_socket: str = "/var/run/docker.sock"
    prefix: str = "selfmcp"
    runner_python_image: str = "selfmcp-runner-python:dev"
    runner_node_image: str = "selfmcp-runner-node:dev"
    egress_image: str = "selfmcp-egress-proxy:dev"
    oci_registries: tuple[str, ...] = ()
    # M4 build path (ADR 0057): rootless BuildKit, pinned by digest in production.
    buildkit_image: str = ("moby/buildkit:v0.20.0-rootless@sha256:"
                           "fb1eebae6d812e6ac49e95e23155120b7242b790588081404693ddac32385328")
    build_memory_mb: int = 1024
    build_timeout_s: float = 900.0
    build_image_max_mb: int = 4096
    # Plain-HTTP registries BuildKit may pull a base from (test registries only).
    build_insecure_registries: tuple[str, ...] = ()
    scaffold_python_image: str = "selfmcp-scaffold-python:dev"
    scaffold_node_image: str = "selfmcp-scaffold-node:dev"
    allow_pool: str = "10.214.0.0/16"
    public_pool: str = "10.213.0.0/16"
    subnet_prefix: int = 28
    service_budget_mb: int = 300
    on_demand_max: int = 2
    memory_cap_mb: int = 1024
    install_memory_mb: int = 512
    install_timeout_s: float = 600.0
    install_queue_max: int = 3
    stop_timeout_s: int = 30
    tick_s: float = 5.0
    quota_every_s: float = 600.0
    backoff_s: tuple[float, ...] = (1.0, 5.0, 30.0, 120.0)
    stable_after_s: float = 600.0
    socket_mode: SocketMode = "auto"
    allow_legacy_engine: bool = False
    sockets_volume: str = "selfmcp-bridge-sockets"
    policy_volume: str = "selfmcp-egress-policy"
    trash_volume: str = ""          # the app's data volume; "" = trash copies refused
    trash_dir: str = "trash"
    install_hosts: tuple[str, ...] = ("registry.npmjs.org", "pypi.org",
                                      "files.pythonhosted.org", "github.com",
                                      "codeload.github.com", "gitlab.com")
    egress_extra_networks: tuple[str, ...] = ()
    egress_allow_private: tuple[str, ...] = ()
    firewall: FirewallMode = "none"
    firewall_state_dir: str = "/run/selfmcp-fw"
    firewall_ack_timeout_s: float = 15.0   # wait for the host unit's apply ack (0 = no wait)
    quota_volume_timeout_s: float = 60.0
    runtime: str | None = None
    # Docker's embedded resolver forwards to this address inside the runner's own network
    # namespace, where nothing listens: no DNS even on hosts that intercept port 53 (seen on
    # Docker Desktop behind a fake-IP VPN). The DOCKER-USER rules drop port 53 as well.
    unreachable_dns: str = "127.0.0.1"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        e = dict(os.environ if env is None else env)

        def g(name: str, default: object) -> str:
            return e.get(f"SELFMCP_ORCH_{name}", str(default))

        d = cls()
        return cls(
            token=g("TOKEN", ""),
            listen=g("LISTEN", d.listen),
            docker_socket=g("DOCKER_SOCKET", d.docker_socket),
            prefix=g("PREFIX", d.prefix),
            runner_python_image=g("RUNNER_PYTHON_IMAGE", d.runner_python_image),
            runner_node_image=g("RUNNER_NODE_IMAGE", d.runner_node_image),
            egress_image=g("EGRESS_IMAGE", d.egress_image),
            oci_registries=_csv(g("OCI_REGISTRIES", "")),
            buildkit_image=g("BUILDKIT_IMAGE", d.buildkit_image),
            build_memory_mb=int(g("BUILD_MEMORY_MB", d.build_memory_mb)),
            build_timeout_s=float(g("BUILD_TIMEOUT_S", d.build_timeout_s)),
            build_insecure_registries=_csv(g("BUILD_INSECURE_REGISTRIES", "")),
            scaffold_python_image=g("SCAFFOLD_PYTHON_IMAGE", d.scaffold_python_image),
            scaffold_node_image=g("SCAFFOLD_NODE_IMAGE", d.scaffold_node_image),
            allow_pool=g("ALLOW_POOL", d.allow_pool),
            public_pool=g("PUBLIC_POOL", d.public_pool),
            service_budget_mb=int(e.get("SELFMCP_SERVICE_BUDGET_MB", d.service_budget_mb)),
            on_demand_max=int(g("ON_DEMAND_MAX", d.on_demand_max)),
            memory_cap_mb=int(g("MEMORY_CAP_MB", d.memory_cap_mb)),
            install_timeout_s=float(g("INSTALL_TIMEOUT_S", d.install_timeout_s)),
            stop_timeout_s=int(g("STOP_TIMEOUT_S", d.stop_timeout_s)),
            tick_s=float(g("TICK_S", d.tick_s)),
            backoff_s=tuple(float(x) for x in _csv(g("BACKOFF_S", "1,5,30,120"))),
            socket_mode=g("SOCKET_MODE", "auto"),  # type: ignore[arg-type]
            allow_legacy_engine=g("ALLOW_LEGACY_ENGINE", "0") == "1",
            sockets_volume=g("SOCKETS_VOLUME", d.sockets_volume),
            policy_volume=g("POLICY_VOLUME", d.policy_volume),
            trash_volume=g("TRASH_VOLUME", ""),
            install_hosts=_csv(g("INSTALL_HOSTS", ",".join(d.install_hosts))),
            egress_extra_networks=_csv(g("EGRESS_EXTRA_NETWORKS", "")),
            egress_allow_private=_csv(g("EGRESS_ALLOW_PRIVATE", "")),
            firewall=g("FIREWALL", "none"),  # type: ignore[arg-type]
            firewall_state_dir=g("FIREWALL_STATE_DIR", d.firewall_state_dir),
            firewall_ack_timeout_s=float(g("FIREWALL_ACK_TIMEOUT_S",
                                           d.firewall_ack_timeout_s)),
            runtime=g("RUNTIME", "") or None,
        )

    def name(self, *parts: str) -> str:
        return "-".join((self.prefix, *parts))
