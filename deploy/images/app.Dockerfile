# syntax=docker/dockerfile:1.7
# SelfMCP app image: one image for server, worker, orchestrator (`selfmcp-orchestrator`,
# ADR 0032) and later panel/tg-listener commands.
# Multi-arch: docker buildx build --platform linux/amd64,linux/arm64 -f deploy/images/app.Dockerfile .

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
# uv_cache.json (uv's own cache key for local packages) holds source file times: drop it
# and its RECORD line so the venv is the same on every build.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package selfmcp-server \
 && find /opt/venv -path '*.dist-info/uv_cache.json' -delete \
 && sed -i '/\/uv_cache\.json,/d' /opt/venv/lib/python3.12/site-packages/*.dist-info/RECORD

FROM ${PYTHON_IMAGE} AS app
ARG DEBIAN_SNAPSHOT
ARG SOURCE_DATE_EPOCH
# Packages from the dated Debian snapshot (same versions on every build); apt and dpkg
# logs and caches that hold build times are removed; useradd dates come from
# SOURCE_DATE_EPOCH.
RUN printf 'Types: deb\nURIs: http://snapshot.debian.org/archive/debian/%s\nSuites: bookworm bookworm-updates\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\n\nTypes: deb\nURIs: http://snapshot.debian.org/archive/debian-security/%s\nSuites: bookworm-security\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\n' \
      "$DEBIAN_SNAPSHOT" "$DEBIAN_SNAPSHOT" > /etc/apt/sources.list.d/debian.sources \
 && apt-get -o Acquire::Check-Valid-Until=false -o Acquire::Retries=5 update \
 && apt-get install -y --no-install-recommends git ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/* /var/cache/debconf/*-old \
      /var/cache/ldconfig/aux-cache /var/log/apt /var/log/dpkg.log /var/log/alternatives.log \
      /etc/ssl/certs/java \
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
