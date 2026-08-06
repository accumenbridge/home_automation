SHELL := /bin/bash
PY ?= python3
PYTEST ?= $(PY) -m pytest

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show available targets
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

.PHONY: install
install: ## Install Python dev dependencies
	$(PY) -m pip install -r requirements-dev.txt

.PHONY: sim
sim: ## Run every simulation scenario headless (no hardware)
	$(PY) -m sim.runner

.PHONY: sim-json
sim-json: ## Run scenarios and emit machine-readable results
	$(PY) -m sim.runner --json

.PHONY: test
test: ## Run all unit tests
	$(PYTEST) sim/tests -q

.PHONY: coverage
coverage: ## Run tests with coverage thresholds enforced
	$(PYTEST) sim/tests -q \
	  --cov=sim --cov-report=term-missing --cov-fail-under=80

.PHONY: mutation
mutation: ## Prove the safety scenarios can actually fail
	$(PY) tools/mutation_check.py

.PHONY: lint
lint: lint-python ## Lint everything that exists at this phase

.PHONY: lint-python
lint-python: ## Byte-compile check + wall-clock ban check
	$(PY) -m compileall -q sim tools > /dev/null
	$(PY) tools/check_no_wallclock.py

.PHONY: lint-firmware
lint-firmware: ## Validate ESPHome YAML (Phase 2)
	@echo "lint-firmware: no firmware yet (Phase 2)"

.PHONY: hardware
hardware: ## Switch from simulated devices to real hardware
	@echo "hardware: available once firmware exists (Phase 2)"

.PHONY: check
check: lint test sim mutation ## Everything CI runs

.PHONY: clean
clean: ## Remove caches
	find . -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .coverage
