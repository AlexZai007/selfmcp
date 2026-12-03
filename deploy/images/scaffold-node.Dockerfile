# syntax=docker/dockerfile:1.7
# Test sandbox for AI-scaffolded Node connectors (`connectors_test`, ADR 0057): the Node
# runner + the template's locked dependencies, installed at image build time from
# connectors/_templates/node/package-lock.json with --ignore-scripts, so a test run needs
# no network. Projects are copied to /opt/scaffold/w; Node resolves
# /opt/scaffold/node_modules from there.
#   docker build -f deploy/images/scaffold-node.Dockerfile \
#     --build-arg RUNNER_NODE_IMAGE=selfmcp-runner-node:dev -t selfmcp-scaffold-node:dev .
ARG RUNNER_NODE_IMAGE=selfmcp-runner-node:dev
FROM ${RUNNER_NODE_IMAGE}
COPY connectors/_templates/node/package.json connectors/_templates/node/package-lock.json \
     /opt/scaffold/
RUN cd /opt/scaffold \
 && npm ci --ignore-scripts --no-audit --no-fund --cache /tmp/npm-cache \
 && rm -rf /tmp/npm-cache \
 && mkdir -p /opt/scaffold/w && chown 10001:10001 /opt/scaffold/w
LABEL io.selfmcp.scaffold-sandbox="node"
WORKDIR /opt/scaffold/w
