"""What phases 6-12 share inside one daemon run (ADR 0067): the scan of this computer, the
migration plan, the ledger, the command runner and the server connection.

Built lazily from ``FlowContext`` and cached in ``ctx.extra["runtime"]``. Tests and the e2e
inject seams through ``ctx.extra``: ``env`` (path variables), ``reader`` (a ``HostReader``
factory), ``runner`` (client CLIs), ``probe`` (running clients), ``trash_backend``,
``trash_probe``, ``catalog``, ``ocr_loader``, ``uv_path``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from selfmcp_core.connectors.infer import EMPTY_CATALOG, InferCatalog
from selfmcp_installer.clients.system import (
    CommandRunner,
    ProcessProbe,
    PsutilProbe,
    SubprocessRunner,
)
from selfmcp_installer.contracts.phase import PhaseFailed
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.device.hub import OwnerSession
from selfmcp_installer.migrate.catalog import load_catalog
from selfmcp_installer.migrate.ledger import Ledger
from selfmcp_installer.migrate.plan import MigrationPlan, plan_migration
from selfmcp_installer.migrate.upload import ledger_path
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import ScanResult, scan
from selfmcp_installer.upload.api import InstallerApi

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext

NO_API = ("this SelfMCP server does not offer the installer API yet, so notes, settings "
          "and AI apps cannot be moved; the server part is still being built (see the "
          "project's plan, M5)")


def _source_root() -> Path | None:
    """The repository root of a source checkout (catalog + first-party manifests)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "catalog" / "connectors").is_dir() and (parent / "connectors").is_dir():
            return parent
    return None


def default_catalog() -> InferCatalog:
    """Curated catalog + first-party manifests from a source checkout. An installed wheel
    has neither yet (PLAN M5 open item): inference then has only its built-in rules."""
    root = _source_root()
    if root is None:
        return EMPTY_CATALOG
    return load_catalog(root / "catalog" / "connectors", root / "connectors")


@dataclass
class Runtime:
    ctx: FlowContext
    _scan: ScanResult | None = None
    _plan: MigrationPlan | None = None
    _ledger: Ledger | None = None
    _session: OwnerSession | None = field(default=None, repr=False)

    @classmethod
    def of(cls, ctx: FlowContext) -> Runtime:
        rt = ctx.extra.get("runtime")
        if not isinstance(rt, Runtime):
            rt = ctx.extra["runtime"] = cls(ctx)
        return rt

    # ---------------------------------------------------------------- local

    @property
    def env(self) -> Mapping[str, str]:
        return cast(Mapping[str, str], self.ctx.extra.get("env") or self.ctx.host.env)

    @property
    def selfmcp_dir(self) -> Path:
        return self.ctx.home.root

    def reader(self, os_name: OsName) -> HostReader:
        make = self.ctx.extra.get("reader")
        return make(os_name) if callable(make) else HostReader(os=os_name)

    @property
    def reader_factory(self) -> Callable[[OsName], HostReader]:
        return self.reader

    @property
    def runner(self) -> CommandRunner:
        return cast(CommandRunner, self.ctx.extra.get("runner") or SubprocessRunner())

    @property
    def probe(self) -> ProcessProbe:
        return cast(ProcessProbe, self.ctx.extra.get("probe") or PsutilProbe())

    def opt(self, key: str, default: Any = None) -> Any:
        return self.ctx.extra.get(key, default)

    def scan(self, os_name: OsName, *, fresh: bool = False) -> ScanResult:
        if self._scan is None or fresh:
            self._scan = scan(os_name, self.env, reader=self.reader(os_name))
        return self._scan

    def plan(self, os_name: OsName) -> MigrationPlan:
        if self._plan is None:
            cat = self.ctx.extra.get("catalog")
            self._plan = plan_migration(self.scan(os_name).findings,
                                        cat if cat is not None else default_catalog())
        return self._plan

    def ledger(self, state: InstallState) -> Ledger:
        if self._ledger is None:
            self._ledger = Ledger.load(ledger_path(self.selfmcp_dir), str(state.install_id))
        return self._ledger

    def vaults(self, os_name: OsName) -> dict[str, Path]:
        return {str(f.payload["name"]): f.source_path
                for f in self.scan(os_name).of("obsidian_vault")}

    # ---------------------------------------------------------------- server

    async def server(self) -> tuple[InstallerApi, OwnerSession]:
        if self.ctx.api is None or self.ctx.owner_session is None:
            raise PhaseFailed(NO_API)
        if self._session is None:
            self._session = await self.ctx.owner_session()
        return self.ctx.api, self._session
