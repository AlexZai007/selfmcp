"""Phase 6 "scan" for the daemon (ADR 0067): ``ScanPhase`` over this computer's path
variables; seams from ``ctx.extra`` (see ``upload.runtime``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from selfmcp_installer.contracts.phase import Phase
from selfmcp_installer.scan.phase import ScanPhase
from selfmcp_installer.upload.runtime import Runtime

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext


def phases(ctx: FlowContext) -> list[Phase]:
    rt = Runtime.of(ctx)
    return [ScanPhase(rt.env, rt.selfmcp_dir, reader=rt.reader_factory, runner=rt.runner)]
