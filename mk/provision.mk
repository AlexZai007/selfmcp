# WS-Provision (M5, ADR 0064): the installer's provisioning on a fresh fake VPS.
# Own compose project (selfmcp-e2einstall) and ports, so it never touches the
# `make fakevps-e2e` bed or other stacks. Volumes are kept; see tests/e2e/install.
E2E_INSTALL_APP_IMAGE ?= selfmcp-app:e2einstall
E2E_INSTALL := $(UV) run python tests/e2e/install/harness_install.py

.PHONY: e2e-install-provision e2e-install-stop

e2e-install-provision: ## Fresh fake VPS -> installer phases 1/3/4 -> hardening, TLS chain, vaultd checks
	docker build -q -f deploy/images/app.Dockerfile -t $(E2E_INSTALL_APP_IMAGE) .
	$(MAKE) --no-print-directory vaultd-image
	SELFMCP_E2E_INSTALL=1 SELFMCP_APP_IMAGE=$(E2E_INSTALL_APP_IMAGE) \
		SELFMCP_VAULTD_IMAGE=$(VAULTD_IMAGE) $(UV) run pytest \
		tests/e2e/install -q -s -p no:cacheprovider

e2e-install-stop: ## Stop the e2e-install bed (containers only; volumes are kept)
	$(E2E_INSTALL) stop
