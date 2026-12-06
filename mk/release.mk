# Release builds (ADR 0070): reproducible wheels and images. Publishing itself is the
# GitHub workflows release.yml (images, signed feed; docs/RELEASING.md, ADR 0106) and
# publish.yml (PyPI Trusted Publishing, off until SELFMCP_PYPI_ENABLED).
.PHONY: dist-check image-repro

dist-check: ## Build the installer wheels twice (must match), install them, check package data
	$(UV) run python tools/dist_check.py

image-repro: ## Build the app and vaultd images twice without cache; file contents must match
	$(UV) run python tools/image_repro.py deploy/images/app.Dockerfile packages/vaultd/Dockerfile

.PHONY: release

release: ## Tag and push a release: make release TAG=vX.Y.Z[-beta.N] (CI green, changelog)
	@test -n "$(TAG)" || { echo "usage: make release TAG=vX.Y.Z[-beta.N]"; exit 1; }
	@python3 tools/release.py tag-info "$(TAG)" | grep -q '"version"' \
	  || { python3 tools/release.py tag-info "$(TAG)"; exit 1; }
	@test -z "$$(git status --porcelain --untracked-files=no)" \
	  || { echo "commit or stash tracked changes first"; exit 1; }
	@git fetch -q origin main && test "$$(git rev-parse HEAD)" = "$$(git rev-parse origin/main)" \
	  || { echo "HEAD is not origin/main"; exit 1; }
	@python3 tools/release.py notes --tag "$(TAG)" --out /dev/null >/dev/null \
	  || { echo "CHANGELOG.md has no '## $(TAG)' section"; exit 1; }
	@c="$$(gh run list --workflow ci.yml --commit "$$(git rev-parse HEAD)" --json conclusion --jq '.[0].conclusion')"; \
	  test "$$c" = success || { echo "CI on HEAD is '$${c:-not run}', not success"; exit 1; }
	git tag -a "$(TAG)" -m "SelfMCP $(TAG)"
	git push origin "$(TAG)"
	@echo "release workflow: $$(gh run list --workflow release.yml -L 1 --json url --jq '.[0].url')"
