# db

Purpose: Postgres access and the schema. One linear Alembic chain, **expand-only** in
alpha (add tables/columns/indexes; never drop or rewrite; no downgrades).

Interface:
- `engine.create_engine(settings)` / `session_factory(engine)` — SQLAlchemy 2 async + asyncpg.
- `models/` — ORM per area: `auth`, `catalog`, `calllog`, `gateway`, `notes`, `settings`,
  `devices` (M2a), `connectors` (M2a: connector, events, rules, updates, audit), `panel`,
  `vault` (M3), `content` (M4: files, scaffold projects/test runs, OCI allow-list).
  `import selfmcp_core.db.models` populates `Base.metadata`.
- `migrate.upgrade/check/current/heads(settings)` — used by `selfmcp db ...`.
- `roles.ensure_app_role(owner_url, password)` — the app's non-superuser role `selfmcp_app`
  (data privileges, no `vault_*`, ADR 0070); `python -m selfmcp_core.db.roles migrate`.
- `migrations/` — Alembic env (runs on sync psycopg 3 so raw multi-statement SQL works),
  `versions/0001_m1_schema.py` (all M1 tables), `0002_procrastinate.py` (vendored SQL),
  `0003_m2a_identity_connectors.py` (devices, connector vs instance, events; ADR 0022),
  `0005`/`0006` (M3: vault, approvals, panel; ADR 0040), `0007_m4_catalog_content.py`
  (registry snapshot, annotations, files, scaffold, OCI allow-list; ADR 0050).

Notes: `tool_call` is RANGE-partitioned by month (UTC) with a DEFAULT partition;
`selfmcp_ensure_tool_call_partition(date)` creates a month. `tsv`/`embedding` columns are
filled by catalog/notes code. Schema change requests go to WS0 (PR description).

Test: `make db-check` (upgrade + autogenerate diff must be empty), `make test-db`.
New revision: `uv run alembic -c <cfg> revision` is not wired; copy the latest file,
bump `revision`/`down_revision`, keep it expand-only.
