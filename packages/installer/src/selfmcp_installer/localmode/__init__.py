"""Local mode (``selfmcp-install start --local``): Docker Desktop preflight and the
compose ``local`` profile on this computer (ARCH §1.3; PLAN M5 "Local mode")."""

from selfmcp_installer.localmode.docker import DockerFacts, docker_preflight, wsl_check
from selfmcp_installer.localmode.phases import (
    LocalPreflightPhase,
    LocalProvisionPhase,
    LocalSetupToken,
    local_phases,
)
from selfmcp_installer.localmode.stack import LocalStack, pick_port

__all__ = ["DockerFacts", "LocalPreflightPhase", "LocalProvisionPhase", "LocalSetupToken",
           "LocalStack", "docker_preflight", "local_phases", "pick_port", "wsl_check"]
