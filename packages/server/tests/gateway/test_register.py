from fastapi.testclient import TestClient

from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeCallLog, FakeCatalogStore, FakeDispatcher
from selfmcp_server.app import build_context, create_app
from selfmcp_server.calllog import MemoryCallLog
from selfmcp_server.gateway import GatewayDispatcher, GatewayRegistry
from selfmcp_server.modules.outbox import OutboxService

MODS = ["selfmcp_server.calllog", "selfmcp_server.modules.outbox", "selfmcp_server.gateway"]


def test_use_fakes_defers_to_fakes(settings):
    ctx = build_context(settings, modules=MODS)
    assert isinstance(ctx.services.dispatcher, FakeDispatcher)
    assert isinstance(ctx.services.calllog, FakeCallLog)
    assert {n for _, n in ctx.cli_groups} == {"calllog", "outbox"}
    assert not (settings.data_dir / "secrets").exists()  # registering touches no files


def test_memory_mode_app_lifespan(tmp_path, monkeypatch):
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    s = Settings(env="test", use_fakes=False, data_dir=tmp_path / "d", log_json=False)
    app = create_app(s, modules=MODS, services={"catalog": FakeCatalogStore()})
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200
    svc = app.state.ctx.services
    assert isinstance(svc.dispatcher, GatewayDispatcher)
    assert isinstance(svc.upstreams, GatewayRegistry)
    assert isinstance(svc.outbox, OutboxService)
    assert isinstance(svc.calllog, MemoryCallLog)
    assert svc.secrets is not None
    assert {n for _, n in app.state.ctx.cli_groups} == {"calllog", "outbox", "upstream", "inbox"}
