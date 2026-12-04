#!/bin/sh
# One-shot `migrate` service (ADR 0070): as the database owner, apply the migrations
# (expand-only, safe to repeat) and give the app's own role its data privileges. The app
# and the worker never see the owner's password.
set -eu
exec python -m selfmcp_core.db.roles migrate
