import pytest

from selfmcp_core.settings import Settings


def test_env_prefix(monkeypatch):
    monkeypatch.setenv("SELFMCP_ENV", "prod")
    monkeypatch.setenv("SELFMCP_PUBLIC_URL", "https://example.com/")
    s = Settings()
    assert s.env == "prod"
    assert s.resource_uri == "https://example.com/mcp"


@pytest.mark.parametrize("url", [
    "postgresql://u:p@db:5432/x",
    "postgres://u:p@db:5432/x",
    "postgresql+asyncpg://u:p@db:5432/x",
])
def test_driver_urls(url):
    s = Settings(database_url=url)
    assert s.async_database_url() == "postgresql+asyncpg://u:p@db:5432/x"
    assert s.sync_database_url() == "postgresql+psycopg://u:p@db:5432/x"
    assert s.libpq_conninfo() == "postgresql://u:p@db:5432/x"


def test_database_url_hidden_in_repr():
    s = Settings(database_url="postgresql://u:secretpw@db/x")
    assert "secretpw" not in repr(s)
