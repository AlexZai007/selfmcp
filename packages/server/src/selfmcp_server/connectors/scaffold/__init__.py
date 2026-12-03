"""AI-scaffold tools, ``selfmcp connector push``, Dockerfile builds and third-party OCI
registries, app side (WS-Scaffold+Build, PLAN M4, ADR 0057). See README.md.

``register(ctx)`` (after ``selfmcp_server.connectors``): builds a ``ScaffoldModule``, adds
the builtin ``connectors_*`` provider, the push route and the CLI commands.
"""

from __future__ import annotations

import importlib.util
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.scaffold import SCAFFOLD_ROOT, ScaffoldRefused, ScaffoldSandbox
from selfmcp_server.connectors.scaffold.builder import (
    BuildPreview,
    OrchestratorImageBuilder,
    RegistryAllow,
    oci_install_extras,
)
from selfmcp_server.connectors.scaffold.projects import ProjectFiles, Templates
from selfmcp_server.connectors.scaffold.provider import ScaffoldProvider
from selfmcp_server.connectors.scaffold.service import Review, ScaffoldManager
from selfmcp_server.connectors.scaffold.store import (
    MemoryScaffoldStore,
    PgScaffoldStore,
    ScaffoldStore,
)

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext
    from selfmcp_server.connectors import ConnectorModule

__all__ = [
    "BuildPreview",
    "MemoryScaffoldStore",
    "OrchestratorImageBuilder",
    "PgScaffoldStore",
    "ProjectFiles",
    "RegistryAllow",
    "Review",
    "ScaffoldManager",
    "ScaffoldModule",
    "ScaffoldProvider",
    "ScaffoldSettings",
    "Templates",
    "build",
    "curated_ids",
    "default_templates",
    "get",
    "oci_install_extras",
    "refresh",
    "register",
    "registry_installer",
    "taken_ids",
]
log = logging.getLogger(__name__)
CLI_PROFILES = ("dev", "test")
_REPO = Path(__file__).resolve().parents[6]


class ScaffoldSettings(BaseSettings):
    """``SELFMCP_SCAFFOLD_*``."""

    model_config = SettingsConfigDict(env_prefix="SELFMCP_SCAFFOLD_", extra="ignore",
                                      frozen=True)

    enabled: bool = True
    templates_dir: Path | None = None  # default /app/connectors/_templates, else the repo's
    sdk_dir: Path | None = None  # the selfmcp_connector_sdk package folder to vendor
    git_bin: str = "git"
    # registries BuildKit may pull base images from (also need approval or the operator list)
    build_hosts: tuple[str, ...] = ()


def default_templates(s: ScaffoldSettings) -> Templates:
    root = s.templates_dir
    if root is None:
        for cand in (Path("/app/connectors/_templates"), _REPO / "connectors" / "_templates"):
            if cand.is_dir():
                root = cand
                break
    sdk = s.sdk_dir
    if sdk is None:
        spec = importlib.util.find_spec("selfmcp_connector_sdk")
        locs = list(spec.submodule_search_locations or []) if spec else []
        for cand in [*(Path(p) for p in locs),
                     Path("/app/connector-sdk/selfmcp_connector_sdk"),
                     _REPO / "packages" / "connector-sdk" / "src" / "selfmcp_connector_sdk"]:
            if cand.is_dir():
                sdk = cand
                break
    return Templates(root or Path("/app/connectors/_templates"), sdk)


@dataclass
class ScaffoldModule:
    service: ScaffoldManager
    provider: ScaffoldProvider
    registries: RegistryAllow
    store: ScaffoldStore
    allow_cli: bool
    builder: OrchestratorImageBuilder | None = None


REVIEW_TRUST = {"ai": "ai", "user": "user"}  # review kind -> the trust its origin derives


def registry_installer(mod: ConnectorModule) -> Any:
    """Review -> registry: first install (origin ``ai``/``upload``) or update proposal.

    An update proposal keeps the installed connector's trust and source kind
    (``decide_update``), so it is filed only onto a ``local`` connector of the same trust
    the review's origin derives: AI code never lands on a curated or user connector id,
    and a push never lands on a curated one (ADR 0057 #3, review fix)."""
    from selfmcp_core.contracts.connectors import SourceOrigin
    from selfmcp_server.connectors.registry import ReviewChoices

    async def install(review: Review, manifest: Any) -> dict[str, Any]:
        if mod.parse_manifest is None:
            raise RuntimeError("manifest parser unavailable")
        parsed = mod.parse_manifest(manifest)
        want = REVIEW_TRUST[review.kind]
        existing = await mod.registry.connector(review.connector_id)
        if existing is not None:
            if existing.trust != want or existing.source_kind != "local":
                raise ScaffoldRefused(
                    "exists", f"{review.connector_id} is installed with trust "
                    f"{existing.trust} ({existing.source_kind}); a {want} review cannot "
                    "update it")
            prop = await mod.registry.propose_update(
                review.connector_id, to_digest=f"local:{review.sha256}", manifest=parsed,
                diff={"scaffold_review": review.id})
            return {"update_id": str(prop.id)} if prop else {"unchanged": True}
        ai = review.kind == "ai"
        inst = await mod.registry.install(
            parsed, origin=SourceOrigin(kind="ai" if ai else "upload", digest=None,
                                        channel="model" if ai else "owner"),
            # below curated, declared effects stay `send` unless the owner accepted them
            # on this review (policy.effects_for, ARCH §4.4a)
            review=ReviewChoices(accept_effects=review.accept_effects, enable_hints=False),
            actor="owner")
        return {"instance": inst.id, "state": inst.state, "trust": inst.trust}

    return install


def taken_ids(mod: ConnectorModule | None, catalog_root: Path | None = None) -> Any:
    """``name -> bool``: an installed connector id or a curated catalog id (a scaffold
    project may never share one, ADR 0057 #1)."""
    async def taken(name: str) -> bool:
        if mod is not None and await mod.registry.connector(name) is not None:
            return True
        return name in curated_ids(catalog_root)

    return taken


def curated_ids(root: Path | None = None) -> frozenset[str]:
    if root is None:
        from selfmcp_server.catalog.curated import default_root

        root = default_root()
    d = root / "connectors"
    if not d.is_dir():
        return frozenset()
    return frozenset(p.name[:-5] for p in d.glob("*.yaml")
                     if not p.name.endswith(".catalog.yaml"))


def build(ctx: AppContext, *, settings: ScaffoldSettings | None = None,
          store: ScaffoldStore | None = None, sandbox: ScaffoldSandbox | None = None,
          connectors: ConnectorModule | None = None) -> ScaffoldModule:
    s = settings or ScaffoldSettings()
    data = ctx.settings.data_dir
    if store is None:
        store = MemoryScaffoldStore() if ctx.settings.use_fakes else PgScaffoldStore(
            ctx.sessions)
    api = getattr(getattr(connectors, "runner", None), "api", None)
    if sandbox is None:
        if api is not None:
            from selfmcp_server.connectors.scaffold.sandbox import OrchestratorSandbox

            sandbox = OrchestratorSandbox(api)
        else:
            from selfmcp_core.testing.m4_fakes import FakeSandbox

            sandbox = FakeSandbox(status="error", log="no test sandbox: the orchestrator "
                                  "is not configured (SELFMCP_CONNECTORS_ORCHESTRATOR_URL)")
    sources = (connectors.sources.root if connectors and connectors.sources
               and connectors.sources.root else data / "connectors" / "sources")
    allow_cli = ctx.settings.env in CLI_PROFILES
    service = ScaffoldManager(
        root=data / SCAFFOLD_ROOT, sources_dir=sources,
        reviews_dir=data / "connectors" / "scaffold-reviews", templates=default_templates(s),
        store=store, sandbox=sandbox, clock=ctx.clock, inbox=ctx.services.inbox,
        approvals=ctx.services.approvals,
        installer=registry_installer(connectors) if connectors else None,
        taken=taken_ids(connectors),
        git_bin=s.git_bin, allow_unverified_approve=allow_cli)
    registries = RegistryAllow(store, approvals=ctx.services.approvals, clock=ctx.clock,
                               allow_unverified=allow_cli)
    runner = getattr(connectors, "runner", None)
    if runner is not None:  # owner-approved registries reach every oci install and run
        runner.approved_registries = registries.approved
    builder = None
    if api is not None and connectors is not None:
        builder = OrchestratorImageBuilder(api, source_of=_source_of(connectors),
                                           approvals=ctx.services.approvals,
                                           build_hosts=tuple(s.build_hosts),
                                           registries=registries,
                                           allow_unverified=allow_cli,
                                           index=getattr(runner, "index", None))
    return ScaffoldModule(service, ScaffoldProvider(service), registries, store, allow_cli,
                          builder)


def _source_of(mod: ConnectorModule) -> Any:
    from selfmcp_server.connectors.runner import install_spec

    async def go(connector_id: str) -> tuple[dict[str, Any], str]:
        conn = await mod.registry.connector(connector_id)
        if conn is None:
            raise KeyError(connector_id)
        mj = dict(conn.manifest_json)
        if (mj.get("source") or {}).get("build") != "dockerfile":
            raise ScaffoldRefused("not_dockerfile", f"{connector_id} is not a "
                                  "`build: dockerfile` connector")
        if mod.sources is None:
            raise ScaffoldRefused("unavailable", "local sources are not configured")
        return install_spec(mj, mod.sources), conn.trust  # the fetch-only spec

    return go


def refresh(ctx: AppContext, m: ScaffoldModule) -> None:
    """Pick up the ``approvals`` and ``inbox`` slots, filled by modules that register later."""
    approvals, inbox = ctx.services.approvals, ctx.services.inbox
    if approvals is not None:
        m.service.approvals = m.registries.approvals = approvals
        if m.builder is not None:
            m.builder.approvals = approvals
    if inbox is not None:
        m.service.inbox = inbox


def get(ctx: AppContext) -> ScaffoldModule | None:
    return getattr(ctx, "scaffold_module", None)


def register(ctx: AppContext) -> None:
    s = ScaffoldSettings()
    if not s.enabled:
        return
    try:
        from selfmcp_server.connectors import get_module

        connectors: ConnectorModule | None = get_module(ctx)
    except (ImportError, KeyError):
        connectors = None
    holder: dict[str, ScaffoldModule] = {}

    def module() -> ScaffoldModule:
        if "m" not in holder:
            holder["m"] = build(ctx, settings=s, connectors=connectors)
            ctx.scaffold_module = holder["m"]  # type: ignore[attr-defined]
        refresh(ctx, holder["m"])
        return holder["m"]

    m = module()
    ctx.add_builtin_provider(m.provider)

    async def start() -> None:
        refresh(ctx, m)  # approvals / inbox register after the connectors module

    ctx.on_startup(start)

    async def verify(token: str) -> Principal | None:
        verifier: Any = ctx.services.token_verifier
        if verifier is None:
            return None
        at = await verifier.verify_token(token)
        p = (at.claims or {}).get("principal") if at is not None else None
        return p if isinstance(p, Principal) else None

    from selfmcp_server.connectors.scaffold.push import build_push_router

    base = ctx.settings.public_url.rstrip("/")
    ctx.include_router(build_push_router(
        verify, lambda data: m.service.push(data, principal_id="owner"),
        review_url=lambda rid: f"{base}/panel/inbox#{rid}"))
    _attach_cli(ctx, module)


def _attach_cli(ctx: AppContext, module: Any) -> None:
    """``selfmcp connector push`` etc. live in WS-C3's ``connector`` group; added at run
    time so that group's file stays untouched (falls back to ``connector-scaffold``)."""
    import typer

    from selfmcp_server.connectors.scaffold.cli import attach

    group = next((app for app, name in ctx.cli_groups if name == "connector"), None)
    if group is None:
        group = typer.Typer(no_args_is_help=True, help="Connector scaffolding and push.")
        ctx.add_cli(group, "connector-scaffold")
    attach(group, ctx, module)
