SHELL := /bin/bash
PY ?= python3
PYTEST ?= $(PY) -m pytest
ESPHOME_VENV ?= .venv-esphome
ESPHOME_VERSION ?= 2026.6.5

# Phase 5's client is the only tree here with a non-Python toolchain -- the
# firmware is YAML compiled by ESPHome, which is itself Python -- so it gets its
# own three variables rather than being special-cased inside every target that
# touches it. `npx` and not a global install: the toolchain a
# contributor happens to have on their PATH is not the one package-lock.json
# pins, and the difference shows up as a type error nobody else can reproduce.
APP ?= app
NPM ?= npm
NPX ?= npx
# app/package.json declares `engines: {node: ">=22"}`. Named here as well so the
# preflight can say which version it wanted rather than failing inside jest.
NODE_MIN_MAJOR ?= 22

# Phase 6 ships as two importable packages under one directory rather than as an
# installed distribution, so every vision target carries the same PYTHONPATH.
# `edge-vision/tests` is on it too: the fixture package (synthetic frame
# rendering) is imported by name from the accuracy suite.
VISION_PYTHONPATH := edge-vision:edge-vision/tests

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
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

.PHONY: install
install: ## Install Python dev dependencies
	$(PY) -m pip install -r requirements-dev.txt

.PHONY: install-cloud
install-cloud: ## Install the cloud service's runtime and test dependencies
	$(PY) -m pip install -r cloud/requirements.txt

# The simulator, the hub and the vision pipeline all run on requirements-dev.txt
# alone. This is the target for someone who wants the whole tree working at once
# and does not want to discover the cloud's and the app's dependencies one
# failing suite at a time.
.PHONY: install-all
install-all: install install-cloud install-app ## Every dependency in the tree

.PHONY: sim
sim: ## Run every simulation scenario headless (no hardware)
	$(PY) -m sim.runner

.PHONY: sim-json
sim-json: ## Run scenarios and emit machine-readable results
	$(PY) -m sim.runner --json

.PHONY: test
test: test-python test-app ## Run all unit tests

# The Python suites, grouped, because two callers need exactly this set and not
# `test`: the compose `checks` container and anyone without Node installed. A
# group that stops short of the app is honest about it here rather than by
# failing halfway through a target whose name promised everything.
.PHONY: test-python
test-python: test-sim test-tools test-hub test-cloud test-vision ## Every Python suite (no Node needed)

.PHONY: test-sim
test-sim: ## Simulator unit tests
	$(PYTEST) sim/tests -q

# Its own invocation, not folded into test-sim, for a mechanical reason and a
# real one. Mechanically: `hub/tests` is a package named `tests` and
# `tools/tests` deliberately is not one, so collecting both in a single pytest
# session collides on the name. Really: these cover the provisioning, hardware
# switch-over and bench-calibration tools -- the three that run against a
# customer's actual house, where a wrong constant is a signature on an error.
# A tool with no suite of its own is one nobody notices has rotted.
.PHONY: test-tools
test-tools: ## Provisioning, calibration and hardware-switch tooling
	$(PYTEST) tools/tests -q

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

# ------------------------------------------------------- Phase 5: the app
#
# Node is a preflight for the same reason PostgreSQL is: without one, a
# contributor on Node 18 gets a stack trace out of ts-jest about syntax it does
# not recognise, and reads it as a broken test rather than a wrong toolchain.
# app/package.json says `engines: {node: ">=22"}`; this is that line, enforced.
.PHONY: node-ready
node-ready: ## Fail early, and usefully, if Node is missing or too old
	@command -v node > /dev/null || { \
	  echo "the app suite needs Node >= $(NODE_MIN_MAJOR); no 'node' on PATH."; \
	  echo "  https://nodejs.org  (or nvm install $(NODE_MIN_MAJOR))"; \
	  exit 1; }
	@major=$$(node -p 'process.versions.node.split(".")[0]'); \
	if [ "$$major" -lt "$(NODE_MIN_MAJOR)" ]; then \
	  echo "node $$(node --version) is older than the $(NODE_MIN_MAJOR) app/package.json requires."; \
	  exit 1; \
	fi
	@echo "node: $$(node --version)"

# A file target, not a phony one. `npm ci` deletes and rebuilds node_modules
# from the lockfile, which takes half a minute; making the directory depend on
# the lockfile means `make check` installs once and then never again until the
# lockfile actually moves. `install-app` below is the way to force it.
$(APP)/node_modules: $(APP)/package-lock.json $(APP)/package.json | node-ready
	cd $(APP) && $(NPM) ci
	@touch $(APP)/node_modules

.PHONY: install-app
install-app: node-ready ## Install the app's node_modules from the lockfile
	cd $(APP) && $(NPM) ci
	@touch $(APP)/node_modules

# Two separate targets because they answer two questions and a failure in each
# goes to a different person. `tsc` is the only thing in this repository that
# checks the `.tsx` screens at all -- jest deliberately does not render them --
# so a typecheck that is folded into the test target is one that gets skipped
# the moment somebody runs `make test-app` to iterate.
.PHONY: typecheck-app
typecheck-app: $(APP)/node_modules ## Type-check the app, screens included
	cd $(APP) && $(NPX) tsc --noEmit

.PHONY: test-app
test-app: $(APP)/node_modules ## App unit tests (connection, api, i18n, screens, business, installer)
	cd $(APP) && $(NPX) jest

# The floors are here rather than in jest.config.js for the same reason the
# Python ones are here: `make coverage` locally and CI have to agree on what
# "covered enough" means, and a threshold inside a config file is one that a
# `--coverage` run on a laptop quietly uses a different value for. Branch and
# function floors are lower than the line floor on purpose -- the shell models
# carry a lot of defensive branches for a hub that answers with a field missing,
# and those are exercised by type rather than by test.
APP_COVERAGE_FLOOR ?= 80
APP_BRANCH_FLOOR ?= 65

.PHONY: coverage-app
coverage-app: $(APP)/node_modules ## App coverage, with the floors enforced
	cd $(APP) && $(NPX) jest --coverage --coverageThreshold \
	  '{"global":{"lines":$(APP_COVERAGE_FLOOR),"statements":$(APP_COVERAGE_FLOOR),"branches":$(APP_BRANCH_FLOOR),"functions":$(APP_BRANCH_FLOOR)}}'

# ------------------------------------------------- Phase 6: edge vision
.PHONY: test-vision
test-vision: ## Edge-vision unit tests: pipeline, non-scan rules, fixture accuracy
	PYTHONPATH=$(VISION_PYTHONPATH) $(PYTEST) edge-vision/tests -q

# THE LICENCE GATE IS A COMMERCIAL CONSTRAINT, NOT A LINT
#
# Veyviz installs this software on hardware in a customer's house. That is
# distribution, and AGPL-3.0 section 13 then reaches the entire work the AGPL
# component is combined with. The two honest outcomes of shipping one AGPL model
# wrapper are open-sourcing this repository or buying a per-deployment enterprise
# licence, and neither should ever begin with somebody typing `pip install
# ultralytics` on a Friday. So this fails the build, it has its own target so
# that the failure is legible on its own, and it runs in `check`.
#
# Two halves, because they catch different mistakes. The suite proves the
# classifier still reads metadata correctly and that nothing *declared* anywhere
# in the tree -- including commented-out optional dependencies, which are what
# somebody uncomments on a site visit -- is AGPL. The audit proves nothing AGPL
# is actually *installed* in the environment this box is about to run on, which
# is the one a transitive dependency arrives through.
.PHONY: licence
licence: ## Fail the build on any AGPL dependency, declared or installed
	PYTHONPATH=edge-vision $(PYTEST) edge-vision/tests/test_licence.py -q
	@audit="$$(PYTHONPATH=edge-vision $(PY) -m pipeline licences 2>&1)" || { \
	  echo "$$audit"; \
	  echo ""; \
	  echo "An AGPL package is installed. This is a licensing decision, not a"; \
	  echo "test failure: shipping it means open-sourcing this repository or"; \
	  echo "buying a per-deployment enterprise licence. Remove it, or take the"; \
	  echo "decision deliberately and write down which one you took."; \
	  exit 1; }
	@echo "licence: no AGPL package declared in the tree or installed in this environment"

.PHONY: check-vision-config
check-vision-config: ## The shipped example site config still loads
	PYTHONPATH=edge-vision $(PY) -m pipeline check --config edge-vision/pipeline/config.example.yaml

.PHONY: coverage
coverage: coverage-sim coverage-hub coverage-cloud coverage-vision coverage-app ## Run tests with coverage thresholds enforced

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

# Same two-gate shape as the hub, and the same argument: the package total
# catches a module nobody tested, the per-module loop catches one thin module
# hiding behind twenty-four healthy ones. The three named here are the ones the
# phase contract turns on -- non-scan detection, retail counting, and the tuning
# file that changes both of their thresholds.
#
# The two floors are deliberately different numbers. The package measures 91%
# and holds a total floor of 85 comfortably; rules/tuning.py measures 80.7%,
# because it is a YAML loader whose uncovered lines are one-line validation
# rejections for malformed operator input. A per-module floor of 85 would be a
# floor the tree fails on its first run, which is a floor nobody keeps.
VISION_COVERAGE_FLOOR ?= 85
VISION_MODULE_FLOOR ?= 80
VISION_CONTRACT_MODULES := rules/nonscan rules/retail rules/tuning

.PHONY: coverage-vision
coverage-vision: ## Edge-vision coverage, with the non-scan rule modules gated individually
	PYTHONPATH=$(VISION_PYTHONPATH) $(PYTEST) edge-vision/tests -q \
	  --cov=pipeline --cov=models --cov-report=term-missing \
	  --cov-fail-under=$(VISION_COVERAGE_FLOOR)
	@for module in $(VISION_CONTRACT_MODULES); do \
	  $(PY) -m coverage report --include="*/pipeline/$$module.py" \
	    --fail-under=$(VISION_MODULE_FLOOR) > /dev/null || { \
	      echo "coverage below $(VISION_MODULE_FLOOR)% on pipeline/$$module.py"; \
	      $(PY) -m coverage report --include="*/pipeline/$$module.py"; \
	      exit 1; }; \
	done
	@echo "coverage: $(VISION_CONTRACT_MODULES) each at or above $(VISION_MODULE_FLOOR)%"

.PHONY: mutation
mutation: ## Prove the safety scenarios can actually fail
	$(PY) tools/mutation_check.py

.PHONY: lint
lint: lint-python ## Lint every Python tree (firmware and app have their own)

.PHONY: lint-python
lint-python: ## Byte-compile check + wall-clock ban check
	$(PY) -m compileall -q sim hub/veyviz_agent hub/tests cloud tools \
	  edge-vision/pipeline edge-vision/models edge-vision/tests > /dev/null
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

# The three tools that touch a real house rather than the simulator. Thin
# wrappers, on purpose: each script's own `--help` is the documentation, and a
# Makefile that re-explained their subcommands would be a second copy to keep
# true. What these targets buy is discoverability -- `make help` is where
# somebody looks -- and one place that says which script does what.
# Read-only by default, and that is the whole of the choice: a bare `make
# hardware` reports which transport is selected and why. Throwing the switch
# writes `transport: real` into the site file, and a target that did that
# because somebody typed the shortest thing in `make help` would be a house
# commanded over a transport nobody chose. `ARGS=enable` is the deliberate act.
.PHONY: hardware
hardware: ## Simulated/real transport: status by default, ARGS=enable to switch
	$(PY) tools/hardware_mode.py $(if $(ARGS),$(ARGS),status)

.PHONY: provision
provision: ## Provision a device from the QR code on its enclosure
	$(PY) tools/provision.py $(if $(ARGS),$(ARGS),--help)

.PHONY: calibrate
calibrate: ## Bench calibration, docs/calibration.md made executable
	$(PY) tools/calibrate.py $(if $(ARGS),$(ARGS),--help)

# ------------------------------------------------------------ the local stack
#
# `docker compose up` is the README's headline and it has to be true rather than
# aspirational, so it gets a target that checks the claim instead of a paragraph
# that repeats it. `docker compose config --services` lists only the services in
# enabled profiles, which is exactly the question: does a bare `up` start the
# hub, the cloud and the simulator?
COMPOSE ?= docker compose
COMPOSE_UP_SERVICES := sim hub cloud

.PHONY: compose-check
compose-check: ## The compose file is valid and `up` really starts hub+cloud+sim
	$(COMPOSE) config --quiet
	@enabled="$$($(COMPOSE) config --services)"; \
	for service in $(COMPOSE_UP_SERVICES); do \
	  echo "$$enabled" | grep -qx "$$service" || { \
	    echo "docker compose up would not start '$$service'."; \
	    echo "The README's headline is that it starts the hub, the cloud and"; \
	    echo "the simulator together; a service behind a profile does not."; \
	    echo "services a bare 'up' would start:"; echo "$$enabled" | sed 's/^/  /'; \
	    exit 1; }; \
	done
	@echo "compose: 'up' starts $(COMPOSE_UP_SERVICES)"

# The entrypoint the `sim` and `hub` containers run, exercised here without
# Docker. A compose file whose command has never been executed is a compose file
# that comes up dead, and the failure would land on whoever tried the quickstart
# rather than on CI. `--for` bounds the same loop the container runs, rather
# than running a second code path written for the check.
DEV_STACK_SECONDS ?= 4

.PHONY: dev-stack-smoke
dev-stack-smoke: ## Run both dev-stack entrypoints briefly, without Docker
	$(PY) tools/dev_stack.py house --speed 3600 --report-every 7200 \
	  --for $(DEV_STACK_SECONDS)
	$(PY) tools/dev_stack.py hub --speed 3600 --report-every 7200 \
	  --for $(DEV_STACK_SECONDS) --bind 0.0.0.0 --port 0

.PHONY: dev-house
dev-house: ## Run the virtual house live, nothing attached (Ctrl-C to stop)
	$(PY) tools/dev_stack.py house --speed 60

.PHONY: dev-hub
dev-hub: ## Run the hub live against a virtual house, API on 127.0.0.1:8123
	$(PY) tools/dev_stack.py hub --speed 60 --port 8123

# Everything CI runs, in the order that puts the cheapest answer first. `licence`
# is in here rather than only in its own CI job because a developer who adds an
# AGPL wheel should find out before they open the pull request, not after. Kept
# on one line so `make help` can see it: the help target reads the `##` off the
# same line as the target name, and a continuation would hide it.
CHECK_TARGETS := lint test sim mutation lint-firmware entity-diff licence check-vision-config typecheck-app dev-stack-smoke compose-check

.PHONY: check
check: $(CHECK_TARGETS) ## Everything CI runs

.PHONY: clean
clean: ## Remove caches
	find . -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .coverage edge-vision/.coverage $(APP)/coverage
