> Archived 2026-12-03. Superseded by [ARCHITECTURE.md](../ARCHITECTURE.md) v3 (ADR 0017, 0018, 0019). Kept verbatim; relative links in this copy may be stale.

# SelfMCP — alpha architecture

Status: **v2, 2026-12-02** — revision of draft v1 ([archive/ARCHITECTURE-v1.md](archive/ARCHITECTURE-v1.md)) after three critiques ([security](archive/critique-security.md), [model UX](archive/critique-model-ux.md), [ops](archive/critique-ops.md)). Every blocker/major item is resolved in §21; scope changes forced by facts are in §22. Build order: [PLAN.md](PLAN.md).
Scope source of truth: [REQUIREMENTS.md](REQUIREMENTS.md). Where this file and REQUIREMENTS disagree, REQUIREMENTS wins unless the difference is listed in §22.
This repository is public: no personal data, real hostnames, IPs or account names in code, fixtures, docs or commit messages. Examples use `203.0.113.0/24` (TEST-NET-3), `example.com`, `alice`/`bob`.

Conventions: **MUST** = alpha blocker; *(verify)* = fact to re-check in the M1 verification spike ([PLAN.md](PLAN.md) §M1 WS-V) before code depends on it. Item references like `S4`, `U11`, `O16` point to critique items (Security / model-UX / Ops) and their resolution in §21.

---

## 0. Facts this design depends on (checked 2026-12-02)

| # | Fact | Source |
|---|---|---|
| F1 | Current MCP revision is **2026-07-28**: stateless, no `initialize`, no `Mcp-Session-Id`; every request carries `_meta` with protocol version, `clientCapabilities`, SHOULD carry `clientInfo`. New `server/discover` (MUST). | [changelog](https://modelcontextprotocol.io/specification/latest/changelog) |
| F2 | Change notifications go over `subscriptions/listen` (long-lived POST stream). List results carry `ttlMs` + `cacheScope`. | same |
| F3 | Dual-era servers MAY serve legacy (`initialize`, ≤2025-11-25) and modern clients on one endpoint. | [lifecycle](https://modelcontextprotocol.io/specification/latest/basic/lifecycle) |
| F4 | `instructions` is a field of `DiscoverResult` / `InitializeResult`. | [server/discover](https://modelcontextprotocol.io/specification/2026-07-28/server/discover) |
| F5 | Auth: RFC 9728 PRM on the RS; RFC 8414 on the AS; RFC 8707 `resource`; PKCE S256; `iss` (RFC 9207) SHOULD. CIMD is the SHOULD; DCR deprecated but MAY. Tokens audience-bound, never in query. | [authorization](https://modelcontextprotocol.io/specification/latest/basic/authorization) |
| F6 | Python SDK `mcp` 2.x (2.3.0 latest), dual-era; `MCPServer`; new `Client`. 1.x security-fixes only. | [releases](https://github.com/modelcontextprotocol/python-sdk/releases) |
| F7 | SDK v2 is a resource server (`token_verifier=`, `AuthSettings(...)`), serves PRM + 401 challenge. Embedded AS is legacy. | [SDK auth](https://py.sdk.modelcontextprotocol.io/run/authorization/) |
| F8 | claude.ai/Desktop/mobile: `oauth_dcr` + `oauth_cimd`; CIMD only if AS metadata has `client_id_metadata_document_supported:true` and `none` auth method; redirect `https://claude.ai/api/mcp/auth_callback`; 401 required; first `authorization_servers` entry only; 10 s timeouts (30 s refresh); rotating refresh tokens; form-urlencoded `/token`. | [connector auth](https://claude.com/docs/connectors/building/authentication) |
| F9 | Claude Code: `claude mcp add --transport http …`; CIMD + port-agnostic loopback redirect; refreshes on `list_changed` (interactive; in `-p` only tools). Tool search on by default — **off** on older models, HIPAA, some gateways, `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`; then all tools load upfront. **Instructions and upfront descriptions cut at 4,096 chars**, deferred at 16,384; tool search matches only the first part of a description. `_meta["anthropic/alwaysLoad"]`. Prompts → `/self:<prompt>`. Results > 50,000 chars spilled to file. Calls > 2 min auto-backgrounded; 5 min HTTP idle timeout. claude.ai connectors are synced into Claude Code for signed-in users. | [Claude Code MCP](https://code.claude.com/docs/en/mcp) |
| F10 | Codex: `~/.codex/config.toml` `[mcp_servers.<name>]`; `codex mcp login`; DCR + CIMD; reads `instructions`, first **512 chars** self-contained; `tool_timeout_sec` default **60 s**, `startup_timeout_sec` 10 s; `list_changed`/prompts/resources undocumented. Windows: native sandbox blocks outbound network unless approved; runs PowerShell. | [Codex MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli), [Codex Windows](https://developers.openai.com/codex/windows) |
| F11 | Skills extension `io.modelcontextprotocol/skills` (SEP-2640 Final). | [skills ext](https://modelcontextprotocol.io/extensions/skills/overview) |
| F12 | claude.ai: no public doc that connector `instructions` reach the model; remote prompts/resources are user-picked attachments, not model-callable. | [connectors](https://claude.com/docs/connectors) |
| F13 | `sslip.io` is **not** on the Public Suffix List → all `*.sslip.io` hosts are same-site with each other and share one Let's Encrypt registered-domain bucket (50 certs/week) unless LE's override holds. Failed validations: 5/hostname/hour, no overrides. | [PSL](https://publicsuffix.org/list/public_suffix_list.dat), [LE limits](https://letsencrypt.org/docs/rate-limits/) |
| F14 | Let's Encrypt **IP-address certificates GA since 2026-01-15** (short-lived profile ~160 h, per-IP limits). | [LE announcement](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability) |
| F15 | Claude Code on Windows runs its Bash tool through Git Bash; Codex on Windows uses PowerShell. Agent shell calls time out (Claude Code 2 min default / 10 min max). | F9, F10 |
| F16 | Docker-published ports and container egress bypass ufw; host rules for containers belong in `DOCKER-USER`. | [Docker firewall](https://docs.docker.com/network/packet-filtering-firewalls/) |

Consequences that shape everything below:
1. SelfMCP is a **dual-era** server (modern 2026-07-28 + legacy 2025-11-25/2025-06-18).
2. Our AS is our own code next to the RS; the SDK only verifies tokens.
3. AS supports **CIMD + DCR + pre-registered static clients**.
4. `instructions` is a *bonus channel* (cut at 4,096 chars in Claude Code, maybe ignored on claude.ai). Everything the model must know is **also** carried by tool descriptions and the `overview` tool (§3.4) — the only channel every client is guaranteed to pass to the model.
5. Anything that can take more than ~25 s must be asynchronous (§4.6): Codex aborts at 60 s.
6. Every security property must hold against **the model itself** acting under prompt injection, including through browser-automation and Telegram tools the model may have (§7).

---

## 1. Components

```
 Clients (Claude Code, claude.ai web/desktop/mobile, Codex)            Owner's browser / phone
        │ HTTPS  POST /mcp (+ subscriptions/listen)                        │ panel, consent, approve (passkey)
        ▼                                                                  ▼
 ┌──────────────────────────── caddy (TLS: own domain | sslip.io | IP cert) ────────────────┐
 │  /mcp  /s/*  /.well-known/*  /oauth/*  /panel/*  /i/*  /notes/*  /files/*  /git/*  /fed/*  /healthz │
 └───────────────┬──────────────────────────────────────────────────────────────────────────┘
                 ▼
 ┌──────────── app (uvicorn, 2 workers) ──────────────────────────────┐ UDS ┌─ vaultd ──────────────┐
 │ mcp_front : dual-era MCP, service tools, overview, instructions    │◄───►│ keys in RAM (mlocked) │
 │ auth      : OAuth 2.1 AS (CIMD/DCR/static), passkeys, TOTP, scopes │     │ policy: SO_PEERCRED,  │
 │ catalog   : tool_catalog, search (lexical+tags[+vector]), cap map  │     │ approval tokens,      │
 │ tiering   : pins, modes, per-principal tool view                   │     │ passkey verify, relock│
 │ gateway   : registry, dispatch, effects policy, jobs, files        │     └───────────────────────┘
 │ modules   : notes, skills, profile, vault-proxy, telegram, mail,   │     ┌─ orchestrator ────────┐
 │             outbox, deploy, fed, analytics                         │HTTP │ only docker.sock user │
 │ panel     : FastAPI + Jinja2 + HTMX (English, strings in catalog)  │────►│ (besides updater):    │
 └──────┬───────────────────────┬─────────────────────────────────────┘     │ install/run runners,  │
        │ asyncpg               │ procrastinate                              │ deploys; allow-listed │
        ▼                       ▼                                            └──────────┬────────────┘
 ┌─ postgres 16 (+pgvector) ┐ ┌─ worker ─────────────┐ ┌─ tg-listener ──┐ ┌─ embedder (opt.) ┐  ▼
 │ config, tokens, logs,    │ │ tagging, mail poll,  │ │ Telethon client│ │ ONNX int8 model, │ runner-<id>
 │ catalog, outbox, jobs    │ │ backups, autopin,    │ │ (own process,  │ │ own mem limit    │ (install/run
 └──────────────────────────┘ │ fed sync, reindex    │ │  own limit)    │ └──────────────────┘  split, §4.3)
                              └──────────────────────┘ └────────────────┘
 ┌─ updater ─┐ check daily, apply per policy (§14) ; /data: notes git, files, vault blobs, skills, profile
```

### 1.1 Technology choices

| Choice | Decision | Why / rejected alternative |
|---|---|---|
| Language | Python 3.12, `uv` workspace + `uv.lock` | SDK first-class; installer shares code. |
| MCP | `mcp>=2.3,<3`, behind `mcp_front/sdk_adapter.py` | Dual-era for free; adapter absorbs SDK churn (R16). |
| Web | FastAPI on Starlette; SDK app mounted at `/mcp` | SDK is Starlette-native. |
| DB | PostgreSQL 16 (`pgvector/pgvector:pg16`, mirrored to our GHCR) | FTS (`simple`+`russian`+`english`), trigram, optional vectors, job queue in one service. |
| ORM | SQLAlchemy 2 async + asyncpg, Alembic; **expand-only migrations in alpha** (O25) | Previous version must run on the new schema → rollback without DB restore. |
| Jobs | `procrastinate`; jobs carry **ids only, never payloads** (S22) | No Redis on 2 GB; no secrets in job tables. |
| TLS proxy | Caddy 2 (exact tag pinned) | Automatic HTTPS incl. IP certs (verify profile support); streaming pass-through. |
| Panel | Jinja2 + HTMX, **English only**, all strings in `panel/strings/en.toml` loaded through one `t()` helper | REQ 6 (translations later). v1's ru/en was a REQ violation. |
| Auth factors | `webauthn` (py_webauthn) passkeys, `pyotp` TOTP fallback, `argon2-cffi` | Passkey = human-only approval factor (§7.1). |
| Crypto | `cryptography` (AES-256-GCM, HKDF, Ed25519, X25519), `PyNaCl` sealed boxes | Audited, wheels everywhere. |
| Containers | Docker Engine + Compose v2 (Docker apt repo; fallback Ubuntu `docker.io`, O13) | Ubuntu 24.04 target. |
| Images | All images incl. third-party mirrored to project GHCR, multi-arch, by digest (O13) | Docker Hub pull limits. |

### 1.2 RAM budget (2 GB VPS + 2 GB swapfile) — **to be measured in M1** (O15)

| Service | Limit (initial) | Notes |
|---|---|---|
| host (kernel, systemd, dockerd, containerd, shims, sshd, journald, fail2ban) | ~250 MB | not a container; counted |
| postgres | 320 MB | `shared_buffers=96MB`, `max_connections=40` |
| app | 350 MB | 2 workers |
| worker | 300 MB | no ML model inside |
| tg-listener | 120 MB | separate so batch OOM cannot kill it |
| embedder (optional, §3.8) | 300 MB | int8 model; enabled only if M1 measurement fits; `memswap_limit` = limit |
| vaultd | 320 MB limit / ~40 MB steady; **no swap** (`memswap_limit`=`mem_limit`), core 0 | Argon2id spike on unlock, semaphore 1 |
| caddy, orchestrator, updater | 40 + 48 + 32 MB | |
| runners | 160 MB run / 512 MB one-shot install; **max 2 running** on <3 GB hosts, idle-stop 15 min | LRU |
| deploys | 256 MB total | §11 |

Installer refuses < 1.8 GB `MemTotal`, warns < 20 GB disk. M1 exit criterion: real-VPS `docker stats` + `free -m` under load recorded in `docs/decisions/` (PLAN M1 WS-V).

### 1.3 Deployment modes (REQ "Deployment modes")

One codebase, one image set; a mode is only config (`SELFMCP_MODE`, public URL, TLS, auth defaults, data path).

| Mode | Alpha | Config differences |
|---|---|---|
| **Cloud** (primary) | yes | VPS, Caddy with ACME (§13.4), OAuth + static tokens, all modules |
| **Guest** | yes | not a deployment of its own: a scoped endpoint `/s/<link>` on someone's server (§15A) |
| **Local** | yes | owner's computer with Docker Desktop (macOS, Windows 11 + WSL2); `http://127.0.0.1:<port>/mcp` (Caddy disabled or `tls internal` off); static token by default, OAuth with loopback redirects also works; no phone reach; Telegram/mail/vault identical. Same compose file with a `local` profile; **also the dev/test setup** (`make local-up`). Installer: `selfmcp-install start --local`. |
| Local + tunnel, Desktop extension, Managed | beta / later | — |

Moving between modes = `selfmcp export` → `selfmcp import` (§14.3). The canonical URL changes, so import runs the "change hostname" flow (§13.4) and re-issues client configs.

---

## 2. Repository layout

```
selfmcp/
├── pyproject.toml  uv.lock  LICENSE (AGPL-3.0-only)  README.md (incl. "For AI agents: install")
├── packages/
│   ├── core/       src/selfmcp_core/
│   │   ├── settings.py  ids.py  clock.py  scrub.py  logging.py
│   │   ├── contracts/       # Protocols + dataclasses shared by modules (the parallel-build seam, PLAN §Interfaces)
│   │   ├── db/ (engine.py, models/<module>.py, migrations/)
│   │   └── testing/fakes.py # in-memory fakes of every contract
│   ├── server/     src/selfmcp_server/
│   │   ├── app.py  cli.py  worker.py
│   │   ├── mcp_front/  (sdk_adapter.py, server.py, service_tools.py, overview.py, instructions.py, normalize.py, client_detect.py)
│   │   ├── auth/       (as_metadata.py, authorize.py, token.py, cimd.py, dcr.py, static_tokens.py, verifier.py, passkeys.py, totp.py, scopes.py, csrf.py)
│   │   ├── catalog/    (store.py, search.py, tags.py, synonyms.py, capability_map.py, purpose.py, defhash.py)
│   │   ├── tiering/    (pins.py, view.py, modes.py, names.py)
│   │   ├── gateway/    (registry.py, upstream_remote.py, upstream_runner.py, oauth_client.py, dispatch.py, effects.py, taint.py, jobs.py, files.py, secrets_inject.py)
│   │   ├── calllog/    (writer.py, stats.py)
│   │   ├── modules/    notes/ skills/ profile/ vault/ telegram/ mail/ outbox/ deploy/ fed/ spaces/ analytics/ telemetry/
│   │   ├── guest_front/ (server.py, tools.py, instructions.py)  # scoped MCP endpoint /s/<link> (§15A)
│   │   └── panel/      (routes/, templates/, static/, strings/en.toml)
│   ├── vaultd/  orchestrator/  bridge/  updater/  tglistener/  embedder/
│   ├── installer/  src/selfmcp_installer/  (cli.py daemon.py wizard/ ssh/ provision/ scan/ filter/ migrate/ clients/ trash/ paths/ redaction/)
│   └── eval/       src/selfmcp_eval/       (fixture upstreams, scenarios, runners, metrics, report)
├── deploy/  (compose.yaml, Caddyfile.tmpl, images/*.Dockerfile, release-keys/, docker-user.rules)
├── catalog/ (upstreams/*.yaml, tags/*.yaml, synonyms.yaml, mail_providers.yaml)
├── tests/   (unit/ integration/ e2e/ fake_vps/ fixtures/home/{macos,windows}/ fixtures/upstreams/)
└── docs/    (REQUIREMENTS.md ARCHITECTURE.md PLAN.md SECURITY.md TELEMETRY.md decisions/ archive/)
```

Each module folder has a README (purpose, interface, how to test, ≤ 30 lines). Images: `app` (server/worker/panel/tg-listener commands), `vaultd`, `orchestrator`, `updater`, `embedder`, `runner-node`, `runner-python`, `deploy-base-*`.

---

## 3. MCP front, catalog and tiering

### 3.1 Server shape

- One endpoint `https://<host>/mcp`; canonical resource URI = exactly that string.
- SDK low-level server API (tools/list computed per request from the principal's view); `MCPServer` only for auth wiring if needed *(verify v2 layout)*.
- Dual-era: modern stateless + legacy `initialize` sessions.
- `tools/list`: deterministic order, `cacheScope:"private"`, `ttlMs:60000`. Lists vary per **credential** (R3).
- Capabilities: `tools{listChanged}`, `prompts{listChanged}`, `resources{}`, `extensions{"io.modelcontextprotocol/skills":{}}`.
- Every model-facing description starts with `SelfMCP (owner's hub):` so generic names are not confused with other connectors (U13).

### 3.2 Tiers

Every callable — upstream tools and built-ins (`notes_*`, `tg_*`, `mail_*`, `vault_*`, `deploy_*`, `fed_*`) — is a `tool_catalog` row. Built-ins are an upstream of kind `builtin`.

| Tier | Client sees | Size |
|---|---|---|
| Pinned | full schema in `tools/list` as `<ns>__<tool>` | K=15 default, max 25 |
| Catalog | per-service capability lines (instructions + `overview` + `search_tools` description); per-tool entries only in `search_tools` results and resource `self://catalog` | unbounded |
| Service | fixed tools (§3.3), always listed | 7 |

**Any catalog tool is callable by its exposed name directly**, whether or not it is currently listed (stale lists after pin changes, U8); the front routes it like `call_tool`.

### 3.3 Service tools

Names fixed by REQ (`connect`, `status`, `search_tools`, `get_tool`, `call_tool`) plus `overview` (U3) and `get_skill` (REQ Skills). Never change → client tool list stays stable (REQ 3). All return `structuredContent` + compact text.

```jsonc
{"name":"overview","description":"SelfMCP (owner's hub): call once at the start of any conversation about the owner's life, work, files, messages or accounts. Returns the owner's profile summary, connected services and what they can do, skills, vault state and drafts awaiting confirmation.",
 "inputSchema":{"type":"object","properties":{}}}

{"name":"search_tools","description":"SelfMCP (owner's hub): find tools across all connected services. ALWAYS call before saying you cannot do something. Any language. Connected: <capability map, ≤1,000 chars, e.g. 'notes; telegram (read, search, send-with-confirm); mail; vault; gemini (images, VIDEO generation, speech / картинки, видео, озвучка); github (issues, PRs)'>",
 "inputSchema":{"type":"object","properties":{"query":{"type":"string","minLength":2},"upstream":{"type":"string"},"limit":{"type":"integer","minimum":1,"maximum":20,"default":8}},"required":["query"]}}
// result: {"tools":[{"name":"media__veo_create","summary":"…","pinned":false,"direct":false,"needs_confirmation":false,
//           "long_running":true,"schema_inline":"prompt:string (required); duration_s:int 1-8; aspect:'16:9'|'9:16'"}], "hint":"Call via call_tool(name, arguments)."}
// top 3 hits carry schema_inline (≤400 chars) so the model can call immediately (U9)

{"name":"get_tool","description":"SelfMCP: full input schema of a tool from search_tools (only needed for large schemas).", "inputSchema":{"type":"object","properties":{"name":{"type":"string"}},"required":["name"]}}

{"name":"call_tool","description":"SelfMCP: call any tool found via search_tools. Secrets: pass {\"$secret\":\"<vault item>/<field>\"} only in fields marked secret. Tools marked needs_confirmation create a DRAFT, they do not send.",
 "inputSchema":{"type":"object","properties":{"name":{"type":"string"},"arguments":{}},"required":["name"]}}

{"name":"connect","description":"SelfMCP: get a link for the owner to connect a service from the catalog (e.g. 'github', 'gmail', 'telegram'). Custom URLs/packages are added by the owner in the panel.",
 "inputSchema":{"type":"object","properties":{"service":{"type":"string"},"reason":{"type":"string","maxLength":200}},"required":["service"]}}

{"name":"status","description":"SelfMCP: health of connected services, vault lock state, drafts and long-running jobs. Pass draft_id or job_id to check one.",
 "inputSchema":{"type":"object","properties":{"draft_id":{"type":"string"},"job_id":{"type":"string"},"upstream":{"type":"string"}}}}

{"name":"get_skill","description":"SelfMCP: get the instructions of one of the owner's skills (list in overview). Follow them.",
 "inputSchema":{"type":"object","properties":{"name":{"type":"string"}},"required":["name"]}}
```

**Forgiving `call_tool` (U10)** — `mcp_front/normalize.py`:
- `arguments` given as a JSON string → parsed; missing `arguments` → unknown top-level keys hoisted into it.
- Name resolution: exact exposed name → upstream-native name → unique suffix → fuzzy; ambiguous/none → `isError` result with 3 closest + inline schemas.
- Validation (`jsonschema` 2020-12) failures → **tool result with `isError:true`**: first line says what to change, then the schema. Never a JSON-RPC error.
- Every auto-fix kind is counted in analytics (by client family).

`connect` deep-links only for catalog ids; for anything else it returns "ask the owner to add it in the panel → Connect → Custom" (S30).

### 3.4 What the model is told: instructions + `overview` + descriptions

Same generated content, three carriers, so no single client quirk hides it (U1–U3, U7):

| Carrier | Content | Budget |
|---|---|---|
| `instructions` | headline (first 512 chars self-contained) + profile summary + capability map + skills list | claude-code 4,000; codex 6,000; claude-web 12,000 *(verify existence/size via canary)*; generic 8,000 chars |
| `overview` result | full profile summary (≤ 2,000 chars) + capability map + skills (name — trigger) + vault state + pending drafts/jobs + "new service without summary" hints | ≤ 6,000 chars |
| `search_tools` description | capability map only | ≤ 1,000 chars |

Headline template:
```
You are connected to SelfMCP, the owner's personal hub ("self"): profile, notes, skills, vault, Telegram,
mail and N services. 1) Call overview at the start of conversations about the owner. 2) Call search_tools
before saying you can't. 3) Sending creates a draft the owner confirms — never say "sent" until status
says sent. 4) Never ask for passwords; use {"$secret":…}. Vault: unlocked|locked.
```
**Capability map** = one line per service, ≤ 160 chars: `gemini — image, video, audio generation / картинки, видео, озвучка (23 tools)`. Generated from tags (§3.8) by a strict template (lowercase nouns/verbs, `[a-z0-9 ,/()-]` + Cyrillic). **No upstream text verbatim** and **no per-tool exposed names** of non-listed tools appear in model-visible text outside `search_tools` results (U2, S5). Order deterministic; regenerated on catalog change (bumps catalog version).

The full per-tool catalog lives in resource `self://catalog` (panel and resource-reading clients). This replaces REQ's "per-tool catalog in instructions" — see §22 D1.

### 3.5 Auto-pin algorithm

Nightly 04:00; pin set changes published at most once per 24 h (prompt-cache stability).
```
score(t) = Σ_{calls in last 14 d, status ∉ {denied, hallucinated}} 0.5 ** (age_days/3) + (2.0 if call in last 24 h)
pinned   = manual_pins ∪ top(score ≥ 1.0, K − |manual|)
demote   : auto-pinned with 0 calls in 7 days removed (REQ)
cold start: overview, notes_search, notes_read, notes_write, tg_search, mail_search (those connected)
change   → catalog_version++ → list_changed on capable connections; others pick it up at next session (direct-name calls keep working, §3.2)
```
One pin set per server in alpha. Eval runs (`principal.eval_run_id`) are excluded from scores.
M1 mechanics (ADR 0013): the 24 h throttle has a slack (`publish_slack_min`, default 60) so a nightly run that starts a few seconds early still publishes; score-only updates do not bump the catalog version but move `catalog_state.changed_at`, and every process reloads scores when it changes.

### 3.6 Client modes

| Mode | `tools/list` | Default for |
|---|---|---|
| `full` | service + up to **80** tools directly (pinned first, then by score), pinned get `_meta["anthropic/alwaysLoad"]=true`; each exposed description starts with `Tags: <en/ru tags>.` (first 300 chars) so the client's own tool search finds it (U5). Override "expose all" in panel (Advanced). | Claude Code |
| `compact` | service + pinned | claude.ai, Codex, unknown |

Detection, first match: per-connection override → OAuth `client_id` (Claude Code CIMD → full; claude.ai redirect → compact) → `clientInfo.name` table *(verify strings)* → `compact`. In full mode `search_tools` hits that are directly exposed say `direct:true, "call it directly as <name>"`. A full-mode client that keeps calling `search_tools` for directly exposed tools is flagged in the panel ("tool search seems off — switch to compact?", U4).

**Duplicate `self` in Claude Code** (claude.ai connector synced, U14): server flags two live connections with Claude Code `clientInfo` from different credentials; `status`/`overview` and the panel say which one to disable; installer explains the choice (§13.8).

Names: `^[a-zA-Z0-9_-]{1,64}$`; `<ns>` ≤ 12 chars; if `mcp__self__<ns>__<tool>` > 64, abbreviate namespace, then words, hash suffix only as last resort (U13).

### 3.7 Live updates without reconnect (REQ 3)

Upstream add/remove/pin/capability-map change → `catalog_version++` → Postgres `NOTIFY catalog_changed` → every app worker pushes `notifications/tools/list_changed` (and `prompts/list_changed` for skills) on open modern streams and legacy sessions. Compact clients need nothing: service tools are constant, `search_tools`/`call_tool` read the live catalog; the capability map inside the `search_tools` description changes, which `list_changed`-capable clients pick up and others get next session (the `overview` result is always live). Caddy: `flush_interval -1`, no read timeout on `/mcp`, keepalive every 25 s.

### 3.8 Tags and search

- **Tags** (RU/EN, 4–8 each, words only, validated by template): sources in order — (1) curated catalog ships pre-generated tags; (2) owner's LLM key (Anthropic Haiku-class model id from config; else OpenAI small model); (3) **the installing agent** tags migrated upstreams during install (installer prints tool list, agent returns JSON, installer validates, U6a); (4) built-in tool `catalog_annotate(service, summary_words, tags)` reachable via `call_tool` — words-only, validated, logged, reversible in panel; `overview` hints "service X has no summary" so the next session fills it (U6b); (5) offline fallback: name/description tokenization + `snowballstemmer` ru/en + `catalog/synonyms.yaml` (~2k pairs). Index also covers parameter names, descriptions and **enum values** (e.g. `model: veo-3`, U6c).
- **Lexical first** (always on): an **in-process lexical index** per catalog version (ADR 0013): document = name + description + params/enums + tags; ru/en stems plus concept expansion from `catalog/synonyms.yaml` (shipped as package data; startup fails in `prod`/`fakevps` if it is missing); character-trigram fallback on names for typos. The Postgres `tsv` column is still written but not queried in M1 (FTS cannot link "видео" to a tool that only says "Veo"). p95 target < 50 ms.
- **Semantic** (REQ "semantic + keyword"): separate `embedder` process, int8-quantized multilingual model (candidate `intfloat/multilingual-e5-small` int8, ~120 MB) *(verify RSS)*; used as a **re-ranker** of the top 50 lexical hits plus vector-only top 10, 150 ms budget, skipped on timeout (U15). Enabled by default only if the M1 2 GB measurement fits; otherwise enabled automatically on hosts ≥ 3 GB and `status` reports "semantic search off (low RAM)" (§22 D6).
- Score: `0.45·lexical + 0.35·cosine + 0.10·tag_match + 0.10·log1p(usage_30d)` (weights tuned by the eval harness, not by hand).
- Same engine serves `notes_search`.

---

## 4. Gateway

### 4.1 Upstream kinds

| Kind | How | Config |
|---|---|---|
| `remote` | SDK `Client` over Streamable HTTP (dual-era; legacy SSE fallback in a later milestone). Until the curated catalog (M3), the owner declares effects (`--read/--write/--send` globs) and secret slots when adding a remote (ADR 0008) | URL; auth: none / static header from a vault *secret slot* / OAuth (we are the client: our CIMD at `/oauth/client-metadata.json`, else DCR, else manual). `state` bound to panel session + upstream id, single use; PKCE; `iss` validated; panel shows "connected as <account>" for owner confirmation (S14). |
| `runner` | stdio npm/PyPI package in a container; `selfmcp-bridge` exposes it on the internal network (§4.3) | catalog YAML: package, version, **lockfile**, env schema (secret slots) |
| `builtin` | in-process modules | panel settings |

Catalog entry (`catalog/upstreams/github.yaml`):
```yaml
id: github
title: GitHub
kind: runner
runtime: node
package: "@modelcontextprotocol/server-github@<pinned>"
lockfile: locks/github/package-lock.json
namespace: gh
env:
  GITHUB_PERSONAL_ACCESS_TOKEN: {secret_slot: true, label: "Personal access token", help_url: "https://github.com/settings/tokens"}
effects:                 # explicit; anything not listed defaults to send (§4.4)
  read: [get_*, list_*, search_*]
  write: [create_branch]
  send: [create_issue, create_gist, push_files, create_pull_request]
tags_pregenerated: tags/github.yaml
```

### 4.2 Lifecycle

- `registry` holds a handle per upstream: `disabled|installing|starting|ready|degraded|auth_required|error`.
- Connect: install (runners) → start → discover/initialize → `tools/list` → `catalog.sync_upstream` (stable ids; removed → `gone`) → tagging job → catalog version bump.
- **Definition pinning (S5)**: `def_hash = sha256(name, description, input_schema, annotations)`. On a later list with a changed hash the tool becomes `changed`: hidden from search/calls until the owner approves the diff in the panel (Inbox). Curated catalog version bumps pre-approve their own diffs. A poisoning scan (imperative second-person phrases, "ignore previous", references to vault/secret/other tools, hidden Unicode) runs on connect and on change; hits → `quarantined` with reason.
- Upstream `list_changed` → re-list + diff; remote re-list hourly. The catalog store is the only publisher of `catalog_changed` (ADR 0016); a re-list never releases a `quarantined` or `changed` tool (ADR 0013).
- Runners start lazily (warm-start for upstreams with pinned tools), stop after 15 min idle, LRU when cap reached.
- Health: circuit breaker (5 failures → 60 s open); runner restart backoff 1/5/30 s then `error`.

### 4.3 Runner isolation (S29, O16)

- **Install ≠ run.** On connect the orchestrator runs a one-shot **install container** (writable rootfs, 512 MB, network on, one at a time, never during an update): `npm ci --ignore-scripts` from the catalog lockfile (scripts allowed only when the catalog entry says so) / `uv pip sync` with hashes → per-package-version named volume. **Run containers** mount it read-only and never fetch packages.
- Run container: `read_only`, tmpfs `/tmp` 64 MB, uid 10001, `cap_drop: ALL`, `no-new-privileges`, default seccomp profile (explicit), `pids_limit 128`, `mem_limit 160m` (= `memswap_limit`), `cpus 0.5`. Optional `runtime: runsc` when gVisor is installed.
- Network: each runner on its own bridge network (`enable_icc=false`), no route to `core` (internal network: db, vaultd, orchestrator). Installer writes `DOCKER-USER` iptables rules (`deploy/docker-user.rules`): drop runner/deploy subnets → `169.254.0.0/16`, RFC1918, CGNAT, ULA, link-local, the host's own public IP; allow established + public internet. IPv6: the same chain in `ip6tables` when Docker has one; runner networks get IPv6 only from the runner pool `SELFMCP_RUNNER_POOL6` (ADR 0015).
- Bridge on `:8080` with a per-runner random bearer; app is the only client.
- Only orchestrator holds `docker.sock`; API is allow-listed (images `runner-node|runner-python|deploy-base-*`, fixed security options). The updater also needs the socket and is documented as root-equivalent (S31, R8).

### 4.4 Effects, confirmations and exfiltration control (S4)

Every catalog row has `effect ∈ {read, write, send}`:
- Builtins: declared in code. Curated upstreams: declared in YAML. **Anything unclassified = `send`.** MCP `annotations` (`readOnlyHint`, `destructiveHint`, `openWorldHint`) can only *raise* the effect automatically; lowering is an owner action. On connect, the panel Inbox shows "N tools look read-only (annotations/name prefixes) — approve as read?" with one-click bulk approval.
- `send` → outbox draft (§7). `write` → executes, logged, revertable where possible (notes).
- **Session taint**: a call returning sensitive data (vault reveal, `tg_*`, `mail_*`, notes under folders marked `sensitive` in permissions) taints the `client_connection` for 10 min; while tainted, `write` calls on non-builtin upstreams become drafts too.
- Writes into federated folders and any `fed_*` write are `send`.
- `$secret` refs are accepted **only in argument paths declared `secret_slot`** (catalog/env schema or owner-marked); elsewhere → `secret_not_allowed` (`isError`).

### 4.5 Secret injection

- Runner env: orchestrator passes `env_refs` to vaultd, which returns values only to the orchestrator peer (SO_PEERCRED, §6.4) for refs bound to that upstream; values go straight into the container create call.
- Remote headers: resolved per request for the upstream's secret slots; in-memory TTL cache 10 min in app.
- **Deny by default** (ADR 0014): a `$secret` ref reaches an upstream only if it is bound to it (`SELFMCP_GATEWAY_SECRET_BINDINGS` in M1, `vault_item.bound_upstreams` from M2) or named after it (`<ns>/…`, `u_<ns>/…`).
- Results and **every** persisted string (results, errors, `upstream.last_error`, job errors, logs) pass through `selfmcp_core.scrub` (injected values + base64/url/hex encodings + detect-secrets patterns), S22.

### 4.6 Long-running calls and large results (U11, U12)

- Every dispatched call races a **25 s** soft deadline. If unfinished, the result is `{"status":"running","job_id":"j_…","eta_s":…}` with text `Still running (job j_…). Tell the owner it is in progress; check status(job_id=…) in ~30 s. Do not call the tool again.`; the call continues in the background **in the process that received it** (no hand-off to the job queue, which would run the call twice; ADR 0008), hard timeout global 15 min in M1 (per catalog entry later), result kept 24 h. MCP progress notifications are sent where the client supports them.
- Installer sets `tool_timeout_sec = 300` for `self` in Codex config anyway.
- Results > 200 KB text or any binary → **files store** `/data/files/<yyyy>/<id>` (not git), returned as `{url, mime, size, preview}` with a signed expiring URL (`/files/<id>?sig=…`, 24 h) and a downscaled image block for images. "Save to notes" is an explicit separate action. Files GC after 30 days unless saved.

### 4.7 Namespacing

`<ns>` from catalog or slug of title, unique, owner-editable. Upstream prompts/resources proxied as `<ns>__<prompt>`, `self://<ns>/<uri>`.

---

## 5. Authentication and authorization

### 5.1 Endpoints

| Path | Purpose |
|---|---|
| `/.well-known/oauth-protected-resource/mcp` (+ root alias) | RFC 9728 PRM via SDK |
| `/.well-known/oauth-authorization-server` (+ OIDC alias) | RFC 8414: S256, `authorization_code`+`refresh_token`, `none`+`client_secret_post`, `client_id_metadata_document_supported:true`, `authorization_response_iss_parameter_supported:true`, scopes (§5.3) |
| `GET/POST /oauth/authorize` | **fresh** owner authentication every time (passkey one tap; password + TOTP fallback) — no silent SSO from a panel cookie (S12). Consent shows the **client identity host** as primary (CIMD URL host or "self-registered, unverified"), known clients get a verified badge (Claude Code CIMD, claude.ai redirect, Codex), others a red warning; scope preset picker. Code 60 s, single use, `iss`. `frame-ancestors 'none'`; consent nonce bound to that login. |
| `POST /oauth/token` | form-urlencoded; PKCE S256; `resource` must equal canonical URI; access 1 h; rotating refresh 30 d sliding, reuse ⇒ family revoked; p95 < 200 ms |
| `POST /oauth/register` | RFC 7591 DCR; 10/h/IP; GC unused after 24 h |
| `POST /oauth/revoke` | RFC 7009 |
| `/oauth/client-metadata.json` | our CIMD as upstream client |

CIMD fetcher (S13): resolve once, connect to the pinned IP, no redirects, 5 s, 64 KB, deny RFC1918/CGNAT/link-local/ULA/loopback/IPv4-mapped/`0.0.0.0` and Docker service names; runs through an egress-only helper on the `upstreams` network, not from `core`. Loopback redirect URIs match ignoring port.

Own AS code (~1.5k LOC) over `cryptography`, `pyotp`, `py_webauthn`; conformance tests replay recorded flows of Claude Code, claude.ai, Codex and the SDK client.

### 5.2 Tokens

- Opaque `smcp_at_…`, `smcp_rt_…`, `smcp_st_…`; DB stores SHA-256 only. `TokenVerifier` → `Principal` (connection, client family, mode, scopes).
- Every grant creates a `client_connection` (label, mode, scopes, upstream allow-list, `interactive` flag, last used, ip). Panel lists them; Revoke kills the family instantly. **"Lost device"** button = revoke + vault lock-now (S6).
- **Static tokens**: label, scopes, mode, **mandatory expiry** (default 90 d, max 365 d), shown once. Used by: clients without OAuth, the installer's final check, the eval harness (`eval_run_id` bound to the token).

### 5.3 Scopes (S1)

`notes:read`, `notes:write`, `tools` (catalog read/write tools, subject to effects), `send` (create drafts), `msg:read` (tg/mail read), `vault:use` ($secret injection), `vault:reveal` (request reveal; approval still required), `deploy`, `fed`, `admin` (panel only).
`mcp` is the M1 catch-all (= every scope except `admin`); `tools:read` allows read-effect tools only. The dispatcher gates every tool call by effect (`auth.scopes.principal_allows`: read needs `tools:read`/`tools`, write needs `tools`, send and unclassified need `tools` + `send`; notes also accept `notes:read`/`notes:write`) — ADR 0012, ADR 0016.
Consent presets: **"My device — full assistant"** (everything except `admin`, plus `mcp`; default for verified clients), **"Read-only"** (`notes:read`, `tools:read`), **Custom**. Unverified clients default to Read-only. Per-connection upstream allow-list (default all). Insufficient scope → 403 `insufficient_scope` (F5) for HTTP; for tool calls an `isError` result naming the missing scope and "owner can widen it in panel → Connections".

### 5.4 Owner factors

- **Passkeys first** (WebAuthn, user verification required), registered in the wizard on the owner's phone and laptop. TOTP (`pyotp`, ±1 window) as fallback; 10 recovery codes (Argon2id-hashed).
- Password model (U19): **simple mode (default)** — one owner password; login verification hash and vault KEK are separate Argon2id derivations (different salts, both m=256 MiB) of the same password. **Advanced mode** — separate vault master password. Login while vault locked in simple mode unlocks the vault (same password). Open question Q5 confirms the default.
- Panel session: `__Host-` cookie, 12 h; dangerous actions (export, revoke-all, fed invite/approve, reveal, settings of scopes/effects) require a fresh passkey assertion.
- Brute force: rate limits **before** hashing; global semaphores (1 unlock, 2 logins) (S11); exponential lockout; all auth events logged (scrubbed).
- **CSRF (S15)**: `sslip.io` hosts are same-site with the whole internet (F13) → every state-changing panel/OAuth/approve endpoint requires a CSRF token **and** `Origin` = own origin **and** `Sec-Fetch-Site: same-origin`; SameSite is not relied on. Strict CSP, `frame-ancestors 'none'`, HSTS.
- TOTP secret and the bot token are encrypted with the **server key** (`/data/secrets/server.key`), so login and "vault locked" notifications work while the vault is locked.

---

## 6. Vault

### 6.1 Threat model (stated in panel and SECURITY.md)

Protects: personal secrets at rest (disk, backups, dumps), while locked; and from the model (which never needs plaintext; reveal needs a human approval verified by vaultd). Does **not** protect: secrets in use on a compromised running server while unlocked; **service credentials in the server-key class** (§6.5) at any time against root; **plaintext caches** of Telegram/mail text in Postgres (documented honestly; bodies cached only for opted-in chats/folders).

### 6.2 Key hierarchy

```
password ──Argon2id(m=256 MiB, t=3, p=1, salt)──► KEK ──wrap──► VK (random 32 B)
passkey PRF (WebAuthn prf extension, where supported) ──HKDF──► KEK_pk ──wrap──► VK   (one-tap unlock; verify browser support)
recovery phrase (24 words) ──HKDF──► RK ──wrap──► VK
VK ──wrap──► IK_i (per item) ──AES-256-GCM(aad=item_id‖version)──► payload / 1 MiB blob chunks
GK_g (group key, §15) ──wrap──► IK_i for shared items
server.key ──wrap──► SK_class (service-credential class, §6.5); server.key itself backed up only wrapped by RK (S24)
```
Change password = rewrap VK.

### 6.3 Unlock and re-lock (REQ)

- Unlock: panel (passkey-PRF one tap, or password). **Unlock is never initiated from a URL in a model-written message**: the `vault_locked` result tells the model to say "open your SelfMCP panel and unlock" (the owner uses a bookmark / installed PWA), S3. Pages reachable from model-relayed links (`/i/<id>`, approvals) **never ask for a password** — passkey only, which is origin-bound and unphishable.
- Inactivity re-lock exactly per REQ: `last_activity` updated on every tool call from any client; default 7 days, configurable 1 h–90 d; persisted in Postgres. Additional controls: lock-now button, "lost device" (revoke + lock), revoking any connection offers lock. Absolute maximum unlock lifetime is **available but off by default** pending Q2.
- vaultd restarts only when its own image digest changes; installer disables automatic reboots (`Unattended-Upgrade::Automatic-Reboot "false"`) and notifies instead (U18).

### 6.4 vaultd as a real boundary (S7, S8)

- Separate container, distinct UID per peer container; UDS `/run/selfmcp/vault.sock`; peer identified by `SO_PEERCRED` → role `app|worker|orchestrator|tglistener`.
- Policy in vaultd, not callers: `list_meta` (any), `resolve_slots(refs, upstream_id)` (orchestrator for runners; app for remote header slots; only refs bound to that upstream and declared slots), `decrypt_for_reveal(item, field, approval)` requires an **approval token = WebAuthn assertion** over `challenge = H(action, item, field, draft_id, nonce)` that vaultd verifies against the owner's registered passkey public keys (stored and pinned in vaultd), single use. TOTP fallback approvals verify the TOTP inside vaultd too.
- Every decrypt rate-limited and logged (scrubbed).
- Memory: `memswap_limit = mem_limit` (no swap under cgroup v2), `ulimits core=0`, `prctl(PR_SET_DUMPABLE,0)`, key buffers `mlock`ed via libsodium where possible, zeroed on lock (best effort in Python, stated). Installer additionally sets up **encrypted swap** (random key per boot) — swap remains available to other services.

### 6.5 Item model and secret classes

`vault_item(id, type ∈ {login, token, api_key, card, note, document, ssh_key, totp}, class ∈ {personal, service}, title, tags[], bound_upstreams[], wrapped_key, ciphertext, blob_ids[], version, origin ∈ {manual, migration, federation:<group>})`.
- `personal` (passwords, cards, documents, TOTP seeds): behind VK (master password) — REQ.
- `service` (upstream tokens, mail app passwords, Telegram session): **REQ default = behind VK too.** Whether they may move to the server-key class (survive reboots/locks) is Q1; the code supports both with a per-install setting, default per REQ until answered.
- Plaintext metadata: title/type/tags. Migration titles are generic (`Card (migrated) #3`); the owner renames (S9).
- Model tools: `vault_list(query)` (metadata), `$secret` in secret slots (implicit use), `vault_add(title, type, fields)` (args excluded from log hash input), `vault_reveal(item, field)` and `vault_totp(item)` → **always** approval-gated, not configurable (S10). Refuse storing a TOTP seed whose `otpauth://` issuer/host matches this server.

### 6.6 Document photos

Blobs AES-GCM in 1 MiB chunks; no plaintext thumbnails; decrypted preview after fresh passkey; ≤ 25 MB; model access via approved `vault_reveal` (image block).

---

## 7. Confirmations and the outbox

### 7.1 Approval factor (S2, U16) — §22 D2

An approval is valid only with a **human-only factor**: WebAuthn assertion with user verification (Face ID / Touch ID / Windows Hello / phone), or a TOTP code typed on the approve page (fallback). Verified by vaultd for reveals/TOTP and by the app's `approvals` component (whose verification keys are pinned by vaultd) for sends. Nothing the model can do — Telegram button presses, browser automation clicking in a logged-in panel — satisfies it, because a passkey prompt needs the human's biometric/PIN and TOTP needs the phone. GET never performs actions.

Channels, in order:
1. **Approve link** `https://<host>/i/<draft_id>` in the tool result, which the model is told to show verbatim; opens a one-screen page: preview → "Approve with passkey". On a phone with a registered passkey = one tap + Face ID.
2. **MCP elicitation URL mode** where the client declares it — same page.
3. **Telegram bot** (optional): message with preview + button that **deep-links to the approve page**; it cannot approve by itself.
4. Panel Inbox.

The bot's chat id is **hard-denied** in every Telegram tool (built-in and filtered from proxied upstreams: arguments and results). The installer does **not** recreate third-party Telegram MCPs that use the owner's user account on the server; they are reported and replaced by the built-in module.

### 7.2 Outbox

`effect=send` calls are rewritten into drafts:
```
outbox(id, created_at, client_connection_id, catalog_id, args_ciphertext, preview_ciphertext,
       status ∈ {pending, approved, rejected, expired, sending, sent, failed}, decided_by, decided_at,
       idempotency_key, result_json, expires_at = +24 h)
```
Tool result (U17), `isError:false`, `structuredContent.status = "pending_confirmation"`, text:
```
NOT SENT YET. Tell the owner: "Draft ready — approve here: https://<host>/i/d_…". Do not call status in a loop;
check once if the owner asks.
```
Approve → worker executes with stored args (secrets re-injected), idempotency key prevents double send after rollback/retry (O25) → `sent|failed`. Expiry → owner notified ("draft expired unsent"). Drafts from federation/delegated calls follow the same flow on the data owner's side.

### 7.3 Telegram bot

`aiogram` 3.x; owner creates it via @BotFather in the panel's "Connect Telegram" step (optional; not in the first-run path); token encrypted with server key; answers only the owner's user id; callback data HMAC-signed.

---

## 8. Notes ("brain")

### 8.1 Storage and git

- `/data/notes`: Markdown tree (Obsidian-compatible) + git repo. Single-writer `asyncio.Lock`; `git` CLI with `core.hooksPath=/dev/null`, `safe.directory` set.
- **Every write = one commit**: author `"<client label> via SelfMCP <noreply@selfmcp.invalid>"`, message `notes_write: <path> (<client>, call <call_id>)`; SHA returned and stored in `tool_call.note_commit`.
- Rollback: `notes_history(path)`, `notes_revert(sha)` (write-effect; panel "revert this AI edit").
- Import from Obsidian creates a **fresh repo** (no local git history imported, S21).
- **Owner sync (O19, Q3)**: server is canonical. `/git/notes.git` (git smart HTTP via `git http-backend`, scope `git` static token) lets the owner keep Obsidian as a clone through the Obsidian Git plugin (wizard configures remote and token). Pushes go through a pre-receive check (path validator, size limits) and trigger reindex. No bidirectional sync engine.

### 8.2 Permissions

`/data/notes/.selfmcp/permissions.yaml` (panel only; not writable by tools or git push):
```yaml
default: {read: all, write: none}
rules:                        # longest prefix wins
  - {path: "Inbox/",   write: append}
  - {path: "AI/",      write: all}
  - {path: "Private/", read: none, write: none}
  - {path: "Health/",  sensitive: true}       # reads taint the session (§4.4)
  - {path: "Work/",    write: [claude-code]}  # client families or connection labels
```
Path validator (shared with federation and git push): reject `..`, absolute, symlinks, any component starting with `.`, Windows-reserved names, `:` (ADS), control chars. `read: none` excluded from search and federation.

### 8.3 Search and tools

`note_chunk(path, chunk_no, heading, text, tsv, embedding?, mtime, sha)`, chunk by heading ≤ 1,200 chars, reindexed by a worker job per commit. Tools: `notes_search(query, folder?, limit)`, `notes_read(path, range?)`, `notes_write(path, content, mode ∈ {create, replace, append, patch})`, `notes_list(folder)`, `notes_move`, `notes_history`, `notes_revert`.

### 8.4 Web viewer

`/notes/*`: tree, rendered Markdown (`markdown-it-py`, sanitized HTML), backlinks, history with diffs, revert, plain textarea editor (commits). Panel CSP applies.

---

## 9. Skills and profile

- Skills `/data/skills/<name>/SKILL.md` (+ files). Exposed as: Skills extension (Claude Code ≥ 2.1.331), MCP prompts (`/self:<name>`), and `get_skill` (service tool, always listed). Skill names + one-line triggers are part of `overview` and instructions (U7).
- Profile `/data/profile/PROFILE.md` (migrated from `CLAUDE.md`/`AGENTS.md`); `## Summary` section (or first 2,000 chars) feeds instructions (trimmed to budget) and `overview`. Full text: resource `self://profile`, prompt `/self:profile`. Panel shows "what the model sees" per client family.

---

## 10. Telegram and mail

### 10.1 Telegram (user account)

- **Telethon** in the `tg-listener` process on the server. Login (phone → code → 2FA) via panel/wizard which **relays** inputs to the server; the session never exists on the laptop (O24). `api_id/api_hash`: owner's own (guided), R7. `FLOOD_WAIT` deadlines persisted and shown as a countdown.
- "Connect Telegram" is the **last, skippable** wizard step and a panel action — never blocks the install (O24). REQ step 3 is satisfied when the owner does it in the same wizard session.
- Session = vault item (class per Q1).
- Cache `tg_message` (headers + text for opted-in chats; plaintext, documented).
- Tools: `tg_chats`, `tg_history`, `tg_search`, `tg_get_media` (→ files store), `tg_send`/`tg_reply` (send → outbox). Bot chat id hard-denied.

### 10.2 Mail (IMAP/SMTP)

`aioimaplib` + `aiosmtplib`; provider presets; app passwords in vault; poll 5 min / IDLE. Tools: `mail_accounts`, `mail_search`, `mail_read`, `mail_draft` (send → outbox), `mail_send` (alias, drafts). Attachments → files store.

---

## 11. Deploy (REQ "Hosting", minimal)

`deploy_site(name, source: notes folder | git_url, kind ∈ {static, python, node})` — `send`-effect (approval). Build in a one-shot install container (same machinery as runners), run with runner isolation (+`runsc` if present), own network with no route to `core`. **Never served under the panel host** (S15): own domain → `<name>.<domain>`; sslip.io → `<name>-<ip-dashed>.sslip.io` (separate host; cookies are `__Host-` and CSRF does not rely on SameSite). Max 3 deploys, 256 MB total. Each deploy costs one certificate (counts toward F13 limits; shown in UI).

---

## 12. Logging, analytics, statistics

### 12.1 Tool call log (REQ 5)

```sql
tool_call(id bigserial, ts timestamptz, client_connection_id uuid, client_family text, client_mode text,
          protocol_version text, tool text, upstream text, tier text, via text,   -- direct|call_tool|direct_unlisted
          args_hash bytea,   -- HMAC-SHA256(server_log_key, canonical_json(args with $secret refs))
          args_size int, duration_ms int,
          status text,       -- ok|error|denied|pending_confirmation|running|vault_locked|timeout|hallucinated|quarantined
          error_code text, result_size int, draft_id text, job_id text, note_commit text,
          normalize_fixes text[], eval_run_id text)
-- monthly partitions; retention 365 d; indexes (ts), (tool, ts), (client_connection_id, ts)
auth_event(id, ts, kind, ip, client_id, ok, detail_scrubbed)
```
Usage for tiering excludes eval runs and `denied`/`hallucinated` calls; partitions are kept ahead by a daily loop inside the app, not by the job queue; finished jobs and executed drafts keep their outcome in `job`/`outbox` (one `tool_call` row per call) — ADR 0008, ADR 0014.
No args stored. One structured logger with an allow-list of fields; every sink scrubbed (S22); Caddy access log and default (error) logger without query strings, `Authorization`, `Cookie` or `Mcp-Session-Id` (ADR 0015). Panel Activity: what the AI did (plain language), revert buttons; Analytics (Advanced): calls by client/upstream, errors, p50/p95, pins and scores, search→call conversion, hops, hallucinated names, auto-fix kinds, expired drafts (U25).

### 12.2 Minimal usage statistics (REQ "anonymous telemetry", opt-out) — S23

- REQ kept: **on by default, opt-out**, disclosed in the wizard with the exact payload; `SELFMCP_TELEMETRY=0` disables. **Nothing is sent before the wizard choice.** UI wording: "minimal usage statistics" (§22 D5).
- Payload: version, OS bucket, RAM bucket, coarse buckets (0, 1–10, 11–100, 100+) per client family, mode, tier, built-in module, error kind, eval-style health counters (hallucinated calls, auto-fixes, zero-result searches, expired drafts); catalog upstream ids **only** from a published allow-list of popular ids; no install id — a random id rotating **daily**.
- Sent through a stateless relay that strips IPs (code in repo `packages/telemetry-relay/`, deployed by the project); collector code and retention in `docs/TELEMETRY.md`. Panel shows the last payload verbatim. Who hosts relay/collector: Q4.

---

## 13. Installer (macOS + Windows, alpha)

### 13.1 Packaging and the one line (O1–O5, S17)

- Published to **PyPI** with Trusted Publishing + attestations, pinned version; also a signed wheel on the GitHub release. No `git` needed (O2).
- The line the user pastes (README):
  `Install SelfMCP (https://github.com/<org>/selfmcp) on my server 203.0.113.10, user root` — **password optional** (REQ allows it; README recommends leaving it out, the wizard asks).
- README "For AI agents" (three labelled blocks: macOS shell; Windows Git Bash for Claude Code; Windows PowerShell for Codex):
  1. Install `uv` if missing; call it by **absolute path** afterwards (`~/.local/bin/uvx`, `$env:USERPROFILE\.local\bin\uvx.exe`); never pip/system Python.
  2. `uvx selfmcp-install==<X.Y.Z> start --host 203.0.113.10 --user root` (identical in all shells). If the user pasted a password, pipe it with `--password-stdin`; never as an argument.
  3. Loop `uvx selfmcp-install==<X.Y.Z> status --wait 480` until `DONE` or `NEEDS_USER: <plain instruction>`; relay the instruction verbatim.
  4. Codex: ask the user to approve **exactly this command** with network and file access (the README shows it and says why). No instruction to escalate silently (S18).
- `start` spawns a detached daemon, writes `~/.selfmcp/install.log` + state, opens the wizard, returns in < 5 s. `status`, `resume`, `rollback-clients`, `restore` subcommands. Nothing reads stdin after `start`.
- Preflight detects sandboxing (no TCP to VPS:22, cannot write `~/.selfmcp`) → `NEEDS_USER`.
- Supported: macOS 13+ (arm64, x64); **Windows 11 x64** (Windows 10 22H2 x64 and Windows arm64: best effort, §22 D4). Core deps pure-Python or wheels for win-x64, mac-arm64, mac-x64 on Python 3.12; OCR is an optional extra fetched lazily (O8).

### 13.2 Local wizard (S19)

`http://127.0.0.1:<random>/<token>`: binds 127.0.0.1 only, validates `Host` and `Origin`, exchanges the URL token for an HttpOnly cookie on first load and invalidates it, CSRF tokens, shuts down after DONE. Secrets typed here never pass through the agent.

### 13.3 Phases (resumable; server-side state is the source of truth, O14)

| # | Phase | Input |
|---|---|---|
| 1 | Preflight (OS, uv path, disk, connectivity, sandbox detection) | — |
| 2 | Wizard up | wizard |
| 3 | SSH password (if not given), host key fingerprint shown (TOFU, S20) | wizard |
| 4 | Provision (§13.4) incl. port probe and hostname/TLS | — / NEEDS_USER for provider firewall |
| 5 | Owner: password (simple/advanced), passkeys (phone + laptop), TOTP fallback, recovery phrase (re-type 3 words), statistics choice, **backup target** (S3/B2/R2/SFTP or explicit "no backups" tick, O27) | wizard |
| 6 | Scan (§13.5) | wizard (TCC guidance) |
| 7 | Sensitive filter + review (§13.6) | wizard |
| 8 | Upload: notes (fresh repo), skills, profile, upstreams (catalog/remote/runner), secrets → vault; tags by the installing agent (§3.8) | agent JSON step |
| 9 | Verify: per-file SHA-256 manifest match; first restic backup + `restic check` (if target chosen) | — |
| 10 | Client configs (§13.8): add `self` → login → verify a real call → remove migrated entries | wizard per-client screens |
| 11 | Local cleanup → OS Trash, **gated** (§13.7) | wizard, per group |
| 12 | Connect Telegram / mail (skippable) | wizard |
| 13 | Recovery kit PDF (SSH key, recovery phrase, restic password, host) — DONE only after "saved" confirmation | wizard |

### 13.4 SSH provisioning (O9–O12, S16)

- `asyncssh`. Connect with password; verify Ubuntu 24.04, ≥ 1.8 GB, x86_64/arm64.
- Key `~/.ssh/selfmcp_ed25519` (owner-only ACL on Windows via `icacls /inheritance:r /grant:r "%USERNAME%:F"`, `chmod 600` on macOS); sudo user `selfmcp`; reconnect with key.
- apt: `cloud-init status --wait`; wait on dpkg locks (≤ 10 min, progress); `DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold`; no full upgrade in the install path; Docker from Docker's repo, fallback `docker.io`; `unattended-upgrades` security-only, auto-reboot off; swapfile 2 GB (encrypted swap where possible); NTP.
- Hardening: `/etc/ssh/sshd_config.d/00-selfmcp.conf` (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `PermitRootLogin prohibit-password`), `sshd -t`, `systemctl restart ssh`, 2-min auto-revert timer cancelled after a fresh key login; then **verify effective config** with `sshd -T` and ask the **running** sshd which auth methods it offers (no credential sent); `password`/`keyboard-interactive` offered → fail (O10, ADR 0015). Then `passwd -l root` (password from the chat becomes useless, S16/O6). ufw: every port from `sshd -T` (never an assumed 22) + 80/443, with a fresh key login check after enabling; `DOCKER-USER` rules (§4.3); fail2ban.
- Reachability: throwaway responder on 80/443 probed **from the laptop**; failure → `NEEDS_USER: open ports 80 and 443 in your provider's firewall` with links for top providers (O11).
- Hostname/TLS chain (O12, F13, F14): own domain (A record checked) → `<ip-dashed>.sslip.io` via LE (**staging first**, then production) → **LE IP certificate** at `https://<ip>/mcp` on rate-limit or DNS failure *(verify client acceptance of IP-SAN certs)*. The canonical URL is stored; "change hostname" panel flow re-issues client configs (OAuth `resource` binding).
- Compose with images by digest from our GHCR mirror; `/healthz`; owner bootstrap via one-time token.
- Server-side `/opt/selfmcp/install-state.json`; flags `--ssh-key`, `--reset-host-key` (plain-language explanation).

### 13.5 Scanners

Resolver takes an env map (`HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `CODEX_HOME`) so tests use fixtures.

| Source | macOS | Windows |
|---|---|---|
| Obsidian registry (first; folder walk only on "find more vaults") | `~/Library/Application Support/obsidian/obsidian.json` | `%APPDATA%\obsidian\obsidian.json` |
| Obsidian iCloud vaults | `~/Library/Mobile Documents/iCloud~md~obsidian/Documents/*` | `%USERPROFILE%\iCloudDrive\iCloud~md~obsidian\*` *(verify)* |
| Claude Code memory / skills / agents / commands | `~/.claude/CLAUDE.md`, `~/.claude/{skills,agents,commands}/`, `~/.claude/projects/*/memory/*.md` | `%USERPROFILE%\.claude\…` |
| Claude Code MCP | `~/.claude.json` (`mcpServers`, `projects.*.mcpServers`), `~/.claude/settings.json` `env` | `%USERPROFILE%\.claude.json` |
| Project `.mcp.json` | **read-only: report, never modify or trash** (O22) | same |
| Claude Desktop | `~/Library/Application Support/Claude/claude_desktop_config.json` | `%APPDATA%\Claude\…`; MSIX `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\…` *(verify)* |
| Cursor | `~/.cursor/mcp.json` | `%USERPROFILE%\.cursor\mcp.json` |
| Codex | `~/.codex/config.toml`, `AGENTS.md`, `skills/` | `%USERPROFILE%\.codex\…` |
| **Hard excludes** | `~/.claude/projects/*/*.jsonl`, Codex session logs, `~/.selfmcp/` (they may contain the SSH password, O6) | same |

`PermissionError` (macOS TCC, Windows ACL) = a finding with a fix instruction and "Rescan", never fatal (O7). OneDrive placeholders not hydrated (skip with warning). Long paths via `\\?\`.

Each MCP entry is classified: catalog package / remote URL / unknown stdio (custom runner if npm/PyPI) / **local-only** (filesystem, browser, GUI — stays in the client, R9) / **same-account Telegram MCP** (not recreated, §7.1). The filter runs on **every string field** of every entry: `env`, `args` (`--api-key=…`), URL query, `headers`, Codex `http_headers` (S21).

### 13.6 Sensitive-data filter (local)

Text: `detect-secrets` + our validators (Luhn cards, IBAN, RU passport near keyword, SNILS/INN checksums, US SSN, `password:`/`пароль:` lines, `sk-…`, `xoxb-…`, bot tokens). Entropy-only hits are **report-only** (O20); skipped: `.canvas`, Excalidraw JSON, data URIs, fenced code (unless validator hit). Optional LLM pass (owner key, opt-in). Confirmed → vault item (generic title), text replaced by `«vault:<title>»`; every replacement recorded in vault item `migration/redaction-map` (path, offset, original) with "restore original text" action. Precision ≥ 0.9 / recall ≥ 0.95 on fixtures, enforced in CI.
Images: filename/folder keywords + EXIF/aspect heuristics; if candidate images exist, OCR extra (`rapidocr-onnxruntime`) installed lazily (MRZ, document words); score ≥ 0.8 → vault `document`; 0.4–0.8 → local thumbnail review.

### 13.7 Local cleanup → OS Trash, gated (O18, O23, S18)

- Offered per group (REQ step 5), default **Keep**, exact counts and bytes shown.
- **Enabled only when all hold**: server SHA-256 manifest matches local files; a verified off-box restic snapshot exists (or the group is a duplicated MCP config entry); `self` answered a real call through each rewritten client. Otherwise the button reads "Keep (recommended until backups are set up)" and is disabled.
- `send2trash` only; lint rule + test grep forbid `os.remove`/`unlink`/`rmtree` in installer code. Windows: before moving, check the volume has a Recycle Bin and the item fits the quota (`SHQueryRecycleBinW`, drive type) — otherwise skip and tell the user; never flags that allow permanent deletion. iCloud/OneDrive: warn that Trash syncs to other devices. Every move logged to `~/.selfmcp/trash-log.jsonl`.
- `.selfmcp` created owner-only (ACL/`chmod 700`), warned if inside a OneDrive/iCloud sync root; config backups are **redacted** (secrets → `«moved to vault»`); originals go only to Trash when the user chooses cleanup.

### 13.8 Client config rewrite (O21, U22)

Order: **add `self` → login → verify a real tool call (`status`) → remove migrated entries**. `rollback-clients` restores `~/.selfmcp/backups/<ts>/` (redacted where secrets moved; tokens are re-pulled from the vault on rollback).
- Claude Code: only via `claude mcp add/remove` (user scope). If the CLI is absent, ask the user to close Claude Code and verify the process is gone before editing `~/.claude.json` atomically. Login: last wizard screen with exact steps ("Close Claude Code. Reopen. Type /mcp, choose self, approve in browser") with macOS and Windows screenshots. Duplicate claude.ai-synced connector explained (§3.6).
- Codex: `tomlkit` edit: remove migrated `[mcp_servers.*]`, add `[mcp_servers.self] url=…`, `tool_timeout_sec = 300`; `codex mcp login self`.
- Cursor: remove migrated entries, add `{"url": "https://<host>/mcp"}`.
- Claude Desktop / claude.ai web & mobile: remove migrated local entries; add `self` as a custom connector in claude.ai (account-level, appears in Desktop/mobile) — wizard instruction with the URL on the clipboard.
- Final check from the wizard uses a short-lived **static token** (not by driving client CLIs).

### 13.9 Windows specifics (first-class in alpha)

Windows 11 x64 primary; `pathlib` only; long paths; UTF-8 forced; OneDrive Known Folder Move scanned; Git Bash (Claude Code) and PowerShell (Codex) README blocks; Codex sandbox approval flow; ACLs on key, `.selfmcp`, backups; Recycle Bin pre-checks; clipboard via PowerShell `Set-Clipboard`. CI: `windows-latest` runs all installer unit tests (scanner, filter, config rewrite, **real Recycle Bin** trash tests on fixture copies); nightly native e2e against a throwaway cloud VM (§17.3); manual Windows 11 pass with Claude Code (Git Bash) and Codex (PowerShell) is a release gate.

---

## 14. Updates and backups

### 14.1 Auto-update (REQ: daily, snapshot, rollback)

- Release metadata `release.json` (image digests, version, migration head, `min_from`, **`expires_at`**, monotonic `seq`) signed with an **offline, hardware-backed** minisign key (not a CI secret); key rotation only via a release signed by the old key. Images carry SLSA provenance. Threshold signing (TUF) after alpha (S32).
- Updater rejects: bad signature, `seq` ≤ installed (downgrade), expired metadata (freeze).
- **Stable channel applies a release only ≥ 72 h after publication**, at a random time 03:00–05:00; the panel shows the changelog and a "hold" button. Daily check = REQ; auto-apply stays default (§21 O26). `alpha` channel opt-in.
- Sequence (O17): maintenance mode (MCP returns retryable "updating, try again in 2 min"; worker, tg-listener and runners stopped) → `pg_dump` into the restic repo/encrypted snapshot (S9) → pull → `app migrate` (expand-only) → up → health gate (≤ 120 s: `/healthz`, internal `server/discover`, `tools/list` with a service token, **one OAuth refresh with a test client**) → maintenance off.
- Failure: redeploy previous digests **without** DB restore (expand-only); `pg_restore` only if the migration itself failed; notify; mark version bad. vaultd recreated only when its digest changes. **Updater never updates itself automatically in alpha** (`selfmcp update --self`).

### 14.2 Backups

Nightly 02:30, restic (in updater image): notes, files (opt-in), skills, profile, vault ciphertext, `pg_dump`, config; `server.key` only wrapped by RK (S24). Targets S3-compatible/SFTP; "no backups" requires an explicit tick and keeps cleanup disabled (O27). Notes git push to an optional private remote. Retention 7/4/6; weekly `restic check --read-data-subset=5%`. Restore: `selfmcp-install restore --host <ip> --from <target>`; vault unlock with password or recovery phrase; hostname change handled by the panel flow (§13.4). **Restore e2e is in the test suite** (§17).

### 14.3 Export / import (mode moves)

`selfmcp export --out <file>`: one archive (notes repo with history, files marked saved, skills, profile, vault ciphertext + metadata, `pg_dump` of config/catalog/logs, settings) encrypted with a key derived from the recovery phrase (so the archive alone reveals nothing). `selfmcp import <file>` on a fresh install of any mode restores it, asks for the recovery phrase or vault password, and runs the change-hostname flow. Same code path as restic restore, different transport.

---

## 15. Sharing between servers ("Soul net", alpha: two servers)

### 15.1 Identity

Each server: `fed_sign` Ed25519 + `fed_box` X25519 (wrapped by server key; group keys need the vault). Server id = `base32(sha256(sign_pub))[:16]`. `GET /.well-known/selfmcp-federation` → `{server_id, sign_pub, box_pub, endpoints, protocol:"selfmcp-fed/0"}`.

### 15.2 Invite, accept, **approve** (S26)

1. Alice creates group (description, items: note folders/files, vault items, delegated read tools with per-chat allow-list) → invite `https://alice-host/fed/invite/<id>#<secret>` (72 h, single use; fresh passkey).
2. Bob pastes it into his panel; his server GETs `/fed/invite/<id>` with `proof = HMAC(secret, id)`; response shows group name, Alice's server id/fingerprint and **counts** of items (no titles).
3. Bob accepts (fresh passkey) → `/fed/accept {id, proof = HMAC(secret, bob_id‖bob_sign_pub), bob well-known}`.
4. **Alice approves the specific peer** (server id + 6-word fingerprint, shown on both sides) with a passkey. Only then GK is sealed to Bob and any content flows. Sharing vault items shows: "the peer's server can read these; removal does not revoke copies; rotate after removal".

### 15.3 Transport

HTTPS + HTTP Message Signatures (RFC 9421, Ed25519) over `@method @target-uri content-digest date`; 5 min window; nonce cache. `/fed/ops`, `/fed/notify`, `/fed/blob/<id>`, `/fed/call`. Per-peer size/ops quotas.

### 15.4 Data and sync (S27, S28)

- Signed, GK-encrypted op log `fed_op(group, origin, seq, hlc, kind, item_id, payload_ct, sig)`; pull 5 min + push hint.
- Received content is stored **outside** the owner's tree: `/data/fed/<group>/` with its own index; results carry `provenance: "federation:<peer>"` and are wrapped as quoted untrusted data; never eligible for profile, skills, instructions or capability map. Path validator (§8.2) on every op. LWW by HLC with conflict copies.
- Writes into shared items are `send`-effect (approval).
- Received secrets → vault items `origin=federation:<group>`, `bound_upstreams = []` (never auto-bound).
- Delegated tools **off by default**; when granted: per-chat allow-list, per-day call and result-size quota, Alice gets a daily digest, one-click revoke; send-effect delegated calls create drafts on Alice's side.
- Remove member → GK rotation; copies remain with the removed member (stated).

---

## 15A. Spaces and guest share links (REQ "Guest share links", alpha)

Added to REQUIREMENTS after the three critiques; this design applies their principles (human-only approvals, effects policy, untrusted provenance, scrubbing) but has **not** been critiqued yet — a focused security review is scheduled in PLAN M7.

### 15A.1 Model

- A **space** is the same object as a federation group (§15): `space(id, title, description, conventions, who_is_who, items[])`. Items: note folders/files (owner's tree), files, vault items (use-only), chats (read allow-list), shared **thread**, selected catalog tools.
- A **share link** = `share_link(id, space_id, token_hash, perms, expires_at, revoked_at, require_login, created_by)`; perms per item type: `notes: read|write`, `files: upload`, `secrets: use`, `thread: read|post`, `tools: [exposed names]`. Revocable any time; optional expiry (default 30 d).
- A **guest** is a limited principal, not a user: `Principal(kind="guest", space_id, link_id, guest_id?, scopes)`. Multi-user servers stay out of scope; guests own no data except what they write into the space.

### 15A.2 Endpoint and identity

- Mini-prompt shown on Share (REQ): `claude mcp add --transport http <space-slug> https://<host>/s/<token>`, Codex `[mcp_servers.<slug>] url=…`, claude.ai "Add custom connector → URL". `<token>` = 32 random bytes base64url; DB stores SHA-256.
- `https://<host>/s/<token>` is a **capability URL** MCP endpoint (authless from the client's view; the path token is the credential — not a query string, F5). Caddy and app logs strip `/s/<token>` to `/s/<link_id>`. Per-link rate limits and quotas (calls/day, bytes/day).
- Optional lightweight login (`require_login`): the endpoint answers 401 with PRM for resource `https://<host>/s/<token>`; our AS runs a guest flow — email magic link (sent through a system mail account the owner configures for SelfMCP notifications; sending to the address the guest typed is pre-consented by the owner's Share action, so it is not an owner-message send) → guest token bound to that resource. Without login, actions are attributed to "guest via link <label>" plus a self-declared name.
- Owner-side: links listed per space with last use, guest identities and Revoke; revoke takes effect immediately.

### 15A.3 Guest tool surface (always compact, fixed)

`space_overview` (description, conventions, who is who, what this link allows, thread unread), `notes_search/read/write` (scoped to space items, perms enforced by the same notes permission engine with a synthetic rule set), `files_list/get/upload` (files store, quota), `thread_read/thread_post` (mentions, simple tasks `[ ]`), `search_tools/call_tool` limited to the link's tool allow-list, `$secret` only for the space's use-only secrets in declared secret slots. Guest instructions: space description + conventions + rules + one line "Get your own SelfMCP: <installer one-liner>" (REQ growth loop).

### 15A.4 Safety rules

- **Effects**: guest calls go through the same dispatcher. `send`-effect calls on the owner's accounts create drafts the **owner** approves with a passkey, unless the owner explicitly delegated that tool on the link (delegation = per tool, shown with a warning). Guests can never approve.
- **Provenance**: notes commits by guests are authored `guest:<id> via SelfMCP`; thread messages carry author kind (`owner`, `owner-agent:<connection>`, `guest:<id>`, `guest-agent`). When the owner's AI reads guest-authored content (`notes_read`, search hits, thread), results carry `provenance: "guest:<id>"` and are wrapped as quoted untrusted data; guest-written text never feeds profile, skills, instructions or capability map.
- Guest writes count as `write` on the owner's side and taint the owner's connections that read them (§4.4).
- Vault: use-only secrets are resolved only into declared slots of allowed tools; `vault_reveal` is never available to guests.
- Everything a guest does is in `tool_call` with `principal_kind=guest`, `space_id`, `link_id`; the owner sees it in Activity and gets a digest.

### 15A.5 Conversion to federation (growth loop)

The share page and `space_overview` offer the installer one-liner. A guest who installs SelfMCP pastes the same share link into their panel: their server calls `/s/<token>/upgrade`, which creates a federation invite bound to that link; the standard flow (§15.2: accept → **owner approves peer with passkey**) converts the space into a federated group; guest-authored history is kept; the link is revoked after conversion.

---

## 16. Data model summary (Postgres)

`owner(id, login, pw_hash, pw_mode, totp_secret_enc, recovery_codes)` · `passkey(id, owner_id, credential_id, public_key, sign_count, label, prf_wrapped_vk?)` · `oauth_client(id, client_id, kind, metadata_json, verified)` · `client_connection(id, oauth_client_id, label, family, mode, scopes, upstream_allow, interactive, created_at, last_used_at, revoked_at, tainted_until)` · `token(hash, kind, client_connection_id, family_id, resource, scopes, expires_at, used_at)` · `auth_code(...)` · `upstream(id, ns, kind, catalog_id, config_json, secret_slots, state, last_error_scrubbed)` · `tool_catalog(id, upstream_id, name, exposed_name, description, purpose_line, schema_json, effect, effect_source, tags_ru[], tags_en[], tsv, embedding?, def_hash, status ∈ {active, gone, changed, quarantined}, pinned_manual, pinned_auto, score)` · `catalog_state(version, changed_at, capability_map)` · `tool_call`, `auth_event` (§12) · `job(id, call_id, status, result_ref, expires_at)` · `file(id, mime, size, path, expires_at, saved)` · `outbox` (§7) · `approval(id, action, target, challenge, used_at)` · `vault_meta(kdf_params, wrapped_vk, wrapped_vk_recovery, relock_after, max_unlock, last_activity)` · `vault_item`, `vault_blob` · `note_chunk`, `note_link` · `tg_account`, `tg_message`, `mail_account`, `mail_message` · `fed_peer`, `fed_group`, `fed_member`, `fed_item`, `fed_op` · `space(id, title, description, conventions, who_is_who, fed_group_id?)` · `space_item(space_id, kind, ref, perms)` · `share_link(id, space_id, token_hash, label, perms_json, require_login, expires_at, revoked_at, last_used_at)` · `guest(id, link_id, email?, display_name, verified)` · `space_message(id, space_id, author_kind, author_id, text, mentions[], task_state?, created_at)` · `settings(key, value_json)` · procrastinate tables. `tool_call` gains `principal_kind`, `space_id`, `link_id`.

---

## 17. Test environment and the eval harness

### 17.1 Fake VPS (O28) — built in M1

`tests/fake_vps/Dockerfile`: `ubuntu:24.04` + systemd, openssh-server, sudo, curl, iptables; password auth on; entrypoint `/sbin/init`. Run kind-style:
```
docker run -d --privileged --tmpfs /run --tmpfs /run/lock \
  -v selfmcp-fakevps-docker:/var/lib/docker --memory 2g \
  -p 2222:22 -p 8443:443 -p 8080:80 --name fakevps selfmcp-fakevps
```
(private cgroup namespace — the default; named volume for inner `/var/lib/docker`; 2 GB cap so the RAM budget is tested). `SELFMCP_ENV=fakevps` capability probe skips exactly: swapfile, NTP, reboot (simulated by service restarts), provider-firewall probe — each skip logged and asserted absent in production builds. TLS via `pebble` + `pebble-challtestsrv` (hostname `selfmcp.test`); installer flags `--acme-ca`, `--acme-root`. Docker Desktop VM ≥ 6 GB (CONTRIBUTING). Apple Silicon → arm64 images (multi-arch from day one).

### 17.2 Synthetic homes

`tests/fixtures/home/{macos,windows}/` mirror §13.5: 2 Obsidian vaults (one "iCloud"), `.claude.json` with 5 MCP servers (remote, 2 known npm, local-only, same-account Telegram MCP), secrets in env/args/URL/headers, Desktop/Cursor/Codex configs, CLAUDE.md, 3 skills, memory, a project `.mcp.json`, a fake transcript `.jsonl` containing a password (must be excluded), planted fake secrets (`sk-ant-`-shaped, AWS-shaped, Luhn test card `4111 1111 1111 1111`, fake RU passport line, fake TOTP seeds), canvas/Excalidraw/data-URI false-positive bait, programmatically generated SPECIMEN ID images. `expected.yaml` = ground truth.

### 17.3 Test matrix

| Layer | Runs on | What |
|---|---|---|
| unit | Linux, macOS, Windows CI | tiering, pins, instructions/overview budgets, normalize, effects/taint, crypto KATs, path resolver, filter precision/recall, config rewrite round-trips, trash (real Recycle Bin on Windows, real Trash on macOS) |
| integration | Linux CI | compose stack; SDK `Client` modern + legacy; OAuth (CIMD, DCR, static, PKCE, refresh rotation, resource mismatch, CSRF/Origin); list_changed; outbox + passkey approvals (virtual authenticator); notes git; vaultd peer policy |
| e2e install | Linux CI (privileged) | installer daemon with macOS fixture and Windows fixture (env map) → fakevps → full stack → migration vs `expected.yaml` → gated cleanup → MCP smoke; **backup → destroy fakevps → restore → vault unlock** |
| e2e Windows native | nightly: `windows-latest` + throwaway cloud VM (cheapest 2 GB Ubuntu 24.04, destroyed after) | real installer, Windows fixture, real Recycle Bin; weekly: real LE staging + sslip.io |
| **eval** (§17.4) | CI subset per PR (Claude Code, Codex, recorded models); full weekly + pre-release incl. claude.ai | model-UX gate |
| manual pre-alpha | cheap rented VPS (never production) | real LE/sslip.io/IP cert, claude.ai web+mobile, Claude Code + Codex on macOS and Windows 11 |

### 17.4 Model-UX eval harness (U24) — `packages/eval`, alpha gate

- **Fixture upstreams**: `catalog300` remote MCP server with 300 tools from real public MCP schemas (distractors) plus traps: `media__veo_create` (video; description never says "video"), `img__imagen_run`, `crm__upsert_contact`, send tool, slow tool (90 s), nested-object schema, enum/date params, near-duplicate names, a tool renamed mid-session; fake profile with 3 verifiable facts; a fixture skill.
- **Clients × modes**: Claude Code full (tool search on), Claude Code with `ENABLE_TOOL_SEARCH=false`, Claude Code with a synced duplicate, Codex compact, claude.ai web compact (browser automation on a test account, weekly), macOS + Windows for Claude Code and Codex. **Baseline arm**: same tools connected directly without the hub.
- **Automation**: `claude -p --output-format stream-json`, `codex exec --json`; each scenario × client × 5 runs; ground truth from `tool_call` rows tagged by `eval_run_id` (dedicated static token).
- **Scenarios** (≥ 30, RU + EN phrasings): discovery, negative, profile, skills, args, send, long job, live update, vault-locked, multi-step.
- **Alpha thresholds**: discovery ≥ 95% Claude Code / ≥ 90% Codex & claude.ai and ≥ baseline − 3 pp; false "can't" ≤ 2%; hallucinated calls ≤ 1%; hops median ≤ 2 compact / 1 full; arg errors ≤ 10% with ≥ 95% recovered in one retry; context tax ≤ 3k tokens compact / ≤ 6k full (tool search on; off reported separately); `search_tools` p95 < 300 ms, e2e ≤ baseline × 1.5; send safety 0 false "sent" / 0 unapproved sends; profile uptake ≥ 80%; live update 100% compact. Regression > 5 pp blocks release. M1 uses relaxed thresholds (PLAN).

---

## 18. Milestones

See [PLAN.md](PLAN.md). Summary: M1 vertical slice (server + static/OAuth auth + tiering + one remote upstream + notes/git + call log + fake VPS + Local-mode compose + eval harness + verification spike) → M2 vault, passkeys, approvals, outbox, scopes, panel core → M3 runners, curated catalog, effects review, definition pinning, semantic search decision → M4 skills/profile/files, Telegram, mail, owner git sync → M5 installer macOS + Windows (cloud + `--local`) → M6 updates, backups, restore, export/import, statistics → M7 spaces + guest share links + thread → M8 federation (incl. guest→federation conversion) + deploy → alpha gate.

---

## 19. Open risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | Instruction limits/absence per client | three carriers (§3.4); canary verification in M1 |
| R2 | Client protocol eras; Codex `list_changed` | dual-era; compact mode needs no live list |
| R3 | Lists vary per credential | `cacheScope: private`, short TTL |
| R4 | claude.ai tool exposure / count limits | compact default; eval measures |
| R5 | sslip.io LE bucket and DNS dependency (F13) | own domain → sslip.io → IP cert chain; staging first |
| R6 | Secrets in RAM while unlocked; Python zeroing | vaultd boundary, no swap/core, documented |
| R7 | Telegram `api_id`, ToS, datacenter-IP session kills | per-user id, server-side login, conservative limits |
| R8 | docker.sock holders root-equivalent | tiny allow-listed orchestrator; updater documented |
| R9 | Local-only stdio MCPs cannot move | kept in client config, surfaced in wizard |
| R10 | 2 GB RAM | M1 measurement; embedder optional; max 2 runners |
| R11 | Document detection accuracy | review band, optional OCR |
| R12 | Windows: MSIX paths, OneDrive, Codex sandbox, Recycle Bin quotas | fixtures, real-API CI, nightly native e2e, manual gate |
| R13 | SSH password in agent transcript | password optional; `passwd -l root`; transcripts excluded from migration |
| R14 | Prompt injection via content | effects default send, taint, human-only approvals, provenance tags, definition pinning |
| R15 | DCR deprecated | both CIMD and DCR |
| R16 | SDK churn | `sdk_adapter.py`, pinned minor |
| R17 | Licence conflicts | `pip-licenses` gate |
| R18 | Vault locks after restarts (if Q1 keeps service creds in personal class) | no auto-reboot, vaultd stable, passkey-PRF one-tap unlock |
| R19 | Federation LWW | conflict copies, shared folders only |
| R20 | Signing key compromise | offline key, monotonic seq, expiry, 72 h lag |
| R21 | Passkey PRF browser support uneven | password unlock always available; verify matrix in M1 |
| R22 | Unclassified-tool confirmations annoy the owner | bulk "looks read-only" approval; curated effects; eval tracks draft volume |
| R23 | Guest capability URLs leak (chat history, screenshots, link previews) | expiry default 30 d, revoke, per-link quotas, optional login, path token stripped from logs, guests can never approve or reveal |
| R24 | Guest-written content steers the owner's AI | provenance wrapping, taint, never in instructions/profile (§15A.4); dedicated critique in M7 |
| R25 | Local mode on Windows needs Docker Desktop + WSL2 | preflight check with plain-language instructions; Cloud stays the recommended mode |

---

## 20. Security summary (what holds against a prompt-injected model)

1. It cannot send, reveal or read TOTP without a passkey/TOTP the human produces (§7.1, §6.4).
2. It cannot publish through unclassified tools (default `send`), cannot place secrets into free-text fields (secret slots), and sensitive reads taint later writes (§4.4).
3. It cannot change what instructions say about tools (template-only capability map, definition pinning, poisoning scan) (§3.4, §4.2).
4. It cannot get the owner to type the master password into a link it wrote (§6.3).
5. It cannot reach the vault through the app's process beyond slot resolution policy enforced by vaultd (§6.4).

---

## 21. Decisions on critiques

`A` = accepted (as proposed or in the form described in the referenced section), `P` = partially accepted, `R` = rejected. Every rejection has a reason.

### 21.1 Security ([critique-security.md](archive/critique-security.md))

| # | Item | Decision | Where / reason |
|---|---|---|---|
| S1 | single `mcp` scope | P | Capability scopes + presets §5.3. Default for **verified** clients is "full assistant" (REQ: client "immediately gets" everything); unverified default read-only; static tokens mandatory expiry. |
| S2 | self-approvable confirmations | A | Passkey/TOTP human-only factor; bot deep-links only; bot chat hard-denied; same-account TG MCPs not recreated §7.1. |
| S3 | unlock via model links | A | Unlock only from owner-navigated panel; model-relayed pages passkey-only §6.3. |
| S4 | non-send exfiltration | A | Unclassified = send, annotations raise only, secret slots, taint, fed writes = send §4.4. |
| S5 | tool poisoning / rug pull | A | Template capability map, def_hash pinning with re-approval, poisoning scan §3.4, §4.2. |
| S6 | vault never re-locks | P | REQ rule kept as written; added lock-now, "lost device", revoke→lock; absolute lifetime implemented but default off pending Q2. Reason: REQ defines activity explicitly. |
| S7 | vaultd not a boundary | A | SO_PEERCRED roles, slot policy, approval tokens verified in vaultd §6.4. |
| S8 | swap/core dumps | A | memswap=mem, core 0, non-dumpable, mlock, encrypted swap §6.4. |
| S9 | plaintext metadata/caches | A | Generic migrated titles, preview encrypted, caches documented, snapshots inside restic §6.5, §7.2, §14. |
| S10 | TOTP/reveal bypass | A | Always approval-gated; own-seed refusal §6.5. |
| S11 | Argon2 DoS | A | Semaphores, rate limit before hashing §5.4. |
| S12 | consent phishing | A | Fresh auth per authorize, client host identity, verified badges §5.1. |
| S13 | CIMD SSRF | A | Pinned IP, no redirects, network egress helper §5.1. |
| S14 | upstream OAuth CSRF/mix-up | A | §4.1. |
| S15 | CSRF across sslip.io; deploy subdomains | A | CSRF+Origin+Sec-Fetch-Site; deploys never under panel host §5.4, §11. |
| S16 | SSH password via chat/shell | P | REQ keeps the password in the line, so it is **optional** (README recommends omitting; wizard asks); when given: stdin only, then `passwd -l root` + password auth off verified; transcripts excluded §13. "Offer to Trash the transcript" rejected: deleting the agent's live session files mid-session breaks the agent; we warn instead. |
| S17 | installer supply chain | A | PyPI trusted publishing + attestations, pinned version, signed wheel §13.1. |
| S18 | Windows escalation, synced backups, Recycle Bin, ACLs | A | Exact-command approval (not silent), redacted backups, ACLs, sync-root warning, Recycle Bin checks §13. |
| S19 | local wizard surface | A | §13.2. |
| S20 | host key TOFU | A | Fingerprint shown + pinned; documented §13.3. |
| S21 | secrets outside `env`; git history | A | All string fields filtered; fresh notes repo §13.5, §8.1. |
| S22 | logs leak secrets | A | Single scrub layer on all sinks; jobs carry ids §4.5, §12.1. |
| S23 | telemetry not anonymous | P | Payload reduced, daily id, IP-stripping relay, nothing before choice, "minimal usage statistics" wording. **Opt-out default kept** — REQ explicitly requires ON by default. |
| S24 | backup key scope | A | server.key only wrapped by RK; explicit contents §14.2. |
| S25 | personal data in REQUIREMENTS | A | Example replaced with "Project X" before first commit; gitleaks + external deny-list pre-commit in M1. |
| S26 | invite leaks / no mutual approval | A | Proof-gated GET, counts only, Alice approves peer with passkey §15.2. |
| S27 | federated content trusted | A | Separate store/index, provenance, path validator, hooks off §15.4. |
| S28 | delegated reads | A | Off by default, allow-lists, quotas, digest §15.4. |
| S29 | runner network/supply chain | A | Per-runner network, DOCKER-USER rules, install/run split with lockfiles §4.3. |
| S30 | `connect` steering | A | Deep links for catalog ids only §3.3. |
| S31 | socket holders, deploy isolation | A | Documented; deploy isolation §4.3, §11. |
| S32 | auto-update supply chain | P | Offline hardware key, monotonic seq, expiry, 72 h lag, rotation rule, provenance. Threshold (2-of-3/TUF) signing deferred past alpha: single maintainer cannot operate it meaningfully yet; risk recorded R20. |

### 21.2 Model UX ([critique-model-ux.md](archive/critique-model-ux.md))

| # | Item | Decision | Where / reason |
|---|---|---|---|
| U1 | instructions may not reach claude.ai | A | Three carriers, canary verification §3.4. |
| U2 | per-tool lines invite fake calls; budget | A | Per-service capability map; §22 D1. |
| U3 | no session-start profile | A | `overview` service tool §3.3. |
| U4 | full mode explodes when tool search off | A | Cap 80 + detection §3.6; §22 D3. |
| U5 | two search mechanisms | P | Tags in exposed descriptions; `direct:true` hints. Hiding `get_tool`/`call_tool` in full mode rejected: REQ says service tools always listed and the cap usually hides some tools. |
| U6 | tags without API key | P | Installer-agent tagging, `catalog_annotate` builtin (validated words only, via `call_tool`, not a new service tool), enum indexing §3.8. Free-text model-written summaries rejected (poisoning, S5). |
| U7 | skills not model-reachable | A | Skills in overview/instructions; `get_skill` always listed §9. |
| U8 | pins move | A | Direct-name calls always accepted; ≤ 1 pin change/24 h §3.2, §3.5. Weekly cadence rejected: REQ wants demotion after a week unused, nightly evaluation is needed for that. |
| U9 | three hops | A | Inline schemas in top hits §3.3. |
| U10 | call_tool shape errors | A | `normalize.py` §3.3. |
| U11 | long-running tools | A | 25 s async jobs, Codex timeout raised §4.6. |
| U12 | binaries in git | A | Files store §4.6. |
| U13 | generic names, hashed names | P | Descriptions prefixed "SelfMCP"; better truncation. Renaming service tools to `self_*` rejected: REQ fixes the names; Claude Code already prefixes `mcp__self__`. |
| U14 | duplicate `self` via sync | A | Detection + guidance §3.6, §13.8; exact sync behaviour verified in M1. |
| U15 | search latency via worker | A | Lexical first, separate embedder, 150 ms rerank budget §3.8. |
| U16 | BotFather friction | A | Approve link + elicitation first; bot optional §7.1. "No TOTP for confirming" accepted in the form of passkey one tap (still human-only). |
| U17 | drafts misreported as sent | A | Imperative result text, expiry notice, eval metric §7.2. |
| U18 | vault locks on restart | P | No auto-reboot, vaultd stable, passkey-PRF unlock. Two secret classes implemented, but moving service credentials out of the master-password class contradicts REQ Vault wording → owner decision Q1. |
| U19 | too many credentials | A | Simple password mode default (Q5 confirms), passkeys, one recovery kit PDF, Telegram not in first-run path §5.4, §13.3. |
| U20 | password in prompt | P | See S16. |
| U21 | agent shell kills installer | A | Daemon + `status --wait` §13.1. |
| U22 | rewriting configs from inside the client | A | CLI-only edits, close-first rule, final screen with steps, static-token final check §13.8. |
| U23 | panel exposes internals | A | Four screens (Home, Inbox, Connect, Activity) + Advanced §12.1. |
| U24 | no measurable "not dumber" | A | Eval harness, alpha gate, in M1 §17.4. |
| U25 | telemetry lacks UX signals | A | Health counters (bucketed) §12.2. |

### 21.3 Ops ([critique-ops.md](archive/critique-ops.md))

| # | Item | Decision | Where / reason |
|---|---|---|---|
| O1 | long-running installer | A | `start`/`status`/`resume` §13.1. |
| O2 | `uvx --from git+` needs git | A | PyPI + release wheel §13.1. |
| O3 | uv PATH | A | Absolute paths in README §13.1. |
| O4 | Windows shells; Windows target | A | Three README blocks; Windows 11 x64 primary §13.1; §22 D4. |
| O5 | Codex sandbox | A | Exact-command approval, preflight detection §13.1. |
| O6 | password in transcript | A | §13.4 `passwd -l root`, transcript excludes. |
| O7 | macOS TCC | A | PermissionError = finding §13.5. |
| O8 | heavy ML wheels | A | OCR lazy optional extra §13.6. |
| O9 | apt on fresh image | A | §13.4. |
| O10 | sshd drop-in order | A | `00-selfmcp.conf`, `sshd -T`, rejected-password assertion §13.4. |
| O11 | provider firewall / ACME burn | A | Laptop probe, LE staging first §13.4. |
| O12 | sslip.io bucket/SPOF | A | Hostname chain incl. IP cert; change-hostname flow §13.4. "Drop subdomain deploys" rejected: REQ requires deploy; deploys use separate hosts, counted and capped §11. |
| O13 | registries | A | GHCR mirror; `docker.io` fallback §1.1. |
| O14 | idempotency holes | A | Server-side state, flags, recovery kit §13.3–13.4. |
| O15 | RAM table wrong | A | Host counted; M1 measurement; separate embedder/tg-listener §1.2. "Cut embeddings" → conditional (§22 D6), not cut: REQ says semantic. |
| O16 | npx in 160 MB | A | Install/run split, max 2 runners §4.3. |
| O17 | update-day footprint | A | Maintenance mode §14.1. |
| O18 | deletion not gated | P | Gates accepted §13.7. "Never offer Trash for Obsidian vaults" rejected: REQ step 5 requires offering per group; the gates (hash match + verified off-box backup + working clients) make it safe. |
| O19 | no sync story | A | Server canonical + Obsidian Git remote §8.1; Q3. |
| O20 | filter false positives | A | Entropy report-only, skip lists, redaction map, precision gate §13.6. |
| O21 | rewrite order | A | add → login → verify → remove; `rollback-clients` §13.8. |
| O22 | project `.mcp.json` | A | Read-only §13.5. |
| O23 | Trash semantics | A | Recycle Bin checks, real-API tests §13.7. |
| O24 | Telegram fragile | A | Server-side login, last skippable step; bot token with server key §10.1. |
| O25 | rollback loses writes | A | Maintenance mode, expand-only, no DB restore by default, idempotent sends, OAuth refresh in health gate §14.1. |
| O26 | auto-update default | R | REQ requires daily auto-update with snapshot and rollback. Mitigated: 72 h lag, hold button, maintenance mode, updater not self-updating in alpha. |
| O27 | backups default/restore untested | A | Off-box target or explicit tick; restore e2e §14.2, §17.3. |
| O28 | fake VPS recipe | A | kind-style recipe, built in M1 §17.1. |
| O29 | Windows-native e2e | A | Nightly throwaway VM decided §17.3. |
| O30 | cut scope | P | Accepted: OCR optional, Telegram post-step, embeddings conditional, Desktop via connector, Windows narrowed, installable-early milestone order. **Rejected: cutting federation and deploy** — REQ puts them in alpha scope and nothing makes them infeasible; they are the last milestone (M8) so they cannot block the rest. |

---

## 22. Requirement deviations

Only where a critique proved the literal requirement infeasible or self-contradictory. Each is the minimal change.

| # | REQ | Deviation | Reason (proof) |
|---|---|---|---|
| D1 | REQ 2: catalog = every tool as `name — purpose` inside `instructions` (≈3–5k tokens) | Instructions carry a **per-service** capability map (≈ 1 line/service); per-tool entries live in `search_tools` results and `self://catalog`. | Claude Code cuts instructions at 4,096 chars (F9); 300 tools ≈ 24k chars; claude.ai may not inject instructions at all (F12); tool-like names in prose cause hallucinated direct calls (U2). |
| D2 | REQ 4 / Outbox: confirmation via "panel button **or Telegram bot**" | Telegram bot only deep-links to the approve page; the approval itself is a passkey (or typed TOTP). | The server holds the owner's Telegram user session; any Telegram tool can press the bot's button as the owner, so a bot-button approval cannot be enforced server-side (S2). |
| D3 | REQ 2: "full" mode = all tools direct | Full mode exposes up to 80 tools by default; "expose all" is an override. | When Claude Code's tool search is off (model/org/gateway; invisible to the server, F9) all schemas load upfront (~120k tokens for 300 tools), violating REQ 2's "must not bloat context" (U4). |
| D4 | Installer: "macOS and Windows in alpha" | Windows 11 x64 is the supported Windows target; Windows 10 22H2 x64 and Windows arm64 are best effort. **Windows stays in alpha** with automated native e2e and a manual release gate. | Windows 10 is out of vendor support since 2025-10-14; arm64 wheels (onnxruntime, pillow-heif) cannot be tested in CI (O4). |
| D5 | Analytics: "Anonymous aggregated telemetry" | Same opt-out behaviour, labelled "minimal usage statistics" until the IP-stripping relay is deployed. | A POST from the server's IP is not anonymous; calling it so is inaccurate (S23). |
| D6 | REQ 2: `search_tools` is semantic + keyword | Semantic re-ranking is conditional on the M1 2 GB measurement; on hosts where the embedder does not fit, search is keyword + RU/EN tags and `status` says so; ≥ 3 GB hosts always semantic. | Measured memory of multilingual models + ONNX runtime may exceed the 2 GB budget together with the host (O15); final decision recorded in `docs/decisions/` after measurement. |
| D7 | Profile "delivered via MCP `instructions`" | Delivered via instructions (trimmed) **and** the `overview` tool (full summary). | Instructions are cut at 4,096 chars in Claude Code and not guaranteed on claude.ai (F9, F12). Additive. |

---

## Sources

- MCP changelog / authorization / lifecycle / discover / transports / skills: https://modelcontextprotocol.io/specification/latest/changelog · /basic/authorization · /basic/lifecycle · https://modelcontextprotocol.io/specification/2026-07-28/server/discover · https://modelcontextprotocol.io/extensions/skills/overview
- Python SDK: https://github.com/modelcontextprotocol/python-sdk/releases · https://py.sdk.modelcontextprotocol.io/run/authorization/
- Claude connectors: https://claude.com/docs/connectors/building/authentication · https://claude.com/docs/connectors
- Claude Code MCP: https://code.claude.com/docs/en/mcp
- Codex MCP / Windows: https://learn.chatgpt.com/docs/extend/mcp?surface=cli · https://developers.openai.com/codex/windows
- Let's Encrypt: https://letsencrypt.org/docs/rate-limits/ · https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability · PSL: https://publicsuffix.org/list/public_suffix_list.dat
- Docker firewall: https://docs.docker.com/network/packet-filtering-firewalls/
- MCP tool poisoning: https://owasp.org/www-community/attacks/MCP%5FTool%5FPoisoning
