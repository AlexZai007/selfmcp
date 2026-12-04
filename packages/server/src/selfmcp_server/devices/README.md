# devices — who and which device (WS-C5)

**Purpose.** Devices, identity from the credential, consent device picker, applicability of
notes/skills, local-only capability lines (ARCH §5.5–5.6, ADR 0018, 0020 #27–#33, 0021, 0026).
Devices are labels for applicability and `overview`; never permission subjects. Facts are hints.

**Interface.**
- `register(ctx)` (after `selfmcp_server.auth`): wraps `token_verifier` with
  `DeviceAwareVerifier` (principal id, `client_verified`, device snapshot; revoked device → 401;
  guest credentials and `{device:facts}`-only tokens refused on owner surfaces), adds
  `POST /api/device/facts` (scope set exactly `{device:facts}`, own device only) and the CLI
  `selfmcp device add|list|revoke|rename|facts|helper-token`.
- `registry.py`: `MemoryDeviceRegistry`, `SqlDeviceRegistry` (`contracts.devices.DeviceRegistry`
  + connection identity columns). `facts.py`: vocabulary filter.
- `consent.py` + `config.py` (`SELFMCP_CONSENT_*`): preset default (Full assistant only for
  official apps + strong login, else Read-only), picker with no default, "trust as Codex",
  request IP country / User-Agent, single-use step-2 blob. Used by `auth/routes.py`.
- `identity.py`: `device_from_token()`, `other_devices_from_token()`, `commit_author()`.
- `applies.py`: `Applicability.applies()`, `spec_from_front_matter`, `skill_preamble`, `flag`.
- `capabilities.py`: "only on <device>" lines and the refusal text. `skills.py`: `get_skill` stub.
- `local_entries.py`: how a device runs its kept MCPs, without values (installer
  `PUT /setup/api/devices/{id}/local-mcps`), for the panel's "Move to the server" (ADR 0085).

**Test.**
```
uv run pytest packages/server/tests/devices packages/server/tests/security -q
SELFMCP_TEST_DATABASE_URL=... uv run pytest packages/server/tests/devices \
  packages/server/tests/security tests/integration/test_impersonation.py -q   # + Postgres
```
