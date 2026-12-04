# SelfMCP — alpha build plan

Status: **v3.1, 2026-12-03** (v2 order: git history). M2 split into M2a/M2b after the v3 critique ([ADR 0020](decisions/0020-critique-v3-resolution.md)). Design: [ARCHITECTURE.md](ARCHITECTURE.md) (v3). Scope: [REQUIREMENTS.md](REQUIREMENTS.md). Order rationale: [ADR 0019](decisions/0019-plan-v3-offline-milestone.md).
Rules: a milestone item is **done** only when its acceptance commands pass in CI; until CI can run (blocked on the owner, below) an item can be **done locally** with `make ci-local` output recorded in its ADR. Module README per folder. New design decisions → `docs/decisions/NNNN-*.md`.
**Windows is in alpha**: every pure-Python package's unit tests run on `windows-latest` as well as Linux and macOS; M5 makes Windows a release gate.

## Milestone overview

| M | Name | Proves / delivers | Depends on | Needs the owner? |
|---|---|---|---|---|
| **M1** | Vertical slice | dual-era MCP front + static token → OAuth AS; tiering engine; gateway proxying one remote MCP; notes with git; call log; fake VPS deploy over HTTPS; model-UX eval harness; verification spike | — | exit: yes (CI, WS-V, eval runs) |
| **M2a** | **Identity + connector core (offline)** | all open M1 fixes + `make ci-local`; devices (not permission subjects), Read-only consent default, applicability, overview identity, IMP-1…10 incl. guest cases on fakes; manifest (instances, auth alternatives, trust from source), `server.json` import, offline inference with closed grammar; orchestrator, Unix-socket bridge (untrusted), runners, egress spec, volumes, limits; lifecycle, pinning, update proposals; framed `__setup` page + URL elicitation (SDK client); events with core caps + instance-bound rules; fixture connectors; mail (GreenMail) | M1 code | **no** — buildable overnight |
| **M2b** | Telegram, notify, relay, export (offline) | Telegram connector (mocked MTProto), opt-in notify sinks with bot one-time-code binding, Inbox-only upstream elicitation relay, `server.json` export | M2a | **no** (real Telethon: B5) |
| M3 | Vault, approvals, panel core | vaultd boundary, passkeys, human-only approvals, outbox, scopes, upstream OAuth client, panel (Home, Inbox, Connect + Review, Activity, Devices, connector Setup) | M2a, M2b | partly (passkey devices for manual check) |
| M4 | Catalog, search, content, live connectors | curated `catalog/connectors` (≥ 10), registry snapshot import, effects review, embedder decision, LLM tagging; skills, profile, files store, notes viewer, owner git sync; AI-scaffold tools, Dockerfile builds, third-party OCI registries, `pnpm dlx`/`bunx`/`pipx` inference; Telegram and mail live | M2b, M3 | yes for live Telegram (api_id, phone) and the embedder measurement (VPS) |
| M5 | Installer macOS + Windows | daemon/wizard, provisioning hardening, scanners → inference → connector drafts, device registration + helper, filter, upload, gated cleanup, client rewrite; Cloud + `--local`; fake-VPS e2e both fixtures; nightly Windows-native e2e | M1–M4 | yes (Windows machine, cloud VM for nightly) |
| M6 | Updates, backups, export/import, statistics | signed releases, updater with maintenance/rollback, restic, restore e2e, export/import between modes, statistics relay | M5 | yes (signing key, hosting) |
| M7 | Spaces + guest share links | spaces, capability-URL guest endpoint, optional magic-link login, shared thread, owner-approved guest sends, security review, guest impersonation tests | M3, M4 | no |
| M8 | Federation + deploy | two-server groups with owner approval; guest→federation conversion; deploy_site | M7 | no |
| α | Alpha gate | eval thresholds (ARCH §17.4), all e2e green, manual matrix macOS + Windows × Claude Code / claude.ai / Codex | all | yes |

## Blocked on the owner

Nothing below blocks M2a or M2b. Each line says what is needed and what it unblocks; agents ask for it, never work around it.

| # | Item | Needs from the owner | Unblocks |
|---|---|---|---|
| B1 | **CI on GitHub** (matrix ubuntu/macos/windows, never run) | create the private repo, allow a push | "done in CI" for M1+ items; Windows unit runs |
| B2 | **WS-V verification spike** (10 items) | a cheap rented throwaway 2 GB VPS (money), real Claude Code / Codex / claude.ai sessions on the owner's accounts | A1 (real clients), A2, A6, A8, A9; elicitation in Codex and claude.ai (ARCH F19); replayed OAuth fixtures for WS2 |
| B3 | **Eval real runs** | model usage on the owner's accounts; Codex CLI installed | A3, A4, A5 thresholds (M1 exit), every later eval gate |
| B4 | **M1 manual exit** | B2 + owner logs in from three clients | M1 = done |
| B5 | **Live Telegram** | own `api_id`/`api_hash`, a test phone number/account | M4 Telegram live acceptance (M2b uses mocked MTProto) |
| B6 | Real LE / sslip.io / IP certificates | B2 VPS | WS-V 7, 9; M5 TLS chain |
| B7 | Windows 11 machine + cloud VM budget | hardware/money | M5 Windows gate, nightly native e2e |
| B8 | Signing key, PyPI name, telemetry hosting | decisions + accounts (ADR 0002 Q4, Q6) | M5 publish, M6 |
| B9 | Overrides of ADR 0002 / ADR 0020 defaults, if any | decision | vault classes, unlock limit, Read-only consent default (ARCH §22 D9) |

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

## M1 open findings → fix tasks (built in M2a, WS-C6 unless noted)

From the M1 final review and from checking M1 code against ADR 0003/0004. Each has a test that fails today.

| # | Finding | Fix | Test |
|---|---|---|---|
| F1 | Scope presets are enforced at call time only: `tools/list`, `search_tools`, `get_tool`, capability map and direct routing ignore scopes and the upstream allow-list (`TieringEngine` caches by mode + family only) | filter every view with `principal_allows` + allow-list; view cache key includes a scopes/allow-list hash | read-only token: no write/send tool in `tools/list` or `search_tools`; `get_tool` on a send tool → `insufficient_scope` |
| F2 | `vault:use` is not enforced: any principal can pass `$secret` refs into declared slots | dispatcher checks `vault:use` before `find_refs`/resolve | read-only token with a `$secret` arg → `insufficient_scope`, resolver never called |
| F3 | Per-process state (legacy sessions, background jobs, listen streams) silently breaks with > 1 worker or restarts | ARCH §5.7: startup guard on `SELFMCP_WEB_WORKERS`, jobs marked `interrupted` on boot | guard test; restart test → `status(job_id)` says interrupted |
| F4 | Eval thresholds: A3 (`discovery_vs_baseline_pp`) and A4 (`live_update_rate`) are `report_only` in `thresholds.m1.yaml`, so M1 cannot fail on them | M1: `discovery_vs_baseline_pp ≥ -10` required, `live_update_rate ≥ 1.0` (compact) required; alpha file unchanged | `uv run pytest packages/eval` threshold-loader test; real runs blocked (B3) |
| F5 | CI never ran | `make ci-local`: lint + mypy + licence + unit (macOS native and `python:3.12` Linux container) + integration (compose.test); output saved to `build/ci-local/` | the target itself; GitHub run blocked (B1) |
| F6 | `tiering/settings.py` `COLD_START` hard-codes `tg_search`, `mail_search` | cold start = notes tools + manifest `cold_start_pin` hints (first_party/curated only, max 2 per instance) | no service names in `tiering/`, `catalog/`, `gateway/`, `mcp_front/`, `selfmcp_core/connectors/`, `selfmcp_server/connectors/`, `packages/installer/src/` (grep test over a deny list: `telegram`, `tg_`, `mail_`, `imap`, `smtp`; ADR 0020 #1) |
| F7 | Contracts assume upstream kinds `builtin/remote/runner` and `UpstreamRegistry.add_remote` only; gateway CLI `upstream add-remote` | `ToolProvider.kind ∈ {builtin, connector}` + `source_kind`; `ConnectorRegistry.install(manifest)`; `upstream add-remote` kept as an alias that builds a remote manifest | M1 integration tests pass unchanged through the alias |
| F8 | No `principal_id`, no `client_verified`, no device snapshot on the call context; `CallRecord` lacks `principal_id` | ARCH §5.5 contract changes + expand-only migration (`device`, `device_fact`, `client_connection.{principal_id, device_id, client_verified}`, `tool_call.{principal_id, client_verified}`) | `db check`; contract tests; legacy tokens resolve to `device unknown` |
| F9 | **Impersonation gap**: unverified DCR clients get family `claude-code`/`codex` from their self-chosen `client_name`; notes rules match `client_family` **and** `client_label` (defaults to that name) → `write: [claude-code]` folders writable by any client calling itself "Claude Code" once consented | rules match verified families and connection ids only (IMP-2; devices are not subjects, ADR 0020 #28); labels never | IMP-2 test |
| F10 | `overview` says only "registered device"; commit author uses the client label | identity + device block (ARCH §5.5), commit author from credential (§8.5) | overview snapshot tests (owner, guest, account surface, unknown device); notes commit author test |
| F11 | `EventTopic` covers change signals only; no contract for connector events | new `contracts/connectors.py`: `ConnectorEvents`, `SetupStep`, `SecretSink`, `ConnectorManifest` re-export | fakes + contract tests |
| F12 | `connect` only knows catalog ids | paste → **offline** inference → review link; setup link for `needs_config` instances (ADR 0020 #12) | front tests; zero outbound requests |

---

## M2a — Identity + connector core (offline)

**Goal.** Build who + device (ADR 0004/0018) and the connector core (ADR 0003/0017) as resolved by the v3 critique (ADR 0020), end to end on the dev machine and the fake VPS; close every open M1 finding; need nothing from the owner. The security-critical parts of ADR 0020 (#2, #10, #11, #12, #13, #17) are each owned by exactly one workstream below and each has a named test. Mail is tested against GreenMail, package installs against local registry containers (images pinned by digest; pulling them needs internet but no owner account).

**Assumptions proven**

| # | Assumption | Proven by |
|---|---|---|
| C1 | One manifest + `server.json` import covers every M2a source (remote, npm, pypi, oci from the local registry, git, local) | WS-C1 round-trip + inference tests |
| C2 | Install/run split, Unix-socket bridge channel, volumes, limits and egress modes work for on-demand and service connectors within the 2 GB fake VPS | WS-C2 on `make fakevps-e2e` |
| C3 | A multi-step login (phone → code → password) works through `__setup` + the framed setup page, and as URL elicitation to the **SDK client** declaring it (real clients: B2) | WS-C3 + fixture `multi-step-login` |
| C4 | Service connectors emit events that reach instance-bound notification rules without a runner → core route, and cannot exhaust storage | WS-C2/C3 + fixture `event-burst` |
| C5 | Mail needs no core code; nothing in core names a service | WS-C4 + extended F6 grep |
| C6 | Identity cannot be forged by any client-controlled input, and a connector cannot claim trust or impersonate core | WS-C5 IMP suite + WS-C1/C3 trust and bridge tests |

### Workstreams (parallel agents; WS-C0 lands first)

| WS | Scope | Paths (exclusive write) | Provides |
|---|---|---|---|
| **WS-C8 Design critique** | done: [critique](archive/critique-v3.md), [ADR 0020](decisions/0020-critique-v3-resolution.md), ARCH v3.1 | — | resolved design |
| **WS-C0 Contracts + migrations** | contract changes (F7, F8, F11) incl. connector vs instance (`connector` + `upstream.connector_id`), `Trust` enum, `notification_rule.upstream_id`, device kinds `computer/account_surface/cloud_session`; fakes (incl. guest `principal(...)`); one Alembic step (expand-only); `selfmcp-connector-sdk` skeleton | `packages/core/src/selfmcp_core/{contracts,db,testing}/**`, `packages/core/tests/contracts/**`, `packages/connector-sdk/**`, `pyproject.toml`, `uv.lock` | `contracts.connectors`, `Principal` v3, `DeviceView`, `Trust`, fakes |
| **WS-C6 M1 fixes + ci-local** | F1–F12 in their modules (F9 without devices, ADR 0020 #28); extended F6 grep; `make ci-local` that prints "Windows: not run (B1/B7)" | `tiering/**`, `catalog/**`, `gateway/dispatch.py`, `mcp_front/{server,service_tools,normalize}.py`, `modules/notes/permissions.py`, `tests/eval/thresholds.m1.yaml`, `tests/static/test_no_service_names.py`, `Makefile` | — |
| **WS-C5 Devices + identity** | `server/devices/` (registry by id, CLI `selfmcp device add|list|revoke`, consent device picker with no default, `account_surface`, `POST /api/device/facts` with exact-scope check), consent changes (Read-only pre-selected, "official app" label, start-it-yourself line, IP country/UA, 10-min expiry, "trust as Codex"), applicability engine + `get_skill` stub, overview identity block incl. account-surface text, local-only capability lines, notes commit author, IMP-1…10 incl. ADR 0020 #33 guest cases on fakes | `packages/server/src/selfmcp_server/devices/**`, `auth/{templates.py,routes.py}` consent parts, `mcp_front/overview.py`, `packages/server/tests/security/**`, `tests/integration/test_impersonation.py` | `DeviceRegistry`, `applies()` |
| **WS-C1 Manifest, trust, import, inference** | pydantic manifest (instances, auth alternatives, `help_hosts`, `supersedes`, no trust keys), `docs/schemas/connector.v1.json`, `trust.py` (derive from source + release digest list), hint gating, `serverjson.py` **import** only, `infer.py` offline with closed grammar, docker option allow-list, value-based secret detection, channel-aware secret handling (model channel → drop), `supersedes` matching; vendored fixtures | `packages/core/src/selfmcp_core/connectors/**`, `packages/core/tests/connectors/**`, `tests/fixtures/connectors/**` | `parse_manifest`, `derive_trust`, `from_server_json`, `infer(text, channel)` |
| **WS-C2 Orchestrator, bridge, runners** | allow-listed HTTP API (`/installs`, `/runners`, volumes, logs), install/run split (npm/pypi with `--ignore-scripts` unless approved, oci from local registry, git, local; **no Dockerfile builds**), per-runner networks, egress `none` / `allow` (no DNS, CIDR rules, egress proxy with `{config.x}` hosts) / `public`, Unix-socket bridge via volume `subpath`, per-instance stop-before-start lock, `HOME` tmpfs, limits, service budget, log scrubbing hook; bridge as uid 10002 parent; images `runner-python`, `runner-node`, `egress-proxy`; registries profile in `deploy/compose.test.yaml`; bridge RSS measured | `packages/orchestrator/**`, `packages/bridge/**`, `packages/egress-proxy/**`, `deploy/images/runner-*.Dockerfile`, `deploy/images/egress-proxy.Dockerfile`, `deploy/docker-user.rules`, `deploy/compose.test.yaml` (registries profile), `tests/integration/runners/**` | orchestrator client, bridge |
| **WS-C3 Connector lifecycle in the server** | `server/connectors/`: registry, instances, state machine, manifest/artifact/def pinning, update proposals, review backend with owner-session network probes (CLI `selfmcp connector paste|review|approve`), `__setup` driver, framed setup page `/c/<instance>/setup` (block list, `help_hosts`, sensitive steps only for `interactive`, scrubber registration), signed `requestState`, URL elicitation via `InputRequiredResult` (SDK spike first; else plain link + recorded decision), app-side re-validation of everything from the bridge, output-slot policy (fresh items only), events collector with core caps, `connector_event`, `events_recent`, instance-bound notification rules with core templates and a log sink, `connect` quotas, install queue | `packages/server/src/selfmcp_server/connectors/**`, `packages/server/tests/connectors/**` | `ConnectorRegistry` |
| **WS-C4 Fixture + mail connectors** | `connectors/_templates/{python,node}`; `connectors/_fixtures/{echo-service, multi-step-login, event-burst, hostile-bridge, phishing-setup, claims-first-party, needs-home-dir, postinstall-pkg}`; `connectors/mail` (`instances: multiple`, presets, `api_key` path, `{config.imap_host}` egress, events, GreenMail tests; OAuth alternative declared, flow in M3) | `connectors/**` | installable local-source connectors |
| **WS-C9 Eval content** | scenarios only (runs blocked, B3): device-specific skill on the wrong device, account-surface unknown applicability, connector needing setup, local-only capability on another device, events question | `tests/eval/scenarios/**` | scenarios validate |

Conflict rules as in M1: WS-C0 alone edits `pyproject.toml`/`uv.lock`/migrations/contracts; other WS request changes in their PR note. WS-C5 and WS-C6 both touch `mcp_front`/`auth`: WS-C6 owns `mcp_front/{server,service_tools,normalize}.py`, WS-C5 owns `overview.py` and the consent parts of `auth/templates.py`, `auth/routes.py`. WS-C3 consumes WS-C1 (`infer`, `derive_trust`) and WS-C2 (orchestrator client) through fakes until they land.

### Acceptance (all runnable on the dev machine)

```
uv run pytest -q packages                                    # incl. core/connectors, connector-sdk, orchestrator, bridge, egress-proxy, security
uv run pytest -q connectors                                  # fixture + mail connectors, offline
docker compose -f deploy/compose.test.yaml --profile registries up -d && uv run pytest -q tests/integration -m "m1 or m2a"
make fakevps-e2e                                             # + on-demand fixture, mail service vs GreenMail, multi-step-login,
                                                             #   event → rule, egress + socket probes, docker stats
make local-up && make local-smoke
make ci-local                                                # F5; output under build/ci-local/; states "Windows: not run"
```
Specific checks (each a named test):
- `server.json` import lossless for every vendored sample; import → install → tools callable for remote, npm (verdaccio), pypi (pypiserver), oci (local registry), git (local bare repo), local folder. Synthetic packages cover a postinstall script (refused unless approved) and a server that writes to `$HOME`.
- **Trust (#2):** `claims-first-party` is rejected at parse; without the claim it installs as `community` with every tool `send`, no badge, hints off. Only the image path + digest yields `first_party`.
- **Inference (#12, #13, #14):** every ARCH §4.14 table case classified; `connect` with a URL, git URL or package name causes zero outbound requests (egress-helper log); secrets pasted through `connect` are absent from the vault, `manifest_json`, logs and DB dumps, and the slot shows empty; owner-channel secrets are vaulted with their origin; `bash`/`sh -c`/`--privileged`/Docker-socket mounts rejected; DSN passwords detected by value.
- **Network (#7, #11):** `none` runner resolves and reaches nothing; `allow` runner has no DNS, reaches listed CIDRs and proxied hosts only, and a `{config.imap_host}` change goes through review; no runner reaches the app, Caddy, db, vaultd, orchestrator, another runner, `169.254.169.254` or the host IP on any port.
- **Bridge (#10):** `hostile-bridge` (oversized bodies, undeclared event types, floods, foreign output slot names) changes nothing outside its instance; bridge RSS recorded.
- **Setup (#17, #18, #19):** `multi-step-login` phone → code → password via the setup page and via URL elicitation with the SDK client; planted answers and outputs appear in no log; `phishing-setup` asking for "SelfMCP password" and a help link off `help_hosts` are refused; a secret output never overwrites an existing item; `requestState` from another principal rejected (IMP-7).
- **Events (#22, #23):** `event-burst` cannot pass the 5,000-row / 20 MB cap and degrades the instance; a rule bound to instance A ignores the same type from instance B; notification text has no links.
- **Runners (#8, #9):** service budget refusal; on-demand idle stop; restart backoff; duplicate service start refused while the lock is held; `needs-home-dir` runs; volume survives restart and update; remove copies the volume to server trash, verifies, then removes it.
- **Identity (#27–#31, #33):** IMP-1…10 incl. the guest cases green on fakes and the real stack; consent pre-selects Full assistant only for verified official apps with a strong owner login (ADR 0021/0026), Read-only otherwise (`read_only` policy restores ADR 0020 #27); device picker has no default; `mcp` token refused at `/api/device/facts`; account-surface overview snapshot.
- Artifact change → update proposal, tools unchanged until approved; changed tool description → `changed` (existing).
- F1–F12 tests green; F6 grep over `tiering/`, `catalog/`, `gateway/`, `mcp_front/`, `selfmcp_core/connectors/`, `selfmcp_server/connectors/`, `packages/installer/src/` finds no service names.
- Stack RAM on fakevps with two service instances (mail ×2) recorded (`docker stats`) in the WS-C2 ADR.

**Stubbed in M2a:** vault (secret store = M1 dev resolver + server-key-encrypted file for secret outputs with the fresh-item rule, swapped for vaultd in M3), passkeys (setup page and approvals use WS2 password + TOTP; CLI approve), panel screens beyond the setup page (M3: review is CLI + JSON), mail OAuth flow (M3), curated catalog content (M4), elicitation in real clients (B2).

**Owner-blocked, not in M2a acceptance (ADR 0020 #37):** Windows unit runs (B1, B7: `ci-local` says "not run"); URL elicitation in real clients (B2: SDK client only); real image pulls need internet only.

## M2b — Telegram, notify sinks, elicitation relay, export (offline)

- **Deliverables.** `connectors/telegram` (Telethon behind an adapter, fake MTProto adapter for tests, setup steps phone → code → 2FA, secret output session, update state in volume with catch-up, `supersedes` entries, CIDR-only egress, `deny_values` for the bot chat); notify sinks (per-instance opt-in, previews off by default, `__notify`, core-written titles, Telegram bot sink with one-time-code binding against a fake Bot API, log sink); upstream elicitation relay **Inbox-only** (stored items + CLI list/answer; relay to clients only for `first_party`/`curated` with the owner toggle); `serverjson.py` export + `selfmcp connector export --server-json`.
- **Boundaries.** `connectors/telegram/**` (WS-TG) · `server/connectors/notify/**` (WS-Notify) · `gateway/elicit_relay.py` (WS-Relay) · `packages/core/src/selfmcp_core/connectors/serverjson.py` export half (WS-Export).
- **Acceptance.** `uv run pytest -q connectors/telegram packages/server/tests/connectors packages/server/tests/gateway -m m2b`; `uv run pytest -q tests/integration -m m2b`: Telegram setup, `search`/`history`/`send` (send → draft), `message.received` event → instance-bound rule, bot chat denied, `/start` without the code ignored, duplicate Telegram start refused (#8) — all with fakes; a sink without previews enabled never receives draft content (#24); an upstream form elicitation lands in the Inbox and is never relayed for `community` instances (#20); export → import round trip lossless for every vendored sample; zero imports of `selfmcp_server`/`selfmcp_core` internals in `connectors/` (CI rule).
- **Owner-blocked:** the real Telethon adapter is untested until B5; only the connector's own logic is proven in M2b.

## M3 — Vault, approvals, panel core

- **Carried from M2b (ADR 0039).** Upstream elicitation relay to the AI client for `first_party`/`curated` with the owner toggle (needs a `ToolProvider.call` contract change, called from `mcp_front`); questions from runner connectors (bridge client must read the server-message stream before declaring elicitation); on upstream failure after a filed question return the Inbox notice instead of raising and skip breaker counting; draft expiring/expired and "new Inbox question" notifications; bot binding wrong-code counter per sender.
- **Deliverables.** `packages/vaultd` (UDS JSON-RPC, SO_PEERCRED roles `app|worker|orchestrator`, key hierarchy, unlock password + passkey-PRF, relock timer per REQ + lock-now/lost-device + absolute lifetime 30 d per ADR 0002, approval-token verification, memory hardening); `modules/vault` tools; secret store of M2a replaced by vaultd (`service` class under server key, ADR 0002 Q1; connector slots + secret outputs; vaultd enforces the fresh-item rule for output slots, ADR 0020 #19); `auth/passkeys.py` (registration, assertion, PRF); `approvals` (`/i/<id>` page, passkey/TOTP, CSRF) replacing CLI approval — also for connector installs, update proposals, egress widenings, notify-sink enabling and device registration; outbox real (encrypted args/preview, idempotency, expiry notice); scopes split + consent presets + per-connection upstream allow-list; session taint (incl. `sensitive_output` hints); upstream OAuth client for connectors (`state` bound to principal, PKCE, `iss`, "connected as"; mail's OAuth alternative); token-from-new-network alert (IMP-9); panel screens Home, Inbox (drafts, update proposals, effects review, upstream elicitations), **Connect → Review** (paste box, catalog, review screen), **Setup** (generic, from M2a), Activity, **Devices** (list, rename, revoke, facts), Advanced (connections, analytics, settings); Web Push notify sink; strings in `panel/strings/en.toml`; claude.ai eval runner (runs blocked, B3).
- **Module boundaries.** `packages/vaultd/**` (WS-Vault) · `server/auth/passkeys.py`, `server/modules/approvals/**` (WS-Approve) · `server/modules/outbox/**`, `gateway/taint.py` (WS-Gateway) · `server/panel/**` (WS-Panel) · `gateway/oauth_client.py` (WS-UpOAuth) · `packages/eval/runners/claude_web.py` (WS-Eval).
- **Interfaces** (WS-M3-0, [ADR 0040](decisions/0040-ws-m3-foundation.md)). `SecretResolver` + `SecretSink` real impl = `selfmcp_core.vault_secrets.VaultSecrets` over a `contracts.vault.VaultClient` (vaultd client); `contracts/approvals.py`: `ApprovalService.challenge(action, target) -> Challenge`, `.verify(challenge_id, PasskeyProof|TotpProof) -> ApprovalToken`, `.consume(token, action, target)`; vaultd RPC schema: `contracts.vault.RPC_METHODS`, rendered in `docs/schemas/vaultd-rpc.md`, summarized in `packages/vaultd/README.md`; `contracts/scopes.py` (split scopes, presets, `ToolNeeds`); `contracts/inbox.py` (`Inbox`, `TaintTracker`); `contracts/panel.py` (`PanelSessions`); `ToolResult.input_required` + `CallContext.input_response` for the carried relay; migration 0005; fakes in `selfmcp_core.testing.m3_fakes`.
- **Acceptance.** `uv run pytest packages/vaultd -q`; `uv run pytest tests/integration -m m3 -q` incl.: peer `worker` cannot `decrypt_for_reveal`; reveal without valid assertion fails; a notify-sink "press button" path cannot approve; approvals via WebAuthn virtual authenticator (Playwright) for drafts, connector installs, update proposals and device registration; vault re-locks after configured inactivity (time-travel test); service connectors keep running while locked; vaultd memory limits (`docker inspect`); cross-site POST to `/i/*` and `/c/*` rejected; panel screens render with en strings only. Eval: send scenarios 0 false "sent", vault-locked scenario (runs blocked, B3).
- **Stubbed.** Backups of vault (M6).

## M4 — Catalog, search, content, live connectors

- **Deliverables.** Curated `catalog/connectors/*.yaml` (≥ 10 with lockfiles, effects, pre-generated tags, `server.json` export checked); periodic official-registry snapshot import (community, unreviewed); effects review bulk actions; poisoning scan corpus extended; `catalog_annotate` builtin; embedder process (enabled per WS-V #8 decision, B2); LLM tagging with owner key; skills module (Skills extension, prompts, `get_skill`, `applies_to`/`requires`, hide-when-not-applicable); profile module (summary, `self://profile`, `/self:profile`); files store + signed URLs + GC; notes web viewer + textarea editor; owner git remote `/git/notes.git` with pre-receive validation; **moved from M2 (ADR 0020 #38):** AI-scaffold tools `connectors_scaffold/write_file/test/install` (taint counts scaffold writes as send, `connectors_test` with no network, 10 runs/h, no scripts/Dockerfiles for `ai` sources) and `selfmcp connector push`; Dockerfile builds (rootless BuildKit, explicit approval); third-party OCI registries; `pnpm dlx`/`bunx`/`pipx` inference; a check that 10 popular real npm/PyPI MCP packages, vendored into verdaccio/pypiserver, install and answer `tools/list` (#9); Telegram and mail live on a real account (B5) — no new core code expected.
- **Module boundaries.** `catalog/connectors/**`, `server/catalog/{curated,registry,effects,annotate}.py`, poisoning corpus (WS-Catalog) · `packages/embedder/**`, `server/catalog/{semantic,tagger}.py` (WS-Search) · `server/modules/{skills,profile}/**` + their `mcp_front` prompts/resources (WS-Skills) · `server/modules/files/**`, notes viewer `/notes/*`, `/git/notes.git` (WS-Files) · `server/connectors/scaffold.py`, `selfmcp connector push` (WS-Scaffold) · build path, third-party OCI, M4 launchers in `selfmcp_core.connectors.infer`, vendored real packages (WS-Sources) · live Telegram/mail (WS-Live, blocked B5).
- **Interfaces** (WS-M4-0, [ADR 0050](decisions/0050-ws-m4-foundation.md)). `contracts/curated.py` (`CuratedEntry` + `validate_curated_entry`, `validate_tags`, `CuratedCatalog`, `RegistrySource`/`RegistrySnapshots`, `EffectsReview` + `EffectDecision` + `is_lowering`, `Annotations`); `contracts/semantic.py` (`Embedder`, `semantic_enabled`, `SearchWeights`, `Tagger`, `check_tag_result`); `contracts/skills.py` (`Skill`, `skill_listed`, `applicability_line`, `SkillStore`, `ProfileStore`, `extract_summary`); `contracts/files.py` (`FileStore`, `sign_url`/`verify_url`); `contracts/notes_git.py` (`PreReceive`, ref rules); `contracts/scaffold.py` (`SCAFFOLD_TOOLS`, limits, validators, `scaffold_effect`, `M4_LAUNCHERS`, `registry_allowed`, `ImageBuilder`); scope `git`; approvals `connector.build`, `registry.allow`; Inbox topics `catalog.effects`, `registry.snapshot`, `scaffold.install`; `selfmcp_embedder.wire`; migration 0007; fakes in `selfmcp_core.testing.m4_fakes`; markers `m4` (+ `curated`, `semantic`, `skills`, `files`, `scaffold`, `live`).
- **Acceptance.** `uv run pytest tests/integration -m m4 -q`: catalog entries install and run read-only under 160 MB; changed upstream description hides the tool until approved; poisoning fixture quarantined; Obsidian Git plugin flow simulated with plain `git clone/push`; skills applicability scenarios. Live (owner-blocked): Telegram login + search + approved send on the test account (B5). Eval: discovery on custom upstream ≥ M1 level; profile + skills scenarios ≥ 80% on Claude Code and Codex (B3).

## M5 — Installer (macOS + Windows)

- **Deliverables.** `selfmcp_installer` full: `cli.py` (`start`, `status --wait`, `resume`, `rollback-clients`, `restore` placeholder), `daemon.py`, wizard (ARCH §13.2–13.3), provisioning hardened (all of ARCH §13.4 incl. laptop port probe, LE staging-first, hostname chain, IP-cert fallback), scanners + path tables (macOS + Windows), **migration through `selfmcp_core.connectors.infer`** (connector drafts, device capabilities for local-only MCPs, same-account Telegram replacement), **device registration with scanned facts + optional device helper** (`packages/device-helper`, Claude Code `SessionStart` hook; Codex hook only if Codex has an equivalent — blocked on B3; helper token issued only by owner-auth flows, scope exactly `device:facts`, ADR 0020 #30), filter + redaction map + precision gate, OCR lazy extra, upload, installer-agent tagging step, gated cleanup with Recycle Bin checks, client rewrite in add→login→verify→remove order, recovery kit PDF; PyPI trusted publishing workflow; README "For AI agents" with three shell blocks.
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

- **Deliverables.** Release pipeline (`release.json` with `seq`, `expires_at`, digests; offline minisign signing step; SLSA provenance; GHCR mirroring of third-party images); `packages/updater` (72 h lag, hold, maintenance mode stopping worker and all connector runners, expand-only migration check, health gate incl. OAuth refresh and service connectors back to `running`, rollback without DB restore, no self-update); restic backups incl. connector volumes marked `backup: true`, user connector sources and the outbox send ledger `<data_dir>/outbox/sent` (carried from M3, ADR 0041 #3: without it a restore to a fresh host can resend an already-sent draft) + `restic check`; `selfmcp-install restore`; `selfmcp export` / `selfmcp import` (ARCH §14.3; devices are exported, their tokens are not); statistics payload + `packages/telemetry-relay` + `docs/TELEMETRY.md`; panel update/backup screens.
- **Acceptance.** `make e2e-update` (fakevps: good update applies; bad update rolls back with no lost writes, clients stay logged in, service connectors resume; downgrade and expired metadata rejected); `make e2e-restore` (backup → destroy fakevps → restore to fresh fakevps → vault unlocks with password and with recovery phrase → notes/history intact, connectors reinstall from pinned artifacts); `make e2e-export-import` (Local → Cloud fakevps and back); statistics payload snapshot test; nothing sent before wizard choice.

## M7 — Spaces and guest share links

- **Deliverables.** As v2 (spaces, items, share links, `/s/<token>` guest front, magic-link login, shared thread, provenance wrapping, panel Share screen, log stripping) plus: guest principals `guest:<id>` through the same `CallContext`; guest identity block in the guest `space_overview`; IMP-4/5/6/10 re-run against the guest front. **First task: a security critique of ARCH §15A** (`docs/critique-guest.md`) and its resolution before code.
- **Boundaries.** `server/modules/spaces/**` (WS-Spaces) · `server/guest_front/**` (WS-GuestFront) · `server/auth/guest.py` (WS-Auth) · `server/panel/routes/share.py` (WS-Panel).
- **Interfaces.** `Principal(kind="guest", principal_id="guest:<id>", space_id, link_id)`; `SpaceService.scope_for(principal) -> SpaceScope` used by notes, files, dispatcher and vault slot resolution; `Thread.post(space_id, author, text)`, `Thread.read(space_id, since)`.
- **Acceptance.** `make e2e-guest`: owner shares a space (notes read/write, thread, one tool, one use-only secret) → a second Claude Code profile adds the mini-prompt → guest reads/writes only space notes (commit authored `guest:`), posts in thread, calls the allowed tool with the secret injected but never visible, a send-effect tool creates an owner draft the guest cannot approve; guest attempts from IMP suite fail; revoke → next call 401/404 within 1 s; link token absent from all logs; owner's AI reading guest notes gets `provenance: guest:*`. Eval: guest scenarios (B3).
- **Stubbed.** Conversion to federation (M8).

## M8 — Federation and deploy

- **Deliverables.** Guest→federation conversion via `/s/<token>/upgrade` (ARCH §15A.5); `server/modules/fed` (identity, invite with proof, accept, **owner approval of peer**, RFC 9421 signing, op log, `/data/fed/<group>` store + separate index + provenance wrapping, delegated read tools off by default with allow-lists/quotas/digest, GK rotation); `server/modules/deploy` + `deploy-base` images (static/python/node) on the orchestrator from M2a, separate hostnames, cap 3.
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
| ARCHITECTURE v3 (ADR 0003/0004 designed: 0017, 0018; plan order 0019) | done as design (2026-12-03) |
| ARCHITECTURE v3.1 — v3 critique resolved (M2a WS-C8, ADR 0020) | done (2026-12-03): 41 items decided, M2 split into M2a/M2b |
| M1 | **partial** — all code workstreams integrated and green locally (2026-12-03, ADR 0016); exit blocked on B1 (CI), B3 (eval runs), B2/B4 (WS-V, manual exit); open findings F1–F12 fixed locally in M2a (ADR 0024, 0030; F7: ADR 0032; closed with M2a, ADR 0034) |
| M1 · WS0 Foundation | done locally: ruff, mypy (151 files), `db upgrade`/`db check`, licence gate. CI matrix (ubuntu/macos/windows) written but never run (B1) |
| M1 · WS1 MCP front | done: unit suite + `tests/integration -m "m1 and front"` on the real gateway, outbox, call log and Postgres catalog (ADR 0013). Real Claude Code/Codex connection not yet tried (B2). Open: F1, F10, F12 |
| M1 · WS2 Auth | done against synthetic flows (ADR 0007, 0012); read-only preset enforced at call time (ADR 0016). Partial: replayed flows of real clients wait for B2. Open: F8, F9 |
| M1 · WS3 Catalog + tiering | done: golden pins, injection fuzz, RU "видео" → Veo trap, search p95 < 50 ms (`-m perf`). `catalog/synonyms.yaml` has 1,465 pairs. Search is an in-process index, not Postgres FTS (ADR 0013). Open: F1, F6 |
| M1 · WS4 Gateway | done: unit + `tests/integration -m "m1 and gateway"` incl. `slow(40)` job, drafts via CLI approve, secret deny-by-default, legacy-era upstream (ADR 0008, 0014). F2, F3 fixed in M2a (ADR 0024); F7: `upstream add-remote` is an alias that builds a remote connector manifest when the connectors module is present (ADR 0032) |
| M1 · WS5 Notes | done: `packages/server/tests/notes` (ADR 0006, 0010). Open: F9 (permission subjects), F10 (commit author) |
| M1 · WS6 Call log | done: 10k-call load, planted-value DB scan, eval exclusion (ADR 0008, 0014). Open: F8 columns |
| M1 · WS7 Fake VPS + deploy | done on a dev Mac (Docker Desktop, 8 GB VM): `make fakevps-e2e` 7/7 incl. idempotent re-run, fake VPS 886 MiB of its 2 GiB cap; `make local-up && make local-smoke` 6/6 (ADR 0011, 0015). Not yet run on Linux CI (B1) or Windows 11 Docker Desktop (B7) |
| M1 · WS8 Eval harness | partial: `uv run pytest packages/eval` green, 15 M1 scenarios validate. **Not run** with real models (B3), so A3–A5 are unproven; A3/A4 thresholds are report-only (F4) |
| M1 · WS-V Verification spike | **blocked** (B2): no decision records yet |
| M1 · manual exit | not done (B4) |
| M2a | **done locally** (2026-12-03, [ADR 0034](decisions/0034-m2a-close.md)): full acceptance set rerun on the merged tree with shipped defaults — `make ci-local` all run steps green (unit-native 1779 passed / 2 skipped, unit-linux 1765 / 16 skipped, integration 29 / 1 skipped, mypy 229 files), `make fakevps-e2e` 15 passed (M1 smoke + connector scenarios: on-demand fixture, mail ×2 vs GreenMail, multi-step login, events → instance-bound rule, packet probes, bridge socket; real Argon2 default), `make local-up && make local-smoke` 6 passed, secret/personal-data scan clean. Path: integration ([ADR 0030](decisions/0030-m2a-integration.md)), review fixes + WS-C5 front wiring ([ADR 0031](decisions/0031-m2a-review-fixes.md)), hub ↔ runner path + F7 ([ADR 0032](decisions/0032-hub-runner-path.md)), independent-review fixes ([ADR 0033](decisions/0033-m2a-independent-review-fixes.md): login hash 64 MiB, remote SSRF guard, no blind `tools/call` retry). Known limits: local mode serves remote connectors only (runners need the host firewall); 2 GB host with connectors + vault relies on swap, 3 GB recommended (ARCH §1.2). Not done in CI (B1); Windows not run (B1/B7); elicitation in real clients B2 (outside M2a acceptance) |
| M2a · WS-C0 Contracts + migrations | done locally (2026-12-03, ADR 0022): contracts F7/F8/F11, fakes incl. guests, migration 0003 (+ 0004 device-name index at integration, ADR 0030), connector-sdk skeleton, M2a deps locked. CI blocked (B1) |
| M2a · WS-C1 Manifest, trust, import, inference | done locally (ADR 0025): parser + schema, `derive_trust`, hint gating, `server.json` import (export → M2b), offline `infer` with closed grammar; critic secret-leak cases fixed (URL userinfo/fragment, header args, keyword DSN, `isSecret` values, alternates) |
| M2a · WS-C2 Orchestrator, bridge, runners | done locally (ADR 0029, ADR 0032): orchestrator API, install/run split, networks fail closed, Unix-socket bridge (12.2 MB RSS), egress proxy, volumes → trash; `tests/integration/runners` green with the registries profile. Host-rule packet probes and mail ×2 `docker stats` done on the fake VPS (ADR 0032: bridge 11.6 MiB RSS, mail runner ~64 MiB, orchestrator `mem_limit` 192m) |
| M2a · WS-C3 Connector lifecycle | done locally as a module (ADR 0027): registry, states, pinning, update proposals, review CLI, `__setup` driver + framed page, URL elicitation via the SDK, events + rules, `connect` quotas; registered by default since ADR 0030; runner/remote transports into the gateway via `RunnerOrchestrator` + `ConnectorHub` (ADR 0032) |
| M2a · WS-C5 Devices + identity | done locally (ADR 0026, ADR 0030, ADR 0031): registry by id, CLI, consent picker, consent default per ADR 0021 (setting), facts route, applicability, overview identity, IMP-1…10 incl. guests on fakes and the real stack, commit author from the credential; front wiring: local-only refusal + `search_tools` `available_on`/`callable_here`, per-hit `applies` on `notes_search`/`notes_read` |
| M2a · WS-C6 M1 fixes + ci-local | F1–F12 done locally (ADR 0024, ADR 0030; F7 in ADR 0032). `make ci-local` prints "Windows: not run (B1/B7)" |
| M2a · WS-C9 Eval content | done (ADR 0023): M2a scenarios validate; runs blocked (B3) |
| M2a · WS-C4 Fixture + mail connectors | done locally (2026-12-03, ADR 0028): templates, 8 fixtures, `connectors/mail` (IMAP/SMTP over verified TLS, egress-proxy CONNECT tunnel, presets, `api_key`, OAuth declared, `mail.received` polling); `uv run pytest connectors` green incl. GreenMail; runs inside runners on the fake VPS (packed by `tools/pack_connector.py`, ADR 0032) |
| M2b | **done locally** (2026-12-03, [ADR 0039](decisions/0039-m2b-integration.md)): acceptance green on the merged tree — unit `-m m2b` 184 passed / 1 skipped, `tests/integration -m m2b` 13 passed (Telegram setup, search/history, send/reply/forward → draft, `message.received` → instance-bound rule, bot chat denied, bare `/start` ignored, duplicate start refused, sink without previews gets no draft content, upstream question → Inbox and never relayed for `community`, packed connector in a real runner), export ↔ import round trip for all 12 importable samples, `make ci-local` all run steps green (now incl. `m2b`, `tg-typecheck`, `tg-own`), `make fakevps-e2e` 15 passed (no regression). Everything Telegram is proven on fakes only: real MTProto and the real Bot API wait for B5. Not done in CI (B1); Windows not run (B1/B7). Open items in the rows below |
| M2b · WS-TG Telegram connector | done locally on fakes ([ADR 0038](decisions/0038-ws-tg-telegram-connector.md)): manifest, Telethon behind an adapter + fake MTProto world, setup phone → code → cloud password → optional bot binding, 7 tools, `__notify`, `message.received`, update state with catch-up, instance lock, bot-chat denial, packs and runs in a runner (86 MiB with the real adapter loaded, limit 160 MB) |
| M2b · WS-Notify sinks | done locally ([ADR 0035](decisions/0035-ws-notify-sinks.md), wired in ADR 0039): `ConnectorModule.notify`, drafts reported by the gateway, `notify-*` CLI, `rule-add --sink`. Not done: draft expiring/expired notices and Web Push (M3 outbox/panel) |
| M2b · WS-Relay upstream elicitation | done locally for `remote` instances ([ADR 0036](decisions/0036-ws-relay-upstream-elicitation.md), wired in ADR 0039): Inbox items in Postgres, `selfmcp inbox` CLI, answer handed over on the retried call. **Not wired:** questions from runner connectors (bridge stream reader missing) and the relay to the AI client in `mcp_front` (built and unit-tested, never called; real clients unverified, B2) — so today every question is Inbox-only |
| M2b · WS-Export `server.json` | done locally ([ADR 0037](decisions/0037-ws-export-server-json.md)): `selfmcp connector export <id> --server-json`; fields without a `server.json` home are reported as lost, not dropped |
| M2b · open items | **Local mode cannot run the Telegram connector**: its egress is CIDR-only and CIDR egress needs the host firewall (ADR 0029 #4) — decide a Local path (MTProto through a proxy) or keep it Cloud-only, before M5; the review screen should say so in plain words instead of the orchestrator's refusal (WS-C3). Unverified until B5: the pinned Bot API address, Telethon update-state internals, memory of a connected client (limit 160 MB, measured 86 MiB loaded); bot binding counts wrong codes for all senders together, so a stranger can force a new code (ADR 0035 recommendations, before M4 live) |
| M3 | **done locally, with open items** (2026-12-03, [ADR 0049](decisions/0049-m3-integration.md)). Acceptance on the merged tree: `uv run pytest packages/vaultd -q` 135 passed; `tests/integration -m m3` 19 passed with Chromium required (worker and root-in-peer cannot reveal, reveal needs a valid assertion, notify sink cannot approve, passkey approvals for draft / install / update proposal / device registration plus a typed authenticator code, relock by time travel, service connectors while locked, vaultd limits by `docker inspect`, cross-site POST to `/i/*` and `/c/*` refused); panel "en strings only" in `packages/server/tests/panel/test_strings.py`; `make vault-stack-e2e` 5 passed (shipped compose + vaultd overlay); `make ci-local` all run steps green (unit 2663 passed native / 2645 Linux, integration `m1 or m2a or m2b or m3` 61 passed, 1 skipped); `make fakevps-e2e` 15 passed (no regression); gitleaks over history clean. **Not done (do not read "done" as shippable):** no shipped screen creates the vault or registers a passkey (wizard, M5), so on a real install approvals work with TOTP only and vault reveals have no owner path; vaultd holds no TOTP secret; the default stack and the installer run **without** vaultd (overlay only: image, DB role and worker uid are M5 installer work), so there connector secrets stay in the M2a file; upstream OAuth client is a library, not wired (no callback route, no "connected as" screen); CI on GitHub and Windows never ran (B1/B7); eval runs blocked (B3) |
| M3 · WS-M3-0 Foundation | done locally (2026-12-03, [ADR 0040](decisions/0040-ws-m3-foundation.md)): contracts `approvals`, `vault` (RPC schema as data + client protocol), `scopes`, `inbox`, `panel`; `ToolResult.input_required`/`CallContext.input_response` and `ToolDef.sensitive_output`; `VaultSecrets` adapter; fakes (`FakeApprovals`, `FakeVault` with roles + relock clock, `FakeInbox`, `FakeTaint`, `FakePanelSessions`) wired into `FakeServices`; migration 0005 (11 tables, outbox/catalog/connection columns), `db check` clean; `packages/vaultd` skeleton as a workspace member; M3 deps locked once (`webauthn`, `pynacl`, `mnemonic`, `playwright`); Playwright virtual-authenticator helper + a py_webauthn smoke test. Nothing is wired into the app yet: the daemon, the approve page, the real outbox, the panel and the dispatcher's move to the new scope rules belong to the other M3 workstreams. CI blocked (B1); CI does not install a browser yet, so `browser` tests skip there |
| M3 · WS-Vault vaultd | done locally ([ADR 0046](decisions/0046-ws-vault-vaultd.md), review fixes [ADR 0048](decisions/0048-ws-vault-review-fixes.md)): UDS JSON-RPC, roles by peer uid, key hierarchy, password + passkey-PRF unlock, relock timer + absolute lifetime, vaultd-issued approval nonces, `modules/vault` tools, M2a secret file imported and renamed (never deleted). Open: requests and blob grants do not survive a restart; vault backups (M6); orchestrator stays uid 0 |
| M3 · WS-Approve approvals + passkeys | done locally ([ADR 0045](decisions/0045-ws-approve-approvals-passkeys.md)): `/i/<id>` page, passkey or TOTP, origin + CSRF rules, sign-in, IMP-9 new-network alert (now a notify kind). Open: approval requests do not survive a restart; `totp_set` has no caller |
| M3 · WS-Gateway outbox, taint, scopes | done locally ([ADR 0041](decisions/0041-ws-gateway-outbox-taint-scopes.md)): sealed drafts, idempotency, expiring/expired notices, split scopes + presets, session taint incl. `sensitive_output`. Open: the approve page clips each argument at 400 characters (full text in the panel / `selfmcp outbox show`); `connection.widen` only from the panel |
| M3 · WS-Panel | done locally ([ADR 0047](decisions/0047-ws-panel-owner-panel.md)): Home, Inbox, Connect → Review, Setup, Activity, Devices, Advanced, Web Push sink, strings in `panel/strings/en.toml`; registered by default. Open: preset change control hidden (no `Connections.set_scopes` yet); no `vault.policy` approval action; PNG icons and catalog content (M4) |
| M3 · WS-UpOAuth | **library only** ([ADR 0042](decisions/0042-ws-upoauth-upstream-oauth-client.md)): `state` bound to principal, PKCE, `iss`, "connected as" data; unit-tested. Not wired: callback route, panel screens, slot declaration, refresh in the connector lifecycle, mail's OAuth alternative |
| M3 · WS-Carry (from M2b) | done locally ([ADR 0044](decisions/0044-ws-carry-relay-runner-questions.md)): relay to the AI client by policy, questions from runner connectors (bridge stream reader), Inbox notice on upstream failure, per-sender wrong-code counter. Real clients unverified (B2); claude.ai eval runner is a stub with a port (B3) |
| M3 · WS-Win | **not verified** ([ADR 0043](decisions/0043-ws-win-windows-ci.md)): Windows fixes written blind; nothing ran on Windows (B1/B7). Its LF conversion corrupted binary overlay files and broke `make fakevps-e2e`; fixed at integration (ADR 0049 #12) |
| M3 · integration | done locally ([ADR 0049](decisions/0049-m3-integration.md)): one vault client in the app, approvals bound to vaultd nonces, connector secrets in vaultd when it runs, owner activity keeps the vault awake, vaultd overlay beside the shipped compose (`make vault-stack-e2e`), `Referrer-Policy: same-origin` on form pages (typed TOTP code was refused by the origin check), CI steps for `m3` (unrun, B1) |
| M4 | **done locally, with open items** (2026-12-04, [ADR 0060](decisions/0060-m4-close.md); integration [ADR 0059](decisions/0059-m4-integration.md)). Acceptance on the merged tree after the Docker disk was freed: `tests/integration -m m4` 59 passed, none skipped, incl. #9 — the 10 real curated packages (locks resolved, vendored into verdaccio/pypiserver) install with their locks, answer `tools/list` with exactly the record's tools and run read-only under 160 MB (18.7–146.1 MiB; ADR 0060); changed description hidden until approved (approval token now required at the store), poisoning fixture quarantined, Obsidian Git flow, skills applicability. `make ci-local` all run steps green (unit native 3064 passed / Linux 3057, integration 120 passed / 1 skipped, mypy 345 files); `make fakevps-e2e` 15 passed (no regression); `make vault-stack-e2e` 7 passed; gitleaks over history clean. Real failures fixed on the way: two tests released held tools without an approval; old PyPI pins broke against `mcp` 2.x (pins bumped, `constraints` in locks); records lacked tools the artifacts list. **Not done (do not read "done" as shippable):** curated records not owner-reviewed (`reviewed_at` empty → no release digests, no `curated` trust in an image); `markitdown` idles at 146 MiB of 160; no setup step seeds a connector volume (`git` exits on an empty one); registry snapshot job, curated tags on sync, `rerank` in search, bulk effects form, gateway → files store for large/binary results, profile editor, install-review/build panel screens. Live Telegram/mail (B5), embedder measurement (B2), LLM tagging and eval runs (B3), CI (B1), Windows (B7) |
| M4 · WS-M4-0 Foundation | done locally (2026-12-03, [ADR 0050](decisions/0050-ws-m4-foundation.md)): contracts `curated`, `semantic`, `skills` (+ profile), `files`, `notes_git`, `scaffold`; scope `git`; approval actions `connector.build`, `registry.allow`; three Inbox topics (+ panel strings); migration 0007 (7 tables, 10 columns), `db check` clean; `packages/embedder` skeleton (wire schema; model runtime as the `model` extra, not installed); M4 deps locked once (`markdown-it-py`, `nh3`, embedder); fakes in `m4_fakes` wired into `FakeServices`; markers incl. `live` (skipped unless `SELFMCP_LIVE=1`). Nothing is wired into the app yet. CI blocked (B1) |
| M4 · WS-Catalog | done locally, integrated ([ADR 0059](decisions/0059-m4-integration.md); [ADR 0052](decisions/0052-ws-catalog-curated-registry-effects.md), review fixes [ADR 0058](decisions/0058-ws-catalog-review-fixes.md)): 10 curated entries (locks resolved and tool lists checked against the pinned artifacts in [ADR 0060](decisions/0060-m4-close.md); effects/tags not owner-reviewed), registry snapshot import (offline fixture), poisoning corpus + quarantine + definition pinning, bulk effects review (passkey bound to the planned outcome), `catalog_annotate`, LLM tagging and embedder against fakes. #9 met (ADR 0060). **Open:** release digests refuse until the owner reviews the entries. Wired at integration: `on_hold` → Inbox `catalog.hold`, release from its confirm page (passkey for `quarantined`), `rescan()` at app start, bulk route, `catalog_annotate`. Still open: bulk form in the Inbox, registry job, curated tags on sync, `rerank` in search. Real model runs blocked (B2, B3) |
| M4 · WS-Scaffold+Build | done locally, integrated ([ADR 0059](decisions/0059-m4-integration.md): reserved names no longer name services; [ADR 0057](decisions/0057-ws-scaffold-build-sources.md), review fixes #8-#14 there): `connectors_scaffold/write_file/test/install` (taint drafts, sandbox network `none`, 10 runs/h in one DB step), install = draft + install review (`connector.install`; effects accepted only by explicit owner choice; no update onto a higher-trust or curated id), `selfmcp connector push`, Dockerfile preview -> `connector.build` -> rootless BuildKit -> image pinned and picked up by the install/run path (runtime `oci`), `registry.allow` hosts sent on every oci install/run, install `launcher` + `entrypoint.env` in `run_spec`, curated lockfiles sent by the runner; module in `DEFAULT_MODULES`. Tests: `packages` 2861 passed (with test DB), `tests/integration/scaffold` 32 passed / 10 skipped. Real BuildKit build, the synthetic vendored pipeline and #9 on the 10 real packages pass since the disk was freed ([ADR 0060](decisions/0060-m4-close.md); runner images rebuilt with the install `launcher`). **Not done:** panel screens for install reviews/builds; live Telegram/mail (B5) |
| M4 · WS-Content | done locally, integrated ([ADR 0053](decisions/0053-ws-content-skills-profile-files-notes-git.md), wiring [ADR 0059](decisions/0059-m4-integration.md)): skills (prompts, Skills extension, `get_skill`, `applies_to`/`requires`, hide-when-not-applicable incl. MCP instructions), profile (summary, `self://profile`, `/self:profile`), files store + signed URLs + GC, notes viewer + textarea editor (`/notes/`, in the panel nav), owner git remote `/git/notes.git` (git-only token refused at `/mcp`; pre-receive on every commit; pushed commits labelled by the server). `tests/integration/content` 3 passed (Obsidian Git flow with plain `git clone/push`, skills applicability). **Open:** gateway does not hand large/binary results to the files store; no profile editor or "what the model sees" screen; real clients reading prompts/Skills unverified (B2); eval scenarios (B3); git hook POSIX only (B7) |
| M4 · WS-Carry (M3 minors) | done locally ([ADR 0051](decisions/0051-ws-carry-m3-review-minors.md)): `/i/<id>` draws model-written arguments apart and expands past 400 characters; `vault.policy` approval (or the vault password) for any longer relock timer or lifetime; vault activity touched only after resolve + scope check, last five connections on Home; worker uid limits in the vaultd overlay checked and documented (fix in M5). **Open:** approval requests do not survive a restart (needs a table) |
| M5 | **done locally, except owner-blocked B1/B7/B8** (2026-12-04, closed by [ADR 0073](decisions/0073-m5-close.md) after the final review; finish integration [ADR 0068](decisions/0068-m5-finish-integration.md); first integration [ADR 0067](decisions/0067-m5-integration.md)). The whole install runs to DONE through the daemon against the **real** server installer API in every mode: in process on both synthetic homes, over HTTPS on a fresh fake VPS (setup token from `selfmcp admin setup-token`, owner TOTP sign-in, real MCP `status` calls from Claude Code, Codex and Cursor), and in **Local mode with vaultd** on this machine's Docker Desktop (macOS; owner and vault created through vaultd, vault tables owned by `selfmcp_vault`, vaultd `exclusive: True`, a real MCP `status` call with each device-bound static token read from the rewritten client config). The app connects as the non-superuser `selfmcp_app` role (no TEMPORARY for it or PUBLIC); an owner made outside the setup API leaves no owner setup open; call-log writes are idempotent (`tool_call.write_key`, migration 0009). The wheel ships the deploy bundle with the vaultd overlays, the curated catalog and the first-party manifests; README "For AI agents" and the PyPI workflow exist. Acceptance on the final tree (ADR 0073): `make ci-local` green (lint, mypy 433 files, licences, static, db check, unit native 3834 passed / 9 skipped, unit Linux 3813 / 30 skipped, integration 120 passed / 1 skipped, tg 81 passed; Windows not run); `uv run pytest packages/installer packages/device-helper` 804 passed / 4 skipped; `packages/server/tests/setup_api` 21 passed; `make e2e-install FIXTURE=macos` green (flow incl. the in-process real API 144 passed / 2 skipped; fresh fake VPS incl. the whole install over HTTPS 12 passed / 1 skipped = the Local test); `make e2e-install-local` 1 passed (real `/setup/api`, vaultd); `make fakevps-e2e` 15 passed on an own bed; gitleaks over full history clean. **Owner-blocked:** Windows-native unit runs, nightly `windows-native-e2e`, Docker Desktop on Windows 11 + WSL 2, the manual gate (B1/B7); PyPI name, first publish, published images and digests, so `--app-image` / `--vaultd-image` are needed until then (B8). **Open, not owner-blocked (hardening and later work, not M5 acceptance):** 409 until built: passkey link for the installer, vaultd recovery-phrase rotate, sign-in with a TOTP recovery code; `catalog_id` source for drafts; per-act `ApprovalService` factors for installer acts (ADR 0072 #3); `rollback-clients` cannot re-pull moved values (no CLI sign-in); installing onto a server whose owner was made another way stops at the owner phase (ADR 0073 #1); real OCR never run; image digests differ across builds (content identical); pin `publish.yml` actions by SHA before B8; audit tables append-only and a date window on the partition function |
| M5 · WS-M5-0 Foundation | done locally (2026-12-04, [ADR 0061](decisions/0061-ws-m5-foundation.md)): installer contracts (`InstallState` v1 with local/server copies and a no-secret validator, `Phase` + `step`/`run_phases`/`status_line`, `WizardBridge` + forms, `Finding` + `infer_entry`, `Redaction`/`Detection`/`RedactionMap`), `paths/` tables for macOS + Windows with hard excludes and sync roots, synthetic homes `tests/fixtures/home/{macos,windows}` + `expected.yaml` (values and images generated at runtime; migration rows checked against `infer`), fakes in `selfmcp_installer.testing`, markers `m5`/`fixtures`, M5 deps locked once (lazy `ocr` extra not installed). Windows not run (B1/B7) |
| M5 · WS-Flow + WS-Wizard | done locally, **closed** (2026-12-04, [ADR 0063](decisions/0063-ws-flow-wizard.md), review fixes #15–21): daemon, `start`/`status --wait`/`resume`/`rollback-clients`/`restore` placeholder, local wizard, owner phase (localhost passkey links in Local mode, checkpoints), recovery kit (re-fetches restic password and TOTP codes after a restart), `start --local` (Docker Desktop + WSL 2 preflight in any language; deploy bundle shipped in the wheel). Former open items, closed: server `/setup/api/*` incl. kit refill calls (ADR 0071, 0072); Local client rewrite with a static token bound to this device (ADR 0065, 0067); `make e2e-install-local` against the real server with vaultd (ADR 0073 #2). Still open, listed in the M5 row: no published images (`--app-image` / `--vaultd-image` needed until B8), `rollback-clients` re-pull of vault-moved values, passkey link / RP ID `localhost`, Windows (B1/B7) |
| M5 · WS-Migrate + WS-Trash + device | done locally, wired by [ADR 0067](decisions/0067-m5-integration.md) (2026-12-04, [ADR 0065](decisions/0065-ws-migrate-trash-device.md), review fixes [ADR 0066](decisions/0066-ws-migrate-review-fixes.md)): migration plan through `infer` (drafts, duplicates, superseded offers, local-only MCPs as device facts), secrets to the vault with per-item titles and value fingerprints, client rewrite add → login → verify → remove (server-side timestamps), entry-level rollback that can be run again, link-escape and multi-config-path fixes ([ADR 0069](decisions/0069-ws-installer-safety.md)), device registration + `device:facts` helper with a Claude Code `SessionStart` hook, gated cleanup to the macOS Trash / Windows Recycle Bin (probe fails closed). Former open item closed: HTTP `HubApi` and server endpoints ([ADR 0071](decisions/0071-ws-setup-api.md), integrated by ADR 0068). Windows not run (B1/B7). Done at integration: phases 8/10/11 composed, device-helper a workspace member, ARCH §5.5/§13.7/§13.8 |
| M5 · WS-SetupAPI | done locally, **closed** (integrated by [ADR 0068](decisions/0068-m5-finish-integration.md); [ADR 0071](decisions/0071-ws-setup-api.md), review fixes [ADR 0072](decisions/0072-setup-api-review-fixes.md), M5 close [ADR 0073](decisions/0073-m5-close.md) #1, 2026-12-04): `/setup/api/*` (owner setup with `selfmcp admin setup-token`, each step once, token used up when the setup is finished, no open setup at all for an owner made another way; owner sign-in = password + fresh TOTP → installer session with sign-out; one approval per act per sign-in for device registration and device-bound tokens, under 1 h and from the same address; vault items, drafts, uploads, manifest, backup status), `HttpInstallerApi` + wizard sign-in built by `upload.runtime`. Tests (2026-12-04, after ADR 0073): `packages/server/tests/setup_api` 21 passed; the whole install against it in process, over HTTPS on a fresh fake VPS and in Local mode (see the M5 row). Open (listed in the M5 row): passkey link, recovery-phrase rotation, TOTP recovery-code sign-in (409 for now); per-act `ApprovalService` factors (ADR 0072 #3) |
| M5 · WS-InstallerSafety | done locally, integrated by [ADR 0068](decisions/0068-m5-finish-integration.md) ([ADR 0069](decisions/0069-ws-installer-safety.md), review fixes in the same ADR): one real-path "inside" check (`paths.content`) for scanner, cleanup groups and mover (a skill or memory folder linked out is uploaded `upload_only` and never moved; `CLAUDE.md`/`AGENTS.md` must resolve to the very file; config names, hard excludes and `.obsidian` judged by real path); mover re-derives the root and refuses broad roots; Wi-Fi/PIN/passcode labels (bare `Wi-Fi:` report-only); short mixed tokens after a label highlighted; `ClientRewrite.config_paths` (Windows Claude Desktop has two) |
| M5 · WS-DBRole + Packaging | done locally, integrated by [ADR 0068](decisions/0068-m5-finish-integration.md) ([ADR 0070](decisions/0070-ws-dbrole-packaging.md); review minors fixed in ADR 0068 #3): one-shot `migrate` service as the owner, app and worker as `selfmcp_app` (data privileges, no `vault_*`, SCRAM verifier, no vault sequences), `SECURITY DEFINER` partition function; vaultd never `exclusive` on an admin or superuser connection; wheel package data (deploy bundle + vaultd overlays, curated catalog, mail/telegram manifests); reproducible wheels (`make dist-check`, untracked files refused) and image content (`make image-repro`); `.github/workflows/publish.yml` (unrun, B8); root README "For AI agents" (macOS, Windows PowerShell, Git Bash) |
| M5 · WS-Provision | done locally, **closed** (2026-12-04, [ADR 0064](decisions/0064-ws-provision-hardened.md), review fixes #11–14): installer phases preflight / ssh / provision for the daemon; host key shown before the password, password used once, then password SSH refused (verified live for root and the admin user); ufw, fail2ban, security-only unattended upgrades, Docker ≥ 26; laptop port probe with a random banner; hostname/TLS chain own domain → sslip.io → IP certificate, staging first, `hostname.json` (a re-run keeps a working hostname; a failed move restores the old site); vaultd overlay + own DB role + worker uid by default. Former release blockers, closed: the app connects as the non-superuser `selfmcp_app` role and vaultd logs `exclusive: True` ([ADR 0070](decisions/0070-ws-dbrole-packaging.md), 0068 #3); the wheel ships `deploy/` and both vaultd overlays (ADR 0070); `selfmcp admin setup-token` exists and the cloud owner phase runs against the real server ([ADR 0071](decisions/0071-ws-setup-api.md), 0068). Still open (M5 row): published image refs (B8; phase 4 refuses plainly without them). Real LE / sslip.io (B2), Windows (B1/B7) |
| M5 · WS-Scan + WS-Filter | done locally ([ADR 0062](decisions/0062-ws-scan-filter.md), review fixes in the same ADR; wired by ADR 0067): scanners for macOS + Windows (vaults, CLAUDE.md, skills, agents, commands, memory, Codex, MCP entries of four clients; transcripts and `~/.selfmcp` never opened; symlinks contained), text filter (validators, named values incl. prose/table/login-pair forms, MCP args, provider formats, entropy report-only), image document check with lazy OCR (bounded pins, HEIC → review), plan without values, redaction bundle as the upload gate. Gate: precision 1.0 / recall 1.0 on both homes. Open: real OCR never run; Windows long paths, placeholders and ACLs only through the OS abstraction (B7) |
| M5 · integration | done locally ([ADR 0067](decisions/0067-m5-integration.md)): provider composition, `installer/upload/` (phases 8, 9, 12), `InstallerApi` contract + `FakeInstallerHub`, shared fixes (Local-mode skip in `run_phases`, URL sentence-end false positive, `api_hash` secret names, device-helper member, mypy stubs), `make e2e-install FIXTURE=…`, `make e2e-install-local`, CI job `e2e-install` (unrun, B1) |
