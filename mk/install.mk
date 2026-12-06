# PLAN M5 acceptance (ADR 0067, 0071). `e2e-install`: the whole install through the daemon
# on one synthetic home (FIXTURE=macos|windows) in a python:3.12 Linux container, against
# the in-memory installer API and against the real /setup/api routes of an in-process app;
# then a fresh fake VPS: provisioning, and the whole install over HTTPS against the stack
# it deployed (mk/provision.mk).
# `e2e-install-local`: Local mode on this machine's Docker (with vaultd) under its own
# project per run (selfmcp-e2elocal-<id>), the whole install against the real /setup/api;
# its containers and network are removed afterwards, volumes are kept (ADR 0073 #2).
FIXTURE ?= macos
E2E_LINUX_IMAGE ?= python:3.12-bookworm
E2E_LOCAL_APP_IMAGE ?= selfmcp-app:e2elocal
E2E_LOCAL_VAULTD_IMAGE ?= selfmcp-vaultd:e2elocal
E2E_LOCAL_PROJECT ?= selfmcp-e2elocal
E2E_UV_VERSION := $(shell $(UV) --version 2>/dev/null | awk '{print $$2}')

.PHONY: e2e-install e2e-install-flow e2e-install-local

e2e-install: e2e-install-flow e2e-install-provision ## M5: whole install on FIXTURE=macos|windows + fresh fake VPS provisioning

e2e-install-flow: ## M5: daemon phases on the FIXTURE synthetic home (Linux container; fake and in-process real server API)
	@test "$(FIXTURE)" = macos -o "$(FIXTURE)" = windows || { echo "FIXTURE=macos|windows"; exit 2; }
	mkdir -p build/e2e-install-cache
	docker run --rm --name selfmcp-e2e-install-flow \
		-v "$(CURDIR)":/src:ro -v "$(CURDIR)/build/e2e-install-cache":/cache -w /src \
		-e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_CACHE_DIR=/cache/uv -e UV_LINK_MODE=copy \
		-e PIP_CACHE_DIR=/cache/pip -e PYTHONDONTWRITEBYTECODE=1 -e FIXTURE=$(FIXTURE) \
		$(E2E_LINUX_IMAGE) bash -euo pipefail -c "\
			pip install -q --disable-pip-version-check 'uv==$(E2E_UV_VERSION)'; \
			uv sync --frozen --all-packages -q; \
			uv run --frozen pytest packages/installer/tests/flow/test_whole_install.py \
			  packages/installer/tests/flow/test_whole_install_server.py \
			  packages/installer/tests/filter packages/installer/tests/home \
			  -q -p no:cacheprovider"

e2e-install-local: ## M5 Local mode: real Docker preflight + `local` profile with vaultd, then the whole flow against the real /setup/api
	docker build -q -f deploy/images/app.Dockerfile -t $(E2E_LOCAL_APP_IMAGE) .
	docker build -q -f packages/vaultd/Dockerfile -t $(E2E_LOCAL_VAULTD_IMAGE) .
	SELFMCP_E2E_LOCAL=1 SELFMCP_APP_IMAGE=$(E2E_LOCAL_APP_IMAGE) SELFMCP_VAULTD_IMAGE=$(E2E_LOCAL_VAULTD_IMAGE) \
	E2E_LOCAL_PROJECT=$(E2E_LOCAL_PROJECT) $(UV) run pytest \
		tests/e2e/install/test_install_local.py -q -s -p no:cacheprovider

# The owner's real install from a source checkout (ADR 0103, docs/FRESH-INSTALL.md): build
# the images for the server's CPU, save them as archives, then the same `start` an agent
# runs, with the archives and the connector profile. Nothing secret on the command line:
# the wizard asks for the SSH password (or VPS_SSH_KEY names the provider's key).
VPS_HOST ?=
VPS_USER ?= root
VPS_SSH_KEY ?=
# VPS_FLAGS: e.g. --reset-host-key after rebuilding the server, --new for a new install
VPS_FLAGS ?=
VPS_PLATFORM ?= linux/amd64
VPS_DIR ?= build/fresh-install
VPS_TAG := realvps-$(notdir $(VPS_PLATFORM))

.PHONY: vps-images vps-install vps-install-release

vps-images: ## Fresh install: images for VPS_PLATFORM + archives + build/fresh-install/provision.yaml
	$(MAKE) --no-print-directory realvps-images REALVPS_PLATFORM=$(VPS_PLATFORM) REALVPS_CONNECTORS=1
	$(UV) run python -m selfmcp_installer.provision archives --out $(VPS_DIR) --tag $(VPS_TAG)

vps-install: vps-images ## Fresh install on VPS_HOST (one command; opens the wizard). VPS_SSH_KEY optional
	@test -n "$(VPS_HOST)" || { echo "set VPS_HOST=<server IP>"; exit 2; }
	$(UV) run selfmcp-install start --host $(VPS_HOST) --user $(VPS_USER) \
		$(if $(VPS_SSH_KEY),--ssh-key $(VPS_SSH_KEY)) \
		--provision-settings $(VPS_DIR)/provision.yaml $(VPS_FLAGS)
	@echo "Follow the window that opened. Progress: uv run selfmcp-install status --wait 480"

# The same install from the latest signed release (ADR 0106): nothing is built; the
# installer verifies the release and the server pulls its images by digest.
# VPS_FEED / VPS_CHANNEL override the feed and channel.
VPS_FEED ?=
VPS_CHANNEL ?=
vps-install-release: ## Fresh install on VPS_HOST from the latest signed release (no image build)
	@test -n "$(VPS_HOST)" || { echo "set VPS_HOST=<server IP>"; exit 2; }
	$(UV) run selfmcp-install start --host $(VPS_HOST) --user $(VPS_USER) \
		$(if $(VPS_SSH_KEY),--ssh-key $(VPS_SSH_KEY)) \
		$(if $(VPS_FEED),--release-feed $(VPS_FEED)) \
		$(if $(VPS_CHANNEL),--release-channel $(VPS_CHANNEL)) $(VPS_FLAGS)
	@echo "Follow the window that opened. Progress: uv run selfmcp-install status --wait 480"
