# syntax=docker/dockerfile:1.7
# Connector runner base (ARCH §4.7, §4.8): Python + uv + git for the install step, and the
# bridge (selfmcp-bridge, standard library only) as the entrypoint of every run container.
# Also used for the short-lived volume helper (selfmcp_bridge.volume_tools).
#   docker build -f deploy/images/runner-python.Dockerfile -t selfmcp-runner-python:dev .
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE}
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 connector && useradd --system --uid 10001 --gid 10001 \
      --no-create-home --home-dir /tmp/home --shell /usr/sbin/nologin connector \
 && groupadd --system --gid 10002 bridge && useradd --system --uid 10002 --gid 10002 \
      --no-create-home --shell /usr/sbin/nologin bridge \
 && mkdir -p /app /run/bridge /src && chown 10001:10001 /app /src && chown 10002:10002 /run/bridge
COPY --from=uv /uv /usr/local/bin/uv
COPY packages/bridge /opt/selfmcp-bridge-src
RUN pip install --no-cache-dir --no-deps /opt/selfmcp-bridge-src && rm -rf /opt/selfmcp-bridge-src
LABEL io.selfmcp.runner-base="python"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
ENTRYPOINT ["selfmcp-bridge", "--"]
