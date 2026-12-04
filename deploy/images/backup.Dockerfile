# syntax=docker/dockerfile:1.7
# SelfMCP backup runner (ARCH §14.2, ADR 0078): restic + pg_dump/pg_restore 16 +
# `python -m selfmcp_updater.backup`. Runs as a one-shot on the stack's networks with the
# data volume at /data (deploy/compose.backup.yaml). Root inside: restic must read every
# file of the data volume and restore owners. Until the updater image (WS-Updater) carries
# restic and pg_dump 16 itself, this is the image the nightly job and `selfmcp-install
# restore` use; the two can then merge.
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
COPY packages/updater/pyproject.toml packages/updater/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package selfmcp-updater
COPY packages/core packages/core
COPY packages/updater packages/updater
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package selfmcp-updater

FROM ${PYTHON_IMAGE} AS backup
# restic from Debian (0.14: s3/b2/sftp, --read-data-subset, JSON output); pg_dump 16 from
# the PostgreSQL project's repository (the stack runs Postgres 16; Debian's client is 15).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg restic openssh-client \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
      https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update && apt-get install -y --no-install-recommends postgresql-client-16 \
 && apt-get purge -y curl gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/*
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:/usr/lib/postgresql/16/bin:$PATH PYTHONUNBUFFERED=1 \
    SELFMCP_DATA_DIR=/data SELFMCP_BACKUP_CACHE=/data/cache/restic
WORKDIR /data
ENTRYPOINT ["python", "-m", "selfmcp_updater.backup"]
CMD ["--help"]
