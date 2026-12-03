# WS7: app image, fake VPS e2e, Local mode. See tests/fake_vps/README.md, deploy/README.md.
APP_IMAGE ?= selfmcp-app:dev
FAKEVPS := $(UV) run python tests/fake_vps/harness.py
LOCAL_DIR := deploy/.local
LOCAL_PORT ?= 8000
LOCAL_COMPOSE := docker compose -p selfmcp-local -f deploy/compose.yaml --env-file $(LOCAL_DIR)/local.env

.PHONY: app-image runner-images fakevps-up fakevps-e2e fakevps-down fakevps-stats \
        local-up local-smoke local-token local-logs local-down

app-image: ## Build the app image from deploy/images/app.Dockerfile (host arch)
	docker build -f deploy/images/app.Dockerfile -t $(APP_IMAGE) .

runner-images: ## Build the connector runner base and egress proxy images (ADR 0029/0032)
	docker build -q -f deploy/images/runner-python.Dockerfile -t selfmcp-runner-python:dev .
	docker build -q -f deploy/images/egress-proxy.Dockerfile -t selfmcp-egress-proxy:dev .

fakevps-up: ## Start the fake VPS (privileged, 2 GB cap) and pebble ACME
	$(FAKEVPS) up

fakevps-e2e: app-image runner-images ## Fresh fake VPS -> provision -> HTTPS smoke -> idempotent re-run -> connectors
	@if [ "$(FAKEVPS_REUSE)" != "1" ]; then $(FAKEVPS) down; fi
	$(FAKEVPS) up
	SELFMCP_FAKEVPS_E2E=1 SELFMCP_APP_IMAGE=$(APP_IMAGE) $(UV) run pytest tests/e2e/test_fakevps.py tests/e2e/test_fakevps_connectors.py -q -s -p no:cacheprovider

fakevps-stats: ## Save docker stats of the fake VPS to tests/fake_vps/.state/artifacts
	$(FAKEVPS) stats

fakevps-down: ## Remove the fake VPS, pebble, their volumes and SSH test state
	$(FAKEVPS) down

local-up: app-image ## Local mode: stack on http://127.0.0.1:$(LOCAL_PORT), no Caddy
	$(UV) run python -m selfmcp_installer.provision local-env --state-dir $(LOCAL_DIR) --port $(LOCAL_PORT) --app-image $(APP_IMAGE)
	$(LOCAL_COMPOSE) up -d --remove-orphans
	@for i in $$(seq 1 90); do \
	  if curl -fsS http://127.0.0.1:$(LOCAL_PORT)/healthz >/dev/null 2>&1; then echo "up: http://127.0.0.1:$(LOCAL_PORT)/mcp"; exit 0; fi; \
	  sleep 2; done; $(LOCAL_COMPOSE) logs --tail 60 app; exit 1

local-smoke: ## Smoke-test the Local mode stack
	SELFMCP_LOCAL_URL=http://127.0.0.1:$(LOCAL_PORT) SELFMCP_LOCAL_COMPOSE="$(LOCAL_COMPOSE)" $(UV) run pytest tests/e2e/test_local_smoke.py -q -p no:cacheprovider

local-token: ## Print the Local mode static token (once WS2 ships `selfmcp token`)
	@$(LOCAL_COMPOSE) exec -T app cat /data/secrets/local-token

local-logs: ## Follow Local mode logs
	$(LOCAL_COMPOSE) logs -f --tail 100

local-down: ## Stop Local mode (keeps data volumes; delete them by hand only if you mean it)
	$(LOCAL_COMPOSE) down
