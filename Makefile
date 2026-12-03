# SelfMCP developer targets. Workstreams add their own targets as mk/<name>.mk
# (included below) instead of editing this file, e.g. mk/fakevps.mk, mk/local.mk.

SHELL := /bin/bash
UV ?= uv
COMPOSE_TEST := docker compose -f deploy/compose.test.yaml
TEST_DB_URL ?= postgresql://selfmcp:selfmcp@127.0.0.1:55432/selfmcp

.PHONY: help sync lint fmt typecheck test test-unit test-db db-up db-down db-upgrade db-check \
        licenses secrets-scan ci ci-local

help: ## List targets
	@grep -hE '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/' | sort

sync: ## Install the whole workspace (all packages + dev tools)
	$(UV) sync --all-packages

lint: ## Ruff lint
	$(UV) run ruff check .

fmt: ## Ruff autofix + format
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

typecheck: ## Mypy (strict) over packages
	$(UV) run mypy packages

test-unit: ## Unit tests (no Docker); DB tests are skipped
	$(UV) run pytest packages -q

db-up: ## Start throwaway Postgres for tests (127.0.0.1:55432)
	$(COMPOSE_TEST) up -d --wait db

db-down: ## Stop it (data lives in tmpfs and is discarded)
	$(COMPOSE_TEST) down

test-db: db-up ## All package tests incl. Postgres-backed ones
	SELFMCP_REQUIRE_DB=1 SELFMCP_TEST_DATABASE_URL=$(TEST_DB_URL) $(UV) run pytest packages -q

test: test-db ## Alias for test-db

db-upgrade: db-up ## Migrate the test database to head
	SELFMCP_DATABASE_URL=$(TEST_DB_URL) $(UV) run selfmcp db upgrade

db-check: db-upgrade ## Fail if models and migrations differ
	SELFMCP_DATABASE_URL=$(TEST_DB_URL) $(UV) run selfmcp db check

licenses: ## Dependency licence gate
	$(UV) run python tools/check_licenses.py

secrets-scan: ## gitleaks over the working tree (needs gitleaks on PATH)
	gitleaks dir --config .gitleaks.toml --redact .
	$(UV) run python tools/denylist_check.py --all

ci: lint typecheck test-db db-check licenses ## What CI runs on Linux

ci-local: ## F5: lint+mypy+licences+static+db check+unit incl. DB (native + python:3.12 Linux)+integration; logs in build/ci-local/
	UV=$(UV) TEST_DB_URL=$(TEST_DB_URL) bash tools/ci_local.sh

-include mk/*.mk
