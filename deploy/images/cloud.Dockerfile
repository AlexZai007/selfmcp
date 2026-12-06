# syntax=docker/dockerfile:1.7
# SelfMCP Cloud control plane (ADR 0104): one image for `selfmcp-cloud web` (no Docker
# access) and `selfmcp-cloud provisioner` (docker.sock, docker CLI + compose plugin), plus
# the tenant stack bundle the provisioner copies into each tenant folder.
#   docker build -f deploy/images/cloud.Dockerfile -t selfmcp-cloud:dev .
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12
ARG DOCKER_CLI_IMAGE=docker:29-cli

FROM ${UV_IMAGE} AS uv
FROM ${DOCKER_CLI_IMAGE} AS dockercli

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages packages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package selfmcp-cloud

FROM ${PYTHON_IMAGE}
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose \
     /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=build /opt/venv /opt/venv
# the tenant stack: the same files the installer deploys (deploy/, packages/vaultd/)
COPY deploy/compose.yaml deploy/compose.ops.yaml deploy/app-start.sh deploy/db-migrate.sh \
     deploy/local-bootstrap.sh packages/vaultd/compose.vaultd.yaml \
     packages/vaultd/compose.peers.yaml /opt/selfmcp-cloud-bundle/stack/
RUN useradd --system --uid 10001 --home-dir /var/lib/selfmcp-cloud --shell /usr/sbin/nologin \
      selfmcp-cloud \
 && mkdir -p /var/lib/selfmcp-cloud && chown selfmcp-cloud /var/lib/selfmcp-cloud
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 \
    SELFMCP_CLOUD_BUNDLE_DIR=/opt/selfmcp-cloud-bundle/stack
# root by default: the provisioner needs docker.sock and the host folders; compose runs
# the web side as uid 10001 (deploy/cloud/compose.cloud.yaml)
ENTRYPOINT ["selfmcp-cloud"]
CMD ["web"]
