# selfmcp-server

Purpose: the server process (`selfmcp serve`), worker (`selfmcp worker`) and admin CLI.
WS0 owns `app.py`, `cli.py`, `worker.py`; every other folder belongs to its workstream.

Plugging a module in (no shared file edits): create the package listed in
`app.DEFAULT_MODULES` and define `register(ctx: AppContext) -> None` in its `__init__.py`:
- `ctx.provide("<slot>", impl)` — slots: catalog, tiering, dispatcher, upstreams, calllog,
  events, secrets, outbox, profile, token_verifier; `ctx.add_builtin_provider(p)`
- `ctx.include_router(router, prefix)`, `ctx.mount("/mcp", asgi)`, `ctx.add_middleware(...)`
- `ctx.add_cli(typer_app, "token")`, `ctx.add_cli_command(fn, "stats")`
- `ctx.jobs.task(name=...)` / `ctx.jobs.periodic(cron=...)` — procrastinate, ids only
- `ctx.on_startup(fn)`, `ctx.on_shutdown(fn)`; data: `ctx.engine`, `ctx.sessions`, `ctx.settings`
Consumers read slots lazily (`ctx.services.require("catalog")`) at request time.
Missing packages are skipped. `SELFMCP_USE_FAKES=1` fills empty slots with fakes (refused
when `SELFMCP_ENV=prod`). `SELFMCP_MODULES` overrides the module list.

Endpoints owned here: `/healthz` (liveness), `/readyz` (DB reachable).
CLI: `selfmcp version | serve | worker | db upgrade|check|current`.
Test: `uv run pytest packages/server -q`.
