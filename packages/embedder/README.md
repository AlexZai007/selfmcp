# selfmcp-embedder

Purpose: a separate process that turns text into multilingual sentence vectors (candidate
`intfloat/multilingual-e5-small`, int8 ONNX, 384 dims) for re-ranking `search_tools` and
`notes_search` hits (ARCH §3.8). Behind a flag: the app's `semantic_enabled` rule (hosts
>= 3 GB, or 2 GB once the B2 measurement says it fits, WS-V #8) decides; ADR 0050, 0052.

Interface:
- `wire` — `POST /embed`, `GET /status` bodies and their parsers (shared with the app).
- `runtime` — `OnnxE5Runtime(model_dir)` (`model.onnx` + `tokenizer.json`; imports the
  `model` extra only when built), `HashRuntime` (tests only).
- `server` — `build_app(runtime)`: one computation at a time, a concurrent request gets 503
  `busy`; off or without weights it answers `/status` with the reason. `selfmcp-embedder`
  runs it from `SELFMCP_EMBEDDER_{ENABLED,MODEL_DIR,MODEL_ID,HOST,PORT,UDS,FAKE}`.
- App client: `selfmcp_server.catalog.semantic.HttpEmbedder` + `rerank`.
No weights are shipped or downloaded by tests; the model runtime is
`uv sync --extra model --package selfmcp-embedder`.

Test: `uv run pytest packages/embedder -q`.
