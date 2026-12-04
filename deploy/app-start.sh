#!/bin/sh
# App container start. Migrations ran before, as the database owner, in the one-shot
# `migrate` service (ADR 0070); the app connects as its own non-superuser role.
set -eu
exec selfmcp serve --host 0.0.0.0 --port 8000 --workers "${SELFMCP_WEB_WORKERS:-1}"
