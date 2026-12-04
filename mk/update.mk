# PLAN M6, WS-Release+Updater (ADR 0076): the updater image, release metadata, and the
# update e2e on a fake VPS of its own (project selfmcp-e2eupdate, state in build/e2e-update).
E2E_UPDATE_APP_IMAGE ?= selfmcp-app:m6upd
UPDATER_IMAGE ?= selfmcp-updater:dev
E2E_UPDATE_UPDATER_IMAGE ?= selfmcp-updater:m6upd

.PHONY: updater-image e2e-update e2e-update-down release-keygen

updater-image: ## Build the updater image (docker CLI + compose plugin + selfmcp-updater)
	docker build -f deploy/images/updater.Dockerfile -t $(UPDATER_IMAGE) .

e2e-update: runner-images ## M6: good update applies, bad one rolls back, downgrade/expired/tampered refused (fake VPS)
	docker build -q -f deploy/images/app.Dockerfile -t $(E2E_UPDATE_APP_IMAGE) .
	docker build -q -f deploy/images/updater.Dockerfile -t $(E2E_UPDATE_UPDATER_IMAGE) .
	SELFMCP_E2E_UPDATE=1 SELFMCP_APP_IMAGE=$(E2E_UPDATE_APP_IMAGE) \
	SELFMCP_UPDATER_IMAGE=$(E2E_UPDATE_UPDATER_IMAGE) \
	  $(UV) run pytest tests/e2e/update -q -s -p no:cacheprovider

e2e-update-down: ## Remove the update e2e bed (its own containers, network and volumes)
	FAKEVPS_PROJECT=selfmcp-e2eupdate FAKEVPS_STATE=build/e2e-update/bed \
	  $(UV) run python tests/fake_vps/harness.py down

release-keygen: ## A throwaway release test key in build/release-test-key (never for releases)
	$(UV) run python tools/release.py keygen --out-dir build/release-test-key
