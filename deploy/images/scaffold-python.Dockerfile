# syntax=docker/dockerfile:1.7
# Test sandbox for AI-scaffolded Python connectors (`connectors_test`, ARCH §4.14 item 4,
# ADR 0057): the Python runner base + the template's locked dependencies + pytest, baked in
# at image build time, so a test run needs no network at all. Projects are copied to
# /opt/scaffold/w by the orchestrator and run as uid 10001 with network "none".
#   docker build -f deploy/images/scaffold-python.Dockerfile \
#     --build-arg RUNNER_PYTHON_IMAGE=selfmcp-runner-python:dev -t selfmcp-scaffold-python:dev .
ARG RUNNER_PYTHON_IMAGE=selfmcp-runner-python:dev
FROM ${RUNNER_PYTHON_IMAGE}
COPY connectors/_templates/python/requirements.txt /opt/scaffold/requirements.txt
COPY deploy/images/scaffold-python-test.txt /opt/scaffold/test-requirements.txt
COPY packages/connector-sdk /opt/scaffold/sdk
RUN pip install --no-cache-dir --only-binary :all: --require-hashes \
      -r /opt/scaffold/requirements.txt -r /opt/scaffold/test-requirements.txt \
 && pip install --no-cache-dir --no-deps /opt/scaffold/sdk \
 && rm -rf /opt/scaffold/sdk \
 && mkdir -p /opt/scaffold/w && chown 10001:10001 /opt/scaffold/w
LABEL io.selfmcp.scaffold-sandbox="python"
WORKDIR /opt/scaffold/w
