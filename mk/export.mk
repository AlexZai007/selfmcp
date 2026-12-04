# PLAN M6 WS-Export (ADR 0075). `e2e-export-import`: Local stack A (own compose project,
# vaultd) -> `selfmcp export` -> a fresh fake VPS of its own (project selfmcp-e2eexport,
# ports 2262/8128/8483/15030) provisioned by the installer -> `selfmcp import` -> export
# again -> a fresh Local stack B -> `selfmcp import`. Local volumes are kept; the bed is
# recreated at the start of each run and removed after it (its own volumes only).
E2E_EXPORT_APP_IMAGE ?= selfmcp-app:e2eexport
E2E_EXPORT_VAULTD_IMAGE ?= selfmcp-vaultd:e2eexport

.PHONY: e2e-export-import e2e-export-import-stop

e2e-export-import: ## M6: Local -> Cloud fake VPS -> Local through selfmcp export/import
	docker build -q -f deploy/images/app.Dockerfile -t $(E2E_EXPORT_APP_IMAGE) .
	docker build -q -f packages/vaultd/Dockerfile -t $(E2E_EXPORT_VAULTD_IMAGE) .
	SELFMCP_E2E_EXPORT=1 SELFMCP_APP_IMAGE=$(E2E_EXPORT_APP_IMAGE) \
		SELFMCP_VAULTD_IMAGE=$(E2E_EXPORT_VAULTD_IMAGE) $(UV) run pytest \
		tests/e2e/export -q -s -p no:cacheprovider; rc=$$?; \
	FAKEVPS_PROJECT=selfmcp-e2eexport FAKEVPS_STATE=build/e2e-export/bed \
		$(UV) run python tests/fake_vps/harness.py down >/dev/null 2>&1; exit $$rc

e2e-export-import-stop: ## Stop the export bed if a run was interrupted (containers only)
	docker compose -p selfmcp-e2eexport -f tests/fake_vps/compose.yaml stop
