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
from selfmcp_installer.migrate.placement import load_choices
from selfmcp_installer.migrate.plan import MigrationPlan, plan_migration
from selfmcp_installer.migrate.upload import ledger_path
from selfmcp_installer.scan.options import load_options
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import ScanResult, scan
from selfmcp_installer.upload.api import InstallerApi

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext

NO_API = ("the installer API of your SelfMCP server is not reachable (no server address "
          "recorded yet), so notes, settings and AI apps cannot be moved; run: "
          "selfmcp-install resume")


def _source_root() -> Path | None:
    """The repository root of a source checkout (catalog + first-party manifests)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "catalog" / "connectors").is_dir() and (parent / "connectors").is_dir():
            return parent
    return None


def packaged_catalog(package_dir: Path | None = None) -> tuple[Path, Path] | None:
    """``selfmcp_installer/_catalog`` of an installed wheel (package data, ADR 0070):
    ``curated/`` (catalog/connectors) and ``first_party/<id>/selfmcp.connector.yaml``.
    ``local_only/`` (catalog/local-only, ADR 0085) sits next to them."""
    from importlib.resources import files

    try:
        root = Path(str(package_dir or files("selfmcp_installer"))) / "_catalog"
    except TypeError:  # pragma: no cover - zip import; wheels are installed unpacked
        return None
    if (root / "curated").is_dir() and (root / "first_party").is_dir():
        return root / "curated", root / "first_party"
    return None


def default_catalog() -> InferCatalog:
    """Curated catalog + first-party manifests: the wheel's package data, else a source
    checkout; neither (a broken install) leaves inference its built-in rules only."""
    packaged = packaged_catalog()
    if packaged is not None:
        return load_catalog(*packaged, local_only_dir=packaged[0].parent / "local_only")
    root = _source_root()
    if root is None:
        return EMPTY_CATALOG
    return load_catalog(root / "catalog" / "connectors", root / "connectors",
                        local_only_dir=root / "catalog" / "local-only")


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
            self._scan = scan(os_name, self.env, reader=self.reader(os_name),
                              options=load_options(self.selfmcp_dir))
        return self._scan

    def full_plan(self, os_name: OsName) -> MigrationPlan:
        """Every MCP the owner chose to move, including those the server did not take
        yet (phase 8 sends them, again on a resume)."""
        return plan_migration(self.scan(os_name).findings, self.catalog,
                              load_choices(self.selfmcp_dir) or {})

    def plan(self, os_name: OsName) -> MigrationPlan:
        """The migration plan with the owner's saved placement choices (ADR 0085); MCPs
        the server could not take stay in the clients (ADR 0103)."""
        if self._plan is None:
            self._plan = self.full_plan(os_name).keeping(self._not_moved())
        return self._plan

    def _not_moved(self) -> set[str]:
        led = self._ledger
        if led is None:
            try:
                state = self.ctx.home.load()
            except Exception:
                state = None
            if state is None:
                return set()
            led = self.ledger(state)
        return led.not_moved()

    @property
    def catalog(self) -> InferCatalog:
        cat = self.ctx.extra.get("catalog")
        return cast(InferCatalog, cat) if cat is not None else default_catalog()

    def forget_plan(self) -> None:
        """The choices changed: build the plan again on the next ``plan()``."""
        self._plan = None

    def ledger(self, state: InstallState) -> Ledger:
        if self._ledger is None:
            self._ledger = Ledger.load(ledger_path(self.selfmcp_dir), str(state.install_id))
        return self._ledger

    def vaults(self, os_name: OsName) -> dict[str, Path]:
        return {str(f.payload["name"]): f.source_path
                for f in self.scan(os_name).of("obsidian_vault")}

    # ---------------------------------------------------------------- server

    def _http_api(self) -> InstallerApi | None:
        """The real client for this install's server (ADR 0071), with the wizard sign-in
        as its owner session source. None without a known server address, or when a test
        turned the real client off (``extra["installer_api"] = False``)."""
        from selfmcp_installer.upload.http import HttpInstallerApi
        from selfmcp_installer.upload.signin import WizardSignIn

        if self.ctx.extra.get("installer_api") is False:
            return None
        try:
            state = self.ctx.home.load()
        except Exception:
            state = None
        url = state.target.canonical_url if state is not None else None
        if not url:
            return None
        api = HttpInstallerApi(url, client=self.ctx.extra.get("http_client"))
        current = self.ctx.extra.get("current_phase")
        signin = WizardSignIn(api, lambda: self.ctx.extra.get("ui"),
                              current if callable(current) else (lambda: None))
        api.reauth = signin
        if self.ctx.owner_session is None:
            self.ctx.owner_session = signin
        return api

    async def server(self) -> tuple[InstallerApi, OwnerSession]:
        if self.ctx.api is None:
            self.ctx.api = self._http_api()
        if self.ctx.api is None or self.ctx.owner_session is None:
            raise PhaseFailed(NO_API)
        if self._session is None:
            self._session = await self.ctx.owner_session()
        return self.ctx.api, self._session
