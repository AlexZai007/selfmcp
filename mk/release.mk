# Release builds (ADR 0070): reproducible wheels and images. Publishing itself is the
# GitHub workflow .github/workflows/publish.yml (Trusted Publishing, never run: B8).
.PHONY: dist-check image-repro

dist-check: ## Build the installer wheels twice (must match), install them, check package data
	$(UV) run python tools/dist_check.py

image-repro: ## Build the app and vaultd images twice without cache; file contents must match
	$(UV) run python tools/image_repro.py deploy/images/app.Dockerfile packages/vaultd/Dockerfile
