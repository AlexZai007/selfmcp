# syntax=docker/dockerfile:1.7
# Node connector runner: the Python runner base (bridge, install step) + Node.js and npm.
#   docker build -f deploy/images/runner-node.Dockerfile \
#     --build-arg RUNNER_PYTHON_IMAGE=selfmcp-runner-python:dev -t selfmcp-runner-node:dev .
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb
ARG RUNNER_PYTHON_IMAGE=selfmcp-runner-python:dev

FROM ${NODE_IMAGE} AS node

FROM ${RUNNER_PYTHON_IMAGE}
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && node --version && npm --version
LABEL io.selfmcp.runner-base="node"
