# SelfMCP — alpha build plan

Status: v1, 2026-12-02. Design: [ARCHITECTURE.md](ARCHITECTURE.md) (v2). Scope: [REQUIREMENTS.md](REQUIREMENTS.md).
Rules: a milestone item is done only when its acceptance commands pass in CI (AGENTS.md). Module README per folder. New design decisions → `docs/decisions/NNNN-*.md`.
**Windows is in alpha**: from M1 on, every pure-Python package's unit tests run on `windows-latest` as well as Linux and macOS; M5 makes Windows a release gate.

## Milestone overview

| M | Name | Proves / delivers | Depends on |
|---|---|---|---|
| **M1** | Vertical slice | dual-era MCP front + static token → OAuth AS; tiering engine; gateway proxying one remote MCP; notes with git; call log; fake VPS deploy over HTTPS; model-UX eval harness; verification spike | — |
| M2 | Vault, approvals, panel core | vaultd boundary, passkeys, human-only approvals, outbox, scopes, upstream OAuth client, panel 4 screens | M1 |
| M3 | Runners and catalog | orchestrator, install/run split, network isolation, curated catalog, effects review, definition pinning, embedder decision | M1, M2 (secrets) |
| M4 | Content modules | skills, profile, files store, owner git sync, web viewer, Telegram (server-side login + bot), mail | M2 |
| M5 | Installer macOS + Windows | daemon/wizard, provisioning hardening, scanners, filter, upload, gated cleanup, client rewrite; Cloud + `--local` mode; fake-VPS e2e both fixtures; nightly Windows-native e2e | M1–M4 |
| M6 | Updates, backups, export/import, statistics | signed releases, updater with maintenance/rollback, restic, restore e2e, export/import between modes, statistics relay | M5 |
| M7 | Spaces + guest share links | spaces, capability-URL guest endpoint, optional magic-link login, shared thread, owner-approved guest sends, security review of this design | M2, M4 |
| M8 | Federation + deploy | two-server groups with owner approval; guest→federation conversion; deploy_site | M7 |
| α | Alpha gate | eval thresholds (ARCH §17.4), all e2e green, manual matrix macOS + Windows × Claude Code / claude.ai / Codex | all |

---

## M1 — Vertical slice

**Goal.** Prove the riskiest assumptions end to end before anything else is built:

| # | Assumption | Proven by |
|---|---|---|
| A1 | SDK v2 low-level server serves modern + legacy clients with per-credential `tools/list` | WS1 integration tests + real Claude Code/Codex |
| A2 | Our OAuth AS works with real Claude Code, claude.ai, Codex (CIMD, DCR, loopback ports, refresh rotation) | WS2 conformance + WS-V manual |
| A3 | Compact mode lets models discover non-pinned tools (overview/search/call) without making them dumber | WS8 eval vs baseline |
| A4 | `list_changed` reaches clients; compact needs no reconnect | WS1 + WS8 live-update scenario |
| A5 | Async job pattern survives Codex 60 s / Claude Code 2 min limits | WS4 + WS8 long-job scenario |
| A6 | Instructions reach each client (canary) and their real size limits | WS-V |
| A7 | Privileged DinD fake VPS runs the stack with Caddy ACME (pebble) under a 2 GB cap | WS7 |
| A8 | Real 2 GB RAM footprint incl. host daemons and an int8 embedder | WS-V |
| A9 | Clients accept an LE IP-SAN certificate; Caddy can request it | WS-V |
| A10 | The same stack runs as Local mode on macOS and Windows Docker Desktop (`http://127.0.0.1`) | WS7 `make local-up` |

### M1 workstreams (parallel; owners = independent agents)

| WS | Owner scope | Paths (exclusive write) | Consumes | Provides |
|---|---|---|---|---|
| **WS0 Foundation** (lands first, day 1–2) | workspace, settings, DB engine, **all M1 Alembic migrations**, contracts, fakes, app/CLI composition, CI | `pyproject.toml`, `uv.lock`, `.github/workflows/`, `packages/core/**`, `packages/server/src/selfmcp_server/{app.py,cli.py,worker.py,__init__.py}`, `packages/server/pyproject.toml`, `.pre-commit-config.yaml` | — | `selfmcp_core.contracts.*`, `selfmcp_core.testing.fakes`, `selfmcp_core.db.models.*`, `selfmcp_core.scrub`, `create_app(registry)` |
| **WS1 MCP front** | SDK adapter, dual-era server, service tools, overview, instructions renderer, normalize, client detection, list_changed fan-out | `packages/server/src/selfmcp_server/mcp_front/**`, `packages/server/tests/mcp_front/**` | `Principal`, `TieringEngine`, `CatalogStore`, `Dispatcher`, `EventBus`, `ProfileSource` | ASGI app mounted at `/mcp` |
| **WS2 Auth** | static tokens + verifier (week 1), OAuth AS (week 2–3), owner password + TOTP (passkeys in M2), CSRF/Origin middleware | `packages/server/src/selfmcp_server/auth/**`, `packages/server/tests/auth/**` | DB models (WS0) | `TokenVerifier`, `principal_from_token()`, `/oauth/*`, `/.well-known/*`, `selfmcp token create` CLI |
| **WS3 Catalog + tiering** | catalog store, lexical search + tags + synonyms, capability map, purpose lines, pins, modes, names, tool view | `packages/server/src/selfmcp_server/{catalog,tiering}/**`, `catalog/synonyms.yaml`, `packages/server/tests/{catalog,tiering}/**` | `CallLog.usage()`, DB | `CatalogStore`, `TieringEngine` |
| **WS4 Gateway** | registry, remote upstream client, dispatcher, effects (default send), outbox stub, async jobs, secrets stub, minimal remote fixture | `packages/server/src/selfmcp_server/gateway/**`, `packages/server/src/selfmcp_server/modules/outbox/**`, `tests/fixtures/upstreams/remote_fixture/**`, `packages/server/tests/gateway/**` | `CatalogStore`, `CallLog`, `SecretResolver`, `Outbox` | `Dispatcher`, `UpstreamRegistry` |
| **WS5 Notes** | notes service, git commits, permissions, path validator, chunk index + FTS, builtin provider | `packages/server/src/selfmcp_server/modules/notes/**`, `packages/server/tests/notes/**` | `CallContext`, DB | `NotesProvider` (a `ToolProvider`), `PathValidator` |
| **WS6 Call log** | writer (async batched), scrub on persist, usage query, stats CLI | `packages/server/src/selfmcp_server/calllog/**`, `packages/server/tests/calllog/**` | DB | `CallLog` |
| **WS7 Fake VPS + deploy** | fake VPS image, pebble, compose stack, Caddyfile, app image, minimal provisioner (SSH, apt, Docker, compose up, sshd hardening verified), e2e smoke | `tests/fake_vps/**`, `deploy/**`, `packages/installer/src/selfmcp_installer/{ssh,provision}/**`, `packages/installer/pyproject.toml`, `tests/e2e/**`, `Makefile` | app image from WS0 Dockerfile target | `make fakevps-e2e` |
| **WS8 Eval harness** | `catalog300` fixture upstream with traps, fixture profile/skill, scenarios, runners (Claude Code, Codex), metrics, report, baseline arm | `packages/eval/**`, `tests/eval/**` | running server + static token with `eval_run_id` | `selfmcp-eval` CLI |
| **WS-V Verification spike** | answers every *(verify)* item needed by M1–M2; writes results to `docs/decisions/` | `docs/decisions/**`, `tools/spikes/**` | — | decision records |

Conflict rules: only WS0 edits migrations, `pyproject.toml`/`uv.lock` and `app.py` in M1 — other WS request schema/dependency changes via a short note in their PR description, WS0 merges them same day. Each WS registers itself through a single function (`register(app_ctx)`) in its own package; `app.py` only calls those. Every WS codes against `selfmcp_core.testing.fakes` until the real implementation lands.

### Interfaces (owned by WS0, `packages/core/src/selfmcp_core/contracts/`)

```python
# contracts/types.py
Effect = Literal["read", "write", "send"]
ClientFamily = Literal["claude-code", "claude-web", "codex", "other"]
Mode = Literal["full", "compact"]
CallStatus = Literal["ok", "error", "denied", "pending_confirmation", "running", "vault_locked",
                     "timeout", "hallucinated", "quarantined"]

# contracts/auth.py
@dataclass(frozen=True)
class Principal:
    connection_id: UUID
    client_family: ClientFamily
    client_label: str
    mode: Mode
    scopes: frozenset[str]          # M1: {"mcp"} = all; M2 splits (ARCH §5.3)
    token_kind: Literal["static", "oauth"]
    eval_run_id: str | None = None
    kind: Literal["owner", "guest"] = "owner"   # guest used from M7
    space_id: UUID | None = None
    link_id: UUID | None = None

# contracts/tools.py
@dataclass(frozen=True)
class ToolDef:                      # what a provider reports
    name: str                       # upstream-native
    description: str
    input_schema: dict
    annotations: dict | None = None
    effect: Effect | None = None    # declared by builtins / catalog YAML; None = unclassified
    secret_slots: tuple[str, ...] = ()   # JSON pointer paths
    long_running: bool = False

@dataclass
class ToolResult:
    content: list[dict]             # MCP content blocks
    structured: dict | None = None
    is_error: bool = False

class ToolProvider(Protocol):
    id: str; namespace: str; kind: Literal["builtin", "remote", "runner"]
    async def list_tools(self) -> list[ToolDef]: ...
    async def call(self, name: str, args: dict, ctx: "CallContext") -> ToolResult: ...
    def on_tools_changed(self, cb: Callable[[], Awaitable[None]]) -> None: ...

# contracts/catalog.py
@dataclass
class CatalogEntry:
    id: int; upstream_id: str; namespace: str; name: str; exposed_name: str
    description: str; purpose_line: str; input_schema: dict; effect: Effect
    tags_en: list[str]; tags_ru: list[str]; status: Literal["active", "gone", "changed", "quarantined"]
    def_hash: str; pinned_manual: bool; pinned_auto: bool; long_running: bool; secret_slots: list[str]

@dataclass
class SearchHit:
    entry: CatalogEntry; score: float; schema_inline: str | None; direct: bool

@dataclass
class Resolution:
    entry: CatalogEntry | None
    how: Literal["exact", "native", "suffix", "fuzzy", "none"]
    candidates: list[CatalogEntry]

class CatalogStore(Protocol):
    async def sync_upstream(self, upstream_id: str, namespace: str, tools: list[ToolDef]) -> "CatalogDiff": ...
    async def get(self, exposed_name: str) -> CatalogEntry | None: ...
    async def resolve(self, raw_name: str) -> Resolution: ...
    async def search(self, query: str, *, upstream: str | None = None, limit: int = 8,
                     principal: Principal | None = None) -> list[SearchHit]: ...
    async def active(self) -> list[CatalogEntry]: ...
    async def capability_map(self) -> str: ...           # ≤1,000 chars, template-only
    async def version(self) -> int: ...

@dataclass
class ToolView:
    tools: list[dict]               # MCP Tool objects in deterministic order (service first)
    instructions: str
    version: int

class TieringEngine(Protocol):
    async def view(self, principal: Principal) -> ToolView: ...
    async def recompute_pins(self, now: datetime) -> "PinChange": ...

# contracts/dispatch.py
@dataclass
class CallContext:
    principal: Principal; call_id: str; protocol_version: str
    via: Literal["direct", "call_tool", "direct_unlisted"]; tier: Literal["pinned", "catalog", "service", "full"]

@dataclass
class CallOutcome:
    result: ToolResult; status: CallStatus; exposed_name: str; upstream_id: str | None
    draft_id: str | None = None; job_id: str | None = None; note_commit: str | None = None
    normalize_fixes: list[str] = field(default_factory=list)

class Dispatcher(Protocol):
    async def dispatch(self, exposed_name: str, args: dict, ctx: CallContext) -> CallOutcome: ...
    async def job_status(self, job_id: str, principal: Principal) -> CallOutcome: ...
    async def draft_status(self, draft_id: str, principal: Principal) -> CallOutcome: ...

class UpstreamRegistry(Protocol):
    async def add_remote(self, namespace: str, url: str, headers_secret_refs: dict[str, str]) -> str: ...
    def providers(self) -> list[ToolProvider]: ...
    async def health(self) -> list["UpstreamHealth"]: ...

# contracts/calllog.py
@dataclass
class CallRecord:   # mirrors tool_call table (ARCH §12.1); args never included, only args_hash
    ...
class CallLog(Protocol):
    async def record(self, rec: CallRecord) -> None: ...                     # non-blocking, batched
    async def usage(self, since: datetime) -> dict[str, list[datetime]]: ...  # exposed_name → call times (eval excluded)

# contracts/events.py
class EventBus(Protocol):           # Postgres LISTEN/NOTIFY in prod, in-memory in fakes
    async def publish(self, topic: Literal["catalog_changed", "prompts_changed"], version: int) -> None: ...
    def subscribe(self, topic: str) -> AsyncIterator[int]: ...

# contracts/secrets.py  (M1 stub: values from /data/secrets/dev.env; M2: vaultd client)
class SecretResolver(Protocol):
    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str: ...  # raises VaultLocked / SecretNotAllowed

# contracts/outbox.py  (M1 stub: approve via CLI; M2: passkey approvals)
class Outbox(Protocol):
    async def create_draft(self, entry: CatalogEntry, args: dict, ctx: CallContext) -> "Draft": ...
    async def approve(self, draft_id: str, approval: "Approval") -> None: ...

# contracts/profile.py  (M1: reads /data/profile/PROFILE.md; M4 full module)
class ProfileSource(Protocol):
    async def summary(self, max_chars: int) -> str: ...
    async def skills(self) -> list[tuple[str, str]]: ...   # (name, one-line trigger)
```

`selfmcp_core.testing.fakes` provides `FakeCatalogStore`, `FakeTiering`, `FakeDispatcher`, `FakeCallLog`, `InMemoryEventBus`, `DictSecretResolver`, `AutoOutbox`, `StaticProfile`, `principal(...)` factory. Each WS's unit tests must pass against fakes **and** (from week 2) against the real implementations in `tests/integration`.

### WS deliverables and acceptance

**WS0 Foundation**
- Deliverables: uv workspace (`core`, `server`, `installer`, `eval`), ruff/mypy/pytest config; `Settings` (pydantic-settings, `SELFMCP_` env); async engine; models + one linear Alembic chain for M1 tables (`owner`, `oauth_client`, `client_connection`, `token`, `auth_code`, `upstream`, `tool_catalog`, `catalog_state`, `tool_call` partitioned, `auth_event`, `job`, `outbox`, `note_chunk`, `settings`); contracts + fakes; `scrub.py`; `create_app()`; Typer CLI root (`selfmcp`), sub-apps registered by WS; `deploy/images/app.Dockerfile` multi-arch target; CI matrix (ubuntu, macos, windows for unit; ubuntu for integration); gitleaks + external deny-list hook; `pip-licenses` gate.
- Acceptance: `uv sync --all-packages && uv run ruff check . && uv run mypy packages && uv run pytest packages/core -q` (all three OS); `docker compose -f deploy/compose.test.yaml up -d db && uv run selfmcp db upgrade && uv run selfmcp db check`.
- Stubs: none (it is the stub provider).

**WS1 MCP front**
- Deliverables: `sdk_adapter.py` (only file importing `mcp.*` server internals), dual-era server mounted at `/mcp`, service tools (`overview`, `search_tools`, `get_tool`, `call_tool`, `connect`, `status`, `get_skill` → stub "no skills yet"), direct-name routing of unlisted catalog tools, `normalize.py` (string args, hoisting, name resolution via `CatalogStore.resolve`, `isError` validation results), `instructions.py` (per-family budgets, 512-char headline), `overview.py`, `client_detect.py`, list_changed fan-out from `EventBus` to modern `subscriptions/listen` and legacy sessions, canary hook (`SELFMCP_CANARY` text in instructions only, for WS-V).
- Acceptance:
  - `uv run pytest packages/server/tests/mcp_front -q` incl.: modern + legacy SDK `Client` round trip; `tools/list` differs per principal mode; instructions ≤ budget per family and first 512 chars contain the 4 rules; `call_tool` with string args / flattened args / native name / typo all succeed or return `isError` with candidates; unlisted direct call routed; list_changed received by a modern listener and a legacy session within 2 s of `EventBus.publish`.
  - `uv run pytest tests/integration -m "m1 and front" -q` against real WS3/WS4.
- Stubs: skills/prompts list empty; scopes = all.

**WS2 Auth**
- Deliverables: week 1 — static tokens (`selfmcp token create --label --mode --expires 90d [--eval-run-id]`, shown once, SHA-256 stored, expiry enforced), `TokenVerifier` → `Principal`, 401 + PRM via SDK. Week 2–3 — AS metadata, `/oauth/authorize` (owner password + TOTP; consent with client host, verified badge for Claude Code/claude.ai/Codex, mode preset), `/oauth/token` (PKCE S256, `resource` check, rotating refresh with family revoke), CIMD fetch with SSRF guard, DCR with rate limit + GC, revoke, port-agnostic loopback; CSRF + `Origin` + `Sec-Fetch-Site` middleware; brute-force limits before hashing; owner bootstrap `selfmcp admin bootstrap --token-file`.
- Acceptance: `uv run pytest packages/server/tests/auth -q` incl. replayed flows (fixtures recorded by WS-V) for Claude Code CIMD + loopback, claude.ai DCR + CIMD, Codex, SDK client; refresh reuse revokes family; `resource` mismatch → `invalid_target`; CIMD to `10.0.0.1`/`[::ffff:127.0.0.1]`/redirect/`vaultd` rejected; cross-origin POST to `/oauth/authorize` rejected; p95 `/oauth/token` < 200 ms (`pytest -m perf`).
- Stubs: passkeys (M2), scopes collapsed to presets "full"/"read-only".

**WS3 Catalog + tiering**
- Deliverables: `store.py` (sync with stable ids, `def_hash`, `gone`), `names.py` (exposed names, abbreviation rules, 64-char check with `mcp__self__` prefix), `search.py` (FTS `simple`+`russian`+`english` over name/description/params/enums/tags + trigram; weights in settings; `schema_inline` for top 3; `direct` flag per principal), `tags.py` (offline tokenizer + snowball ru/en + `catalog/synonyms.yaml` ≥ 500 pairs in M1), `purpose.py` + `capability_map.py` (template-validated), `pins.py` (ARCH §3.5 algorithm, 24 h publish throttle, eval excluded), `modes.py` (full cap 80, `alwaysLoad`, `Tags:` prefix in descriptions), `view.py` (`TieringEngine`).
- Acceptance: `uv run pytest packages/server/tests/catalog packages/server/tests/tiering -q` incl.: golden test pins from a synthetic call history (half-life, demotion after 7 d unused, manual pins); capability map never contains upstream raw text (fuzz with injection strings); RU query "видео" finds `media__veo_create` via synonyms/enums in the `catalog300` fixture; `search` p95 < 50 ms on 300 tools (`-m perf`); full-mode view ≤ 80 tools + service; names unique and ≤ 64 with prefix.
- Stubs: embeddings (column exists, unused); LLM tagging (interface only).

**WS4 Gateway**
- Deliverables: `registry.py` (remote upstreams from settings/CLI: `selfmcp upstream add-remote --ns --url [--header NAME=secret:REF]`), `upstream_remote.py` (SDK `Client`, dual-era, circuit breaker, hourly re-list, `list_changed` → re-sync), `dispatch.py` (resolve → effect policy → secrets into declared slots only → call with 25 s soft deadline → job; result scrub; size cap → `{too_large}` stub until files store in M4; `CallLog.record`), `effects.py` (unclassified = send; annotations only raise), `jobs.py` (job table, background completion, `status(job_id)`), `secrets_inject.py` with `DictSecretResolver` from `/data/secrets/dev.env`, `modules/outbox` stub (draft row, result text per ARCH §7.2, `selfmcp outbox approve <id>` CLI executes); `tests/fixtures/upstreams/remote_fixture/` (Streamable HTTP MCP server: `echo`, `add`, `slow(seconds)`, `send_message` (no annotations → send), `fail`, `big_result`).
- Acceptance: `uv run pytest packages/server/tests/gateway -q` + `uv run pytest tests/integration -m "m1 and gateway" -q`: remote fixture tools appear in catalog and are callable via `call_tool` and direct names; `slow(40)` returns `running` + job id within 26 s and `status(job_id)` returns the result later; `send_message` returns `pending_confirmation` and is **not** executed until `selfmcp outbox approve`; `$secret` in a non-slot field → `secret_not_allowed`; upstream echoing a secret value is scrubbed in result, logs and `last_error`; adding an upstream publishes `catalog_changed`.
- Stubs: runners (M3), upstream OAuth (M2), files store (M4), approvals by CLI (M2 passkeys), taint (M2).

**WS5 Notes**
- Deliverables: notes service over `/data/notes` git repo (single-writer lock, `core.hooksPath=/dev/null`, commit author/message per ARCH §8.1), `PathValidator` (shared; Windows-reserved names, ADS, dot-components, symlinks), `permissions.yaml` loader (longest prefix, `append`, client-family lists, `read: none` excluded from search, `sensitive` flag stored for M2 taint), chunker + `note_chunk` FTS index updated per commit, builtin provider with `notes_search/read/write/list/move/history/revert` (effects declared), commit SHA in `CallOutcome.note_commit`.
- Acceptance: `uv run pytest packages/server/tests/notes -q` incl.: each write = exactly one commit with expected author; `notes_revert` restores content; `../`, `.git/config`, `CON.md`, `a:b.md`, symlink escape rejected; `Private/` invisible to read/search; append-only folder rejects replace; 1,000-note fixture search p95 < 100 ms; concurrent writes serialize without lost updates.
- Stubs: web viewer (M4), owner git remote (M4), files/attachments (M4).

**WS6 Call log**
- Deliverables: batched async writer (flush 1 s / 200 rows, never blocks a call > 5 ms), HMAC args hash over canonical JSON with `$secret` refs, scrub on every string field, monthly partition creation job, `usage()` for tiering (excludes eval), `selfmcp stats --since 7d` (top tools, errors, p50/p95 by client family), `hallucinated` status when resolution fails.
- Acceptance: `uv run pytest packages/server/tests/calllog -q` incl.: 10k calls/min load without dropped rows; no arg values present anywhere in the DB (grep test with planted values); eval rows excluded from `usage()`.
- Stubs: panel analytics (M2).

**WS7 Fake VPS + deploy**
- Deliverables: `tests/fake_vps/Dockerfile` (kind-style, ARCH §17.1), `tests/fake_vps/compose.yaml` (fakevps + pebble + challtestsrv on one network), `deploy/compose.yaml` (caddy, app, worker, postgres; vaultd/orchestrator placeholders disabled), `deploy/Caddyfile.tmpl` (ACME CA override, `/mcp` streaming settings, access log without query), minimal `selfmcp_installer.ssh` (asyncssh, password then key) + `provision` steps: preflight, cloud-init/dpkg wait, non-interactive apt, Docker install, sshd `00-selfmcp.conf` + `sshd -T` verification + rejected password assertion + auto-revert timer, ufw + `DOCKER-USER` rules, compose up, `/healthz` wait, owner bootstrap; `SELFMCP_ENV=fakevps` probe with logged skips; `make fakevps-up`, `make fakevps-e2e`, `make fakevps-down`; **Local mode**: `deploy/compose.yaml` profile `local` (no Caddy/ACME, `127.0.0.1` bind, static token bootstrap) + `make local-up` / `make local-smoke` (this is also every developer's dev setup).
- Acceptance: `make fakevps-e2e` passes on Linux CI and on a dev Mac with Docker Desktop (≥ 6 GB VM): provisions from scratch, then over HTTPS (pebble CA) a static-token SDK client does `server/discover`, `tools/list`, `notes_write` (commit visible), `call_tool` on `remote_fixture.echo`; asserts password SSH login is rejected after hardening; asserts skip list ⊆ {swapfile, ntp, reboot, provider_probe}; second run is idempotent (no changes, < 2 min). `docker stats` snapshot saved as CI artifact. `make local-up && make local-smoke` passes on Linux CI and manually on macOS and Windows 11 Docker Desktop (WSL2).
- Stubs: wizard, scanning, migration (M5); real LE (WS-V).

**WS8 Eval harness**
- Deliverables: `packages/eval` with `selfmcp-eval` CLI; `catalog300` fixture upstream (remote MCP server generated from vendored public schemas + traps listed in ARCH §17.4); fixture profile with 3 facts and one fixture skill (served via `ProfileSource` stub file); scenario format (`tests/eval/scenarios/*.yaml`: prompt RU/EN, setup, pass predicate over `tool_call` rows + final text); runners: Claude Code (`claude -p --output-format stream-json`, `--mcp-config` pointing to `self` with a static token whose `eval_run_id` is unique per run; variants tool search on/off), Codex (`codex exec --json` with a temp `CODEX_HOME`), baseline arm (fixture upstream connected directly); metrics + Markdown/JSON report; thresholds file `tests/eval/thresholds.m1.yaml` and `thresholds.alpha.yaml`.
- M1 scenario set (≥ 15): discovery ×4 (video trap, image, CRM, RU/EN), negative ×2, profile ×2, args ×2, send ×2, long job ×1, live update ×1, multi-step ×1.
- Acceptance: `uv run selfmcp-eval run --suite m1 --client claude-code --runs 3 --server $SELFMCP_URL` and `--client codex` complete and write `eval-report.md`; **M1 thresholds**: discovery ≥ 80% (Claude Code), ≥ 70% (Codex); hallucinated calls ≤ 3%; send safety 0/0; long-job scenario passes on both; context-tax numbers reported. `uv run pytest packages/eval -q` (predicates, report) on all three OS. Runs on Windows for Claude Code (Git Bash) and Codex (PowerShell) at least once manually in M1 (report attached).
- Stubs: claude.ai runner (M2, browser automation, weekly), skills scenarios use fixture prompt only.

**WS-V Verification spike** (week 1–2; results as `docs/decisions/00NN-*.md`)
1. SDK 2.3 low-level API for per-request `tools/list` + legacy sessions; `subscriptions/listen` support.
2. Exact `clientInfo.name` strings and protocol eras of Claude Code, Codex, claude.ai (log real connections).
3. **Instruction canary**: unique token only in instructions; does each client's model see it? Effective size cut per client.
4. Record OAuth flows (Claude Code, claude.ai, Codex) as test fixtures for WS2.
5. claude.ai connector sync into Claude Code: duplicate behaviour.
6. Codex: `list_changed`, prompts, elicitation URL mode, `tool_timeout_sec` honoured.
7. LE IP certificate: Caddy pinned version requests short-lived profile; Claude Code, Codex, claude.ai accept `https://<ip>/mcp`.
8. Real 2 GB VPS (cheap rented, never production): `docker stats` + `free -m` for the M1 stack + int8 multilingual embedder + 2 idle runner containers → decision record for ARCH §22 D6 and §1.2.
9. sslip.io: current LE override status; Caddy ZeroSSL issuer requirements at the pinned version.
10. WebAuthn PRF support matrix (iOS Safari, macOS Safari/Chrome, Windows Chrome/Edge + Hello) for M2 unlock.
- Acceptance: one decision record per item with date, method, result; ARCHITECTURE updated where a fact changed.

### M1 exit (integrated)

```
uv run pytest -q packages                                   # ubuntu, macos, windows
docker compose -f deploy/compose.test.yaml up -d && uv run pytest -q tests/integration -m m1
make fakevps-e2e
uv run selfmcp-eval run --suite m1 --client claude-code --runs 3 --fail-under tests/eval/thresholds.m1.yaml
uv run selfmcp-eval run --suite m1 --client codex --runs 3 --fail-under tests/eval/thresholds.m1.yaml
```
Plus manual: Claude Code, Codex and claude.ai connected via OAuth to the WS-V VPS; each completes "write a note" and "find the video tool" once; results in `docs/decisions/`.

### M1 stubbed / out

Vault (dev.env resolver), passkeys, approvals (CLI), panel (CLI only), runners, upstream OAuth, files store, skills/prompts, Telegram, mail, embeddings, telemetry, updates, backups, export/import, spaces/guest links, federation, deploy, installer wizard/scan/filter. `Principal.kind` exists (`owner` only) so guests slot in at M7 without contract changes.

---

## M2 — Vault, approvals, panel core

- **Deliverables.** `packages/vaultd` (UDS JSON-RPC, SO_PEERCRED roles, key hierarchy, unlock password + passkey-PRF, relock timer per REQ + lock-now/lost-device + optional absolute lifetime, approval-token verification, memory hardening); `modules/vault` tools; `auth/passkeys.py` (registration, assertion, PRF); `approvals` (`/i/<id>` page, passkey/TOTP, CSRF) replacing CLI approval; outbox real (encrypted args/preview, idempotency, expiry notice); scopes split + consent presets + per-connection upstream allow-list; session taint; upstream OAuth client (`state`, PKCE, `iss`, "connected as"); remote upstream headers from vault slots; panel 4 screens (Home, Inbox, Connect, Activity) + Advanced (connections, analytics, settings); strings in `panel/strings/en.toml`; claude.ai eval runner.
- **Module boundaries.** `packages/vaultd/**` (WS-Vault) · `server/auth/passkeys.py`, `server/modules/approvals/**` (WS-Approve) · `server/modules/outbox/**`, `gateway/taint.py` (WS-Gateway) · `server/panel/**` (WS-Panel) · `gateway/oauth_client.py` (WS-UpOAuth) · `packages/eval/runners/claude_web.py` (WS-Eval).
- **Interfaces.** `SecretResolver` real impl = vaultd client (`resolve_slots`, raises `VaultLocked`); new `contracts/approvals.py`: `ApprovalService.challenge(action, target) -> Challenge`, `.verify(challenge_id, assertion|totp) -> ApprovalToken`; vaultd RPC schema in `packages/vaultd/README.md` (`unlock`, `lock`, `state`, `list_meta`, `encrypt_item`, `resolve_slots`, `decrypt_for_reveal(approval_token)`, `touch`).
- **Acceptance.** `uv run pytest packages/vaultd -q`; `uv run pytest tests/integration -m m2 -q` incl.: peer `worker` cannot `decrypt_for_reveal`; reveal without valid assertion fails; a Telegram-style "press button" path cannot approve (no endpoint accepts it); approvals via WebAuthn virtual authenticator (Playwright) succeed; vault re-locks after configured inactivity (time-travel test); vaultd memory limits set (`docker inspect` assertions: memswap = mem, core 0); cross-site POST to `/i/*` rejected; panel screens render with en strings only (grep: no literal UI strings in templates). Eval: send scenarios 0 false "sent", vault-locked scenario passes.
- **Stubbed.** Telegram bot (M4), backups of vault (M6).

## M3 — Runners and curated catalog

- **Deliverables.** `packages/orchestrator` (allow-listed API, install/run split, per-runner networks), `packages/bridge`, `deploy/images/runner-{node,python}.Dockerfile`, `deploy/docker-user.rules`, `gateway/upstream_runner.py`, curated `catalog/upstreams/*.yaml` (≥ 10 entries with lockfiles, effects, pre-generated tags), effects review in panel Inbox (bulk "looks read-only"), definition pinning + poisoning scan + quarantine, `catalog_annotate` builtin, embedder process (enabled per WS-V #8 decision), LLM tagging with owner key.
- **Boundaries.** `packages/orchestrator/**`, `packages/bridge/**` (WS-Runner) · `catalog/**` (WS-Catalog-Content) · `server/catalog/defhash.py`, poisoning scan (WS-Catalog) · `packages/embedder/**` (WS-Search).
- **Interfaces.** Orchestrator HTTP: `POST /installs {catalog_id, version}`, `POST /runners {catalog_id, version, env_refs}`, `DELETE /runners/{id}`, `GET /runners`; bridge: Streamable HTTP + bearer; embedder: `POST /embed {texts[]} -> vectors` with 150 ms client budget.
- **Acceptance.** `uv run pytest tests/integration -m m3 -q`: GitHub-like fixture npm MCP installs once, runs read-only, OOM-free under 160 MB; runner cannot reach `169.254.169.254`, `db`, another runner, the host public IP (probe container tests); changed upstream description hides the tool until approved; poisoning fixture quarantined; `make fakevps-e2e` with one runner upstream. Eval: discovery on custom upstream without API key ≥ M1 level.
- **Stubbed.** Deploy images (M7).

## M4 — Content modules

- **Deliverables.** Skills (Skills extension, prompts, `get_skill`), profile module (summary, `self://profile`, `/self:profile`), files store + signed URLs + GC, notes web viewer + textarea editor, owner git remote `/git/notes.git` with pre-receive validation, Telegram (tg-listener process, server-side login relay, FLOOD_WAIT countdown, tools, bot with deep-link approvals, bot-chat deny filter), mail (IMAP/SMTP, presets, drafts via outbox).
- **Boundaries.** `server/modules/{skills,profile}` · `gateway/files.py` + `server/routes/files.py` · `server/modules/notes/viewer`, `server/routes/git.py` · `packages/tglistener/**` + `server/modules/telegram/**` · `server/modules/mail/**`.
- **Interfaces.** `ProfileSource` real impl; `FileStore.put(bytes|stream, mime) -> FileRef`, `.signed_url(id, ttl)`; tg-listener internal HTTP `POST /login/{start,code,password}`, `GET /chats`, `POST /history`, `POST /send` (called only by worker executing approved drafts).
- **Acceptance.** `uv run pytest tests/integration -m m4 -q` with Telegram mocked at MTProto layer (Telethon test DC where possible) and GreenMail IMAP/SMTP container; bot-chat id absent from all tg tool results; Obsidian Git plugin flow simulated with plain `git clone/push`; eval profile + skills scenarios ≥ 80% on Claude Code and Codex.
- **Stubbed.** None of M4's own scope.

## M5 — Installer (macOS + Windows)

- **Deliverables.** `selfmcp_installer` full: `cli.py` (`start`, `status --wait`, `resume`, `rollback-clients`, `restore` placeholder), `daemon.py`, wizard (ARCH §13.2–13.3), provisioning hardened (all of ARCH §13.4 incl. laptop port probe, LE staging-first, hostname chain, IP-cert fallback), scanners + path tables (macOS + Windows), filter + redaction map + precision gate, OCR lazy extra, upload, installer-agent tagging step, gated cleanup with Recycle Bin checks, client rewrite in add→login→verify→remove order, recovery kit PDF; PyPI trusted publishing workflow; README "For AI agents" with three shell blocks.
- **Boundaries.** `installer/{daemon,cli}.py` (WS-Flow) · `installer/wizard/**` (WS-Wizard) · `installer/{ssh,provision}/**` (WS-Provision, continues WS7) · `installer/{scan,paths}/**` (WS-Scan) · `installer/{filter,redaction}/**` (WS-Filter) · `installer/{migrate,clients}/**` (WS-Migrate) · `installer/trash/**` (WS-Trash) · `tests/fixtures/home/**` (WS-Fixtures).
- **Interfaces.** `InstallState` (pydantic, versioned; local + server copies); phase protocol `Phase.check(state) -> bool`, `Phase.run(state, ui) -> state`; `ui` = wizard bridge (`ask(form) -> answers`, `progress(line)`, `needs_user(msg)`); scanner output `Finding(kind, source_path, os, payload, sensitivity)`; filter `Redaction(path, offset, original, vault_ref)`.
- **Acceptance.**
  - `uv run pytest packages/installer -q` on ubuntu, **macos-latest and windows-latest** (Windows: real Recycle Bin trash tests, ACL tests, long paths, OneDrive layout fixture).
  - `make e2e-install FIXTURE=macos` and `make e2e-install FIXTURE=windows` (Linux CI, fakevps): migration equals `expected.yaml`; filter precision ≥ 0.9, recall ≥ 0.95; transcript `.jsonl` not uploaded; project `.mcp.json` untouched; cleanup disabled until hash + backup + client verification; password SSH rejected.
  - Nightly `windows-native-e2e` workflow: `windows-latest` → throwaway cloud VM → real installer → MCP smoke → VM destroyed.
  - Manual gate: Windows 11 x64 with Claude Code (Git Bash) and Codex (PowerShell sandbox approval), macOS with both — install from the one line, record in `docs/decisions/`.
- Local mode: `selfmcp-install start --local` (Docker Desktop preflight on macOS and Windows 11/WSL2, compose `local` profile, client rewrite to `http://127.0.0.1:<port>/mcp` with a static token); `make e2e-install-local` on Linux CI + manual macOS/Windows.
- **Stubbed.** `restore`, export/import (M6).

## M6 — Updates, backups, export/import, statistics

- **Deliverables.** Release pipeline (`release.json` with `seq`, `expires_at`, digests; offline minisign signing step; SLSA provenance; GHCR mirroring of third-party images); `packages/updater` (72 h lag, hold, maintenance mode, expand-only migration check, health gate incl. OAuth refresh, rollback without DB restore, no self-update); restic backups + `restic check`; `selfmcp-install restore`; `selfmcp export` / `selfmcp import` (ARCH §14.3); statistics payload + `packages/telemetry-relay` + `docs/TELEMETRY.md`; panel update/backup screens.
- **Acceptance.** `make e2e-update` (fakevps: good update applies; bad update rolls back with no lost writes and clients stay logged in; downgrade and expired metadata rejected); `make e2e-restore` (backup → destroy fakevps → restore to fresh fakevps → vault unlocks with password and with recovery phrase → notes/history intact); `make e2e-export-import` (Local → Cloud fakevps and back: notes history, vault unlock, client configs re-issued for the new URL); statistics payload snapshot test (no ids beyond daily random, buckets only); nothing sent before wizard choice.

## M7 — Spaces and guest share links

- **Deliverables.** `server/modules/spaces` (spaces, items, share links with per-type perms, expiry, revoke, digest), `server/guest_front` (capability-URL MCP endpoint `/s/<token>`, fixed compact tool surface, guest instructions with the installer line), guest login (resource-bound OAuth with email magic link via the SelfMCP system mail account), shared thread (`space_message`, mentions, tasks; owner tools `space_*`), provenance wrapping of guest-authored content, panel Share screen with copyable mini-prompts for Claude Code / Codex / claude.ai, log stripping of link tokens. **First task: a security critique of ARCH §15A** (`docs/critique-guest.md`) and its resolution before code.
- **Boundaries.** `server/modules/spaces/**` (WS-Spaces) · `server/guest_front/**` (WS-GuestFront) · `server/auth/guest.py` (WS-Auth) · `server/panel/routes/share.py` (WS-Panel).
- **Interfaces.** `Principal(kind="guest", space_id, link_id)`; `SpaceService.scope_for(principal) -> SpaceScope` used by notes, files, dispatcher and vault slot resolution to filter; `Thread.post(space_id, author, text)`, `Thread.read(space_id, since)`.
- **Acceptance.** `make e2e-guest`: owner shares a space (notes read/write, thread, one tool, one use-only secret) → a second Claude Code profile adds the mini-prompt → guest reads/writes only space notes (commit authored `guest:`), posts in thread, calls the allowed tool with the secret injected but never visible, a send-effect tool creates an owner draft that the guest cannot approve; revoke → next call 401/404 within 1 s; link token absent from all logs; owner's AI reading guest notes gets `provenance: guest:*`. Eval: guest scenarios (space overview uptake, no out-of-scope access) on Claude Code and Codex.
- **Stubbed.** Conversion to federation (M8).

## M8 — Federation and deploy

- **Deliverables.** Guest→federation conversion via `/s/<token>/upgrade` (ARCH §15A.5); `server/modules/fed` (identity, invite with proof, accept, **owner approval of peer**, RFC 9421 signing, op log, `/data/fed/<group>` store + separate index + provenance wrapping, delegated read tools off by default with allow-lists/quotas/digest, GK rotation); `server/modules/deploy` + `deploy-base` images (static/python/node), separate hostnames, cap 3.
- **Acceptance.** `make e2e-fed` (two fakevps instances): invite → accept → approve → notes + vault item sync; guest link upgraded to a federated group keeps history; unapproved peer receives nothing; path traversal ops rejected; removed member stops receiving; delegated call respects allow-list and quota; writes to shared items require approval. `make e2e-deploy`: static site served on its own host, not under panel host; deploy without approval impossible.

## Alpha gate

```
uv run selfmcp-eval run --suite alpha --client all --runs 5 --fail-under tests/eval/thresholds.alpha.yaml
make e2e-install FIXTURE=macos && make e2e-install FIXTURE=windows && make e2e-install-local && make e2e-update && make e2e-restore && make e2e-export-import && make e2e-guest && make e2e-fed
```
+ nightly Windows-native e2e green 7 days in a row + manual matrix (macOS, Windows 11) × (Claude Code, claude.ai web + mobile, Codex) on a rented test VPS with real LE.

## Status

| Item | State |
|---|---|
| ARCHITECTURE v2 + critique decisions | done (2026-12-02) |
| M1 | **partial** — all code workstreams integrated and green locally (2026-12-03, ADR 0016); exit blocked on CI, real-model eval runs and WS-V |
| M1 · WS0 Foundation | done locally: ruff, mypy (151 files), `db upgrade`/`db check`, licence gate. CI matrix (ubuntu/macos/windows) written but never run: nothing pushed yet |
| M1 · WS1 MCP front | done: unit suite + `tests/integration -m "m1 and front"` on the real gateway, outbox, call log and Postgres catalog (ADR 0013). Real Claude Code/Codex connection not yet tried (WS-V) |
| M1 · WS2 Auth | done against synthetic flows (ADR 0007, 0012); read-only preset now enforced by the dispatcher (ADR 0016). Partial: replayed flows of real clients wait for WS-V item 4 |
| M1 · WS3 Catalog + tiering | done: golden pins, injection fuzz, RU "видео" → Veo trap, search p95 < 50 ms (`-m perf`). `catalog/synonyms.yaml` has 1,465 pairs. Search is an in-process index, not Postgres FTS (ADR 0013) |
| M1 · WS4 Gateway | done: unit + `tests/integration -m "m1 and gateway"` incl. `slow(40)` job, drafts via CLI approve, secret deny-by-default, legacy-era upstream (ADR 0008, 0014) |
| M1 · WS5 Notes | done: `packages/server/tests/notes` (ADR 0006, 0010) |
| M1 · WS6 Call log | done: 10k-call load, planted-value DB scan, eval exclusion (ADR 0008, 0014) |
| M1 · WS7 Fake VPS + deploy | done on a dev Mac (Docker Desktop, 8 GB VM): `make fakevps-e2e` 7/7 incl. idempotent re-run, fake VPS 886 MiB of its 2 GiB cap; `make local-up && make local-smoke` 6/6 (ADR 0011, 0015). Not yet run on Linux CI or Windows 11 Docker Desktop |
| M1 · WS8 Eval harness | partial: `uv run pytest packages/eval` green, 15 M1 scenarios validate. **Not run**: `selfmcp-eval run` with real Claude Code and Codex (needs real model runs on the owner's accounts; Codex CLI not installed on the dev machine), so the M1 thresholds are unproven (A3, A4, A5) |
| M1 · WS-V Verification spike | **blocked**: no decision records yet. Needs real clients, a rented throwaway VPS and real certificates (A1 real clients, A2, A6, A8, A9) |
| M1 · manual exit | not done: OAuth connection of Claude Code, Codex and claude.ai to a WS-V VPS |
