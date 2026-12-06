# SelfMCP Cloud (ADR 0104, docs/CLOUD.md): the host's control plane, front proxy and
# collector images, the host setup over SSH, and the fake-VPS e2e. The server comes only
# from the command line or the environment; nothing about it is written into the repo.
CLOUD_HOST ?= $(SELFMCP_REAL_VPS_HOST)
CLOUD_SSH_KEY ?= $(SELFMCP_REAL_VPS_KEY)
CLOUD_SSH_USER ?= selfmcp
CLOUD_PLATFORM ?= linux/amd64
CLOUD_DOMAINS ?=
CLOUD_OWNER_TENANT ?= owner
CLOUD_TAG ?= cloud-$(shell git rev-parse --short HEAD)-$(notdir $(CLOUD_PLATFORM))
CLOUD_IMAGE := selfmcp-cloud:$(CLOUD_TAG)
CLOUD_CADDY_IMAGE := selfmcp-front-caddy:$(CLOUD_TAG)
CLOUD_COLLECTOR_IMAGE := selfmcp-collector:$(CLOUD_TAG)
# CLOUD_RELEASE=1: also build the tenant images (app, vaultd, runners, egress) at this commit
# and make them the release every tenant follows (rolled out from the console)
CLOUD_RELEASE ?=
CLOUD_BUILD := build/cloud
CLOUD_SSH = ssh -i $(CLOUD_SSH_KEY) -o BatchMode=yes $(CLOUD_SSH_USER)@$(CLOUD_HOST)
REL_IMAGES := app vaultd runner-python runner-node egress-proxy

.PHONY: cloud-images cloud-install cloud-e2e vps-install-cloud

cloud-images: ## Cloud host images for CLOUD_PLATFORM (control plane, front Caddy, collector)
	docker buildx build --platform $(CLOUD_PLATFORM) -f deploy/images/cloud.Dockerfile -t $(CLOUD_IMAGE) --load .
	docker buildx build --platform $(CLOUD_PLATFORM) -f deploy/images/front-caddy.Dockerfile -t $(CLOUD_CADDY_IMAGE) --load .
	docker buildx build --platform $(CLOUD_PLATFORM) -f deploy/images/telemetry-collector.Dockerfile -t $(CLOUD_COLLECTOR_IMAGE) --load .
	@if [ "$(CLOUD_RELEASE)" = "1" ]; then \
	  $(MAKE) --no-print-directory realvps-images REALVPS_PLATFORM=$(CLOUD_PLATFORM) REALVPS_CONNECTORS=1 && \
	  for i in $(REL_IMAGES); do docker tag selfmcp-$$i:realvps-$(notdir $(CLOUD_PLATFORM)) selfmcp-$$i:$(CLOUD_TAG); done; fi

cloud-install: cloud-images ## Set up / update the cloud host on CLOUD_HOST (adopts its stack as CLOUD_OWNER_TENANT)
	@test -n "$(CLOUD_HOST)" -a -n "$(CLOUD_SSH_KEY)" -a -n "$(CLOUD_DOMAINS)" || { echo "set CLOUD_HOST, CLOUD_SSH_KEY, CLOUD_DOMAINS"; exit 2; }
	mkdir -p $(CLOUD_BUILD)/bundle
	cp deploy/cloud/compose.cloud.yaml deploy/cloud/host-install.sh deploy/docker-user.rules $(CLOUD_BUILD)/bundle/
	cp deploy/host/selfmcp-runner-fw.sh $(CLOUD_BUILD)/bundle/
	@imgs="$(CLOUD_IMAGE) $(CLOUD_CADDY_IMAGE) $(CLOUD_COLLECTOR_IMAGE)"; \
	  if [ "$(CLOUD_RELEASE)" = "1" ]; then for i in $(REL_IMAGES); do imgs="$$imgs selfmcp-$$i:$(CLOUD_TAG)"; done; fi; \
	  for img in $$imgs; do \
	    if $(CLOUD_SSH) "sudo docker image inspect $$img >/dev/null 2>&1"; then echo "on host: $$img"; \
	    else echo "upload: $$img"; docker save $$img | gzip -1 | $(CLOUD_SSH) "gunzip | sudo docker load"; fi; \
	  done
	tar -C $(CLOUD_BUILD)/bundle -cf - . | $(CLOUD_SSH) "sudo install -d -m 0750 /opt/selfmcp-cloud/bundle && sudo tar -C /opt/selfmcp-cloud/bundle -xf -"
	$(CLOUD_SSH) "sudo env CLOUD_DOMAINS='$(CLOUD_DOMAINS)' CLOUD_PUBLIC_IP='$(CLOUD_HOST)' \
	  OWNER_TENANT='$(CLOUD_OWNER_TENANT)' CLOUD_IMAGE='$(CLOUD_IMAGE)' \
	  CLOUD_CADDY_IMAGE='$(CLOUD_CADDY_IMAGE)' COLLECTOR_IMAGE='$(CLOUD_COLLECTOR_IMAGE)' \
	  CLOUD_ACME_EMAIL='$(CLOUD_ACME_EMAIL)' \
	  RELEASE_IMAGES='$(if $(CLOUD_RELEASE),SELFMCP_APP_IMAGE=selfmcp-app:$(CLOUD_TAG) SELFMCP_VAULTD_IMAGE=selfmcp-vaultd:$(CLOUD_TAG) SELFMCP_RUNNER_PYTHON_IMAGE=selfmcp-runner-python:$(CLOUD_TAG) SELFMCP_RUNNER_NODE_IMAGE=selfmcp-runner-node:$(CLOUD_TAG) SELFMCP_EGRESS_PROXY_IMAGE=selfmcp-egress-proxy:$(CLOUD_TAG))' \
	  sh /opt/selfmcp-cloud/bundle/host-install.sh"

# Tomorrow's wipe-and-reinstall in one command (docs/FRESH-INSTALL.md): the owner's own
# install (wizard), then the cloud host around it once the installer says DONE.
vps-install-cloud: ## Fresh VPS -> owner install (wizard) -> cloud host with the owner as a tenant
	@test -n "$(VPS_HOST)" -a -n "$(CLOUD_DOMAINS)" || { echo "set VPS_HOST and CLOUD_DOMAINS"; exit 2; }
	$(MAKE) --no-print-directory vps-install
	@echo "Finish the wizard; the cloud host is set up when it says DONE."
	until $(UV) run selfmcp-install status 2>/dev/null | grep -q DONE; do sleep 20; done
	$(MAKE) --no-print-directory cloud-install CLOUD_HOST=$(VPS_HOST) \
	  CLOUD_SSH_KEY=$${CLOUD_SSH_KEY:-$$HOME/.ssh/selfmcp_ed25519} CLOUD_RELEASE=1

cloud-e2e: ## Fake VPS: cloud host with 2 tenants, sign-up, owner setup, MCP calls, isolation, trash
	SELFMCP_CLOUD_E2E=1 $(UV) run pytest tests/e2e/cloud -q -s -p no:cacheprovider
