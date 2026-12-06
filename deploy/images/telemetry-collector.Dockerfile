# syntax=docker/dockerfile:1.7
# SelfMCP statistics collector (ADR 0105, docs/TELEMETRY.md): POST /v1/stats and
# /v1/heartbeat, the owner dashboard, SQLite on a volume. No access log, no IPs stored.
# Build: docker buildx build --platform linux/amd64,linux/arm64 \
#          -f deploy/images/telemetry-collector.Dockerfile -t selfmcp-collector .
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/telemetry-relay/pyproject.toml packages/telemetry-relay/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package selfmcp-telemetry-relay
COPY packages/core packages/core
COPY packages/telemetry-relay packages/telemetry-relay
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package selfmcp-telemetry-relay

FROM ${PYTHON_IMAGE} AS collector
RUN useradd --system --uid 10050 --home-dir /var/lib/selfmcp-collector collector \
 && install -d -o 10050 -g 10050 -m 0700 /var/lib/selfmcp-collector
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 \
    SELFMCP_COLLECTOR_DB=/var/lib/selfmcp-collector/stats.sqlite3 \
    SELFMCP_COLLECTOR_HOST=0.0.0.0 SELFMCP_COLLECTOR_PORT=8091
USER 10050
EXPOSE 8091
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8091/healthz', timeout=2)"]
ENTRYPOINT ["selfmcp-telemetry-collector"]
