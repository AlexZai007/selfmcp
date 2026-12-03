"""SelfMCP orchestrator: the only holder of docker.sock (ARCH §4.7, §4.8). See README.md."""

from __future__ import annotations


def main() -> None:
    import logging

    import uvicorn

    from selfmcp_orchestrator.app import build_app
    from selfmcp_orchestrator.config import Settings
    from selfmcp_orchestrator.docker import Docker
    from selfmcp_orchestrator.engine import Orchestrator

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = Settings.from_env()
    orch = Orchestrator(s, Docker(s.docker_socket))
    host, _, port = s.listen.rpartition(":")
    uvicorn.run(build_app(orch, s.token), host=host, port=int(port), log_level="info",
                access_log=False)
