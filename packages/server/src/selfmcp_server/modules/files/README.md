# modules/files (WS-Files, M4)

Purpose: files store for large results and attachments (ARCH §4.12, ADR 0050 #9, ADR 0053):
blobs `<data>/files/<yyyy>/<id>`, one row in table `file`, signed expiring URLs, GC.

Interface:
- `register(ctx)`: `DiskFileStore` (`contracts.files.FileStore`) in slot `files`; route
  `GET|HEAD /files/<id>?e=&d=&s=`; daily `files.gc` job (worker); CLI
  `selfmcp files gc|save|url`. Settings `SELFMCP_FILES_{INDEX,KEY_FILE,GC_CRON,SCHEDULE}`.
- Signing key `<secrets>/files.key` (32 bytes, 0600, created once). URL TTL 24 h, max 7 d.
- Route: bad, expired or foreign signature = 403 (one answer); collected = 404;
  disposition from the signed URL and the MIME allow-list (HTML/SVG/JS always
  `attachment` + octet-stream), `nosniff`, `CSP: sandbox`.
- `put` streams with a size cap (100 MiB); MIME and display name are cleaned; `gc` removes
  expired unsaved files (server data); `save` keeps one forever;
  `result_ref(rec, base_url)` = `{url, mime, size, name, preview}` for the gateway.

Test: `uv run pytest packages/server/tests/files -q`; Postgres:
`uv run pytest tests/integration -m "m4 and files" -q`.
