# connectors/scaffold

Purpose: AI-written connectors, `selfmcp connector push`, Dockerfile builds and third-party
OCI registries, app side (PLAN M4, ARCH §4.4, §4.14 items 3-4; ADR 0020 #15/#36/#38,
ADR 0050 #11-#12, ADR 0057).

Interface:
- Builtin tools (`provider.py`, owner only; definitions = `contracts.scaffold.SCAFFOLD_TOOLS`):
  `connectors_scaffold` (template copy, own git repo under `<data>/connectors/user/<name>`),
  `connectors_write_file` (no Dockerfiles, `.npmrc`, `setup.py`, npm install hooks, trust or
  non-local source in the manifest), `connectors_test` (orchestrator `/sandbox`, network
  `none`, 120 s, 256 MB, 10 runs/h per connection in `scaffold_test_run`),
  `connectors_install` (`send`: an outbox draft; once approved it files an install review
  with the full diff since the last approved commit). Under taint the writes draft too.
- Reviews: `approve(review_id, token, accept_effects=False)` needs `connector.install`;
  installs with trust `ai`/`user`, or updates only a `local` connector of that same trust.
- `POST /api/connectors/push` (owner token with `connectors:write`), `push.py` client.
- `builder.py`: `OrchestratorImageBuilder` (preview Dockerfile -> `connector.build` on
  `<id>:<ctx sha>:<dockerfile sha>[:<options>]` -> BuildKit -> image pinned in the
  runner's artifact index), `RegistryAllow` (`registry.allow`, fed to the runner).
- CLI in the `connector` group: `push`, `scaffold-list|reviews|review|approve|reject`,
  `build`, `registry-allow|list|revoke` (factor-free only in dev/test profiles).
- Settings `SELFMCP_SCAFFOLD_*` (`enabled`, `templates_dir`, `sdk_dir`, `build_hosts`).

How to test:
- `uv run pytest packages/server/tests/scaffold` (DB parts need `SELFMCP_TEST_DATABASE_URL`).
- `uv run pytest tests/integration/scaffold` (real Docker sandbox, BuildKit build, vendored
  real packages; registries profile of `deploy/compose.test.yaml`).
