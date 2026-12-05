# db

Purpose: Postgres access and the schema. One linear Alembic chain, **expand-only** in
alpha (add tables/columns/indexes; never drop or rewrite; no downgrades).

Interface:
- `engine.create_engine(settings)` / `session_factory(engine)` — SQLAlchemy 2 async + asyncpg.
- `models/` — ORM per area: `auth`, `catalog`, `calllog`, `gateway`, `notes`, `settings`,
  `devices` (M2a), `connectors` (M2a: connector, events, rules, updates, audit), `panel`,
  `vault` (M3), `content` (M4: files, scaffold, OCI allow-list), `ops` (M6 history), `spaces` (M7).
  `import selfmcp_core.db.models` populates `Base.metadata`.
- `migrate.upgrade/check/current/heads(settings)` — used by `selfmcp db ...`.
- `roles.ensure_app_role(owner_url, password)` — the app's non-superuser role `selfmcp_app`
  (data privileges, no `vault_*`, ADR 0070); `python -m selfmcp_core.db.roles migrate`.
- `migrations/` — Alembic env (runs on sync psycopg 3 so raw multi-statement SQL works),
  `versions/0001_m1_schema.py` (all M1 tables), `0002_procrastinate.py` (vendored SQL),
  `0003_m2a_identity_connectors.py` (devices, connector vs instance, events; ADR 0022),
  `0005`/`0006` (M3; ADR 0040), `0007`/`0008` (M4; ADR 0050), `0009` (call-log write key,
  ADR 0073), `0010_m6_ops_history.py` (update/backup/statistics history; ADR 0074),
  `0012_vault_reveal_open.py` (ADR 0096), `0011_m7_spaces.py` (spaces, share links, guests, thread, provenance, guest login and
  tokens; ADR 0088).
- `expand_only.check_after(head)` — static expand-only check (`selfmcp db expand-check`).

Notes: `tool_call` is RANGE-partitioned by month (UTC) with a DEFAULT partition;
`selfmcp_ensure_tool_call_partition(date)` creates a month. `tsv`/`embedding` columns are
filled by catalog/notes code. Schema change requests go to WS0 (PR description).

Test: `make db-check` (upgrade + autogenerate diff must be empty), `make test-db`.
New revision: copy the latest file, bump `revision`/`down_revision`, keep it expand-only.
