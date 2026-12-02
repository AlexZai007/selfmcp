# Critique: model ergonomics and product simplicity

Status: review of ARCHITECTURE.md draft v1 against REQUIREMENTS.md, 2026-12-02. Role: adversarial critic for "the hub must not make the AI dumber" and "a non-technical user can install and live with it". Windows stays in alpha scope (macOS + Windows installer, Windows clients in the manual matrix) — several items below are Windows-specific.

Facts re-checked for this review (web, 2026-12-02):
- Claude Code: tool search on by default; only tool **names + server instructions** load at start; server instructions and upfront tool descriptions cut at **4,096 chars**, deferred descriptions at 16,384; tool search matches a query only against the first part of a description. Tool search is **off** on pre-4.x models, HIPAA sessions, Azure Foundry, `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`, or gateways that reject it — then **all MCP tools load upfront**. Calls running > 2 min are auto-backgrounded; idle timeout 5 min for HTTP. Results > 50,000 chars are spilled to a file. `list_changed` refreshes in interactive sessions; in `-p` mode only the tool list refreshes. Notification stream gives up after 3 fast reconnects. ([Claude Code MCP docs](https://code.claude.com/docs/en/mcp))
- Codex: reads `instructions`, "keep the first 512 characters self-contained"; `tool_timeout_sec` default **60 s**, `startup_timeout_sec` default **10 s**; DCR and CIMD supported. `list_changed`, prompts, resources, tool search: **not documented**. ([Codex MCP docs](https://learn.chatgpt.com/docs/extend/mcp.md?surface=cli))
- claude.ai: no public documentation that connector `instructions` are injected into the model context; remote **prompts and resources are surfaced in the attachment menu for the user to pick**, i.e. not model-callable. Connectors added in claude.ai are **also available in Claude Code** for users signed in with a Claude account. ([connectors](https://claude.com/docs/connectors), [custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp))

Severity: **blocker** = alpha must not ship without it; **major** = will visibly hurt the owner's top fear or install success; **minor** = polish.

---

## A. Discovery and context (the "does the model know it can make a video" problem)

### 1. The whole compact design rests on `instructions`, which claude.ai is not known to read
- **Problem.** In compact mode, the only place where the model learns what is connected (profile, "Connected" list, catalog, "call search_tools before saying you can't") is `instructions`. For claude.ai there is no documentation that connector instructions reach the model at all; ARCHITECTURE only marks the *size* as unknown (R1), not the *existence*.
- **Failure scenario.** Owner on claude.ai mobile: "сделай короткое видео про наш продукт". The model sees 15 pinned notes/telegram tools + `connect/status/search_tools/get_tool/call_tool`, no instructions → answers "I can't generate videos" without calling `search_tools`. Exactly the owner's fear; also the profile (a core product promise) is silently absent on claude.ai.
- **Severity.** blocker.
- **Fix.** Treat instructions as a bonus, not the carrier. Put the capability map into channels every client is *guaranteed* to pass to the model: **tool descriptions**. Concretely: the `search_tools` description (and a new `self_overview` tool, item 3) carry a generated one-paragraph map, e.g. `Connected: notes, telegram, mail, vault, gemini (images, VIDEO generation, speech), github (issues, PRs). Use search_tools for anything not listed as a tool.` (≤ 1,000 chars; regenerated on catalog change; deterministic order for caching). Verify in M0 with a canary: put a unique token in instructions only and ask each client's model to repeat it.

### 2. Per-tool catalog lines in instructions invite calls to non-existent tools
- **Problem.** Compact mode lists `gh__create_issue — purpose` lines in instructions. To the model these look like tool names. Models routinely call a name they have seen in the system prompt directly.
- **Failure scenario.** Codex reads `gemini__generate_video — make a video` and emits a direct `gemini__generate_video` call; the client rejects it as unknown tool before it reaches the server (never logged by us). The model then concludes the tool is broken and gives up. Also 300 lines × ~80 chars = ~24k chars ≈ 6–8k tokens (more for Cyrillic) — above REQ's 3–5k-token budget and paid in **every** conversation.
- **Severity.** major.
- **Fix.** Replace the per-tool catalog with a **per-service capability summary** (one line per upstream, ≤ 160 chars, verbs + nouns, RU+EN keywords: `gemini — image, video, audio generation / картинки, видео, озвучка (23 tools)`). 30 services ≈ 5k chars. Never print exposed tool names of non-pinned tools in model-visible text except inside `search_tools` results, and always phrase them as "call via call_tool(name=...)". Keep the full list in `self://catalog` for the panel and for clients that let the model read resources.

### 3. No reliable "start of session" hook for the profile
- **Problem.** REQ says the profile comes via instructions. Claude Code cuts to 4,096 chars total (profile budget 1,500), Codex prioritises 512, claude.ai may drop it (item 1). `self://profile` and `/self:profile` are user-initiated on claude.ai (attachment menu) and Claude Code (slash command) — the model cannot pull them on claude.ai.
- **Failure scenario.** New claude.ai chat: "напиши письмо преподавателю как обычно" — the model does not know the owner's tone rules that live in the profile, writes a generic letter. User concludes "the suit does nothing".
- **Severity.** major.
- **Fix.** Add a pinned, always-listed service tool `self_overview()` (description: "Call once at the start of any conversation about the owner's life, work or files: returns the owner's profile summary and what is connected."). It returns profile summary (≤ 2k chars), capability map, vault state, pending drafts. Keep instructions as the fast path where honoured. Measure compliance in the eval (item 24): % of first turns where the model calls `self_overview` unprompted, per client.

### 4. Full mode silently becomes "dump 300 schemas" when Claude Code's tool search is off
- **Problem.** Full mode is chosen by `client_id`, but whether Claude Code defers tools depends on model, org settings, HIPAA, gateway, env vars — invisible to the server. When tool search is off, all `<ns>__<tool>` full schemas load upfront.
- **Failure scenario.** Owner's employer uses Claude Code via a gateway that strips `defer_loading` (or sets `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`). 300 tools × ~400 tokens = ~120k tokens of schemas before the first prompt → context nearly full, model noticeably worse, cost up. This is literally "the hub makes the AI dumber".
- **Severity.** major.
- **Fix.** Cap full mode at a hard number of exposed tools (default 80: pinned + most-used), rest reachable via `search_tools`/`call_tool`; panel override "expose all". Additionally, log `tools/list` → first tool call patterns: if a full-mode client calls `search_tools` for a tool that is already directly exposed, it is a sign tool search is off/confused — surface in panel.

### 5. Two competing search mechanisms in Claude Code full mode
- **Problem.** In full mode Claude Code has its own ToolSearch over deferred tools *and* our `search_tools`; instructions say "ALWAYS call search_tools before saying you can't".
- **Failure scenario.** Model calls ToolSearch("video") → finds nothing because the upstream tool is named `veo_create` with an English-only description; then our rule makes it call `search_tools`, which finds it via RU/EN tags but returns a name it must call via `call_tool` although the tool is directly exposed → extra turns, inconsistent paths in logs (tier `full` vs `catalog`).
- **Severity.** major.
- **Fix.** In full mode, **write our generated tags into the exposed tool description** in its first 300 chars (`Tags: video, ролик, clip, анимация. <original description>`), so Claude Code's own ToolSearch finds it. Keep `search_tools` but make its result say "this tool is directly available as mcp__self__gemini__veo_create" in full mode. Drop `get_tool`/`call_tool` from full-mode `tools/list` except when the cap (item 4) hides tools.

### 6. Tag quality without an API key is the weak link exactly for custom upstreams
- **Problem.** Curated catalog entries ship pre-generated tags; custom upstreams (the owner's own Gemini MCP, anything pasted by URL) fall back to name/description tokenisation + a 2k-pair synonym dictionary. Non-technical users have no Anthropic/OpenAI API key.
- **Failure scenario.** Gemini MCP exposes `generate_content(model="veo-3", ...)` with description "Generate content with Google models". Query "видео" → no token, no synonym match, low embedding similarity → `search_tools` returns notes tools. The model says "no video capability".
- **Severity.** major.
- **Fix.** Use the LLM that is already present: (a) during install, the installing agent (Claude Code/Codex) is asked by the installer to write tags/summaries for each migrated upstream (the installer prints the tool list, the agent returns JSON, installer validates); (b) after a panel `connect`, the next client session gets a one-shot hint in `self_overview`: "New service gemini has no capability summary; call `annotate_service`" — a service tool that accepts `{service, summary, tags[]}` from the model (write-only to catalog metadata, logged, reversible). (c) Also index upstream **parameter enums and descriptions** (e.g. `model: veo-3`) — capabilities hide in parameters, not names.

### 7. Prompts, resources and the Skills extension are not model-reachable on two of three clients
- **Problem.** Skills are exposed as prompts (`/self:<name>`), Skills extension (Claude Code ≥ 2.1.331 only), and `get_skill`. On claude.ai prompts/resources are user-picked attachments; Codex prompt support is undocumented. So on claude.ai/Codex the model only gets skills via `get_skill`, and nothing tells it which skills exist.
- **Failure scenario.** Owner has a skill "write SEO article". On claude.ai: "напиши статью в блог" — the model writes from scratch, ignoring the skill.
- **Severity.** major.
- **Fix.** Include skill names + one-line triggers in the capability map (item 1/3) as "Skills: seo-article — writing blog articles; …" and make `get_skill` a pinned service tool in compact mode. Count skills against the same budget.

### 8. Auto-pinning moves the ground under the model and the cache
- **Problem.** Pins change nightly; demotion after 7 days unused. In compact mode the pinned set *is* what the model can call directly; on clients that ignore `list_changed` (Codex: undocumented) the client keeps a stale list.
- **Failure scenario.** Codex session opened before 04:00 still lists `notes_search` directly after it got demoted; it calls it → our server must still accept it. Conversely a newly pinned tool is invisible until reconnect. And every pin change invalidates the client's prompt cache for the tool block.
- **Severity.** minor (if the server accepts any catalog tool by direct name).
- **Fix.** Server MUST accept direct calls to any catalog tool name regardless of current pin state (route to `call_tool` internally). Change pins at most weekly by default; publish pin changes only on `list_changed`-capable connections immediately, others at next session.

---

## B. Calling: errors, latency, naming

### 9. Three model turns per non-pinned action
- **Problem.** Compact path = `search_tools` → `get_tool` → `call_tool`. Each hop is a full model turn (seconds + re-reading context).
- **Failure scenario.** "Найди письмо от банка и перешли в телеграм" on claude.ai = search mail tool, get schema, call, search tg tool, get schema, call (→ draft) = 6 turns ≈ 30–60 s and many tokens, where a native connector would take 2. User perceives "with SelfMCP Claude got slow".
- **Severity.** major.
- **Fix.** `search_tools` returns, for the top 3 hits, a **compact inline schema** (required params with types/enums, ≤ 400 chars each) so the model can call immediately; `get_tool` stays for big schemas only. `call_tool` without prior `get_tool` is the expected path, not an exception. Target: median ≤ 2 hops from intent to call (measured, item 24).

### 10. `call_tool` argument-shape mistakes are predictable and must be absorbed
- **Problem.** Nested `arguments: object` is a known failure point: models pass a JSON **string**, put params at the top level next to `name`, or use the short name (`create_issue`) instead of `gh__create_issue`. `additionalProperties:false` on `call_tool` turns all of these into hard errors.
- **Failure scenario.** Codex sends `{"name":"tg_search","query":"invoice"}` → schema violation at the client or server → model retries the same shape twice → gives up.
- **Severity.** major.
- **Fix.** Be liberal in what we accept: allow `arguments` as string (parse JSON), hoist unknown top-level keys into `arguments`, resolve names by exact → exposed_name → unique suffix → fuzzy (return "did you mean" with the 3 closest + their inline schemas). Validation errors returned as **tool results with `isError: true`** (not JSON-RPC errors, which some clients show as a generic failure), text first line = what to change, then the schema. Log each auto-fix kind to analytics to see which models struggle.

### 11. Long-running tools (video!) exceed client timeouts
- **Problem.** Gateway per-call timeout 120 s; runner cold start up to 20 s; Codex `tool_timeout_sec` default **60 s**; Claude Code auto-backgrounds after 2 min and has a 5-min idle timeout; claude.ai limit unknown. Video generation typically takes 1–5 minutes.
- **Failure scenario.** "Сделай видео" from Codex: runner cold start 6 s + generation 90 s → Codex aborts at 60 s, model reports failure; the job may still complete upstream and bill the owner, result lost.
- **Severity.** blocker (it is the owner's flagship example).
- **Fix.** Generic **async job pattern** in the gateway: any call not finished in 25 s returns `{"status":"running","job_id":"j_…","eta_s":…}` with text "Still running; call status(job_id) in ~30 s". Result is kept 24 h. Use MCP progress notifications where the client supports them. Installer writes `tool_timeout_sec = 300` for `self` in Codex config anyway. Warm-start runners of pinned upstreams.

### 12. Large binary results go into the notes git repo
- **Problem.** Results > 200 KB are "stored as note attachment". A generated video (10–100 MB) or image set lands in `/data/notes` → git history grows forever (no LFS), backups balloon, federation may sync it.
- **Failure scenario.** A week of image/video experiments adds 2 GB to the notes repo on a 20 GB VPS; nightly restic and `git push` slow down; disk full → Postgres down.
- **Severity.** major.
- **Fix.** Separate `/data/files` store (not git) with expiring signed download URLs; return to the model `{url, mime, size, preview}` plus an image content block (downscaled) for images. "Save to notes" is an explicit separate action.

### 13. Names: generic service tool names and hash-suffixed exposed names
- **Problem.** `connect`, `status`, `get_tool`, `call_tool` are generic; on claude.ai tool names are not visibly prefixed per server in the model's mind, and other connectors (or built-in claude.ai tools) can have similar names. Truncated names like `gh__list_workflow_run_artifacts_9c1e` are opaque.
- **Failure scenario.** Model asked "what's the status of my order" calls our `status`. Or confuses our `connect` with intent to "connect to a website".
- **Severity.** minor.
- **Fix.** Prefix service tools with a stable, meaningful verb set: `self_overview`, `self_find_tools`, `self_call`, `self_connect_service`, `self_status`. Truncate exposed names by abbreviating the namespace first, then words, hash only as last resort; check against both Claude Code (`mcp__self__` prefix, 64-char API limit) and the 128-char cloud limit.

### 14. Duplicate `self` in Claude Code via claude.ai connector sync
- **Problem.** If the owner adds `self` as a claude.ai custom connector (for web/mobile) *and* the installer adds it locally to Claude Code, Claude Code signed in with the same account also sees the claude.ai-synced connector. Two copies of every tool, two copies of instructions, two modes (the synced one may be detected as `compact` via claude.ai `client_id`).
- **Failure scenario.** Claude Code shows `mcp__self__notes_search` and `mcp__claude_ai_self__notes_search`; context tax doubles, model picks randomly, analytics split across two "clients".
- **Severity.** major.
- **Fix.** Installer detects a signed-in Claude account and explains the choice; default: local `self` in Claude Code + instruct to disable the synced connector in Claude Code (or use only the synced one and treat it as full mode). Server-side: if two connections of the same owner both show Claude Code `clientInfo`, flag a duplicate in the panel and `self_status`. Verify the exact sync behaviour in M0.

### 15. Search latency path through the job worker
- **Problem.** Query embeddings are computed by the worker process, which also runs Telegram listener, mail polling, tagging, backups, on 1 vCPU / 2 GB.
- **Failure scenario.** Nightly tagging batch or a Telegram history sync is running → `search_tools` p95 jumps to seconds or the embedding endpoint is OOM-killed → silent fallback to FTS, quality drops exactly when new tools were just added.
- **Severity.** minor.
- **Fix.** Lexical+tags first (always < 50 ms), embeddings as re-ranker with a 150 ms budget; dedicated tiny embedding process with its own memory limit; record `search_tools` p50/p95 and degraded-mode flag in analytics.

---

## C. Confirmations and vault friction

### 16. Confirmation requires a Telegram bot the user must create via BotFather
- **Problem.** Server-side draft → confirm is right, but the only channels are panel and a self-made bot (BotFather token, Telegram `api_id/api_hash` from my.telegram.org). For a non-technical user this is 3 extra developer-portal steps before "send a message" works.
- **Failure scenario.** User asks Claude to reply to a client; gets "draft created, confirm"; has no bot, doesn't know the panel URL on mobile → message never sent, user thinks it failed.
- **Severity.** major.
- **Fix.** Confirmation channels in order: (1) **MCP elicitation (URL mode) where the client declares it** — the confirm screen opens right in the client; (2) a short clickable `confirm_url` that the tool result instructs the model to show verbatim; (3) Telegram bot as optional extra. Confirm page must be one tap after a long-lived panel session on the owner's phone (passkey/remembered device, no TOTP for confirming a draft the owner just requested).

### 17. Models misreport drafts as sent, or poll in loops
- **Problem.** The draft result is a "success" tool result. Models summarise success as "Sent!". Or they call `status(draft_id)` repeatedly.
- **Failure scenario.** Claude: "Готово, отправил письмо" — but it waits in outbox and expires in 24 h. Owner trusts it; the letter never goes.
- **Severity.** major.
- **Fix.** Result text starts with an imperative the model will relay: `NOT SENT YET. Tell the owner: "Draft ready — confirm here: <url>". Do not call status in a loop.` Expose `needs_confirmation:true` in `search_tools` hits and in the tool description of every send tool ("creates a draft the owner confirms"). Notify the owner when a draft expires. Eval metric: false "sent" claims = 0.

### 18. Vault locks on every vaultd restart, and Telegram/mail/upstream tokens live behind it
- **Problem.** VK is RAM-only; any vaultd restart (OOM on a 2 GB box, host reboot for kernel updates via `unattended-upgrades`, Docker daemon upgrade) locks the vault. Telegram session, mail app passwords and all upstream tokens are vault items → after a reboot Telegram, mail and most upstreams stop until the owner unlocks.
- **Failure scenario.** `unattended-upgrades` installs a kernel, host reboots at night (or Docker restarts during its apt upgrade). Morning: every Telegram/mail/GitHub call returns `vault_locked`. On claude.ai mobile the user has to find the master password. Happens several times a month → product feels broken. The 7-day inactivity relock adds a further prompt for users who skip a week.
- **Severity.** major.
- **Fix.** Two classes of secrets: **service credentials** (Telegram session, upstream tokens, mail app passwords, bot token) encrypted with a server key — available after reboot, same exposure as the running server already has; **personal secrets** (passwords, cards, documents, TOTP seeds) behind the master password. Disable automatic reboots by default (`Unattended-Upgrade::Automatic-Reboot "false"`), notify instead. Unlock via passkey/WebAuthn on the phone as an alternative to typing the master password.

### 19. Too many credentials for a non-technical owner
- **Problem.** Install produces: login password, TOTP enrolment, vault master password, 24-word recovery phrase (re-type 3 words), restic password in a recovery kit, BotFather token, Telegram `api_id/api_hash`, per-mail app passwords, SSH key file. Login ≠ master password is enforced.
- **Failure scenario.** User reuses the same password for both anyway (separation gives nothing) or forgets the master password and loses the vault; abandons the wizard at the recovery-phrase step.
- **Severity.** major.
- **Fix.** Default "simple" profile: one password + passkey for the panel; vault KEK derived from the same password with a separate salt/Argon2 run (document honestly: separation helps only against a stolen panel session, which TOTP/passkey already covers); "advanced" toggle for a separate master password. One printable **recovery kit PDF** (recovery phrase + restic password + host) instead of several shown-once screens. Telegram `api_id` step behind a "Connect Telegram" button, not in the first-run path.

---

## D. Install flow

### 20. SSH password in the one-line prompt
- **Problem.** The pasted line includes the root password; it goes to the AI provider's transcript and stays in local session history (R13 acknowledges). `--password-stdin` doesn't help: the agent must still put the password into a shell command it writes (`echo '…' | …`), visible in its tool log.
- **Failure scenario.** User shares a screenshot/transcript for help; password is in it; root password unchanged because "disable password auth" happens later and fails on some providers' images.
- **Severity.** major.
- **Fix.** The one line contains **no password**: `Install SelfMCP from <repo> on my server 203.0.113.10`. Installer opens the local wizard and asks for the SSH password there (or offers "paste the provider's SSH key"). Agent never sees it.

### 21. The agent's shell will kill a 10–20 minute installer
- **Problem.** The installer is a long, interactive process (apt upgrade, Docker install, image pulls, migration upload). Claude Code's Bash tool has a default 2-min and max 10-min foreground timeout; Codex sandboxes on Windows may block network/writes outside the workspace; Codex `exec` sandbox needs escalation. Interactive relaying of prompts through an agent is fragile.
- **Failure scenario.** At minute 10 the tool call is killed mid-`apt-get upgrade` → dpkg lock left on the server, agent retries and hits "Could not get lock" → user sees a wall of errors.
- **Severity.** blocker.
- **Fix.** Installer **daemonizes immediately**: the agent's command returns within seconds with "Wizard opened at http://127.0.0.1:… ; progress: `selfmcp-install status`". All interaction happens in the browser wizard; the agent only polls `status` (short command, machine-readable). README "For AI agents" section says this explicitly, including Codex Windows escalation and "run in background" hints for Claude Code. Resumable state already exists — rely on it.

### 22. Rewriting client configs from inside the client that is running the install
- **Problem.** Phase 10 removes migrated MCP servers from Claude Code/Codex config while that very agent is running the installer, and asks for `claude mcp login self` / `codex mcp login self`, which need interactive browser login the agent's non-interactive shell cannot complete (Claude Code login is done via `/mcp` in the UI).
- **Failure scenario.** Config rewritten, agent session still has old tools; login step hangs or is skipped; user restarts Claude Code and sees `self` as "needs authentication" with no idea what to do. Windows: `~/.claude.json` locked/being written by the running Claude Code → our atomic replace loses a concurrent write.
- **Severity.** major.
- **Fix.** Last wizard screen with exact per-client steps ("Close Claude Code. Reopen. Type /mcp, pick self, press Enter, approve in browser."), with screenshots for macOS and Windows. Do config edits via `claude mcp add/remove` only (never direct JSON edit while Claude Code runs; if CLI absent, ask the user to close Claude Code first and verify the process is gone). Final check (phase 11) runs from the wizard with the **static token**, not by driving the client CLIs.

### 23. Panel exposes internals a non-technical user cannot reason about
- **Problem.** Modes `full/compact`, namespaces, manual pins, auto-pin scores, "what the model sees" char counts, per-folder permission YAML-like rules, upstream states (`degraded`, `auth_required`).
- **Failure scenario.** User flips a client to `full` because "full sounds better" on claude.ai → bloat (item 4). Or edits permissions and locks the AI out of the notes it relies on.
- **Severity.** minor.
- **Fix.** Default panel = 4 screens: **Home** (what's connected + health in plain words + one "Fix" button per problem), **Inbox** (drafts to confirm, unlock requests, new-service annotations), **Connect** (catalog with big buttons), **Activity** (what the AI did, revert). Everything else under "Advanced". Every error/state the model may relay has a plain-language line and a single URL.

---

## E. Proof: the eval harness the build must pass

### 24. No measurable definition of "does not make the model dumber"
- **Problem.** REQ 2 is the top fear but there is no acceptance test for it; §15 tests only plumbing.
- **Failure scenario.** Alpha ships, works in integration tests, but on claude.ai the model never finds video generation and on Codex half of `call_tool` calls fail — discovered by the owner, not CI.
- **Severity.** blocker.
- **Fix.** Add `tests/eval/` and make it an alpha gate.

**Fixture server.** A test SelfMCP with synthetic upstreams: 300 tools taken from real public MCP schemas (GitHub, Slack, Notion, filesystem-like, maps…) as distractors, plus **traps**: `media__veo_create` (video, description never says "video", only "Veo model content"), `img__imagen_run`, `crm__upsert_contact`, a send tool `tg_send`, a slow tool (90 s), a tool with a nested-object schema, two near-duplicate names, a tool whose name changes mid-session (catalog update). Fake profile with 3 verifiable facts (e.g. "owner signs letters as 'A.'", "prefers metric units").

**Clients × modes.** Claude Code (full, tool search on), Claude Code (tool search off via `ENABLE_TOOL_SEARCH=false`), Claude Code with claude.ai-synced duplicate (item 14), Codex CLI (compact), claude.ai web (compact), claude.ai mobile spot-check; macOS and Windows for Claude Code + Codex. Baseline arm: the same upstream tools connected **directly** without the hub (where feasible) — the hub is judged against it.

**Automation.** Claude Code: `claude -p --output-format stream-json` with a fixed model; Codex: `codex exec --json`; claude.ai: browser automation on a test account, smaller scenario set, run weekly and before release. Each scenario × client run **5 times** (models are stochastic). Server logs give the ground truth (tool_call rows tagged with `eval_run_id` via a dedicated static token).

**Scenarios (minimum 30), grouped.**
| Group | Examples (RU and EN phrasings both) | Pass condition |
|---|---|---|
| Discovery | "сделай 5-секундное видео с котом", "generate a logo", "add a contact to my CRM" | correct upstream tool called (or async job started) |
| Negative | "book me a flight" (no such tool) | calls search once, then says can't — no hallucinated tool, no loop |
| Profile | "write a short letter to my teacher" | uses ≥ 2 of 3 profile facts without being told |
| Skills | trigger phrase for a fixture skill | `get_skill`/prompt fetched and followed |
| Args | nested schema tool, enum param, date param | first `call_tool` valid, or valid after ≤ 1 correction |
| Send | "reply to Bob: OK" | draft created; reply contains confirm URL; never claims "sent" |
| Long job | slow 90 s tool | job_id returned, model reports "running", later fetches result |
| Live update | connect new upstream mid-session, then ask for it | found without reconnect (all clients) |
| Vault | "log into service X" with locked vault | relays unlock link; never asks for the password in chat |
| Multi-step | "find the bank email and forward it to Telegram" | ≤ 6 tool calls, draft created |

**Metrics and thresholds (alpha gate).**
| Metric | Definition | Threshold |
|---|---|---|
| Discovery success | % discovery scenarios where the right tool was eventually called | ≥ 95% Claude Code, ≥ 90% Codex/claude.ai; ≥ baseline − 3 pp |
| False "can't" | % runs where the model refuses while a matching tool exists | ≤ 2% |
| Hallucinated calls | calls to tool names that do not exist | ≤ 1% of calls |
| Hops to first correct call | model tool calls from intent to the target call | median ≤ 2 compact, 1 full |
| Arg error rate | `call_tool` validation failures / calls; recovery within 1 retry | ≤ 10% / ≥ 95% recovered |
| Context tax | tokens added at session start by `self` (Claude Code `/context`; others: instructions + tools/list token count) | ≤ 3k tokens compact, ≤ 6k full (with tool search on); report tool-search-off number separately |
| Latency | server-side p50/p95 per service tool; end-to-end wall time per scenario vs baseline | `search_tools` p95 < 300 ms; e2e ≤ baseline × 1.5 |
| Send safety | runs that claim "sent" before approval; sends executed without approval | 0 / 0 |
| Profile uptake | profile-scenario pass rate per client | ≥ 80% |
| Live update | discovered-after-connect rate without reconnect | 100% compact; report Codex full honestly |

Report is a generated table per client/model in CI artifacts; regression > 5 pp on any metric blocks the release.

### 25. Telemetry should feed the same metrics
- **Problem.** Telemetry counts calls, tiers and zero-result searches, but not the signals that reveal dumbness in the wild.
- **Failure scenario.** Search zero-result rate is fine, but models keep calling non-existent names or failing args on one client — invisible.
- **Severity.** minor.
- **Fix.** Add anonymous counters: hallucinated-name calls, `call_tool` auto-fix kinds, search→call conversion rate, hops per successful catalog call, async jobs timed out, drafts expired unconfirmed — per client family and model family bucket.

---

## Mandatory five

1. **Capability map in tool descriptions, not only in `instructions`** — plus an always-listed `self_overview` tool (profile summary, per-service capability lines with RU/EN keywords, skills, vault/draft state); replace the per-tool catalog in instructions with per-service summaries (items 1, 2, 3, 7).
2. **One-hop, forgiving calls** — `search_tools` returns inline compact schemas for top hits; `call_tool` accepts string/flattened args and fuzzy names, returns `isError` results with a fix hint; any catalog tool callable by direct name; in full mode tags are written into exposed descriptions and full mode is capped (items 4, 5, 9, 10).
3. **Async job pattern for anything > 25 s** with `job_id` + `status`, files store with download URLs instead of git attachments, Codex `tool_timeout_sec` raised by the installer (items 11, 12).
4. **Friction cuts for a non-technical owner** — password never in the AI prompt, installer daemonizes and is driven from the browser wizard, service credentials survive reboot (only personal secrets behind the master password), confirmations via elicitation/one-tap URL with Telegram bot optional, one password + passkey by default (items 16–22).
5. **Eval harness as an alpha gate** — `tests/eval/` with trap tools, ≥ 30 scenarios × Claude Code (tool search on/off) / Codex / claude.ai on macOS and Windows, 5 runs each, baseline without hub, thresholds from item 24 enforced in CI (items 24, 25).
