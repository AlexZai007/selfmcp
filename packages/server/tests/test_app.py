import pytest
import typer
from fastapi import APIRouter
from fastapi.testclient import TestClient

from selfmcp_core.events import LocalEventBus
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeCatalogStore
from selfmcp_server.app import DEFAULT_MODULES, AppContext, ModuleError, build_context, create_app


def test_healthz_with_default_modules(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200 and r.json()["status"] == "ok"
    ctx: AppContext = app.state.ctx
    # Not-yet-built workstream packages are skipped, not errors.
    assert set(ctx.skipped) | set(ctx.registered) >= set(DEFAULT_MODULES) - set(ctx.registered)
    assert isinstance(ctx.services.events, LocalEventBus)
    assert ctx.services.catalog is not None  # filled by fakes (use_fakes=True)


def test_module_registration_surface(settings):
    router = APIRouter()

    @router.get("/hello")
    async def hello() -> dict[str, str]:
        return {"hi": "there"}

    started: list[str] = []
    cli = typer.Typer()

    def register(ctx: AppContext) -> None:
        ctx.provide("catalog", FakeCatalogStore())
        ctx.include_router(router, prefix="/x")
        ctx.add_cli(cli, "demo")

        async def up() -> None:
            started.append("up")

        ctx.on_startup(up)

    app = create_app(settings, modules=[register])
    with TestClient(app) as client:
        assert client.get("/x/hello").json() == {"hi": "there"}
    ctx = app.state.ctx
    assert started == ["up"]
    assert ctx.cli_groups == [(cli, "demo")]
    assert ctx._providers_by["catalog"].endswith("register")


def test_provide_conflict_and_unknown_slot(settings):
    def a(ctx: AppContext) -> None:
        ctx.provide("catalog", FakeCatalogStore())

    with pytest.raises(ModuleError, match="already provided"):
        build_context(settings, modules=[a, a])
    with pytest.raises(ModuleError, match="unknown service slot"):
        build_context(settings, modules=[lambda ctx: ctx.provide("nope", 1)])


def test_missing_register_is_error(settings):
    with pytest.raises(ModuleError, match="no register"):
        build_context(settings, modules=["selfmcp_core.ids"])


def test_require_without_fakes(tmp_path):
    s = Settings(env="test", use_fakes=False, data_dir=tmp_path)
    ctx = build_context(s, modules=[])
    with pytest.raises(ModuleError, match="dispatcher"):
        ctx.services.require("dispatcher")


def test_fakes_forbidden_in_prod(tmp_path):
    s = Settings(env="prod", use_fakes=True, data_dir=tmp_path)
    with pytest.raises(ModuleError, match="not allowed"):
        build_context(s, modules=[])


def test_jobs_registration(settings):
    def register(ctx: AppContext) -> None:
        @ctx.jobs.task(name="demo.noop", queue="maintenance")
        async def noop(item_id: str) -> None:
            return None

    ctx = build_context(settings, modules=[register])
    assert "demo.noop" in ctx.jobs.tasks


async def test_default_modules_wire_devices_and_connectors(settings):
    """M2a integration: the real default module list provides the device-aware verifier,
    the facts route, the ``devices`` and ``connectors`` slots; ``connect`` from a model
    reaches the connector registry's review backend (offline draft, nothing installed)."""
    from selfmcp_core.contracts import ConnectOutcome
    from selfmcp_core.testing.fakes import principal
    from selfmcp_server.connectors import get_module
    from selfmcp_server.connectors.front import ConnectorFront
    from selfmcp_server.devices import DeviceAwareVerifier
    from selfmcp_server.mcp_front import front_of

    app = create_app(settings)
    ctx: AppContext = app.state.ctx
    assert "selfmcp_server.devices" in ctx.registered
    assert "selfmcp_server.connectors" in ctx.registered
    assert isinstance(ctx.services.token_verifier, DeviceAwareVerifier)
    assert ctx.services.devices is not None
    assert isinstance(ctx.services.connectors, ConnectorFront)
    with TestClient(app) as client:  # routed (401 without a token, not 404)
        assert client.post("/api/device/facts", json={}).status_code == 401
    front = front_of(ctx).front
    owner = principal(family="claude-code")
    r = await front.call(owner, "connect", {"service": "https://mcp.example.com/mcp"},
                         protocol_version="2026-07-28")
    assert not r.is_error and r.structured["result"] == "review"
    assert "mcp.example.com" not in str(r.content)  # never echoes the pasted input
    drafts = await get_module(ctx).review.drafts.all()  # type: ignore[union-attr]
    assert len(drafts) == 1 and drafts[0].channel == "model"
    assert await get_module(ctx).registry.instances() == []
    out = await ctx.services.connectors.connect("x", principal=principal(kind="guest"),
                                                reason=None, channel="model")
    assert isinstance(out, ConnectOutcome) and out.kind == "refused"
