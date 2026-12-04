# syntax=docker/dockerfile:1.7
# SelfMCP vault daemon image (ARCH §6.4): its own image, its own uid, nothing but the daemon.
# Build from the repo root: docker build -f packages/vaultd/Dockerfile -t selfmcp-vaultd:dev .

# Reproducible build (ADR 0070, `make image-repro`): base images by digest, uv.lock frozen,
# Debian packages from a dated snapshot, SOURCE_DATE_EPOCH for wheels, bytecode and users.
# Bump the three pins together.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb
ARG DEBIAN_SNAPSHOT=20261124T000000Z
ARG SOURCE_DATE_EPOCH=1795996800

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
ARG SOURCE_DATE_EPOCH
COPY --from=uv /uv /usr/local/bin/uv
# SOURCE_DATE_EPOCH: hatchling wheels with fixed times, bytecode with hash checks
# instead of source mtimes (py_compile), so two builds produce the same files.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH}
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/server/pyproject.toml packages/server/pyproject.toml
COPY packages/orchestrator/pyproject.toml packages/orchestrator/pyproject.toml
COPY packages/vaultd/pyproject.toml packages/vaultd/pyproject.toml
COPY packages/installer/pyproject.toml packages/installer/pyproject.toml
COPY packages/eval/pyproject.toml packages/eval/pyproject.toml
COPY packages/connector-sdk/pyproject.toml packages/connector-sdk/pyproject.toml
COPY packages/bridge/pyproject.toml packages/bridge/pyproject.toml
COPY packages/egress-proxy/pyproject.toml packages/egress-proxy/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package selfmcp-vaultd
COPY packages/core packages/core
COPY packages/vaultd packages/vaultd
# uv_cache.json (uv's own cache key for local packages) holds source file times: drop it
# and its RECORD line so the venv is the same on every build.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package selfmcp-vaultd \
 && find /opt/venv -path '*.dist-info/uv_cache.json' -delete \
 && sed -i '/\/uv_cache\.json,/d' /opt/venv/lib/python3.12/site-packages/*.dist-info/RECORD

FROM ${PYTHON_IMAGE} AS vaultd
ARG DEBIAN_SNAPSHOT
ARG SOURCE_DATE_EPOCH
# uid/gid 10010: peers reach the socket through this group (compose `group_add`).
RUN groupadd --system --gid 10010 selfmcp-vault \
 && useradd --system --uid 10010 --gid 10010 --home-dir /nonexistent \
            --shell /usr/sbin/nologin selfmcp-vault \
 && mkdir -p /run/selfmcp /var/lib/selfmcp-vault \
 && chown 10010:10010 /run/selfmcp /var/lib/selfmcp-vault \
 && chmod 0750 /run/selfmcp && chmod 0700 /var/lib/selfmcp-vault
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 SELFMCP_ENV=prod
USER 10010:10010
VOLUME ["/run/selfmcp", "/var/lib/selfmcp-vault"]
HEALTHCHECK --interval=10s --timeout=4s --retries=6 CMD ["selfmcp-vaultd", "healthcheck"]
ENTRYPOINT ["selfmcp-vaultd"]
