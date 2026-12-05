# PLAN M7 acceptance (ADR 0093). `e2e-guest`: the shipped app + vaultd as a Local stack of
# its own (compose project selfmcp-e2eguest-<run>, removed with its own volumes after the
# run; SELFMCP_E2E_GUEST_KEEP=1 keeps it) + the WS4 remote fixture; the owner shares a
# space over the real panel and a guest MCP client works inside it. See tests/e2e/README.md.
E2E_GUEST_APP_IMAGE ?= selfmcp-app:e2eguest
E2E_GUEST_VAULTD_IMAGE ?= selfmcp-vaultd:e2eguest

.PHONY: e2e-guest

e2e-guest: ## M7: owner shares a space -> guest client inside it -> revoke; token in no log
	docker build -q -f deploy/images/app.Dockerfile -t $(E2E_GUEST_APP_IMAGE) .
	docker build -q -f packages/vaultd/Dockerfile -t $(E2E_GUEST_VAULTD_IMAGE) .
	SELFMCP_E2E_GUEST=1 SELFMCP_APP_IMAGE=$(E2E_GUEST_APP_IMAGE) \
		SELFMCP_VAULTD_IMAGE=$(E2E_GUEST_VAULTD_IMAGE) $(UV) run pytest \
		tests/e2e/guest -q -s -p no:cacheprovider
