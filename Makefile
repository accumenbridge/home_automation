SHELL := /bin/bash
PY ?= python3
PYTEST ?= $(PY) -m pytest
ESPHOME_VENV ?= .venv-esphome
ESPHOME_VERSION ?= 2026.6.5

# The cloud talks to a real PostgreSQL and to nothing else. There is no SQLite
# fallback anywhere in cloud/tests, deliberately: the property Phase 4 exists to
# prove is that a cross-tenant read is refused by row-level security, and an
# engine with no RLS would run the suite green while proving nothing. So these
# are connection details, not a toggle -- override them, do not remove them.
VEYVIZ_PG_HOST ?= /tmp
VEYVIZ_PG_PORT ?= 5433
VEYVIZ_PG_SUPERUSER ?= postgres
VEYVIZ_PG_DATABASE ?= veyviz
export VEYVIZ_PG_HOST VEYVIZ_PG_PORT VEYVIZ_PG_SUPERUSER

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show available targets
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

.PHONY: install
install: ## Install Python dev dependencies
	$(PY) -m pip install -r requirements-dev.txt

.PHONY: install-cloud
install-cloud: ## Install the cloud service's runtime and test dependencies
	$(PY) -m pip install -r cloud/requirements.txt

.PHONY: sim
sim: ## Run every simulation scenario headless (no hardware)
	$(PY) -m sim.runner

.PHONY: sim-json
sim-json: ## Run scenarios and emit machine-readable results
	$(PY) -m sim.runner --json

.PHONY: test
test: test-sim test-hub test-cloud ## Run all unit tests

.PHONY: test-sim
test-sim: ## Simulator unit tests
	$(PYTEST) sim/tests -q

# The hub is not on the default import path: it ships as a container with
# `hub/` as its root, not as a wheel installed next to the simulator, and
# putting it on sys.path implicitly here would hide the day that stops being
# true. PYTHONPATH says out loud what the container's WORKDIR will say.
.PHONY: test-hub
test-hub: ## Hub agent unit tests, plus the four hub scenarios end to end
	PYTHONPATH=hub $(PYTEST) hub/tests -q

# --------------------------------------------------------------- Phase 4: cloud
#
# `pg-ready` is a preflight, not politeness. Without it a developer with no
# cluster running gets forty connection errors and reads the last one; with it
# they get one line telling them what to start. It fails rather than skips: a
# suite that quietly skipped the isolation tests and printed "ok" would retire
# the reviewer's attention while proving nothing, which is the failure mode this
# repository's mutation check exists to prevent elsewhere.
.PHONY: pg-ready
pg-ready: ## Fail early, and usefully, if PostgreSQL is not reachable
	@$(PY) -c "import psycopg, os, sys; \
	host=os.environ.get('VEYVIZ_PG_HOST','$(VEYVIZ_PG_HOST)'); \
	port=os.environ.get('VEYVIZ_PG_PORT','$(VEYVIZ_PG_PORT)'); \
	user=os.environ.get('VEYVIZ_PG_SUPERUSER','$(VEYVIZ_PG_SUPERUSER)'); \
	psycopg.connect(host=host, port=int(port), user=user, dbname='postgres', connect_timeout=5).close()" \
	  2>/dev/null || { \
	  echo "cloud tests need PostgreSQL at host=$(VEYVIZ_PG_HOST) port=$(VEYVIZ_PG_PORT) user=$(VEYVIZ_PG_SUPERUSER)."; \
	  echo "  docker compose up -d postgres     # then: make cloud-db"; \
	  echo "There is no in-memory substitute on purpose: row-level security is"; \
	  echo "the property under test, and SQLite does not have any."; \
	  exit 1; }
	@echo "postgres: reachable at $(VEYVIZ_PG_HOST):$(VEYVIZ_PG_PORT)"

.PHONY: test-cloud
test-cloud: pg-ready ## Cloud unit tests, against a real PostgreSQL with real RLS
	$(PYTEST) cloud/tests -q

.PHONY: cloud-db
cloud-db: pg-ready ## Create $(VEYVIZ_PG_DATABASE) and apply cloud/migrations
	$(PY) -m cloud.migrations create --database $(VEYVIZ_PG_DATABASE)

.PHONY: cloud-run
cloud-run: cloud-db ## Serve the cloud locally on :8080
	VEYVIZ_PG_DATABASE=$(VEYVIZ_PG_DATABASE) $(PY) -m cloud.app

.PHONY: coverage
coverage: coverage-sim coverage-hub coverage-cloud ## Run tests with coverage thresholds enforced

.PHONY: coverage-sim
coverage-sim: ## Simulator coverage
	$(PYTEST) sim/tests -q \
	  --cov=sim --cov-report=term-missing --cov-fail-under=80

# Two gates, not one. The total catches a module nobody tested at all; the
# per-module loop catches the case the total cannot see -- four well-covered
# modules carrying one that is barely covered. The Phase 3 contract names those
# four by name, so they are named here rather than left to an average.
HUB_COVERAGE_FLOOR ?= 80
CONTRACT_MODULES := rules presence house_state tariff

.PHONY: coverage-hub
coverage-hub: ## Hub coverage, with the contract's four modules gated individually
	PYTHONPATH=hub $(PYTEST) hub/tests -q \
	  --cov=veyviz_agent --cov-report=term-missing \
	  --cov-fail-under=$(HUB_COVERAGE_FLOOR)
	@for module in $(CONTRACT_MODULES); do \
	  $(PY) -m coverage report --include="*/veyviz_agent/$$module.py" \
	    --fail-under=$(HUB_COVERAGE_FLOOR) > /dev/null || { \
	      echo "coverage below $(HUB_COVERAGE_FLOOR)% on veyviz_agent/$$module.py"; \
	      $(PY) -m coverage report --include="*/veyviz_agent/$$module.py"; \
	      exit 1; }; \
	done
	@echo "coverage: $(CONTRACT_MODULES) each at or above $(HUB_COVERAGE_FLOOR)%"

# The cloud's floor is higher than the hub's, and the two named modules are the
# ones the phase contract turns on: db.py is where the tenant context is set, and
# an untested branch in there is an untested branch in the isolation guarantee.
CLOUD_COVERAGE_FLOOR ?= 85
CLOUD_CONTRACT_MODULES := db app

.PHONY: coverage-cloud
coverage-cloud: pg-ready ## Cloud coverage, with db.py and app.py gated individually
	$(PYTEST) cloud/tests -q \
	  --cov=cloud --cov-report=term-missing \
	  --cov-fail-under=$(CLOUD_COVERAGE_FLOOR)
	@for module in $(CLOUD_CONTRACT_MODULES); do \
	  $(PY) -m coverage report --include="*/cloud/$$module.py" \
	    --fail-under=$(CLOUD_COVERAGE_FLOOR) > /dev/null || { \
	      echo "coverage below $(CLOUD_COVERAGE_FLOOR)% on cloud/$$module.py"; \
	      $(PY) -m coverage report --include="*/cloud/$$module.py"; \
	      exit 1; }; \
	done
	@echo "coverage: $(CLOUD_CONTRACT_MODULES) each at or above $(CLOUD_COVERAGE_FLOOR)%"

.PHONY: mutation
mutation: ## Prove the safety scenarios can actually fail
	$(PY) tools/mutation_check.py

.PHONY: lint
lint: lint-python ## Lint everything that exists at this phase

.PHONY: lint-python
lint-python: ## Byte-compile check + wall-clock ban check
	$(PY) -m compileall -q sim hub/veyviz_agent hub/tests cloud tools > /dev/null
	$(PY) tools/check_no_wallclock.py

.PHONY: lint-firmware
lint-firmware: ## Validate every ESPHome device config
	$(PY) tools/lint_firmware.py

.PHONY: entity-diff
entity-diff: ## Firmware entity names vs the simulator's manifest
	$(PY) tools/entity_diff.py

# ESPHome goes in its own venv, not the system interpreter. Debian patches
# setuptools in a way that breaks the legacy setup.py builds several of
# ESPHome's dependencies still ship, so the venv's freshly upgraded
# pip/setuptools/wheel are load-bearing, not hygiene. Pinned because a config
# that validates on one ESPHome release is not promised to validate on the next,
# and tools/entity_diff.py compares the result against the simulator.
.PHONY: firmware-toolchain
firmware-toolchain: ## Create .venv-esphome and install ESPHome
	$(PY) -m venv $(ESPHOME_VENV)
	$(ESPHOME_VENV)/bin/pip install --upgrade pip setuptools wheel
	$(ESPHOME_VENV)/bin/pip install esphome==$(ESPHOME_VERSION)
	$(ESPHOME_VENV)/bin/esphome version

.PHONY: flash
flash: ## Flash one device: make flash DEVICE=sw-living
	@test -n "$(DEVICE)" || { echo "usage: make flash DEVICE=<name>"; tools/flash.sh --list | sed 's/^/  /'; exit 2; }
	tools/flash.sh $(DEVICE) $(FLASH_ARGS)

.PHONY: hardware
hardware: ## Switch from simulated devices to real hardware
	@echo "hardware: available once firmware exists (Phase 2)"

.PHONY: check
check: lint test sim mutation lint-firmware entity-diff ## Everything CI runs

.PHONY: clean
clean: ## Remove caches
	find . -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .coverage
