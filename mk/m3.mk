# M3 (vault, approvals, panel core) developer targets. ADR 0040.

.PHONY: playwright-install test-m3

playwright-install: ## Chromium for the WebAuthn approval tests (not vendored)
	$(UV) run playwright install chromium

test-m3: db-up ## M3 unit tests: contracts, fakes, vaultd, approvals (browser tests skip without Chromium)
	SELFMCP_REQUIRE_DB=1 SELFMCP_TEST_DATABASE_URL=$(TEST_DB_URL) $(UV) run pytest packages -q -m m3

# ---- vaultd (ADR 0046, 0049)
VAULTD_IMAGE ?= selfmcp-vaultd:dev
VAULT_STACK_DIR := build/vault-stack
VAULT_STACK_PORT ?= 8011
VAULT_STACK := docker compose -p selfmcp-vault-e2e -f deploy/compose.yaml \
	-f packages/vaultd/compose.vaultd.yaml -f packages/vaultd/compose.peers.yaml \
	--env-file $(VAULT_STACK_DIR)/local.env

.PHONY: vaultd-image test-vault vault-stack-e2e vault-stack-down

vaultd-image: ## Build the vault daemon image (its own image, ARCH §6.4)
	docker build -q -f packages/vaultd/Dockerfile -t $(VAULTD_IMAGE) .

test-vault: db-up vaultd-image ## vaultd unit + integration tests incl. the container bed
	SELFMCP_REQUIRE_DB=1 SELFMCP_TEST_DATABASE_URL=$(TEST_DB_URL) $(UV) run pytest \
		packages/vaultd packages/server/tests/vault tests/integration/vault -q

# Never `down -v` here: compose.yaml names one volume globally (selfmcp-bridge-sockets) and
# other stacks on this machine share it. Only this project's own volumes are removed.
VAULT_STACK_CLEAN = $(VAULT_STACK) down --remove-orphans >/dev/null 2>&1; \
	docker volume rm -f selfmcp-vault-e2e_pgdata selfmcp-vault-e2e_data \
	  selfmcp-vault-e2e_vault-sock selfmcp-vault-e2e_vault-keys >/dev/null 2>&1 || true

vault-stack-e2e: app-image vaultd-image ## Shipped compose + vaultd overlays, running: peer uids, roles over the real socket
	$(UV) run python -m selfmcp_installer.provision local-env --state-dir $(VAULT_STACK_DIR) --port $(VAULT_STACK_PORT) --app-image $(APP_IMAGE)
	$(VAULT_STACK_CLEAN)
	$(VAULT_STACK) up -d --wait vaultd app
	$(VAULT_STACK) up -d worker
	SELFMCP_VAULT_STACK_COMPOSE="$(VAULT_STACK)" $(UV) run pytest tests/e2e/test_vault_stack.py -q -p no:cacheprovider; \
	  rc=$$?; $(VAULT_STACK_CLEAN); exit $$rc

vault-stack-down: ## Remove the vault e2e stack and its own throwaway volumes
	$(VAULT_STACK_CLEAN)
