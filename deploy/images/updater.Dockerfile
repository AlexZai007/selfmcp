# syntax=docker/dockerfile:1.7
# SelfMCP updater (ARCH §14.1, ADR 0074, ADR 0076): signed release metadata, maintenance,
# snapshot, expand-only check, migrate, health gate, rollback. It drives the stack with the
# Docker CLI + Compose plugin over the host's docker.sock (deploy/compose.updater.yaml);
# it never redeploys itself (`selfmcp-updater self-update` pins the next image, the owner
# recreates it on the host).
# Multi-arch: docker buildx build --platform linux/amd64,linux/arm64 -f deploy/images/updater.Dockerfile .
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb
# Docker's own Debian repository, versions pinned (bump together with the bed's Engine).
ARG DOCKER_CLI_VERSION=5:27.5.1-1~debian.12~bookworm
ARG COMPOSE_VERSION=2.32.4-1~debian.12~bookworm

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/updater/pyproject.toml packages/updater/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package selfmcp-updater
COPY packages/core packages/core
COPY packages/updater packages/updater
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package selfmcp-updater

FROM ${PYTHON_IMAGE} AS updater
ARG DOCKER_CLI_VERSION
ARG COMPOSE_VERSION
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg tini \
 && install -d -m 0755 /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc \
 && echo "deb [signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
      > /etc/apt/sources.list.d/docker.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends "docker-ce-cli=${DOCKER_CLI_VERSION}" \
      "docker-compose-plugin=${COMPOSE_VERSION}" \
 && apt-get purge -y curl gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/*
COPY --from=build /opt/venv /opt/venv
# Root inside: docker.sock is root-equivalent anyway; the state volume is /var/lib/selfmcp-updater.
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 \
    SELFMCP_UPDATER_DATA=/var/lib/selfmcp-updater SELFMCP_STACK_DIR=/opt/selfmcp
ENTRYPOINT ["tini", "--", "selfmcp-updater"]
CMD ["serve"]
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('SELFMCP_UPDATER_LISTEN','0.0.0.0:8095').rsplit(':',1)[1]+'/healthz',timeout=4)"]
