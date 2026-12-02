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
