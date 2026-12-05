# Real VPS (ADR 0086, PLAN B2): the real installer against a disposable server named only
# by the environment (SELFMCP_REAL_VPS_HOST, SELFMCP_REAL_VPS_KEY; never in the repo).
# Real Let's Encrypt (staging, then production, once; re-runs verify). State and the
# test owner's credentials: build/realvps/ (git-ignored, owner.txt is 0600).
REALVPS_PLATFORM ?= linux/amd64
REALVPS_APP_IMAGE ?= selfmcp-app:realvps-$(notdir $(REALVPS_PLATFORM))
REALVPS_VAULTD_IMAGE ?= selfmcp-vaultd:realvps-$(notdir $(REALVPS_PLATFORM))
# REALVPS_CONNECTORS=1: the full profile (ADR 0095): runner + egress images, orchestrator
REALVPS_CONNECTORS ?=
REALVPS_TAG := realvps-$(notdir $(REALVPS_PLATFORM))
REALVPS := SELFMCP_APP_IMAGE=$(REALVPS_APP_IMAGE) SELFMCP_VAULTD_IMAGE=$(REALVPS_VAULTD_IMAGE) \
	SELFMCP_REAL_VPS_CONNECTORS=$(REALVPS_CONNECTORS) \
	$(UV) run python tests/e2e/realvps/harness_realvps.py

.PHONY: realvps-images realvps-install realvps-e2e

realvps-images: ## Build app + vaultd for the server's CPU (REALVPS_PLATFORM)
	docker buildx build --platform $(REALVPS_PLATFORM) -f deploy/images/app.Dockerfile -t $(REALVPS_APP_IMAGE) --load .
	docker buildx build --platform $(REALVPS_PLATFORM) -f packages/vaultd/Dockerfile -t $(REALVPS_VAULTD_IMAGE) --load .
	@if [ "$(REALVPS_CONNECTORS)" = "1" ]; then \
	  docker buildx build --platform $(REALVPS_PLATFORM) -f deploy/images/runner-python.Dockerfile -t selfmcp-runner-python:$(REALVPS_TAG) --load . && \
	  docker buildx build --platform $(REALVPS_PLATFORM) -f deploy/images/runner-node.Dockerfile --build-arg RUNNER_PYTHON_IMAGE=selfmcp-runner-python:$(REALVPS_TAG) -t selfmcp-runner-node:$(REALVPS_TAG) --load . && \
	  docker buildx build --platform $(REALVPS_PLATFORM) -f deploy/images/egress-proxy.Dockerfile -t selfmcp-egress-proxy:$(REALVPS_TAG) --load . ; fi

realvps-install: realvps-images ## Installer phases 1/3/4 on the real VPS, then owner (password + TOTP) and a static token
	@test -n "$$SELFMCP_REAL_VPS_HOST" -a -n "$$SELFMCP_REAL_VPS_KEY" || { echo "set SELFMCP_REAL_VPS_HOST and SELFMCP_REAL_VPS_KEY"; exit 2; }
	$(REALVPS) install
	$(REALVPS) owner
	$(REALVPS) token

realvps-e2e: realvps-install ## Real VPS acceptance: public LE chain, MCP smoke, OAuth DCR+PKCE, hardening
	SELFMCP_REAL_VPS=1 SELFMCP_REAL_VPS_CONNECTORS=$(REALVPS_CONNECTORS) $(UV) run pytest tests/e2e/realvps -q -s -p no:cacheprovider
