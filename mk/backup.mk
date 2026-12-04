# PLAN M6 WS-Backup (ADR 0078).
# test-backup: the runner image against real restic, pg_dump/pg_restore 16 and a local S3
#   over HTTPS (Versity S3 Gateway; throwaway network, volumes and databases).
# e2e-restore: backup -> destroy a fake VPS of its own (project selfmcp-e2erestore, ports
#   2282/8148/8503/15050) -> selfmcp-install restore onto a fresh one -> vault unlocks with
#   the recovery phrase and the password -> notes, history, connector, send ledger intact.
BACKUP_IMAGE ?= selfmcp-backup:dev
E2E_RESTORE_APP_IMAGE ?= selfmcp-app:e2erestore
E2E_RESTORE_VAULTD_IMAGE ?= selfmcp-vaultd:e2erestore
E2E_RESTORE_BACKUP_IMAGE ?= selfmcp-backup:e2erestore

.PHONY: backup-image test-backup e2e-restore e2e-restore-stop

backup-image: ## Build the backup runner image (restic + pg client 16)
	docker build -q -f deploy/images/backup.Dockerfile -t $(BACKUP_IMAGE) .

test-backup: backup-image ## M6: backup runner against restic, Postgres 16 and a local S3
	SELFMCP_BACKUP_IMAGE=$(BACKUP_IMAGE) SELFMCP_TEST_DATABASE_URL=$(TEST_DB_URL) \
		$(UV) run pytest tests/integration/backup \
		packages/updater/tests/backup packages/server/tests/ops/backup \
		packages/installer/tests/restore -q -p no:cacheprovider

e2e-restore: ## M6: backup -> destroy fake VPS -> restore -> vault, notes, connectors intact
	docker build -q -f deploy/images/app.Dockerfile -t $(E2E_RESTORE_APP_IMAGE) .
	docker build -q -f packages/vaultd/Dockerfile -t $(E2E_RESTORE_VAULTD_IMAGE) .
	docker build -q -f deploy/images/backup.Dockerfile -t $(E2E_RESTORE_BACKUP_IMAGE) .
	SELFMCP_E2E_RESTORE=1 SELFMCP_APP_IMAGE=$(E2E_RESTORE_APP_IMAGE) \
		SELFMCP_VAULTD_IMAGE=$(E2E_RESTORE_VAULTD_IMAGE) \
		SELFMCP_BACKUP_IMAGE=$(E2E_RESTORE_BACKUP_IMAGE) $(UV) run pytest \
		tests/e2e/restore -q -s -p no:cacheprovider

e2e-restore-stop: ## Stop the restore bed (containers only; volumes are kept)
	docker compose -p selfmcp-e2erestore -f tests/fake_vps/compose.yaml stop
