"""Phase 11 "cleanup" for the daemon (ADR 0067): groups from the upload manifest that
phase 9 confirmed, moved only through ``Mover`` (OS Trash / Recycle Bin, probe first)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from selfmcp_installer.contracts.phase import Phase
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.trash.groups import GroupPlan, build_groups, load_upload_manifest
from selfmcp_installer.trash.mover import Mover, Send2TrashBackend
from selfmcp_installer.trash.phase import CleanupPhase
from selfmcp_installer.trash.recycle import default_probe
from selfmcp_installer.upload.content import MANIFEST_NAME
from selfmcp_installer.upload.runtime import Runtime

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext


class _LazyProbe:
    """The OS probe is built on first use: the Windows one needs Windows itself."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self._inner = rt.opt("trash_probe")

    def __getattr__(self, name: str) -> object:
        if self._inner is None:
            self._inner = default_probe(self.rt.ctx.host.os_name)
        return getattr(self._inner, name)


def phases(ctx: FlowContext) -> list[Phase]:
    rt = Runtime.of(ctx)

    def groups(state: InstallState) -> list[GroupPlan]:
        uploaded = load_upload_manifest(rt.selfmcp_dir / MANIFEST_NAME)
        vaults = rt.vaults(state.os)
        mover.vaults = vaults  # the mover rechecks each file against the same roots
        return build_groups(uploaded, state.os, rt.env, vaults)

    mover = Mover(ctx.host.os_name, rt.env, rt.selfmcp_dir,
                  _LazyProbe(rt),  # type: ignore[arg-type]
                  rt.opt("trash_backend") or Send2TrashBackend())
    return [CleanupPhase(groups, mover)]
