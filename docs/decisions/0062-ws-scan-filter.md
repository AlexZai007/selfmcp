# 0062 — WS-Scan + WS-Filter: scanners, host path rules, text/image filter, redaction

Date: 2026-12-04. Status: accepted (done locally). Implements PLAN M5 for
`installer/{scan,paths}/**` and `installer/{filter,redaction}/**`. Touches ARCH §13.5,
§13.6, §13.9, §17.2. Reads ADR 0004, 0020 (O7, O20, O22), 0049, 0059, 0061.

## Context
The foundation (ADR 0061) landed the contracts (`Finding`, `Detection`, `Redaction`,
`RedactionMap`), the path tables and the synthetic homes. This workstream builds the scan
(phase 6) and the filter (phase 7) against them, for macOS and Windows, with Windows
behaviour testable on any host.

## Decisions
1. **One read-only door to the disk** (`scan.HostReader`): long Windows paths
   (`paths.host.long_path`, `\\?\` and `\\?\UNC\` from 259 characters), placeholder bits
   (OneDrive `OFFLINE`/`RECALL_ON_OPEN`/`RECALL_ON_DATA_ACCESS`, macOS `SF_DATALESS`,
   `.icloud` stubs) checked from `stat` only, never by reading. Test hooks `denied` and
   `placeholder` stand in for TCC/ACL refusals and cloud placeholders, so both OS fixtures
   exercise them on any host; one real `chmod 0` test runs on POSIX.
2. **Hard excludes are listed, never opened**, wherever they appear (also inside vaults
   and skill folders). `a/**` in a table means "every file under a" (globbed as `a/**/*`).
3. **Logical paths** `payload.rel`: `vaults/<name>/…` first, else the longest base
   (`home/`, `codex/`, `appdata/`, `localappdata/`, `onedrive/`). Same string on both
   OSes; it is the `Detection.path`/`Redaction.path`. Vault de-duplication is
   case-insensitive (APFS and NTFS defaults); duplicate vault names get `-2`.
4. **MCP findings** carry the raw entry plus `config_rel`, `project` (project scope) and
   `config` (`classic`/`msix` for Claude Desktop). A project `.mcp.json` is read for its
   server names only (`project_mcp_config`). `cmd /c` unwrapping stays with WS-Migrate.
5. **Text filter order**: validators (PEM, token prefixes, chat bot tokens, `otpauth`
   seeds, JWT, Luhn cards — grouped or next to a card word, IBAN mod 97, SNILS/INN
   checksums, US SSN rules, RU passport next to its keyword) → URL credentials and
   `Bearer` values → named values (the name must *end* with the secret word:
   "AWS secret access key:" yes, "cache key from the build log, keep for later:" no) →
   `detect-secrets` provider-format plugins only (its keyword and entropy plugins are
   off: we own those rules) → entropy, report-only (O20). Non-overlapping, higher trust
   wins, then the longer span. Entropy is skipped in `.canvas`, Excalidraw and fenced
   code; data-URI payloads are skipped by every rule. The detect-secrets chat-bot plugin
   is not used (our validator covers it; the core service-name rule, ADR 0020 #1).
6. **The plan holds no value.** `FilterPlan` (`~/.selfmcp/filter-plan.json`) stores per
   file the SHA-256 and the hit positions; `redaction.build` re-reads the files at upload,
   refuses a changed file (`FileChanged`: rescan and review again) and only then holds
   values, in memory, on their way to the vault. A resumed install never finds a secret
   on disk outside the owner's own files.
7. **Review defaults**: confirmed hits and `document` images ticked; entropy-only hits and
   `review` images not. A wizard answer without the field keeps the defaults (a dropped
   field must not leave secrets in the upload); an explicit empty list moves nothing.
8. **Vault titles** `migration/<kind>-<n>` (`migration/document-<n>` for images), one
   item per distinct value (a key in two configs is one item with two sources).
9. **Images**: name words (strong +0.5, scan words +0.2, folder +0.1), ID-1 or
   passport-page aspect within 3% (+0.3), flat background (+0.1), camera EXIF (−0.15),
   JPEG without camera data (+0.1); OCR (MRZ +0.5, document words +0.3) only for
   undecided candidates (0.3 ≤ score < 0.8). Thresholds per ARCH: ≥ 0.8 document,
   0.4–0.8 review (thumbnail helper), else none.
10. **OCR extra fetched lazily** by `uv pip install --python <installer python>
    rapidocr>=3.4 onnxruntime>=1.22` (same pins as the `ocr` extra, test-enforced), `uv`
    by absolute path first (`~/.local/bin`). Failure or no `uv` → images stay in review.
11. **Phases** `ScanPhase(env, selfmcp_dir)` and `FilterPhase(env, selfmcp_dir)` follow
    the phase protocol; refused folders → form `scan.denied` (fixes + Rescan / continue);
    the scan writes `~/.selfmcp/findings.jsonl` (`Finding.public()` lines). The filter
    phase rescans instead of loading findings, so it is resumable on its own.

## Results (dev Mac + python:3.12 Linux container, 2026-12-04)
- Gate on both synthetic homes: precision 1.0, recall 1.0 (floor 0.9 / 0.95), with and
  without detect-secrets; 21-case positive corpus all found; 21 look-alikes (git SHA,
  UUID, versions, phones, bad-Luhn card, placeholders, `os.environ`, ISBN, …) no hit;
  bait never hit; the entropy-only value reported, never moved.
- Images without OCR = `expect_without_ocr`; with a fake OCR = `expect`, OCR called once.
- `pytest packages/installer/tests/{scan,filter,redaction,paths,home}`: 174 passed,
  2 skipped (real OCR, extra not installed) on macOS and on Linux as non-root.
  `ruff`, `mypy packages`, `tests/static` clean.

## Review fixes (independent critic, 2026-12-04)
12. **Links.** `HostReader.realpath`/`is_link`; `_Ctx.walk` follows a link only while its
    real target stays inside the walked root (vault or skill folder), keeps a set of real
    folder paths (loops and a second link to one folder are walked once), and skips a
    link out with a plain warning. Hard excludes are checked on the path as written and
    on its real target (against the env with links resolved): `transcript.md -> *.jsonl`
    is excluded. All vault roots are known before the walk: a nested vault is skipped by
    its parent and walked once as its own vault; `rel()` takes the innermost vault.
13. **Split argv.** `"--api-key", "x"` (JSON, also across lines) and `'--token', 'x'`
    (TOML) give a named hit on the second item (same name and value rules).
14. **Prose forms.** `Password for X:` / `Пароль от X:` (secret word + qualifier
    `for|to|of|from|on|at|от|для|на|к` + 1–3 words), ` - ` / ` – ` / ` — ` separators,
    `label: login / password`, `user@example / password`, Markdown table columns whose
    header names a secret, and cards in a table whose header has a card or bank word
    (`bank|банк|debit|credit|…`). The new forms are stricter than `password:`: one token
    that looks like a password (digit with letters, a symbol, or mixed case), so
    "Wi-Fi password - changed" is no hit. Markdown emphasis (`**Password:** x`,
    `**Password: x**`, `**x**`) is cut from the value, so the vault gets the exact
    secret and the note keeps valid Markdown. Fixtures and corpus carry every form.
15. **Images.** An image the heuristics cannot open (HEIC without `pillow-heif`, broken)
    is at least `review`. When any image is not already a sure document, the OCR extra
    is fetched and reads **every** such image, likeliest first, at most 2000 per run
    (about a second each on CPU): an unnamed camera photo of a passport has no telling
    name or shape, so no heuristic threshold can pick it. The extra now includes
    `pillow-heif` (registered when present), so HEIC is read once the extra is in.
    Cloud placeholders and images over 50 MB go to review **unread**. Fixtures add an
    unnamed camera photo of a card (`none` without OCR, `document` with) and an unnamed
    HEIC (`review`).
16. **Upload gate.** `FilterPlan.image_hashes` (SHA-256 of every image read);
    `redaction.build` re-hashes **every** reviewed text file, not only those with moved
    values. `RedactionBundle.redacted(rel, text)` raises `NotReviewed` for a skipped or
    unknown file and `FileChanged` for a text that is not the reviewed one;
    `allowed(rel)` and `image_allowed(rel, data)` tell the uploader what may go up.
17. **Pins and paths.** OCR extra bounded: `rapidocr>=3.4,<4`, `onnxruntime>=1.22,<2`,
    `pillow-heif>=1.1,<2` (pyproject = `OCR_REQUIREMENTS`, test-enforced). Windows
    `\\?\` prefix from 248 characters (`MAX_PATH - 12`: room for `CreateDirectory` and
    the `\*` that `os.scandir` appends).

After the fixes: `pytest packages/installer/tests/{scan,filter,redaction,paths,home}`
193 passed, 2 skipped on macOS and in python:3.12 Linux as non-root; gate still 1.0/1.0
on both homes with the new forms; `ruff`, `mypy packages`, `tests/static` clean.

Rejected or left open from the review:
- `review` images stay unticked by default (decision 7): the owner sees each thumbnail;
  ticking them by default would move receipts and diagrams out of notes.
- No bank brand list for ungrouped card numbers outside a table header or card word
  (`| SomeBank | 5536… |` with no header is still missed): brand lists rot and the
  installer keeps no service names (ADR 0020 #1); a table header or "card"/"bank" word
  is enough context.
- The duplicate 0063 numbers belong to the integrator.
- Still not run on Windows (B7): the 248 threshold and `Path.glob` in the resolver.

## Not done / open
- Windows not run (B1/B7): placeholder attribute bits, `\\?\` reads and ACL refusals are
  covered only through the OS-name abstraction.
- Real OCR never run here (extra not installed); the scoring with real `rapidocr` output
  on the PIL-drawn specimen is unverified. HEIC decoding was checked once with
  `pillow-heif` 1.9 (shape heuristics apply); OCR time per image is an estimate.
- Remaining image limits: a passport photo with neither readable MRZ nor document words
  (blurred, angled) stays `none`; the OCR cap leaves the lowest-scored images beyond
  2000 to the heuristics.
- Optional LLM pass (owner key) not built.
- `Path.glob` in the tables' resolver does not use `\\?\`; a source path over 260
  characters on Windows without long-path support may be missed (not reported).
