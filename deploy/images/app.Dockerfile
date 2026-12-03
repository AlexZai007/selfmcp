# syntax=docker/dockerfile:1.7
# SelfMCP app image: one image for server, worker, orchestrator (`selfmcp-orchestrator`,
# ADR 0032) and later panel/tg-listener commands.
# Multi-arch: docker buildx build --platform linux/amd64,linux/arm64 -f deploy/images/app.Dockerfile .

ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
# Dependency layer first (cache-friendly), then the workspace itself.
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/server/pyproject.toml packages/server/pyproject.toml
COPY packages/orchestrator/pyproject.toml packages/orchestrator/pyproject.toml
COPY packages/vaultd/pyproject.toml packages/vaultd/pyproject.toml
COPY packages/embedder/pyproject.toml packages/embedder/pyproject.toml
COPY packages/installer/pyproject.toml packages/installer/pyproject.toml
COPY packages/eval/pyproject.toml packages/eval/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package selfmcp-server
COPY packages/core packages/core
COPY packages/server packages/server
COPY packages/orchestrator packages/orchestrator
COPY packages/vaultd packages/vaultd
COPY packages/embedder packages/embedder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package selfmcp-server

FROM ${PYTHON_IMAGE} AS app
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin selfmcp \
 && mkdir -p /data && chown selfmcp:selfmcp /data
COPY --from=build /opt/venv /opt/venv
# Curated catalog entries (M4, ADR 0052). Trust `curated` needs release digests from
# `curated check --digests`, which refuses while any lock is a stub or an entry is
# unreviewed (ADR 0058), so no digests are written yet and no entry gets `curated` trust.
COPY catalog /app/catalog
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 SELFMCP_DATA_DIR=/data \
    SELFMCP_HOST=0.0.0.0 SELFMCP_PORT=8000 SELFMCP_ENV=prod
USER selfmcp
WORKDIR /data
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" || exit 1
ENTRYPOINT ["tini", "--", "selfmcp"]
CMD ["serve"]
