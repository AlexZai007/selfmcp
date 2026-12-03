# syntax=docker/dockerfile:1.7
# Egress proxy for `allow` runners (ARCH §4.8): CONNECT / absolute-form HTTP, resolves names
# itself against the per-runner allow list. Standard library only; core is installed
# without its dependencies for the shared deny list (selfmcp_core.netdeny, stdlib-only).
#   docker build -f deploy/images/egress-proxy.Dockerfile -t selfmcp-egress-proxy:dev .
ARG PYTHON_IMAGE=python:3.12-alpine3.22@sha256:a190708a2dec1bd18b1decb539f8e8f5407abaa9bf39cacda583f7f8c11db322
FROM ${PYTHON_IMAGE}
COPY packages/core /opt/core
COPY packages/egress-proxy /opt/src
RUN pip install --no-cache-dir --no-deps /opt/core /opt/src && rm -rf /opt/src /opt/core
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
EXPOSE 3128
ENTRYPOINT ["selfmcp-egress-proxy"]
