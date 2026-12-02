# testing

Purpose: in-memory fakes of every contract + shared pytest fixtures, so each workstream
tests against fakes until the real implementation lands.

Interface (`selfmcp_core.testing.fakes`):
- `FakeCatalogStore`, `FakeTiering`, `FakeDispatcher`, `FakeUpstreamRegistry`,
  `FakeCallLog`, `InMemoryEventBus`, `DictSecretResolver` (also the M1 dev.env stub via
  `from_env_file`), `AutoOutbox`, `StaticProfile`, `StaticToolProvider`
- factories: `principal(...)`, `call_context(...)`, `tool_def(...)`
- `FakeServices.build()` — all of the above wired together

Fixtures (`testing/plugin.py`, loaded by the root `conftest.py`): `settings`, `fakes`,
`migrated_db_url` (fresh DB per session at head), `db_settings`, `db_engine`, `db_session`.
DB fixtures skip without `SELFMCP_TEST_DATABASE_URL`; `SELFMCP_REQUIRE_DB=1` makes that a failure.

Fakes are deterministic and simple: they are not a spec of ranking or tiering.
Test: `uv run pytest packages/core/tests/test_fakes.py -q`.
