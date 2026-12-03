# WS-TG: the Telegram connector (connectors/telegram, ADR 0038). All offline (fakes only).
TG_DIR := connectors/telegram

.PHONY: telegram-test telegram-test-own telegram-typecheck telegram-pack telegram-runner-test

telegram-test: ## Telegram connector: unit tests + hub scenarios (fakes, no Docker)
	$(UV) run pytest -q $(TG_DIR) tests/integration/connectors -m m2b

telegram-test-own: ## Telegram connector tests in its own locked environment (with Telethon)
	cd $(TG_DIR) && $(UV) run --with pytest --with pytest-asyncio --with pyyaml pytest tests \
		-q -c /dev/null --rootdir . --confcutdir . -o asyncio_mode=auto --import-mode=importlib

telegram-typecheck: ## Mypy (strict) over the Telegram connector
	MYPYPATH=$(TG_DIR)/src $(UV) run mypy $(TG_DIR)/src

telegram-pack: ## Pack the Telegram connector as a local source into build/sources (needs Docker, PyPI)
	$(UV) run python tools/pack_connector.py $(TG_DIR) build/sources

telegram-runner-test: ## Packed Telegram connector in a real runner: start, tools, memory (Docker)
	$(UV) run pytest -q -s tests/integration/runners/test_telegram_runner.py
