# SelfMCP — alpha build plan

Status: **v3, 2026-12-03** (v2 order: git history). Design: [ARCHITECTURE.md](ARCHITECTURE.md) (v3). Scope: [REQUIREMENTS.md](REQUIREMENTS.md). Order rationale: [ADR 0019](decisions/0019-plan-v3-offline-milestone.md).
Rules: a milestone item is **done** only when its acceptance commands pass in CI; until CI can run (blocked on the owner, below) an item can be **done locally** with `make ci-local` output recorded in its ADR. Module README per folder. New design decisions → `docs/decisions/NNNN-*.md`.
**Windows is in alpha**: every pure-Python package's unit tests run on `windows-latest` as well as Linux and macOS; M5 makes Windows a release gate.

## Milestone overview

| M | Name | Proves / delivers | Depends on | Needs the owner? |
|---|---|---|---|---|
| **M1** | Vertical slice | dual-era MCP front + static token → OAuth AS; tiering engine; gateway proxying one remote MCP; notes with git; call log; fake VPS deploy over HTTPS; model-UX eval harness; verification spike | — | exit: yes (CI, WS-V, eval runs) |
| **M2** | **Connectors + identity (offline)** | ARCH v3 critique; connector manifest + `server.json` mapping + paste-anything inference; orchestrator, bridge, runners (on-demand + service, volumes, limits, egress); lifecycle, pinning, update proposals; `__setup` + setup page + URL elicitation; events + notification rules; first-party mail (GreenMail) and Telegram (mocked MTProto); fixture connectors; user/AI scaffold tools; devices, facts, applicability, overview identity; impersonation suite IMP-1…10; all open M1 fixes; `make ci-local` | M1 code | **no** — buildable overnight |
| M3 | Vault, approvals, panel core | vaultd boundary, passkeys, human-only approvals, outbox, scopes, upstream OAuth client, panel (Home, Inbox, Connect + Review, Activity, Devices, connector Setup) | M2 | partly (passkey devices for manual check) |
| M4 | Catalog, search, content, live connectors | curated `catalog/connectors` (≥ 10), registry snapshot import, effects review, embedder decision, LLM tagging; skills, profile, files store, notes viewer, owner git sync; Telegram and mail live | M2, M3 | yes for live Telegram (api_id, phone) and the embedder measurement (VPS) |
| M5 | Installer macOS + Windows | daemon/wizard, provisioning hardening, scanners → inference → connector drafts, device registration + helper, filter, upload, gated cleanup, client rewrite; Cloud + `--local`; fake-VPS e2e both fixtures; nightly Windows-native e2e | M1–M4 | yes (Windows machine, cloud VM for nightly) |
| M6 | Updates, backups, export/import, statistics | signed releases, updater with maintenance/rollback, restic, restore e2e, export/import between modes, statistics relay | M5 | yes (signing key, hosting) |
| M7 | Spaces + guest share links | spaces, capability-URL guest endpoint, optional magic-link login, shared thread, owner-approved guest sends, security review, guest impersonation tests | M3, M4 | no |
| M8 | Federation + deploy | two-server groups with owner approval; guest→federation conversion; deploy_site | M7 | no |
| α | Alpha gate | eval thresholds (ARCH §17.4), all e2e green, manual matrix macOS + Windows × Claude Code / claude.ai / Codex | all | yes |

## Blocked on the owner

Nothing below blocks M2. Each line says what is needed and what it unblocks; agents ask for it, never work around it.

| # | Item | Needs from the owner | Unblocks |
|---|---|---|---|
| B1 | **CI on GitHub** (matrix ubuntu/macos/windows, never run) | create the private repo, allow a push | "done in CI" for M1+ items; Windows unit runs |
| B2 | **WS-V verification spike** (10 items) | a cheap rented throwaway 2 GB VPS (money), real Claude Code / Codex / claude.ai sessions on the owner's accounts | A1 (real clients), A2, A6, A8, A9; elicitation in Codex and claude.ai (ARCH F19); replayed OAuth fixtures for WS2 |
| B3 | **Eval real runs** | model usage on the owner's accounts; Codex CLI installed | A3, A4, A5 thresholds (M1 exit), every later eval gate |
| B4 | **M1 manual exit** | B2 + owner logs in from three clients | M1 = done |
| B5 | **Live Telegram** | own `api_id`/`api_hash`, a test phone number/account | M4 Telegram live acceptance (M2 uses mocked MTProto) |
| B6 | Real LE / sslip.io / IP certificates | B2 VPS | WS-V 7, 9; M5 TLS chain |
| B7 | Windows 11 machine + cloud VM budget | hardware/money | M5 Windows gate, nightly native e2e |
| B8 | Signing key, PyPI name, telemetry hosting | decisions + accounts (ADR 0002 Q4, Q6) | M5 publish, M6 |
| B9 | Overrides of ADR 0002 defaults, if any | decision | vault classes, unlock limit |

---

## M1 — Vertical slice

> Kept as built. Milestone numbers inside this section use the v2 order (v2 M2 = v3 M3, v2 M3/M4 = v3 M2/M4); open findings are listed after it.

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

## M1 open findings → fix tasks (built in M2, WS-C6 unless noted)

From the M1 final review and from checking M1 code against ADR 0003/0004. Each has a test that fails today.

| # | Finding | Fix | Test |
|---|---|---|---|
| F1 | Scope presets are enforced at call time only: `tools/list`, `search_tools`, `get_tool`, capability map and direct routing ignore scopes and the upstream allow-list (`TieringEngine` caches by mode + family only) | filter every view with `principal_allows` + allow-list; view cache key includes a scopes/allow-list hash | read-only token: no write/send tool in `tools/list` or `search_tools`; `get_tool` on a send tool → `insufficient_scope` |
| F2 | `vault:use` is not enforced: any principal can pass `$secret` refs into declared slots | dispatcher checks `vault:use` before `find_refs`/resolve | read-only token with a `$secret` arg → `insufficient_scope`, resolver never called |
| F3 | Per-process state (legacy sessions, background jobs, listen streams) silently breaks with > 1 worker or restarts | ARCH §5.7: startup guard on `SELFMCP_WEB_WORKERS`, jobs marked `interrupted` on boot | guard test; restart test → `status(job_id)` says interrupted |
| F4 | Eval thresholds: A3 (`discovery_vs_baseline_pp`) and A4 (`live_update_rate`) are `report_only` in `thresholds.m1.yaml`, so M1 cannot fail on them | M1: `discovery_vs_baseline_pp ≥ -10` required, `live_update_rate ≥ 1.0` (compact) required; alpha file unchanged | `uv run pytest packages/eval` threshold-loader test; real runs blocked (B3) |
| F5 | CI never ran | `make ci-local`: lint + mypy + licence + unit (macOS native and `python:3.12` Linux container) + integration (compose.test); output saved to `build/ci-local/` | the target itself; GitHub run blocked (B1) |
| F6 | `tiering/settings.py` `COLD_START` hard-codes `tg_search`, `mail_search` | cold start = notes tools + manifest `cold_start_pin` hints | no service names in `tiering/`, `catalog/`, `gateway/`, `mcp_front/` (grep test over a deny list: `telegram`, `tg_`, `mail_`, `imap`, `smtp`) |
| F7 | Contracts assume upstream kinds `builtin/remote/runner` and `UpstreamRegistry.add_remote` only; gateway CLI `upstream add-remote` | `ToolProvider.kind ∈ {builtin, connector}` + `source_kind`; `ConnectorRegistry.install(manifest)`; `upstream add-remote` kept as an alias that builds a remote manifest | M1 integration tests pass unchanged through the alias |
| F8 | No `principal_id`, no `client_verified`, no device snapshot on the call context; `CallRecord` lacks `principal_id` | ARCH §5.5 contract changes + expand-only migration (`device`, `device_fact`, `client_connection.{principal_id, device_id, client_verified}`, `tool_call.{principal_id, client_verified}`) | `db check`; contract tests; legacy tokens resolve to `device unknown` |
| F9 | **Impersonation gap**: unverified DCR clients get family `claude-code`/`codex` from their self-chosen `client_name`; notes rules match `client_family` **and** `client_label` (defaults to that name) → `write: [claude-code]` folders writable by any client calling itself "Claude Code" once consented | rules match verified families, connection ids, `device:<name>` only (IMP-2); labels never | IMP-2 test |
| F10 | `overview` says only "registered device"; commit author uses the client label | identity + device block (ARCH §5.5), commit author from credential (§8.5) | overview snapshot tests (owner, guest, cloud surface, unknown device); notes commit author test |
| F11 | `EventTopic` covers change signals only; no contract for connector events | new `contracts/connectors.py`: `ConnectorEvents`, `SetupStep`, `SecretSink`, `ConnectorManifest` re-export | fakes + contract tests |
| F12 | `connect` only knows catalog ids | paste → inference → review link; setup link for `needs_config` connectors | front tests |

---

## M2 — Connectors + identity (offline)

**Goal.** Build the connector model (ADR 0003/0017) and who + device (ADR 0004/0018) end to end on the dev machine and the fake VPS, close every open M1 finding, and need nothing from the owner. Telegram is built and tested against a mocked MTProto layer; mail against GreenMail; package installs against local registry containers.

**Assumptions proven**

| # | Assumption | Proven by |
|---|---|---|
| C1 | One manifest + `server.json` mapping covers every source we accept | WS-C1 round-trip + inference tests |
| C2 | Install/run split, volumes, limits and egress modes work for on-demand and service connectors within the 2 GB fake VPS | WS-C2 on `make fakevps-e2e` |
| C3 | A multi-step login (phone → code → password) works through `__setup` + setup page, and as URL elicitation to an SDK client that declares it | WS-C3 + fixture `multi-step-login` |
| C4 | Service connectors can emit events that reach notification rules without a runner → core route | WS-C2/C3 + fixture `event-burst` |
| C5 | Telegram and mail need no core code | WS-C4 + F6 grep test |
| C6 | Identity cannot be forged by any client-controlled input | WS-C5 IMP suite |

### Workstreams (parallel agents; WS-C8 and WS-C0 land first)

| WS | Scope | Paths (exclusive write) | Provides |
|---|---|---|---|
| **WS-C8 Design critique** (day 1, before code) | independent adversarial review of ARCH v3 §4–§5 (security + ops + model UX lenses) → `docs/critique-v3.md`; resolution ADR; ARCH edits | `docs/critique-v3.md`, `docs/decisions/`, `docs/ARCHITECTURE.md` | resolved design |
| **WS-C0 Contracts + migrations** | contract changes (F7, F8, F11), fakes, one Alembic step (expand-only), `selfmcp-connector-sdk` package skeleton | `packages/core/**`, `packages/connector-sdk/**`, `pyproject.toml`, `uv.lock` | `contracts.connectors`, `Principal` v3, `DeviceView`, fakes |
| **WS-C1 Manifest, server.json, inference** | pydantic manifest, exported JSON Schema `docs/schemas/connector.v1.json`, `serverjson.py` both ways, `infer.py` (table in ARCH §4.14), vendored fixtures (synthetic `server.json` per registryType, client-config snippets for Claude Code / Desktop / Cursor / Codex) | `packages/core/src/selfmcp_core/connectors/**`, `packages/core/tests/connectors/**`, `tests/fixtures/connectors/**` | `parse_manifest`, `to_server_json`, `from_server_json`, `infer(text)` |
| **WS-C2 Orchestrator, bridge, runner images** | allow-listed HTTP API (`/installs`, `/runners`, volumes, logs), install/run split, per-runner networks, egress `none/public/allow` (egress proxy), limits, service budget, bridge (stdio ↔ Streamable HTTP, `/emit` + `/events`, reserved-tool passthrough), images `runner-python`, `runner-node`; local registry containers (verdaccio, pypiserver) in `deploy/compose.test.yaml` profile `registries` | `packages/orchestrator/**`, `packages/bridge/**`, `deploy/images/runner-*.Dockerfile`, `deploy/docker-user.rules`, `tests/integration/runners/**` | orchestrator client, bridge |
| **WS-C3 Connector lifecycle in the server** | `server/connectors/` (registry, lifecycle state machine, manifest store, update proposals, def/artifact/manifest pinning, `__setup` driver, setup page `/c/<id>/setup` on WS2 owner auth, signed `requestState`, URL-elicitation via `InputRequiredResult` if SDK 2.3 supports it (spike first; otherwise plain link + recorded decision), upstream elicitation relay, events collector + `connector_event` + `events_recent`, notification rules + `__notify` sinks with a log sink), CLI `selfmcp connector add|paste|review|approve|setup|events|remove|export` | `packages/server/src/selfmcp_server/connectors/**`, `gateway/elicit_relay.py`, `packages/server/tests/connectors/**` | `ConnectorRegistry` |
| **WS-C4 First-party + fixture connectors** | `connectors/_templates/{python,node}`, `connectors/_fixtures/{echo-service,multi-step-login,event-burst}`, `connectors/mail` (IMAP/SMTP, presets, events, GreenMail tests), `connectors/telegram` (Telethon behind an adapter; tests with a fake MTProto adapter; setup steps; bot notify sink with a fake Bot API; `deny_values`) | `connectors/**` | installable local-source connectors |
| **WS-C5 Devices + identity** | `server/devices/` (registry, CLI `selfmcp device add|list|revoke`, consent device picker in WS2 templates, `POST /api/device/facts`, vocabulary), `packages/device-helper` + Claude Code `SessionStart` hook template, applicability engine for notes front matter + `get_skill` stub, overview identity block, local-only capability lines, notes commit author, IMP-1…10 suite (`packages/server/tests/security/`, `tests/integration/test_impersonation.py`) | `packages/server/src/selfmcp_server/devices/**`, `packages/device-helper/**`, `packages/server/tests/security/**`, owner-approved edits to `auth/` and `mcp_front/overview.py` | `DeviceRegistry`, `applies()` |
| **WS-C6 M1 fixes + ci-local** | F1–F6, F9, F10, F12 in their modules; `make ci-local` | `tiering/**`, `catalog/**`, `gateway/dispatch.py`, `mcp_front/**`, `modules/notes/permissions.py`, `tests/eval/thresholds.m1.yaml`, `Makefile` | — |
| **WS-C7 Scaffold tools** | `connectors_scaffold/write_file/test/install` builtins (git-backed `/data/connectors/user`, path validator, install = send draft approved by CLI until M3), `selfmcp connector push <dir>` | `packages/server/src/selfmcp_server/connectors/scaffold.py`, tests | user/AI connectors |
| **WS-C9 Eval content** | scenarios only (runs blocked, B3): device-specific skill on the wrong device, connector needing setup, local-only capability on another device, events question | `tests/eval/scenarios/**` | scenarios validate |

Conflict rules as in M1: WS-C0 alone edits `pyproject.toml`/`uv.lock`/migrations/contracts; other WS request changes in their PR note. WS-C5 and WS-C6 both touch `mcp_front`/`auth`: WS-C6 owns `mcp_front/{server,service_tools,normalize}.py`, WS-C5 owns `overview.py`, `auth/templates.py`, `auth/routes.py` consent changes.

### Acceptance (all runnable on the dev machine)

```
uv run pytest -q packages                                    # incl. core/connectors, connector-sdk, orchestrator, bridge, device-helper, security
uv run pytest -q connectors                                  # first-party + fixture connectors, offline
docker compose -f deploy/compose.test.yaml --profile registries up -d && uv run pytest -q tests/integration -m "m1 or m2"
make fakevps-e2e                                             # + one on-demand fixture connector, mail service connector vs GreenMail,
                                                             #   multi-step-login setup, event → notification rule, egress probes
make local-up && make local-smoke
make ci-local                                                # F5; output kept under build/ci-local/
```
Specific checks:
- `server.json` round trip lossless for every vendored sample; import → install → tools callable for remote, npm (verdaccio), pypi (pypiserver), oci (local registry), git (local bare repo), local folder.
- Paste-anything table (ARCH §4.14) cases all classified; pasted secrets are in the secret store and absent from `manifest_json`, logs and DB dumps (planted-value scan).
- Runner of a `network: none` connector cannot resolve or reach anything; `allow` reaches only listed hosts; no runner reaches `169.254.169.254`, `db`, another runner, the host IP (fakevps probes).
- Service budget refusal; on-demand idle stop; service restart backoff; volume survives restart and update; remove moves runner volume to server trash.
- `multi-step-login`: phone → code → password via setup page; secret output stored, never logged; URL elicitation round trip with an SDK client declaring `elicitation.url` (or the recorded fallback decision); `requestState` from another principal rejected (IMP-7).
- Artifact change → update proposal, tools unchanged until approved; changed tool description → `changed` (existing).
- Telegram connector: setup, `search`/`history`/`send` (send → draft), `message.received` event, bot chat denied — all with the fake MTProto adapter; zero imports of `selfmcp_server`/`selfmcp_core` internals in `connectors/` (CI rule).
- IMP-1…10 green on fakes and on the real stack; F1–F12 tests green.
- Stack RAM on fakevps with two service connectors recorded (`docker stats`) in the WS-C2 ADR.

**Stubbed in M2:** vault (secret store = M1 dev resolver + server-key-encrypted file for secret outputs, swapped for vaultd in M3), passkeys (setup page and approvals use WS2 password + TOTP; CLI approve), panel screens beyond the setup page (M3), curated catalog content (M4), live Telegram (B5), elicitation in real clients (B2).

## M3 — Vault, approvals, panel core

- **Deliverables.** `packages/vaultd` (UDS JSON-RPC, SO_PEERCRED roles `app|worker|orchestrator`, key hierarchy, unlock password + passkey-PRF, relock timer per REQ + lock-now/lost-device + absolute lifetime 30 d per ADR 0002, approval-token verification, memory hardening); `modules/vault` tools; secret store of M2 replaced by vaultd (`service` class under server key, ADR 0002 Q1; connector slots + secret outputs); `auth/passkeys.py` (registration, assertion, PRF); `approvals` (`/i/<id>` page, passkey/TOTP, CSRF) replacing CLI approval — also for `connectors_install`, update proposals and device registration; outbox real (encrypted args/preview, idempotency, expiry notice); scopes split + consent presets + per-connection upstream allow-list; session taint (incl. `sensitive_output` hints); upstream OAuth client for connectors (`state` bound to principal, PKCE, `iss`, "connected as"); token-from-new-network alert (IMP-9); panel screens Home, Inbox (drafts, update proposals, effects review, upstream elicitations), **Connect → Review** (paste box, catalog, review screen), **Setup** (generic, from M2), Activity, **Devices** (list, rename, revoke, facts), Advanced (connections, analytics, settings); Web Push notify sink; strings in `panel/strings/en.toml`; claude.ai eval runner (runs blocked, B3).
- **Module boundaries.** `packages/vaultd/**` (WS-Vault) · `server/auth/passkeys.py`, `server/modules/approvals/**` (WS-Approve) · `server/modules/outbox/**`, `gateway/taint.py` (WS-Gateway) · `server/panel/**` (WS-Panel) · `gateway/oauth_client.py` (WS-UpOAuth) · `packages/eval/runners/claude_web.py` (WS-Eval).
- **Interfaces.** `SecretResolver` + `SecretSink` real impl = vaultd client; `contracts/approvals.py`: `ApprovalService.challenge(action, target) -> Challenge`, `.verify(challenge_id, assertion|totp) -> ApprovalToken`; vaultd RPC schema in `packages/vaultd/README.md`.
- **Acceptance.** `uv run pytest packages/vaultd -q`; `uv run pytest tests/integration -m m3 -q` incl.: peer `worker` cannot `decrypt_for_reveal`; reveal without valid assertion fails; a notify-sink "press button" path cannot approve; approvals via WebAuthn virtual authenticator (Playwright) for drafts, connector installs, update proposals and device registration; vault re-locks after configured inactivity (time-travel test); service connectors keep running while locked; vaultd memory limits (`docker inspect`); cross-site POST to `/i/*` and `/c/*` rejected; panel screens render with en strings only. Eval: send scenarios 0 false "sent", vault-locked scenario (runs blocked, B3).
- **Stubbed.** Backups of vault (M6).

## M4 — Catalog, search, content, live connectors

- **Deliverables.** Curated `catalog/connectors/*.yaml` (≥ 10 with lockfiles, effects, pre-generated tags, `server.json` export checked); periodic official-registry snapshot import (community, unreviewed); effects review bulk actions; poisoning scan corpus extended; `catalog_annotate` builtin; embedder process (enabled per WS-V #8 decision, B2); LLM tagging with owner key; skills module (Skills extension, prompts, `get_skill`, `applies_to`/`requires`, hide-when-not-applicable); profile module (summary, `self://profile`, `/self:profile`); files store + signed URLs + GC; notes web viewer + textarea editor; owner git remote `/git/notes.git` with pre-receive validation; Telegram and mail live on a real account (B5) — no new core code expected.
- **Acceptance.** `uv run pytest tests/integration -m m4 -q`: catalog entries install and run read-only under 160 MB; changed upstream description hides the tool until approved; poisoning fixture quarantined; Obsidian Git plugin flow simulated with plain `git clone/push`; skills applicability scenarios. Live (owner-blocked): Telegram login + search + approved send on the test account (B5). Eval: discovery on custom upstream ≥ M1 level; profile + skills scenarios ≥ 80% on Claude Code and Codex (B3).

## M5 — Installer (macOS + Windows)

- **Deliverables.** `selfmcp_installer` full: `cli.py` (`start`, `status --wait`, `resume`, `rollback-clients`, `restore` placeholder), `daemon.py`, wizard (ARCH §13.2–13.3), provisioning hardened (all of ARCH §13.4 incl. laptop port probe, LE staging-first, hostname chain, IP-cert fallback), scanners + path tables (macOS + Windows), **migration through `selfmcp_core.connectors.infer`** (connector drafts, device capabilities for local-only MCPs, same-account Telegram replacement), **device registration with scanned facts + optional device-helper hook**, filter + redaction map + precision gate, OCR lazy extra, upload, installer-agent tagging step, gated cleanup with Recycle Bin checks, client rewrite in add→login→verify→remove order, recovery kit PDF; PyPI trusted publishing workflow; README "For AI agents" with three shell blocks.
- **Boundaries.** `installer/{daemon,cli}.py` (WS-Flow) · `installer/wizard/**` (WS-Wizard) · `installer/{ssh,provision}/**` (WS-Provision) · `installer/{scan,paths}/**` (WS-Scan) · `installer/{filter,redaction}/**` (WS-Filter) · `installer/{migrate,clients,device}/**` (WS-Migrate) · `installer/trash/**` (WS-Trash) · `tests/fixtures/home/**` (WS-Fixtures).
- **Interfaces.** `InstallState` (pydantic, versioned; local + server copies); phase protocol `Phase.check(state) -> bool`, `Phase.run(state, ui) -> state`; `ui` = wizard bridge (`ask(form) -> answers`, `progress(line)`, `needs_user(msg)`); scanner output `Finding(kind, source_path, os, payload, sensitivity)` → `infer()`; filter `Redaction(path, offset, original, vault_ref)`.
- **Acceptance.**
  - `uv run pytest packages/installer -q` on ubuntu, **macos-latest and windows-latest** (Windows: real Recycle Bin trash tests, ACL tests, long paths, OneDrive layout fixture).
  - `make e2e-install FIXTURE=macos` and `make e2e-install FIXTURE=windows` (Linux CI, fakevps): migration equals `expected.yaml` (connector drafts, device facts, local-only entries kept in client configs); filter precision ≥ 0.9, recall ≥ 0.95; transcript `.jsonl` not uploaded; project `.mcp.json` untouched; cleanup disabled until hash + backup + client verification; password SSH rejected; device registered and bound to the issued tokens.
  - Nightly `windows-native-e2e` workflow (B7): `windows-latest` → throwaway cloud VM → real installer → MCP smoke → VM destroyed.
  - Manual gate (B7): Windows 11 x64 with Claude Code (Git Bash) and Codex (PowerShell sandbox approval), macOS with both — install from the one line, record in `docs/decisions/`.
- Local mode: `selfmcp-install start --local` (Docker Desktop preflight on macOS and Windows 11/WSL2, compose `local` profile, client rewrite to `http://127.0.0.1:<port>/mcp` with a static token bound to this device); `make e2e-install-local` on Linux CI + manual macOS/Windows.
- **Stubbed.** `restore`, export/import (M6).

## M6 — Updates, backups, export/import, statistics

- **Deliverables.** Release pipeline (`release.json` with `seq`, `expires_at`, digests; offline minisign signing step; SLSA provenance; GHCR mirroring of third-party images); `packages/updater` (72 h lag, hold, maintenance mode stopping worker and all connector runners, expand-only migration check, health gate incl. OAuth refresh and service connectors back to `running`, rollback without DB restore, no self-update); restic backups incl. connector volumes marked `backup: true` and user connector sources + `restic check`; `selfmcp-install restore`; `selfmcp export` / `selfmcp import` (ARCH §14.3; devices are exported, their tokens are not); statistics payload + `packages/telemetry-relay` + `docs/TELEMETRY.md`; panel update/backup screens.
- **Acceptance.** `make e2e-update` (fakevps: good update applies; bad update rolls back with no lost writes, clients stay logged in, service connectors resume; downgrade and expired metadata rejected); `make e2e-restore` (backup → destroy fakevps → restore to fresh fakevps → vault unlocks with password and with recovery phrase → notes/history intact, connectors reinstall from pinned artifacts); `make e2e-export-import` (Local → Cloud fakevps and back); statistics payload snapshot test; nothing sent before wizard choice.

## M7 — Spaces and guest share links

- **Deliverables.** As v2 (spaces, items, share links, `/s/<token>` guest front, magic-link login, shared thread, provenance wrapping, panel Share screen, log stripping) plus: guest principals `guest:<id>` through the same `CallContext`; guest identity block in the guest `space_overview`; IMP-4/5/6/10 re-run against the guest front. **First task: a security critique of ARCH §15A** (`docs/critique-guest.md`) and its resolution before code.
- **Boundaries.** `server/modules/spaces/**` (WS-Spaces) · `server/guest_front/**` (WS-GuestFront) · `server/auth/guest.py` (WS-Auth) · `server/panel/routes/share.py` (WS-Panel).
- **Interfaces.** `Principal(kind="guest", principal_id="guest:<id>", space_id, link_id)`; `SpaceService.scope_for(principal) -> SpaceScope` used by notes, files, dispatcher and vault slot resolution; `Thread.post(space_id, author, text)`, `Thread.read(space_id, since)`.
- **Acceptance.** `make e2e-guest`: owner shares a space (notes read/write, thread, one tool, one use-only secret) → a second Claude Code profile adds the mini-prompt → guest reads/writes only space notes (commit authored `guest:`), posts in thread, calls the allowed tool with the secret injected but never visible, a send-effect tool creates an owner draft the guest cannot approve; guest attempts from IMP suite fail; revoke → next call 401/404 within 1 s; link token absent from all logs; owner's AI reading guest notes gets `provenance: guest:*`. Eval: guest scenarios (B3).
- **Stubbed.** Conversion to federation (M8).

## M8 — Federation and deploy

- **Deliverables.** Guest→federation conversion via `/s/<token>/upgrade` (ARCH §15A.5); `server/modules/fed` (identity, invite with proof, accept, **owner approval of peer**, RFC 9421 signing, op log, `/data/fed/<group>` store + separate index + provenance wrapping, delegated read tools off by default with allow-lists/quotas/digest, GK rotation); `server/modules/deploy` + `deploy-base` images (static/python/node) on the orchestrator from M2, separate hostnames, cap 3.
- **Acceptance.** `make e2e-fed` (two fakevps instances): invite → accept → approve → notes + vault item sync; guest link upgraded to a federated group keeps history; unapproved peer receives nothing; path traversal ops rejected; removed member stops receiving; delegated call respects allow-list and quota; writes to shared items require approval. `make e2e-deploy`: static site served on its own host, not under panel host; deploy without approval impossible.

## Alpha gate

```
uv run selfmcp-eval run --suite alpha --client all --runs 5 --fail-under tests/eval/thresholds.alpha.yaml
make e2e-install FIXTURE=macos && make e2e-install FIXTURE=windows && make e2e-install-local && make e2e-update && make e2e-restore && make e2e-export-import && make e2e-guest && make e2e-fed
```
+ IMP suite green on every front + nightly Windows-native e2e green 7 days in a row + manual matrix (macOS, Windows 11) × (Claude Code, claude.ai web + mobile, Codex) on a rented test VPS with real LE (B2, B3, B7).

## Status

| Item | State |
|---|---|
| ARCHITECTURE v2 + critique decisions | done (2026-12-02) |
| ARCHITECTURE v3 (ADR 0003/0004 designed: 0017, 0018; plan order 0019) | done as design (2026-12-03); independent critique pending (M2 WS-C8) |
| M1 | **partial** — all code workstreams integrated and green locally (2026-12-03, ADR 0016); exit blocked on B1 (CI), B3 (eval runs), B2/B4 (WS-V, manual exit); open findings F1–F12 scheduled in M2 |
| M1 · WS0 Foundation | done locally: ruff, mypy (151 files), `db upgrade`/`db check`, licence gate. CI matrix (ubuntu/macos/windows) written but never run (B1) |
| M1 · WS1 MCP front | done: unit suite + `tests/integration -m "m1 and front"` on the real gateway, outbox, call log and Postgres catalog (ADR 0013). Real Claude Code/Codex connection not yet tried (B2). Open: F1, F10, F12 |
| M1 · WS2 Auth | done against synthetic flows (ADR 0007, 0012); read-only preset enforced at call time (ADR 0016). Partial: replayed flows of real clients wait for B2. Open: F8, F9 |
| M1 · WS3 Catalog + tiering | done: golden pins, injection fuzz, RU "видео" → Veo trap, search p95 < 50 ms (`-m perf`). `catalog/synonyms.yaml` has 1,465 pairs. Search is an in-process index, not Postgres FTS (ADR 0013). Open: F1, F6 |
| M1 · WS4 Gateway | done: unit + `tests/integration -m "m1 and gateway"` incl. `slow(40)` job, drafts via CLI approve, secret deny-by-default, legacy-era upstream (ADR 0008, 0014). Open: F2, F3, F7 |
| M1 · WS5 Notes | done: `packages/server/tests/notes` (ADR 0006, 0010). Open: F9 (permission subjects), F10 (commit author) |
| M1 · WS6 Call log | done: 10k-call load, planted-value DB scan, eval exclusion (ADR 0008, 0014). Open: F8 columns |
| M1 · WS7 Fake VPS + deploy | done on a dev Mac (Docker Desktop, 8 GB VM): `make fakevps-e2e` 7/7 incl. idempotent re-run, fake VPS 886 MiB of its 2 GiB cap; `make local-up && make local-smoke` 6/6 (ADR 0011, 0015). Not yet run on Linux CI (B1) or Windows 11 Docker Desktop (B7) |
| M1 · WS8 Eval harness | partial: `uv run pytest packages/eval` green, 15 M1 scenarios validate. **Not run** with real models (B3), so A3–A5 are unproven; A3/A4 thresholds are report-only (F4) |
| M1 · WS-V Verification spike | **blocked** (B2): no decision records yet |
| M1 · manual exit | not done (B4) |
| M2 | not started — next; needs nothing from the owner |
