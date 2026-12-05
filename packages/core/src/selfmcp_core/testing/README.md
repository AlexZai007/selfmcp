# testing

Purpose: in-memory fakes of every contract + shared pytest fixtures, so each workstream
tests against fakes until the real implementation lands.

Interface (`selfmcp_core.testing.fakes`):
- M1: `FakeCatalogStore`, `FakeTiering`, `FakeDispatcher`, `FakeUpstreamRegistry`,
  `FakeCallLog`, `InMemoryEventBus`, `DictSecretResolver` (also the dev.env stub),
  `AutoOutbox`, `StaticProfile`, `StaticToolProvider`
- M2a: `FakeDeviceRegistry`, `FakeApplicability`, `clean_facts`, `device_view(...)`;
  `FakeConnectorRegistry`, `FakeManifest`/`fake_manifest(...)`, `fake_trust` (naive),
  `FakeConnectorProvider`, `DictSecretSink`, `FakeConnectorEvents` (types, size, row/byte caps)
- M3 (`m3_fakes.py`, also exported from `fakes`): `FakeApprovals` + `FakeAuthenticator`
  (`sign(challenge, uv=)`, `approvals.approve(...)`), `fake_totp`, `FakeVault`
  (`.unlocked()`, `.as_role("worker")`, relock by `Clock`), `FakeInbox`, `FakeTaint`,
  `FakePanelSessions`; `browser.py`: `passkey_page(url)` = Chromium + virtual authenticator
- M4 (`m4_fakes.py`, ADR 0050): curated catalog, registry, effects review, annotations,
  embedder, tagger (no paid calls), skills, profile, files, pre-receive, scaffold, builder
- M6 (`m6_fakes.py`, ADR 0074): release feed/signature (keyed hash), updater ports, restic,
  pg_dump, statistics collector
- M7 (`m7_fakes.py`, ADR 0088): `FakeSpaceService` (`guest_for(link)`), `FakeLinkRegistry`,
  `FakeThread`, `FakeProvenanceStore`, `FakeLoginMailer`
- factories: `principal(...)` (`kind="guest"` → `guest:<uuid>` + space/link ids,
  `client_verified=`), `guest(...)`, `call_context(..., device=)`, `tool_def(...)`
- `FakeServices.build()` — all of the above wired together

Fixtures (`testing/plugin.py`, loaded by the root `conftest.py`): `settings`, `fakes`,
`migrated_db_url` (fresh DB per session at head), `db_settings`, `db_engine`, `db_session`.
`live` tests skip unless `SELFMCP_LIVE=1` (B5). DB fixtures skip without `SELFMCP_TEST_DATABASE_URL`; `SELFMCP_REQUIRE_DB=1` makes that a failure.
Fakes are deterministic and simple, not a spec of ranking, trust or lifecycle. Test: `uv run pytest packages/core/tests/test_fakes.py packages/core/tests/contracts -q`.
