# Test-only: the python runner image + the fake VPS GreenMail certificate as a trusted root
# (tests/fake_vps/harness.py builds it; production runners trust public CAs only).
ARG BASE=selfmcp-runner-python:dev
FROM ${BASE}
USER root
COPY e2e-mail.crt /usr/local/share/ca-certificates/e2e-mail.crt
RUN update-ca-certificates >/dev/null
