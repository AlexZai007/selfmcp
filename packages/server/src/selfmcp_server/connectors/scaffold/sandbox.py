"""``OrchestratorSandbox``: ``contracts.scaffold.ScaffoldSandbox`` over the orchestrator's
``POST /sandbox`` (one-shot container, network ``none``, the language's sandbox image with
the template dependencies baked in; ADR 0057)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.scaffold import ScaffoldLanguage, ScaffoldTestStatus


class OrchestratorSandbox:
    def __init__(self, api: Any) -> None:
        self.api = api  # selfmcp_orchestrator.client.OrchestratorAPI

    async def run(self, project_dir: str, language: ScaffoldLanguage, *, timeout_s: int,
                  memory_mb: int) -> tuple[ScaffoldTestStatus, str, int]:
        from selfmcp_orchestrator.models import SandboxSpec
        from selfmcp_server.connectors.scaffold.projects import pack_for_tests

        data = await asyncio.to_thread(pack_for_tests, Path(project_dir))
        spec = SandboxSpec(language=language, source_b64=base64.b64encode(data).decode(),
                           source_sha256=hashlib.sha256(data).hexdigest(),
                           timeout_s=timeout_s, memory_mb=memory_mb)
        res = await self.api.sandbox(spec)
        return res.status, res.log, res.duration_ms
