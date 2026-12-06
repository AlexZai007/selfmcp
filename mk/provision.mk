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

# A prod-style install from the signed release (ADR 0106 note) on a bed of its own: no
# images are built; the installer verifies the published feed (or E2E_RELEASE_FEED) and
# the bed pulls every image by digest from the registry (needs the internet).
E2E_RELEASE_BED := E2E_INSTALL_PROJECT=selfmcp-e2erelease E2E_INSTALL_NET=10.236.0 \
	E2E_INSTALL_SSH_PORT=2236 E2E_INSTALL_HTTP_PORT=8106 E2E_INSTALL_HTTPS_PORT=8466
E2E_RELEASE_FEED ?=

.PHONY: e2e-install-release e2e-install-release-down

e2e-install-release: ## Fresh fake VPS installed from the latest signed release (digests, connectors, updater at its seq)
	$(E2E_RELEASE_BED) SELFMCP_E2E_INSTALL_RELEASE=1 SELFMCP_E2E_RELEASE_FEED=$(E2E_RELEASE_FEED) \
		$(UV) run pytest tests/e2e/install/test_install_release.py -q -s -p no:cacheprovider

e2e-install-release-down: ## Remove the release-install bed with its own volumes (project selfmcp-e2erelease only)
	docker compose -p selfmcp-e2erelease -f tests/e2e/install/compose.yaml down -v --remove-orphans

# Install on the server itself (ADR 0107): the installer runs INSIDE a fresh fake VPS
# (uv from astral.sh, this checkout), `start --here` through the real CLI, then phases
# 1/3/4 from the signed release over the server's own sshd. Own bed; needs the internet.
E2E_HERE_BED := E2E_INSTALL_PROJECT=selfmcp-e2ehere E2E_INSTALL_NET=10.237.0 \
	E2E_INSTALL_SSH_PORT=2237 E2E_INSTALL_HTTP_PORT=8107 E2E_INSTALL_HTTPS_PORT=8467

.PHONY: e2e-install-here e2e-install-here-down

e2e-install-here: ## Fresh fake VPS installed by the installer running on it (start --here; release images)
	$(E2E_HERE_BED) SELFMCP_E2E_INSTALL_HERE=1 SELFMCP_E2E_RELEASE_FEED=$(E2E_RELEASE_FEED) \
		$(UV) run pytest tests/e2e/install/test_install_here.py -q -s -p no:cacheprovider

e2e-install-here-down: ## Remove the on-server install bed with its own volumes (project selfmcp-e2ehere only)
	docker compose -p selfmcp-e2ehere -f tests/e2e/install/compose.yaml down -v --remove-orphans
