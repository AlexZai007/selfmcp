"""App against a real Postgres (needs SELFMCP_TEST_DATABASE_URL)."""

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from selfmcp_core.events import PgEventBus
from selfmcp_core.settings import Settings
from selfmcp_server.app import create_app
from selfmcp_server.cli import build_cli

pytestmark = pytest.mark.integration


def test_readyz_and_pg_bus(migrated_db_url, tmp_path):
    s = Settings(env="dev", database_url=migrated_db_url, data_dir=tmp_path,  # type: ignore[arg-type]
                 log_json=False)
    app = create_app(s, modules=[])
    with TestClient(app) as client:
        assert client.get("/readyz").json() == {"status": "ready"}
        assert isinstance(app.state.ctx.services.events, PgEventBus)


def test_cli_db_check(migrated_db_url, tmp_path):
    s = Settings(env="test", database_url=migrated_db_url, data_dir=tmp_path)  # type: ignore[arg-type]
    r = CliRunner().invoke(build_cli(s, load_modules=False), ["db", "check"])
    assert r.exit_code == 0, r.output
