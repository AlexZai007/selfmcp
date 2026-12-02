#!/bin/sh
# App container start: migrate (expand-only, safe to repeat), then serve.
set -eu
selfmcp db upgrade
exec selfmcp serve --host 0.0.0.0 --port 8000 --workers "${SELFMCP_APP_WORKERS:-1}"
