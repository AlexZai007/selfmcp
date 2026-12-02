# SelfMCP — alpha architecture

Status: draft v1, 2026-12-02. Scope source of truth: [REQUIREMENTS.md](REQUIREMENTS.md). Where this file and REQUIREMENTS disagree, REQUIREMENTS wins and this file gets fixed.
This repository is public: no personal data, real hostnames, IPs or account names in code, fixtures, docs or commit messages. Examples use `203.0.113.0/24` (TEST-NET-3), `example.com`, `alice`/`bob`.

Conventions: **MUST** = alpha blocker; *(verify)* = fact or library behaviour to re-check in milestone M0 before code depends on it.

---

## 0. Facts this design depends on (checked 2026-12-02)

| # | Fact | Source |
|---|---|---|
| F1 | Current MCP revision is **2026-07-28**. It is stateless: no `initialize` handshake, no `Mcp-Session-Id`; every request carries `_meta` with `io.modelcontextprotocol/protocolVersion`, `clientCapabilities`, and SHOULD carry `clientInfo`. New `server/discover` (MUST implement). | [changelog](https://modelcontextprotocol.io/specification/latest/changelog) |
| F2 | Server → client change notifications (`tools/list_changed`, `prompts/list_changed`) go over `subscriptions/listen`, a long-lived POST response stream; the GET SSE endpoint is gone. List results carry `ttlMs` + `cacheScope`. | same |
| F3 | Dual-era servers MAY serve legacy (`initialize`, ≤2025-11-25) and modern clients on one endpoint. | [versioning](https://modelcontextprotocol.io/specification/latest/basic/lifecycle) |
| F4 | `instructions` is a field of `DiscoverResult` (modern) / `InitializeResult` (legacy). | [server/discover](https://modelcontextprotocol.io/specification/2026-07-28/server/discover) |
| F5 | Auth: server MUST serve RFC 9728 Protected Resource Metadata; AS MUST serve RFC 8414 or OIDC discovery; clients MUST send RFC 8707 `resource`; PKCE S256; AS SHOULD return `iss` (RFC 9207). **Client ID Metadata Documents (CIMD) are the SHOULD; Dynamic Client Registration (DCR) is deprecated but MAY be supported.** Tokens MUST be audience-bound; never in query string. | [authorization](https://modelcontextprotocol.io/specification/latest/basic/authorization) |
| F6 | Official Python SDK: `mcp` 2.x (2.0.0 on 2026-07-28, 2.3.0 latest), dual-era out of the box; `FastMCP` renamed `MCPServer`; new `Client`. 1.x is security-fixes only. | [releases](https://github.com/modelcontextprotocol/python-sdk/releases) |
| F7 | SDK v2 is a resource server: `MCPServer(token_verifier=..., auth=AuthSettings(issuer_url, resource_server_url, required_scopes, validate_token_resource=True))`, serves `/.well-known/oauth-protected-resource/mcp` and the 401 challenge automatically. The embedded `auth_server_provider=` is legacy, "new servers should not reach for it". | [SDK auth guide](https://py.sdk.modelcontextprotocol.io/run/authorization/) |
| F8 | claude.ai / Desktop / mobile: auth types `oauth_dcr` and `oauth_cimd` by default; CIMD used only if AS metadata has `client_id_metadata_document_supported: true` **and** `none` in `token_endpoint_auth_methods_supported`; redirect `https://claude.ai/api/mcp/auth_callback`; 401 required (header on 200 ignored); only first `authorization_servers` entry used; 10 s timeout on discovery/registration/token, 30 s on refresh; refresh tokens must rotate for public clients; `/token` must accept form-urlencoded; egress from `160.79.104.0/21`; static header auth is beta for limited orgs only. | [Claude connector auth](https://claude.com/docs/connectors/building/authentication) |
| F9 | Claude Code: `claude mcp add --transport http <name> <url> [--header "Authorization: Bearer …"] [--scope user]`; config in `~/.claude.json` (user/local) or `.mcp.json` (project); OAuth via `/mcp` or `claude mcp login <name>`; uses its own CIMD (`https://claude.ai/oauth/claude-code-client-metadata`) and loopback redirect `http://localhost:<any>/callback` and `http://127.0.0.1:<any>/callback` (match port-agnostic). Refreshes tools/prompts on `list_changed` without reconnect. Tool search on by default (tools deferred, names + server instructions loaded). **Server instructions and upfront tool descriptions are cut at 4,096 chars; deferred tool descriptions at 16,384.** Per-tool `_meta["anthropic/alwaysLoad"]`. MCP prompts appear as `/self:<prompt>`. Results >50,000 chars are spilled to a file; `anthropic/maxResultSizeChars` per tool. Supports Skills-over-MCP (beta, ≥ v2.1.331). | [Claude Code MCP docs](https://code.claude.com/docs/en/mcp), F8 |
| F10 | Codex CLI: `~/.codex/config.toml`, `[mcp_servers.<name>] url=…, bearer_token_env_var=…, http_headers={…}, env_http_headers={…}`; `codex mcp login <name>` (`--no-browser` supported); OAuth incl. DCR/CIMD per localized docs *(verify in English)*; reads `instructions`, advises first **512 chars** self-contained. `list_changed` handling **not confirmed** *(verify)*. 2026-07-28 support reported opt-in from v0.147 (third-party) *(verify)*. | [Codex MCP docs](https://learn.chatgpt.com/docs/extend/mcp?surface=cli), [summary of zh docs](https://developers.openai.com/zh-Hans/docs/extend/mcp) |
| F11 | Skills extension `io.modelcontextprotocol/skills` (SEP-2640 Final): `skills/list`, `skills/get`, files via `resources/read` with `skill://` URIs, SHA-256 manifest. | [skills ext](https://modelcontextprotocol.io/extensions/skills/overview) |

Consequences that shape everything below:
1. SelfMCP is a **dual-era** server (modern 2026-07-28 + legacy 2025-11-25/2025-06-18) — clients in the wild are mixed (F3, F10).
2. Our AS is our own code next to the RS; the SDK only verifies tokens (F7).
3. AS supports **CIMD + DCR + pre-registered static clients** (F5, F8, F9).
4. Instructions have a hard practical ceiling of **4,096 chars in Claude Code** and a **512-char "headline"** for Codex (F9, F10). The ≈3–5k-token catalog from REQUIREMENTS cannot live in instructions for Claude Code — see §3.4.

---

## 1. Components

```
 Clients (Claude Code, claude.ai web/desktop/mobile, Codex)            Owner's browser / Telegram
        │ HTTPS  POST /mcp  (+ subscriptions/listen stream)                 │ panel, OAuth consent, confirm
        ▼                                                                   ▼
 ┌──────────────────────────── caddy (TLS, LE / sslip.io) ──────────────────────────────┐
 │  /mcp  /.well-known/*  /oauth/*  /panel/*  /notes/*  /fed/*  /healthz                 │
 └───────────────┬───────────────────────────────────────────────────────────────────────┘
                 ▼
 ┌──────────── app (one ASGI process, uvicorn, 2 workers) ────────────┐      ┌─ vaultd ─────────────┐
 │ mcp_front   : SDK MCPServer, dual-era, tiering, instructions        │ UDS  │ holds unlocked keys  │
 │ auth        : OAuth 2.1 AS (CIMD/DCR/static), login+TOTP, tokens    │◄────►│ in RAM only; encrypt │
 │ gateway     : upstream registry, MCP client pool, namespacing       │      │ decrypt, inject,     │
 │ modules     : notes, skills, profile, vault-proxy, telegram, mail,  │      │ re-lock timer        │
 │               outbox/confirm, deploy, fed, analytics                │      └──────────────────────┘
 │ panel       : FastAPI + Jinja2 + HTMX (ru/en)                       │      ┌─ orchestrator ───────┐
 └──────┬──────────────────────────┬───────────────────────────────────┘ HTTP │ only holder of       │
        │ asyncpg                  │ procrastinate jobs                ─────►│ docker.sock; starts/ │
        ▼                          ▼                                         │ stops runner + deploy│
 ┌─ postgres 16 + pgvector ─┐  ┌─ worker (same image) ──────────────────┐    │ containers           │
 │ config, tokens, logs,    │  │ tagging, embeddings, telegram listener,│    └──────────┬───────────┘
 │ catalog, outbox, fed ops │  │ mail poll, fed sync, backups, autopin  │               ▼
 └──────────────────────────┘  └────────────────────────────────────────┘   runner-<id> containers
                                                                              (stdio MCP via bridge,
 ┌─ updater ─┐ daily: verify release → snapshot → pull → migrate → smoke → rollback   net: egress only)
 └───────────┘ /data volume: notes git repo, vault blobs, skills, backups staging
```

### 1.1 Why these pieces

| Choice | Decision | Why / rejected alternative |
|---|---|---|
| Language/runtime | Python 3.12, `uv` workspace + `uv.lock` | REQUIREMENTS default; SDK is first-class in Python; installer shares code. |
| MCP | `mcp>=2.3,<3` (F6) | Dual-era for free; v1 is maintenance-only. |
| Web | FastAPI ≥0.115 on Starlette; SDK app mounted at `/mcp` | SDK is Starlette-native; FastAPI for panel/AS/fed APIs. |
| DB | PostgreSQL 16 + `pgvector` 0.8 (image `pgvector/pgvector:pg16`) | FTS (`tsvector`, `russian`+`english`+`simple`), trigram, vectors, job queue — one service on 2 GB. SQLite rejected: concurrent writers (worker+app) and pgvector parity. |
| ORM/migrations | SQLAlchemy 2.0 async + asyncpg, Alembic | Standard; forward-only migrations + pre-update dump for rollback (§12). |
| Jobs | `procrastinate` (Postgres-backed) | No Redis on a 2 GB box. |
| TLS proxy | **Caddy 2** (pin exact tag at M0) | Automatic HTTPS incl. HTTP-01 for `<ip>.sslip.io` with ~10 lines of Caddyfile; built-in ACME, OCSP, HTTP/2; SSE/streaming pass-through with `flush_interval -1`. Traefik rejected: label-driven config is harder to template and debug for a single-host stack; no gain without dynamic service discovery. |
| Panel UI | Jinja2 + HTMX, `babel` for ru/en | No Node build chain in a Python monorepo; works on mobile; small. |
| Crypto | `cryptography` ≥43 (AES-256-GCM, HKDF, Ed25519, X25519), `argon2-cffi` ≥23 | Audited primitives, wheels for macOS/Windows/Linux. |
| Containers | Docker Engine + Compose v2 plugin from Docker's apt repo | Installer target Ubuntu 24.04. |

### 1.2 RAM budget (2 GB VPS, 2 GB swapfile created by installer)

| Service | Limit | Notes |
|---|---|---|
| postgres | 320 MB | `shared_buffers=96MB`, `work_mem=4MB`, `max_connections=40` |
| app | 350 MB | 2 uvicorn workers |
| worker | 450 MB | includes embedding model (~120–250 MB ONNX) |
| vaultd | 320 MB limit, ~40 MB steady | Argon2id 256 MiB spike on unlock only |
| caddy, orchestrator, updater | 40 + 48 + 32 MB | |
| runners (stdio upstreams) | 160 MB each, **max 3 running**, idle-stop 15 min | LRU eviction |
| deploy containers | 256 MB total cap | `deploy` tool |
Total steady ≈ 1.3 GB + runners. Installer refuses < 1.8 GB RAM (`MemTotal`), warns < 20 GB disk.

---

## 2. Repository layout

```
selfmcp/
├── pyproject.toml              # uv workspace root, ruff, mypy, pytest config
├── uv.lock
├── LICENSE                     # AGPL-3.0-only
├── README.md                   # includes "For AI agents: install" section (§11.1)
├── packages/
│   ├── core/       src/selfmcp_core/      # settings (pydantic-settings), db models, crypto primitives,
│   │                                       # logging, i18n catalogs, shared schemas, version
│   ├── server/     src/selfmcp_server/
│   │   ├── app.py                          # ASGI composition: /mcp, /oauth, /panel, /notes, /fed
│   │   ├── mcp_front/  (server.py, tiering.py, instructions.py, modes.py, service_tools.py)
│   │   ├── auth/       (as_metadata.py, authorize.py, token.py, cimd.py, dcr.py, totp.py, verifier.py)
│   │   ├── gateway/    (registry.py, upstream_remote.py, upstream_runner.py, builtin.py, naming.py, oauth_client.py)
│   │   ├── modules/    notes/ skills/ profile/ vault/ telegram/ mail/ outbox/ deploy/ fed/ analytics/
│   │   ├── search/     (fts.py, embed.py, tags.py)
│   │   ├── panel/      (routes/, templates/, static/, locales/ru, locales/en)
│   │   └── worker.py                       # procrastinate app + periodic tasks
│   ├── vaultd/     src/selfmcp_vaultd/     # UDS JSON-RPC daemon (§6)
│   ├── orchestrator/ src/selfmcp_orch/     # narrow container API over docker.sock (§4.3)
│   ├── bridge/     src/selfmcp_bridge/     # runs inside runner images: stdio MCP ⇄ Streamable HTTP
│   ├── updater/    src/selfmcp_updater/
│   └── installer/  src/selfmcp_installer/  # cross-platform CLI + local wizard (§11)
│       ├── cli.py  wizard/  ssh/  provision/  scan/  filter/  migrate/  clients/  trash.py  paths/
├── deploy/
│   ├── compose.yaml            # all services; image digests filled at release
│   ├── Caddyfile.tmpl
│   ├── images/ (app.Dockerfile, runner-node.Dockerfile, runner-python.Dockerfile)
│   └── release-signing.pub     # minisign public key
├── catalog/upstreams/*.yaml    # curated stdio/remote MCP entries with config forms (§4.1)
├── tests/
│   ├── unit/ integration/ e2e/
│   ├── fake_vps/  (Dockerfile, entrypoint.sh, pebble/)      # §13
│   └── fixtures/home/{macos,windows}/                         # synthetic homes, planted fake secrets
└── docs/ REQUIREMENTS.md ARCHITECTURE.md SECURITY.md TELEMETRY.md
```

Images: `app` (server+worker+panel, one image, different `command`), `vaultd`, `orchestrator`, `updater`, `runner-node` (Node 22 LTS + bridge), `runner-python` (Python 3.12 + `uv` + bridge). Published to GHCR, multi-arch amd64/arm64, referenced by digest.

---

## 3. MCP front and tool tiering engine

### 3.1 Server shape

- One endpoint `https://<host>/mcp`, canonical resource URI = exactly that string (F8: `resource` must equal the URL the user types).
- Built on the SDK low-level server API (not the decorator `MCPServer` tool registry) because `tools/list` is computed per request from (client mode, pins, catalog). `MCPServer` is still used for auth wiring if the low-level path does not expose it *(verify v2 module layout in M0)*.
- Dual-era: modern requests served statelessly; legacy `initialize` sessions supported (SDK default; idle expiry 30 min — SDK 2.2 behaviour, F6).
- `tools/list` result: deterministic order (spec minor change 3), `cacheScope:"private"`, `ttlMs:60000`.
- Capabilities: `tools{listChanged}`, `prompts{listChanged}`, `resources{}`, `extensions{"io.modelcontextprotocol/skills":{}}`.

### 3.2 Three tiers

Every callable thing — upstream tools, built-in module tools (`notes_*`, `tg_*`, `mail_*`, `vault_*`, `deploy_*`) — is a row in `tool_catalog`. Built-ins are just an upstream of type `builtin`. Tiering is uniform.

| Tier | What the client sees | Size |
|---|---|---|
| Pinned | Full schema in `tools/list`, name `<ns>__<tool>` | default K=15, max 25 |
| Catalog | One line per tool in instructions (budgeted) and full in `search_tools` results / resource `self://catalog` | unbounded |
| Service | 5 fixed meta-tools, always listed | 5 |

### 3.3 Service tools (exact names and schemas)

Names are short and never change, so a client's tool list stays stable while the catalog behind it changes (REQ 3). All return `structuredContent` plus a compact text rendering.

```jsonc
// connect — open a panel deep-link to add/authorize an upstream; never takes secrets as args
{"name":"connect","description":"Connect a new service (MCP server, mailbox, Telegram) or re-authorize one. Returns a link the owner opens in a browser. Use when a needed capability is missing from the catalog.",
 "inputSchema":{"type":"object","properties":{
   "service":{"type":"string","description":"Catalog id (e.g. 'github'), MCP URL, or free text like 'gmail'"},
   "reason":{"type":"string","maxLength":200}},
  "required":["service"],"additionalProperties":false}}

// status — what is connected, health, vault lock state, pending drafts
{"name":"status","description":"Show connected services, their health, vault lock state, and drafts awaiting confirmation. Pass draft_id to check one draft.",
 "inputSchema":{"type":"object","properties":{
   "draft_id":{"type":"string"},
   "upstream":{"type":"string"}},"additionalProperties":false}}

// search_tools — semantic + keyword over name, description, RU/EN tags
{"name":"search_tools","description":"Find tools across all connected services. ALWAYS call this before saying you cannot do something. Query in any language.",
 "inputSchema":{"type":"object","properties":{
   "query":{"type":"string","minLength":2},
   "upstream":{"type":"string","description":"Restrict to one namespace"},
   "limit":{"type":"integer","minimum":1,"maximum":20,"default":8}},
  "required":["query"],"additionalProperties":false}}
// result: {"tools":[{"name":"gh__create_issue","summary":"…","score":0.82,"pinned":false,"needs_confirmation":false}]}

// get_tool — full JSON schema of a catalog tool
{"name":"get_tool","description":"Get the full input schema of a tool found via search_tools or the catalog, before calling it with call_tool.",
 "inputSchema":{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}}

// call_tool — invoke any catalog tool
{"name":"call_tool","description":"Call a catalog tool by name with arguments matching its schema (see get_tool). Secrets: pass {\"$secret\":\"<vault item>/<field>\"} instead of a value; the server injects it.",
 "inputSchema":{"type":"object","properties":{
   "name":{"type":"string"},
   "arguments":{"type":"object","additionalProperties":true}},
  "required":["name","arguments"],"additionalProperties":false}}
```

`call_tool` validates `arguments` against the upstream schema (`jsonschema` Draft 2020-12, F1 minor 10) before forwarding; on failure it returns the schema in the error so the model self-corrects in one step. `call_tool` on a pinned tool works too (no "wrong path" errors).

### 3.4 Instructions: format and budget

Built per request from a template, cached per (client profile, catalog version). Hard caps per client profile (§3.6): `claude-code` 4,000 chars (F9), `codex` 6,000 chars with a self-contained first 512 (F10), `claude-web` 12,000 chars (≈3k tokens; limit unknown *(verify)*), `generic` 8,000.

```
[0–512: headline — must stand alone]
You are connected to SelfMCP, the owner's personal hub ("self"). It holds their profile, notes,
skills, secrets vault, Telegram, mail and N other services. Rules: 1) call search_tools before
saying you can't; 2) sending messages/mail creates a draft the owner confirms; 3) never ask for
passwords — use {"$secret":…}. Vault: unlocked|locked.
## Profile            ← owner profile, trimmed to profile_budget (claude-code: 1,500 chars)
## Connected          ← one line per upstream: "gh (GitHub): issues, PRs, repos — 41 tools"
## Catalog            ← "name — purpose" lines, most-used first, until budget; then
                        "+ 212 more: search_tools(query) or read resource self://catalog"
```

- Claude Code is in **full mode** (§3.6), so its catalog section is replaced by the connected-services list; tool search in the client does the rest (F9). This keeps it under 4,096 chars.
- Full profile is always available as resource `self://profile` and prompt `/self:profile`; skills via Skills extension (§7.2). This answers REQ "profile via instructions" within the real limit: the trimmed profile lives in instructions, the full one one call away. Owner sees a live "what the model sees" preview with char counts in the panel.
- One-line purposes are generated once per tool (≤ 80 chars, from upstream description, LLM-shortened if a key is configured, else first sentence truncated).

### 3.5 Auto-pin algorithm

Runs nightly at 04:00 server time (worker) and on manual pin change. Pins are **stable for 24 h** to keep client prompt caches warm (tool list changes invalidate them).

```
for each tool t (non-service):
    score(t) = Σ_{calls c in last 14 days, status != 'denied'} 0.5 ** (age_days(c) / 3)   # half-life 3 days
              + 2.0 if any call in last 24h
candidates = tools with score ≥ 1.0, sorted by score desc
pinned = manual_pins ∪ top(candidates, K - |manual_pins|)
demote: auto-pinned tool with 0 calls in last 7 days is removed even if still top-K (REQ: "demoted after a week unused")
cold start (no history): pin built-ins notes_search, notes_read, notes_write, tg_search, mail_search
if pinned set changed: bump catalog_version, emit tools/list_changed (§3.7)
```

Per-client-profile pin sets are not in alpha; one pin set per server.

### 3.6 Client modes

| Mode | `tools/list` | Instructions catalog | Default for |
|---|---|---|---|
| `full` | service + **all** tools directly (`<ns>__<tool>`), pinned ones get `_meta["anthropic/alwaysLoad"]=true` | connected list only | Claude Code (defers tools itself, honours `list_changed`, F9) |
| `compact` | service + pinned | budgeted catalog | claude.ai, Codex, unknown |

Detection, first match wins:
1. Per-token override set in panel (`client_connection.mode`).
2. OAuth `client_id`: Claude Code CIMD URL → `full`; claude.ai CIMD/DCR with redirect `https://claude.ai/api/mcp/auth_callback` → `compact`.
3. `clientInfo.name` from `_meta` (modern) or `initialize` (legacy): table `client_profiles.yaml` (`claude-code`→full, `codex*`→compact) *(verify exact strings in M1 by logging)*.
4. Default `compact`.
The spec says lists "no longer vary per-connection" (F1); ours vary per **credential**, not connection, which is why `cacheScope` is `private`. Open risk R3.

Name rules: `^[a-zA-Z0-9_-]{1,64}$`; `<ns>` ≤ 12 chars; if `<ns>__<tool>` > 48 chars (Claude Code prefixes `mcp__self__`) truncate and append `_<4 hex of sha1>`; mapping stored in `tool_catalog.exposed_name`.

### 3.7 Live updates without reconnect (REQ 3)

Adding/removing an upstream or pin change → `catalog_version++` → Postgres `NOTIFY catalog_changed` → every app worker pushes `notifications/tools/list_changed` (and `prompts/list_changed` when skills change) on open modern `subscriptions/listen` streams and legacy sessions. Compact clients need nothing: service tools are constant and `search_tools`/`call_tool` read the live catalog. Caddy: `flush_interval -1`, `read_timeout 0` on `/mcp`, idle stream keepalive comment every 25 s.

### 3.8 Tags and semantic search

- **Tags**: on upstream connect, worker job `tag_tools(upstream_id)` batches 25 tools per LLM call → JSON `{"tool": ["ru tags…","en tags…"]}` 4–8 per language. Provider order: owner's key in vault — Anthropic Claude Haiku (latest Haiku model id from config, not hard-coded), else OpenAI small model, else **offline fallback**: split name/description into tokens (snake/camel split), stem with `snowballstemmer` (ru+en), add synonyms from a shipped bilingual dictionary `catalog/synonyms.yaml` (~2k verb/noun pairs: send/отправить, video/видео/ролик…). Curated catalog entries ship pre-generated tags, so most users never need a key.
- **Embeddings**: `fastembed` (ONNX Runtime, no PyTorch) with a multilingual model, default `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384-dim, ~220 MB on disk, ~150 MB RSS) *(verify model availability in fastembed + RSS on 2 GB)*; fallback `intfloat/multilingual-e5-small`. Loaded lazily in worker only; app asks worker via a small in-process HTTP endpoint on the internal network for query embeddings (p50 ≈ 15 ms on 1 vCPU). Stored in `pgvector` `vector(384)`, HNSW index.
- **Query**: hybrid score = `0.55·cosine + 0.30·ts_rank_cd(fts) + 0.15·trigram(name)` + `0.1·log1p(usage_30d)`; FTS document = name + description + tags with `simple` config (language-agnostic) plus `russian`/`english` stems. Same engine serves notes search (§8.3).
- If the embedding model can't load (OOM), search degrades to FTS+trigram and `status` reports it.

---

## 4. Gateway

### 4.1 Upstream types

| Type | How | Config |
|---|---|---|
| `remote` | SDK 2.x `Client` over Streamable HTTP (dual-era; legacy HTTP+SSE fallback) | URL; auth: none / static header from vault / OAuth (we are the OAuth client: CIMD document served at `https://<host>/oauth/client-metadata.json`, else DCR, else manual client id; redirect `https://<host>/oauth/upstream/callback`). Tokens stored in vault. |
| `runner` | stdio package (npm via `npx -y pkg@ver`, PyPI via `uvx pkg==ver`) in a dedicated container; `selfmcp-bridge` inside exposes it as Streamable HTTP on the internal network | Catalog entry YAML: package, pinned version, env schema → panel form; secrets referenced as vault fields |
| `builtin` | In-process Python modules (notes, skills, telegram, mail, vault, deploy, fed) | Panel module settings |

Catalog entry example (`catalog/upstreams/github.yaml`):
```yaml
id: github
title: {en: GitHub, ru: GitHub}
kind: runner            # or remote
runtime: node
package: "@modelcontextprotocol/server-github@<pinned>"
namespace: gh
env:
  GITHUB_PERSONAL_ACCESS_TOKEN: {secret: true, label: {en: "Personal access token", ru: "Токен доступа"}, help_url: "https://github.com/settings/tokens"}
send_tools: []          # tools that require confirmation (§7)
tags_pregenerated: tags/github.yaml
```

### 4.2 Lifecycle

- `registry` keeps a `UpstreamHandle` per upstream: state `disabled|starting|ready|degraded|auth_required|error`.
- On connect: start → `server/discover` or `initialize` → `tools/list` → diff into `tool_catalog` (keep stable ids; mark removed tools `gone`) → enqueue tagging/embedding → bump catalog version.
- Upstream `list_changed` → re-list and diff. Remote upstreams also re-listed hourly (`ttlMs` respected).
- Runners start lazily on first call (cold start 2–6 s; `call_tool` waits up to 20 s), stop after 15 min idle; LRU stop when 3 are running. Tools of stopped runners stay in the catalog.
- Health: remote — failure counter, circuit breaker (5 failures → 60 s open); runner — container exit → restart with backoff 1/5/30 s, then `error`.
- Per-call timeout 120 s default (catalog-overridable), result size cap 200 KB text (larger → stored as note attachment, returned as link + head).

### 4.3 Isolation

- Only `orchestrator` mounts `/var/run/docker.sock`. Its API (internal HTTP, shared-secret header): `POST /runners {catalog_id, version, env_refs}`, `DELETE /runners/{id}`, `GET /runners`, and `POST /deploys` (§9.3). It only launches images from an allow-list (`runner-node`, `runner-python`, `deploy-base`) with fixed security options — the app cannot request arbitrary mounts or privileges.
- Runner container: `read_only: true`, tmpfs `/tmp` and `/home/runner` (64 MB), user 10001, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `pids_limit: 128`, `mem_limit: 160m`, `cpus: 0.5`, network `upstreams` (bridge, egress allowed, **no route** to `db`/`vaultd`/`orchestrator` — those live on `internal: true` network `core`). npm/pip caches in a per-package named volume to speed restarts.
- Bridge listens on `:8080` with a per-runner random bearer token; app is the only client.

### 4.4 Secret injection

- Runner env: orchestrator receives `env_refs` (`{"GITHUB_PERSONAL_ACCESS_TOKEN":"vault:item_8f2/token"}`), asks vaultd over UDS to resolve at container start, writes env directly into the container create call; plaintext never touches Postgres or app logs. Vault locked → runner can't start → `call_tool` returns `vault_locked` with a panel unlock link.
- Remote upstream headers: resolved per request by vaultd, kept in an in-memory TTL cache (10 min) in app.
- Argument placeholders: `{"$secret":"<item>/<field>"}` anywhere in `call_tool.arguments` → replaced server-side, only for upstreams the item is **bound** to (item.allowed_upstreams); otherwise `secret_not_allowed`. Results are scrubbed: any substring equal to an injected value (and its base64) → `«secret:<item>/<field>»`.

### 4.5 Namespacing

`<ns>` = catalog default or slug of title, unique per server, owner-editable. Prompts/resources of upstreams are proxied as `<ns>__<prompt>` and `self://<ns>/<uri-escaped>`.

---

## 5. Authentication and authorization

### 5.1 Endpoints (same origin as `/mcp`)

| Path | Purpose |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` (+ root alias) | RFC 9728: `{"resource":"https://<host>/mcp","authorization_servers":["https://<host>"],"scopes_supported":["mcp"],"bearer_methods_supported":["header"]}` (served by SDK from `AuthSettings`, F7) |
| `GET /.well-known/oauth-authorization-server` (+ `/.well-known/openid-configuration` alias) | RFC 8414: `issuer`, endpoints below, `code_challenge_methods_supported:["S256"]`, `grant_types_supported:["authorization_code","refresh_token"]`, `token_endpoint_auth_methods_supported:["none","client_secret_post"]`, `client_id_metadata_document_supported:true`, `authorization_response_iss_parameter_supported:true`, `scopes_supported:["mcp","mcp:read","offline_access"]` |
| `GET /oauth/authorize` | Login (password + TOTP) → consent page showing client name and **redirect host** → code (60 s, single use) + `iss` |
| `POST /oauth/token` | `application/x-www-form-urlencoded`; PKCE S256 required; `resource` must equal canonical URI; issues access (1 h) + rotating refresh (30 d sliding, reuse ⇒ revoke family); p95 < 200 ms (F8 10 s limit) |
| `POST /oauth/register` | RFC 7591 DCR (deprecated but needed, F5/F8); JSON; rate-limit 10/h/IP; unused registrations GC'd after 24 h |
| `POST /oauth/revoke` | RFC 7009 |
| `/oauth/client-metadata.json` | our CIMD as a client of upstream servers (§4.1) |

CIMD as AS: when `client_id` is an `https://` URL, fetch it (httpx, 5 s timeout, 64 KB cap, deny private/loopback IPs, cache 24 h honouring `Cache-Control`), validate `client_id` equals URL and `redirect_uri` ∈ `redirect_uris`. Loopback redirect URIs (`http://localhost/…`, `http://127.0.0.1/…`) match **ignoring port** (F9). Consent page warns when only loopback redirects are registered (F8).

Implementation: own code (~1k LOC) over `cryptography` + `pyotp`; not Authlib — the MCP-specific parts (CIMD, RFC 8707 binding, RFC 9207 `iss`, port-agnostic loopback) are the bulk of the work and a small purpose-built AS is easier to audit. Conformance tests replay the exact flows of Claude Code, claude.ai and Codex (recorded in M1) plus the SDK's own OAuth client.

### 5.2 Tokens

- Opaque, `smcp_at_<base64url 32 bytes>` / `smcp_rt_…`; DB stores SHA-256 only. `TokenVerifier` (F7) looks up hash → `AccessToken(client_id, scopes, resource)`; `validate_token_resource=True`.
- **Per-client tokens**: every grant creates a `client_connection` (name from CIMD/DCR `client_name` + user-editable label, mode, scopes, last_used, ip). Panel lists them; "Revoke" kills access+refresh family instantly.
- **Static tokens** (clients without OAuth, scripts, Codex `bearer_token_env_var`): `smcp_st_<…>`, created in panel with label, scopes, mode, optional expiry; shown once.
- Scopes: `mcp` (everything), `mcp:read` (no notes writes, no `call_tool` on tools flagged `write|send`), `panel` (cookie sessions only). Insufficient → 403 with `WWW-Authenticate … error="insufficient_scope"` (F5).

### 5.3 Login factors

- Owner password: Argon2id (`argon2-cffi`, m=64 MiB, t=3, p=1). TOTP: `pyotp`, 6 digits, 30 s, ±1 window, secret encrypted with a server key in `/data/secrets/server.key` (not the vault — login must work while vault is locked). 10 single-use recovery codes (Argon2id-hashed).
- Panel session: `__Host-` cookie, 12 h, re-auth with TOTP for dangerous actions (export, revoke-all, federation invite, vault reveal).
- Brute force: 5 failures/15 min per IP and per account → exponential lockout; all auth events logged.
- **Login password ≠ vault master password** (§6.1).

---

## 6. Vault

### 6.1 Threat model (stated honestly in the panel and docs)

Protects: data at rest on disk, in backups, in Postgres dumps, from anyone with disk access while the vault is locked, and from the model (which never needs plaintext). Does **not** protect against an attacker with root on a running server while the vault is unlocked — decryption happens server-side by design (the server injects secrets). This is the price of "AI can use a secret without seeing it".

### 6.2 Key hierarchy

```
master password ──Argon2id(m=256 MiB, t=3, p=1, salt 16B)──► KEK (32B)
KEK ──AES-256-GCM wrap──► VK  (vault key, random 32B, stored wrapped in vault_meta)
VK  ──wrap──► IK_i (per-item key, random 32B, stored wrapped in vault_item.wrapped_key)
IK_i ──AES-256-GCM(aad = item_id || version)──► item payload (JSON fields) / blob chunks
GK_g (group key, §9) ──wrap──► IK_i for shared items (second wrapping)
Recovery: VK also wrapped by RK = HKDF(24-word recovery phrase); phrase shown once in installer wizard.
```
- Argon2id at 256 MiB runs once per unlock in vaultd (memory spike acceptable; hence the 320 MB limit in §1.2). Params stored with the ciphertext for future upgrades.
- Change master password = rewrap VK only.

### 6.3 vaultd and the unlock session

- Separate container, UDS socket `/run/selfmcp/vault.sock` shared only with `app`, `worker`, `orchestrator` (mounted volume, socket mode 0660, group `selfmcp`). Swap: vaultd container sets `mem_swappiness=0`; keys are in a `bytearray` zeroed on lock (best-effort in Python, noted in SECURITY.md).
- API (JSON-RPC over UDS): `unlock(password)`, `lock()`, `state()`, `encrypt_item`, `decrypt_fields(item, fields, purpose, caller)`, `resolve_refs(refs, upstream)`, `touch()`.
- **Inactivity re-lock**: `last_activity` updated by `touch()`, which the app calls on **every tool call from any client** (REQ). Checker every 60 s: `now - last_activity > relock_after` (default **7 days**, panel setting 1 h…90 d) → zero VK, state `locked`, notify owner via Telegram bot. `last_activity` is persisted in Postgres so the timer survives app restarts; VK itself does not survive vaultd restart.
- vaultd is versioned and restarted **only** when its own image digest changes, so daily app updates don't lock the vault (§12).
- Unlock UX: model gets `vault_locked` error containing `https://<host>/panel/unlock?r=<nonce>`; owner unlocks in browser (or replies to the Telegram bot with a one-tap link — the password is never typed into the chat or the AI).

### 6.4 Item model and model-facing tools

`vault_item(id, type ∈ {login, token, api_key, card, note, document, ssh_key, totp}, title, tags[], allowed_upstreams[], wrapped_key, ciphertext, blob_ids[], version, created_at, updated_at, origin ∈ {manual, migration, federation:<group>})`. Title/type/tags are **plaintext metadata** (so the model can find items while locked); everything else encrypted.

Built-in tools: `vault_list(query)` (metadata only), `vault_use` is implicit via `{"$secret":…}` (§4.4), `vault_fill(template, refs)` returns text with placeholders filled **into an outbound draft or upstream call only**, `vault_reveal(item, field)` → creates a confirmation (§7) and returns plaintext only after owner approves, `vault_add(title, type, fields)` (model can store a secret the user just pasted; value then removed from the logs' args hash input). TOTP items: `vault_totp(item)` returns the current code (also confirmation-gated, configurable).

### 6.5 Document photos

Blobs in `/data/vault/blobs/<2-char>/<blob_id>`; each blob AES-256-GCM in 1 MiB chunks with the item key (nonce = blob_id‖chunk_no). No thumbnails stored in plaintext; panel renders a decrypted preview on demand after re-auth. Max 25 MB/file. Model access only via `vault_reveal` → returns an image content block after confirmation.

---

## 7. Confirmations (outbound sends) and skills/profile

### 7.1 Outbox

Server-side enforcement (REQ 4): any tool whose catalog row has `effect = send` (built-in `tg_send`, `mail_send`, `fed_*` writes, upstream tools listed in catalog `send_tools` or flagged by owner) is **never executed directly**. The gateway rewrites the call into a draft:

```
outbox(id, created_at, client_connection_id, tool, upstream, args_ciphertext, preview_text,
       status ∈ {pending, approved, rejected, expired, sent, failed}, decided_by ∈ {panel, telegram},
       decided_at, result_json, expires_at default +24h)
```
1. Model calls `tg_send(...)` → result `{"status":"pending_confirmation","draft_id":"d_…","preview":"…","confirm_url":"…"}` with text "Draft created; the owner must confirm. Check with status(draft_id)."
2. Notify: Telegram bot message with preview + inline buttons ✅ Send / ✏️ Edit (opens panel) / ❌ Cancel; panel badge + list.
3. Approve → worker executes the original call with the stored args (secrets re-injected at that moment) → `sent`/`failed`.
4. `status(draft_id)` reports the outcome. Optional per-recipient auto-approve rules are **out of alpha**.
For modern clients supporting MRTR URL-mode input (F1 major 7) we may later return `input_required` with the confirm URL; alpha uses the plain draft flow, which works everywhere.

Bot: `aiogram` 3.x. Creation: wizard asks owner to create a bot via @BotFather and paste the token (2 min, screenshots in UI); automated BotFather dialogue via the owner's Telethon session is a stretch goal. Bot answers only the owner's Telegram user id (from the Telethon session); callback data signed with HMAC.

### 7.2 Skills and profile

- Skills: `/data/skills/<name>/SKILL.md` (+ files), Agent Skills format. Exposed three ways: Skills extension `skills/list|get` + `resources/read skill://…` (F11; Claude Code ≥2.1.331), MCP prompts `prompts/list` (each skill → prompt `<name>` returning SKILL.md, appears as `/self:<name>`), and built-in tool `get_skill(name)` for clients with neither.
- Profile: `/data/profile/PROFILE.md` (migrated from `CLAUDE.md`/`AGENTS.md`), with an optional `## Summary` section used for the instructions budget; else first N chars.

---

## 8. Notes ("brain")

### 8.1 Storage and git

- `/data/notes` = plain Markdown tree (Obsidian-compatible: wikilinks, frontmatter, attachments) and a git repo. `git` CLI in the image, called via `asyncio.subprocess` with a per-repo `asyncio.Lock` (single writer).
- **Every write = one commit**: author `"<client label> via SelfMCP <noreply@selfmcp.invalid>"`, message `notes_write: <path> (<client>, call <call_id>)`. Commit SHA returned to the model and stored in `tool_call.note_commit`.
- Rollback: panel history per file/client (`git log`), "revert this AI edit" = `git revert <sha>` (itself a commit). Tool `notes_history(path)`, `notes_revert(sha)` (confirmation-gated).
- Attachments > 10 MB stored but excluded from FTS; `.gitattributes` none (no LFS in alpha).

### 8.2 Permissions

`/data/notes/.selfmcp/permissions.yaml` (edited in panel, not writable by tools):
```yaml
default: {read: all, write: none}
rules:                      # longest path prefix wins
  - path: "Inbox/"          ; write: append      # append-only
  - path: "AI/"             ; write: all
  - path: "Private/"        ; read: none ; write: none
  - path: "Work/"           ; write: [claude-code]   # client labels or modes
```
Enforced in the notes module before any FS op, after path normalisation (reject `..`, symlinks, absolute). `read: none` paths are also excluded from search/index results and from federation.

### 8.3 Search

Index table `note_chunk(path, chunk_no, heading, text, tsv, embedding vector(384), mtime, sha)`; chunking by heading, ≤ 1,200 chars. Updated by a worker job on each commit (diff-based). Tools: `notes_search(query, folder?, limit)` hybrid (same scorer as §3.8), `notes_read(path, range?)`, `notes_write(path, content, mode ∈ {create, replace, append, patch})`, `notes_list(folder)`, `notes_move`, `notes_history`, `notes_revert`.

### 8.4 Web viewer

`/notes/*` in the panel: tree, rendered Markdown (`markdown-it-py` + wikilink/embeds plugins), backlinks (from an index table), file history with diffs, "revert" button. Read-only editing in alpha except a plain textarea editor (also commits).

---

## 9. Telegram, mail, deploy

### 9.1 Telegram (user account)

- Library: **Telethon** 1.x (MTProto, maintained, asyncio). Pyrogram rejected (unmaintained).
- `api_id/api_hash`: owner's own from my.telegram.org (wizard walks through it) — shipping a project-wide pair in an open-source repo risks bans for everyone *(open risk R7)*.
- Login: phone → code (+ 2FA password) in the **wizard/panel**, never through the AI. Session = `StringSession`, stored as vault item `telegram/session` → Telegram works only while the vault is unlocked (documented; listener resumes on unlock).
- Worker holds one client; app talks to it via procrastinate jobs/internal HTTP. Local cache table `tg_message(chat_id, msg_id, date, sender, text, tsv, embedding?)` filled on demand + live updates for chats the owner opts in; FloodWait respected.
- Tools: `tg_chats`, `tg_history(chat, limit, before)`, `tg_search(query, chat?)`, `tg_get_media` (download to note attachment), `tg_send` / `tg_reply` (**send → outbox**). Migration from a local session file is not attempted (format differences); fresh code login is required.

### 9.2 Mail (IMAP/SMTP)

- `aioimaplib` + `aiosmtplib` 3.x; parsing with stdlib `email` + `html2text`. Account presets (Gmail/Outlook/Yandex/Mail.ru/iCloud hosts and ports) in `catalog/mail_providers.yaml`; app passwords stored in vault; OAuth2 XOAUTH2 for Gmail/Outlook later.
- Worker polls INBOX every 5 min (IDLE where supported), caches headers + text in `mail_message` with FTS.
- Tools: `mail_accounts`, `mail_search(query, account?, folder?, since?)`, `mail_read(id)`, `mail_draft(to, subject, body, reply_to?)` → outbox; `mail_send` = alias that also drafts. Attachments saved to notes `Attachments/mail/…` on request.

### 9.3 Deploy (REQ "Hosting", minimal)

`deploy_site(name, files_from_note_folder | git_url, kind ∈ {static, python, node})` → orchestrator builds from `deploy-base` images, runs with the same isolation as runners, Caddy route `https://<name>.<host>` (sslip.io supports subdomains). Confirmation-gated. Max 3 deploys.

---

## 10. Logging, analytics, telemetry

### 10.1 Tool call log (REQ 5)

```sql
tool_call(id bigserial, ts timestamptz, client_connection_id uuid, client_name text, client_mode text,
          protocol_version text, tool text, upstream text, tier text check (tier in ('pinned','catalog','service','full')),
          via text,                 -- 'direct' | 'call_tool'
          args_hash bytea,          -- HMAC-SHA256(server_log_key, canonical_json(args with $secret refs, not values))
          args_size int, duration_ms int, status text, -- ok|error|denied|pending_confirmation|vault_locked|timeout
          error_code text, result_size int, draft_id text, note_commit text)
-- partitioned by month; retention 365 d (setting); index (ts), (tool, ts), (client_connection_id, ts)
auth_event(id, ts, kind, ip, client_id, ok, detail)
```
Args are **not** stored (only hash), so logs contain no personal content. Panel "Analytics": calls/day by client and upstream, top tools, error rates, p50/p95 latency, pins and why (score), confirmation stats, unused upstreams.

### 10.2 Anonymous telemetry (opt-out, REQ)

- Disclosed in installer wizard with the exact JSON example and a checkbox (pre-checked) and in panel settings; `SELFMCP_TELEMETRY=0` also disables.
- Daily POST to the project endpoint (URL in config, TBD; documented in `docs/TELEMETRY.md`):
```json
{"v":1,"install_id":"<random UUIDv4, rotated every 90 days>","day":"2026-12-01","version":"0.3.1",
 "ram_mb_bucket":2048,"os":"ubuntu-24.04","clients":{"claude-code":412,"claude-web":37,"codex":5,"other":0},
 "modes":{"full":412,"compact":42},"tiers":{"pinned":120,"catalog":60,"service":80,"full":194},
 "upstreams":{"catalog:github":31,"catalog:notion":4,"custom":2},"builtin":{"notes":210,"telegram":30,"mail":8,"vault":5},
 "errors":{"timeout":2,"vault_locked":1},"search_tools":{"calls":40,"zero_result":3},"confirmations":{"approved":6,"rejected":1}}
```
- Never sent: hostnames, IPs (endpoint drops them; no logging of client IP at the collector), custom upstream URLs or names, tool args, note paths, counts below 1 are omitted; buckets for small counts optional. Panel shows the last payload verbatim.

---

## 11. Installer

### 11.1 The one line

What the user pastes into Claude Code or Codex (README shows it with placeholders):
```
Install SelfMCP from https://github.com/<org>/selfmcp on my server 203.0.113.10, user root, password <pwd>
```
README has a section **"For AI agents: how to install"** the agent reads, saying exactly:
1. Ensure `uv` exists, else install it — macOS: `curl -LsSf https://astral.sh/uv/install.sh | sh`; Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`.
2. Run `uvx --from git+https://github.com/<org>/selfmcp@<release-tag>#subdirectory=packages/installer selfmcp-install --host 203.0.113.10 --user root` and pass the password **on stdin** (`--password-stdin`), never as an argument (process lists, shell history).
3. Relay the installer's printed prompts; the installer opens a local browser wizard for anything secret.
`uv` fetches Python 3.12 itself, so nothing else is required on either OS.

### 11.2 Phases and the local wizard

The installer is a resumable state machine (`~/.selfmcp/install-state.json`, Windows `%USERPROFILE%\.selfmcp\…`), each phase idempotent:

| # | Phase | Where user input happens |
|---|---|---|
| 1 | Preflight: OS, uv, disk, connectivity, SSH reachability | — |
| 2 | Local wizard starts at `http://127.0.0.1:<random>/<token>` (FastAPI, same Jinja templates as panel) and auto-opens the browser | wizard |
| 3 | SSH provision (§11.3) | — (progress in terminal + wizard) |
| 4 | Owner account: login password, TOTP enrol (QR), **vault master password**, recovery phrase (must re-type 3 words), telemetry choice | wizard |
| 5 | Scan local machine (§11.4), show findings grouped | wizard |
| 6 | Sensitive filter (§11.5), review uncertain items | wizard |
| 7 | Upload: notes → server git, skills, profile, upstream configs (recreated as catalog/remote/runner upstreams), secrets → vault (sent over TLS to vaultd `encrypt_item` after the wizard unlocks the vault; same threat model as §6.1) | — |
| 8 | Telegram login (code), mail accounts | wizard |
| 9 | Delete local copies per group → OS Trash (§11.6) | wizard, explicit per group |
| 10 | Rewrite client configs (§11.7), run OAuth login for each client | terminal/browser |
| 11 | Final check: `server/discover`, `tools/list`, one notes search via each configured client CLI | — |

Secrets typed into the wizard never pass through the AI agent's context. The agent only sees progress lines and non-secret prompts.

### 11.3 SSH provisioning

- Library: **asyncssh** 2.x (pure asyncio, Ed25519, works on Windows without OpenSSH installed). Paramiko rejected: sync API, weaker Ed25519/agent story on Windows.
- Steps (each with check-then-act):
  1. Connect with password; verify `Ubuntu 24.04` (`/etc/os-release`), ≥1.8 GB RAM, x86_64/arm64.
  2. Generate local key `~/.ssh/selfmcp_ed25519` (Windows: `%USERPROFILE%\.ssh\…`, ACL restricted to the user via `icacls`), install to `authorized_keys`; create sudo user `selfmcp`; reconnect with key; record host key fingerprint (TOFU, stored locally).
  3. `apt-get update && apt-get -y upgrade`; install Docker Engine + compose plugin from Docker's apt repo; `unattended-upgrades` on; 2 GB swapfile if none; `timedatectl set-ntp true`.
  4. Hardening: `ufw default deny incoming; allow 22,80,443/tcp; enable`; sshd drop-in `PasswordAuthentication no`, `PermitRootLogin prohibit-password`, `KbdInteractiveAuthentication no` — applied **only after** key login verified, with `sshd -t` and a 2-minute auto-revert timer (`systemd-run --on-active=120 …restore`) cancelled once a fresh key session succeeds; `fail2ban` for sshd. Docker bypasses ufw for published ports → only Caddy publishes ports (80/443); everything else on internal networks.
  5. Hostname: `--domain` if given (installer checks A record → IP), else `<ip-with-dashes>.sslip.io` (e.g. `203-0-113-10.sslip.io`). Caddy obtains a Let's Encrypt cert via HTTP-01; fallback ZeroSSL ACME (Caddy default issuer chain). Rate limits: sslip.io is a shared registered domain — see R5.
  6. Write `/opt/selfmcp/{compose.yaml,.env,Caddyfile}`, `docker compose pull && up -d`, wait for `/healthz`, create owner via one-shot `app admin bootstrap` reading a one-time token from the wizard.

### 11.4 Migration scanners — path tables

Resolver takes an env map (`HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`) so tests can point it at fixtures. `~` = home.

| Source | macOS | Windows |
|---|---|---|
| Obsidian vault registry | `~/Library/Application Support/obsidian/obsidian.json` | `%APPDATA%\obsidian\obsidian.json` |
| Obsidian iCloud vaults | `~/Library/Mobile Documents/iCloud~md~obsidian/Documents/*` | (iCloud for Windows: `%USERPROFILE%\iCloudDrive\iCloud~md~obsidian\*`) *(verify)* |
| Fallback vault discovery | dirs containing `.obsidian/` under `~/Documents`, `~/Desktop`, `~`, depth ≤ 4 | same under `%USERPROFILE%\Documents`, `%USERPROFILE%\OneDrive\Documents`, `%USERPROFILE%` |
| Claude Code global memory | `~/.claude/CLAUDE.md` | `%USERPROFILE%\.claude\CLAUDE.md` |
| Claude Code skills / agents / commands | `~/.claude/skills/*/SKILL.md`, `~/.claude/agents/`, `~/.claude/commands/` | `%USERPROFILE%\.claude\…` |
| Claude Code project memory | `~/.claude/projects/*/memory/*.md` | `%USERPROFILE%\.claude\projects\*\memory\` |
| Claude Code MCP (user + per-project) | `~/.claude.json` → `mcpServers`, `projects.*.mcpServers` | `%USERPROFILE%\.claude.json` |
| Claude Code settings | `~/.claude/settings.json` (`env` may hold tokens) | `%USERPROFILE%\.claude\settings.json` |
| Project MCP | `.mcp.json` in dirs listed under `~/.claude.json` `projects` | same |
| Claude Desktop | `~/Library/Application Support/Claude/claude_desktop_config.json` | `%APPDATA%\Claude\claude_desktop_config.json`; MSIX install: `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\claude_desktop_config.json` *(verify)* |
| Cursor | `~/.cursor/mcp.json` (+ `<project>/.cursor/mcp.json`) | `%USERPROFILE%\.cursor\mcp.json` |
| Codex | `~/.codex/config.toml` (`[mcp_servers.*]`), `~/.codex/AGENTS.md`, `~/.codex/skills/` *(verify)* | `%USERPROFILE%\.codex\…` (`CODEX_HOME` overrides) |

Parsers: JSON (`json`), TOML (`tomllib` read, `tomlkit` write to preserve comments). Each MCP entry is classified: known catalog package (match `command`+`args` → catalog id), remote URL, unknown stdio (offered as custom runner if npm/PyPI, else "stays local" — local-only tools like filesystem/browser MCPs cannot move to a VPS and are kept, see R9). `env` values → vault items bound to that upstream.

### 11.5 Sensitive-data filter

Runs **locally** on the user's machine; nothing leaves it unless the user opts into LLM review.

Text (notes, CLAUDE.md, memory, configs):
1. `detect-secrets` (Yelp) plugin set (AWS, GitHub, Slack, Stripe, private keys, JWT, basic-auth URLs, high-entropy base64/hex) + our regexes: card numbers with Luhn, IBAN (mod-97), RU passport (`\b\d{2}\s?\d{2}\s?\d{6}\b` near "паспорт"), SNILS checksum, INN checksum, US SSN, `password:`/`пароль:` key-value lines, `sk-…`, `xoxb-…`, Telegram bot tokens `\d{8,10}:[A-Za-z0-9_-]{35}`.
2. Shannon entropy ≥ 4.0 bits/char on tokens ≥ 20 chars not in a code block of a known language → "uncertain".
3. Optional LLM pass (owner's API key, explicit opt-in) on uncertain snippets only, ±2 lines context.
Action: confirmed secret → vault item (`origin=migration`, title from context), note text replaced by `«vault:<item title>»`. Uncertain → wizard review list (default: move to vault).

Images (`.jpg .jpeg .png .heic .pdf` in vaults/Desktop/Downloads—only inside selected sources):
1. Filename/folder keywords (passport/паспорт/id/скан/scan/visa/виза/license/права/снилс/ssn/insurance).
2. Local OCR with `rapidocr-onnxruntime` (pip wheels for macOS/Windows *(verify arm64 mac)*) on ≤ 1600 px downscale; MRZ regex (`P<`, `<<<`, 44-char lines), document words in ru/en.
3. Aspect ratio of ID-1 (85.6×54 mm ≈ 1.586) / passport page as weak signal.
Score ≥ 0.8 → vault `document` item; 0.4–0.8 → wizard shows thumbnails locally for a decision; HEIC via `pillow-heif`.

### 11.6 Trash-only deletion

`send2trash` (macOS Finder Trash, Windows Recycle Bin via `IFileOperation`). Never `os.remove`/`shutil.rmtree` in installer code (enforced by a lint rule + test grepping the package). Per group the wizard shows exact counts and bytes ("Obsidian vault 'Notes': 1,204 files, 312 MB"); default **Keep**. Items on iCloud/OneDrive: warn that trash syncs to other devices. Every move logged to `~/.selfmcp/trash-log.jsonl` with original path for manual restore.

### 11.7 Client config rewrite

Before any change: backup to `~/.selfmcp/backups/<timestamp>/` (copies, not moves). Then:
- Claude Code: if CLI present run `claude mcp remove <name> -s <scope>` for migrated servers and `claude mcp add --transport http --scope user self https://<host>/mcp`; else edit `~/.claude.json` atomically (write temp + `os.replace`). Then prompt `claude mcp login self`.
- Codex: edit `config.toml` via `tomlkit`: remove migrated `[mcp_servers.*]`, add `[mcp_servers.self] url = "https://<host>/mcp"`; run `codex mcp login self` (`--no-browser` when headless).
- Claude Desktop / Cursor: JSON edit; Desktop gets remote server via its connector UI (claude.ai account-level custom connector) — wizard shows the 3-click instruction with URL copied to clipboard.
- claude.ai web/mobile: wizard instruction "Settings → Connectors → Add custom connector → URL" *(UI path verify)*.
- Local-only MCPs (R9) are left in place unless the user removes them.

### 11.8 Windows specifics (alpha, first-class)

- Supported: Windows 10 22H2+ and 11, PowerShell 5.1+; arm64 via x64 emulation *(verify uv/rapidocr wheels)*.
- Paths via `pathlib` only; long paths (`\\?\`) for deep vaults; UTF-8 forced (`PYTHONUTF8=1` set by entry point, console `chcp`-independent output).
- OneDrive "Known Folder Move": Documents may be `%USERPROFILE%\OneDrive\Documents` — both scanned; files-on-demand placeholders are not hydrated (skip with warning if `FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS`).
- Browser open via `webbrowser`; clipboard via `pyperclip`-free PowerShell `Set-Clipboard` fallback.
- Codex on Windows may run commands in a sandbox that blocks network or writes outside the workspace; README instructs the agent to request escalation for the installer command *(verify Codex Windows sandbox behaviour)*.
- CI: `windows-latest` and `macos-latest` jobs run installer unit + scanner + filter + config-rewrite + trash (mocked) tests on real OS APIs (§15).

---

## 12. Updates and backups

### 12.1 Auto-update with rollback

`updater` container (has docker.sock read/write via orchestrator-like narrow wrapper; it is the only other socket holder), daily at a random minute in 03:00–05:00:
1. Fetch latest GitHub release of channel (`stable` default, `alpha` opt-in); download `release.json` (image digests, migration head, min/max from-version) + `release.json.minisig`; verify with `deploy/release-signing.pub` (minisign Ed25519). Unsigned/invalid → abort + notify.
2. Snapshot: `pg_dump -Fc` → `/data/snapshots/<ver>.dump`; `tar` of `/opt/selfmcp` config; record notes git HEAD. Keep last 3.
3. `docker compose pull` new digests (all except vaultd unless its digest changed).
4. Run `app migrate` (Alembic upgrade) as one-off container.
5. `up -d`; health gate within 120 s: `/healthz` (DB, vaultd reachable, worker heartbeat) + MCP smoke (internal `server/discover`, `tools/list` with a service token).
6. Failure → restore previous compose file/digests, `pg_restore --clean` from snapshot, `up -d`, verify, notify owner (Telegram + panel banner) with logs; mark version as bad (skip until a newer one).
Owner can pin a version or disable auto-update in panel. Updater updates itself last, via a new container that replaces the old one.

### 12.2 Backups

Nightly 02:30:
- Notes git: `git push` to an optional private remote (owner adds deploy key from panel).
- Full backup with **restic** (static binary in updater image): `/data/notes`, `/data/skills`, `/data/profile`, `/data/vault` (ciphertext), `pg_dump`, config. Targets: S3-compatible (B2, R2, any S3), SFTP, or local-only. Restic repo password generated at install, shown in wizard as part of the recovery kit and stored on the server in `/data/secrets/restic.pw` (server compromise already means data exposure; the backup target alone reveals nothing).
- Retention: 7 daily, 4 weekly, 6 monthly. Weekly `restic check --read-data-subset=5%`.
- Restore: `selfmcp-install restore --host <new-ip> --from <target>` provisions a fresh VPS and restores; vault needs master password (or recovery phrase).

---

## 13. Sharing between servers ("Soul net", alpha: two servers)

### 13.1 Identity

Each server at install generates `fed_sign` Ed25519 and `fed_box` X25519 keypairs (private keys wrapped by a server key, usable while vault locked for transport; group keys still need the vault). Server id = `base32(sha256(sign_pub))[:16]`. Well-known: `GET /.well-known/selfmcp-federation` → `{server_id, sign_pub, box_pub, endpoints, protocol: "selfmcp-fed/0"}`.

### 13.2 Invite and pairing

1. Alice creates group "Project X" in panel (description, items: note folders/files, vault items, delegated tools e.g. `tg_search` on chosen chats read-only) and clicks Invite → link `https://alice-host/fed/invite/<invite_id>#<secret>` (secret 32 B in fragment, never sent to logs; expiry 72 h, single use).
2. Bob pastes link into **his** panel. His server GETs `/fed/invite/<invite_id>` (public: group name, Alice's server id + key fingerprint, item summary), shows it, Bob re-auths with TOTP and accepts.
3. Bob's server POSTs `/fed/accept` with `{invite_id, proof = HMAC(secret, bob_server_id‖bob_sign_pub), bob well-known}`. Alice's server verifies, records peer, and returns group membership + `GK` sealed to Bob's `fed_box` (`X25519 + HKDF + AES-GCM`, libsodium-style sealed box via `PyNaCl`).
4. Both panels show the 6-word fingerprint of the other server for out-of-band comparison (optional).

### 13.3 Transport and authentication

All server-to-server calls are HTTPS + **HTTP Message Signatures (RFC 9421)** with Ed25519 over `@method @target-uri content-digest date`; replay window 5 min; nonce cache. No OAuth between servers. Endpoints: `/fed/ops?group=&since=` (pull), `/fed/notify` (push hint), `/fed/blob/<id>`, `/fed/call` (delegated tool calls).

### 13.4 Data and sync

- Group op log: `fed_op(group_id, origin_server, seq, hlc, kind ∈ {note_put, note_del, secret_put, secret_del, member_add, member_remove, grant_tool}, item_id, payload_ciphertext, sig)`. Payload encrypted with `GK`; each op signed by origin. Hybrid logical clock for ordering.
- Pull every 5 min + push `notify` on change. Apply: notes → written under `Shared/<group>/…` in the receiver's notes repo (a commit per op batch, author "fed:<peer>"); conflicts LWW by HLC, loser saved as `<name> (conflict <peer> <date>).md`. Secrets → vault items with `origin=federation:<group>`, IK wrapped by GK and by receiver's VK on first unlock.
- Receiver's vault locked → ops queued encrypted; applied after unlock.
- Delegated tools: Bob's model calls `fed__alice__tg_search` (appears in Bob's catalog) → signed `/fed/call` → Alice's server checks grant scope → executes as an outbound-equivalent action → **send-effect delegated calls create drafts on Alice's side**. Read results logged on both sides.
- Leave/remove: member_remove op, GK rotated, new GK sealed to remaining members; already-synced copies stay with the removed member (stated in UI).
Central directory and public wiki: out of alpha; protocol version field reserved.

---

## 14. Data model summary (Postgres)

`owner(id, login, pw_hash, totp_secret_enc, recovery_codes, locale)` · `oauth_client(id, client_id, kind ∈ {cimd, dcr, static}, metadata_json, created_at)` · `client_connection(id, oauth_client_id, label, mode, scopes, created_at, last_used_at, revoked_at)` · `token(hash, kind, client_connection_id, family_id, resource, scopes, expires_at, used_at)` · `auth_code(hash, client_id, redirect_uri, challenge, resource, scopes, expires_at)` · `upstream(id, ns, kind, catalog_id, config_json, secret_refs, state, last_error, created_at)` · `tool_catalog(id, upstream_id, name, exposed_name, description, purpose_line, schema_json, effect ∈ {read, write, send}, tags_ru[], tags_en[], tsv, embedding, status, pinned_manual, pinned_auto, score)` · `catalog_state(version, changed_at)` · `tool_call` (§10) · `outbox` (§7) · `vault_meta(kdf_params, wrapped_vk, wrapped_vk_recovery, relock_after, last_activity)` · `vault_item` (§6.4) · `vault_blob(id, item_id, size, chunks)` · `note_chunk`, `note_link` · `tg_account`, `tg_message` · `mail_account`, `mail_message` · `fed_peer`, `fed_group`, `fed_member`, `fed_item`, `fed_op` · `settings(key, value_json)` · `job` tables (procrastinate).

---

## 15. Test environment

### 15.1 Fake VPS

`tests/fake_vps/Dockerfile`: `FROM ubuntu:24.04`, install `systemd systemd-sysv openssh-server sudo curl ca-certificates iptables`, root password set from build arg, `PasswordAuthentication yes`, entrypoint `/sbin/init`. Run:
```
docker run -d --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
  --tmpfs /run --tmpfs /run/lock -p 2222:22 -p 8443:443 -p 8080:80 --name fakevps selfmcp-fakevps
```
Docker-in-Docker works inside because the installer installs the real Docker engine (privileged). `ufw` works with iptables-legacy/nft inside privileged containers *(verify; fallback: `SELFMCP_TEST_SKIP_FIREWALL=1` only in test mode, asserted absent in production builds)*.
TLS: a `pebble` (Let's Encrypt test ACME server) + `pebble-challtestsrv` container on the same Docker network; installer flag `--acme-ca https://pebble:14000/dir --acme-root <pebble ca>` and hostname `selfmcp.test` resolved via challtestsrv DNS. This exercises the real Caddy ACME path without the internet.

### 15.2 Synthetic homes

`tests/fixtures/home/macos/` and `…/windows/` mirror §11.4 tables (`Library/Application Support/...`, `AppData/Roaming/...`), containing: 2 Obsidian vaults (one "iCloud"), `.claude.json` with 4 MCP servers (1 remote, 2 known npm, 1 local-only), Desktop/Cursor/Codex configs, CLAUDE.md, 3 skills, memory files, and **planted fake secrets**: `sk-ant-`-shaped strings, AWS-shaped keys, Luhn-valid test card `4111 1111 1111 1111`, fake RU passport line, fake TOTP seeds, synthetic passport/ID images generated programmatically (Pillow: MRZ text with obviously fake names, "SPECIMEN" watermark) — no real document scans in the repo. A manifest `expected.yaml` lists what must end in the vault vs notes vs ignored.

### 15.3 Test matrix

| Layer | Runs on | What |
|---|---|---|
| unit | Linux, macOS, Windows CI | tiering, auto-pin, instructions budget, crypto (KAT vectors), path resolver, filter precision/recall on fixtures, config rewrite round-trips, trash (mocked `send2trash`) |
| integration | Linux CI | app + postgres + vaultd + orchestrator via compose; SDK `Client` in modern and legacy modes; OAuth flows (CIMD, DCR, static, PKCE, refresh rotation, `resource` mismatch); list_changed delivery; outbox; notes git |
| e2e install | Linux CI (needs privileged) | installer (run on the CI host with the macOS fixture **and** with the Windows fixture through the injected env map) → fakevps → full stack → migration assertions vs `expected.yaml` → MCP smoke |
| e2e Windows native | Windows CI | installer with Windows fixture against a **remote** fakevps (Linux job exposes it via SSH port forward, or a nightly throwaway cloud VM) *(decide in M5)* |
| manual pre-alpha | cheap rented VPS (never production) | real sslip.io + LE, claude.ai connector, Claude Code, Codex on macOS and Windows 11 VM |

Acceptance for alpha: e2e green on both fixtures; manual matrix green on macOS + Windows for all three clients.

---

## 16. Milestones (for ordering, not dates)

M0 verify (*verify* items, SDK v2 low-level API, client clientInfo strings) → M1 MCP front + AS + service tools + logging → M2 gateway (remote + runner) + tiering + search → M3 vault + outbox + Telegram bot → M4 notes/skills/profile + Telegram + mail → M5 installer (provision, scan, filter, rewrite; macOS + Windows) + fake VPS e2e → M6 updates/backups → M7 federation → alpha.

---

## 17. Open risks and unknowns

| # | Risk / unknown | Impact | Mitigation / next step |
|---|---|---|---|
| R1 | **Instructions limits**: Claude Code cuts at 4,096 chars (F9); Codex prioritises 512; claude.ai limit unknown | Catalog-in-instructions (REQ 2) not literally possible in CC | Full mode for CC; budgeted catalog + `self://catalog` + `search_tools` elsewhere; measure claude.ai in M1 |
| R2 | Client protocol eras: which of Claude Code / claude.ai / Codex speak 2026-07-28 vs legacy; Codex `list_changed` unconfirmed (F10) | Live updates may not reach Codex | Dual-era server; compact mode for Codex makes live updates unnecessary |
| R3 | Spec: list endpoints "no longer vary per-connection" (F1); we vary per credential | Possible client caching surprises | `cacheScope: private`, short `ttlMs`; per-token mode; watch spec |
| R4 | claude.ai tool exposure: does it defer tools / limit count? | Full mode might bloat context there | Default compact; telemetry on tool counts |
| R5 | sslip.io + Let's Encrypt rate limits (50 certs/registered domain/week shared by all sslip.io users) *(verify current LE policy and whether sslip.io is on the Public Suffix List)* | Install fails on busy weeks | Retry with ZeroSSL issuer; offer own domain; detect and explain |
| R6 | Vault plaintext in server RAM while unlocked; Python can't guarantee zeroing | Root-on-server attacker reads secrets | Documented threat model; separate vaultd; re-lock; short TTL caches |
| R7 | Telegram `api_id` per user is friction; shared id risks bans; user-account automation ToS | Onboarding drop-off / bans | Per-user id with guided wizard; conservative rate limits; no bulk sending |
| R8 | Docker socket in orchestrator/updater = root equivalent | Compromise of those = host | Tiny audited code, allow-listed images/options, not reachable from runners |
| R9 | stdio upstreams in containers: some need local FS/GUI/browser | Can't migrate them | Classify as local-only, keep in client config (violates "only `self`" for those users — surface clearly) |
| R10 | 2 GB RAM: embeddings + Postgres + runners | OOM | Limits, swap, lazy model, degrade to FTS, max 3 runners |
| R11 | Document image detection accuracy offline | Leaks into notes or false positives | Conservative thresholds + mandatory human review band |
| R12 | Windows: Claude Desktop MSIX path virtualisation, OneDrive placeholders, Codex sandbox, arm64 wheels | Missed configs / install blocked | Fixtures for each case; manual Windows 11 VM pass before alpha |
| R13 | Agent-mediated install: SSH password appears in the AI chat transcript | Credential exposure at provider | Disable password auth immediately; wizard tells user to change provider root password; never echo it back |
| R14 | Prompt injection via upstream tool outputs, notes, Telegram messages, federation content | Model induced to send/leak | Server-side outbox for sends, secrets never revealed without confirmation, federation content tagged as untrusted in results |
| R15 | DCR deprecated (F5) while claude.ai may still fall back to it | Must keep both | Implement both; GC DCR clients |
| R16 | SDK 2.x churn (2.0→2.3 in 2 months) and low-level API stability | Rework | Pin minor, thin adapter layer `mcp_front/sdk_adapter.py` |
| R17 | AGPL + Telegram/mail libraries licences (Telethon MIT, aiogram MIT) — check all deps | Licence conflicts | `pip-licenses` gate in CI |
| R18 | Auto-update daily + vault not surviving restart | Frequent re-unlock | vaultd updated only on its own changes; announce when unlock will be required |
| R19 | Federation conflict semantics for notes (LWW) | Lost edits | Conflict copies; only shared folders affected |

## Sources

- MCP changelog 2026-07-28: https://modelcontextprotocol.io/specification/latest/changelog
- MCP authorization: https://modelcontextprotocol.io/specification/latest/basic/authorization
- MCP versioning / dual-era: https://modelcontextprotocol.io/specification/latest/basic/lifecycle
- MCP server/discover: https://modelcontextprotocol.io/specification/2026-07-28/server/discover
- MCP transports: https://modelcontextprotocol.io/specification/latest/basic/transports
- Skills extension: https://modelcontextprotocol.io/extensions/skills/overview
- Python SDK releases: https://github.com/modelcontextprotocol/python-sdk/releases ; auth guide: https://py.sdk.modelcontextprotocol.io/run/authorization/
- Claude connectors auth: https://claude.com/docs/connectors/building/authentication
- Claude Code MCP: https://code.claude.com/docs/en/mcp
- Codex MCP: https://learn.chatgpt.com/docs/extend/mcp?surface=cli ; https://developers.openai.com/zh-Hans/docs/extend/mcp
