# Единственная точка входа. Все цели выполняются внутри контейнера app.
# Если make уже запущен внутри контейнера (/.dockerenv), команды выполняются напрямую.
PROFILE ?= default
ENV_FILE ?= $(if $(filter default,$(PROFILE)),$(if $(wildcard .env),.env,.env.example),.env.$(PROFILE))
COMPOSE := DEBUGMAS_ENV_FILE=$(ENV_FILE) docker compose

ifeq ($(wildcard /.dockerenv),)
DC := $(COMPOSE) run --rm app
else
DC :=
endif

PY := $(DC) python -m debugmas
BACKEND ?= condefects
REPO_CONFIG ?= configs/repo/experiment.yaml
DOCKER_CLI ?= $(shell command -v docker)
DOCKER_SOCKET ?= /var/run/docker.sock
REPO_PY := $(if $(DC),$(filter-out app,$(DC)) -v "$(DOCKER_SOCKET):/var/run/docker.sock" -v "$(DOCKER_CLI):/usr/local/bin/docker:ro" app) python -m debugmas

PRESET ?= paper3
SOLVER ?= workflow
REPO_SOLVER ?= $(if $(filter command line environment,$(origin SOLVER)),$(SOLVER),repo_example)
CONFIG ?= configs/workflow.yaml
SPLIT ?= val
RUNS ?=
RUN_TAG ?=
TASK ?=
ARGS ?=
PILOT_ARGS ?=
DEEPSEEK_CONFIG := configs/repo/deepseek_small.yaml
DEEPSEEK_SOLVERS := workflow single_agent mas_blackboard mas_blackboard_no_reserve mas_debate mas_debate_self_review

.PHONY: build shell fetch-tests data split prepare-pilot30 run-pilot30 test test-targeted lint lint-targeted lint-check-targeted smoke repo-smoke repo-docker-smoke repo-trace-examples repo-dev repo-fetch repo-select deepseek-dev deepseek-final run final report case lock

build:
	$(COMPOSE) build

shell:
	$(COMPOSE) run --rm app bash

lock:
	docker run --rm -v $(CURDIR):/w -w /w ghcr.io/astral-sh/uv:0.4.30-python3.11-bookworm-slim uv lock

# Тесты AtCoder вместо Test.zip (на хосте, нужны git и сеть; можно прерывать и продолжать)
fetch-tests:
	./scripts/fetch_tests.sh

data:
	$(PY) data --config configs/data.yaml $(ARGS)

split:
	$(PY) split --preset $(PRESET)

# Формирование набора читает локальные data/raw/ и быстро готовит выбранные задачи.
prepare-pilot30:
	./scripts/prepare_pilot30.sh

run-pilot30:
	./scripts/run_pilot30.sh $(PILOT_ARGS)

test:
	$(DC) sh -c "ruff check --no-cache src tests && ruff format --no-cache --check src tests && pytest -q"

test-targeted:
	$(DC) pytest -q $(ARGS)

lint-check-targeted:
	$(DC) sh -c "ruff check --no-cache $(ARGS) && ruff format --no-cache --check $(ARGS)"

lint:
	$(DC) sh -c "ruff format --no-cache src tests && ruff check --no-cache --fix src tests"

lint-targeted:
	$(DC) sh -c "ruff format --no-cache $(ARGS) && ruff check --no-cache --fix $(ARGS)"

smoke:
	$(PY) smoke --solver $(SOLVER)

repo-smoke:
	$(PY) repo-smoke --solver $(REPO_SOLVER)

repo-docker-smoke:
	$(REPO_PY) repo-smoke --docker --solver $(REPO_SOLVER)

repo-trace-examples:
	@for solver in workflow single_agent mas_blackboard mas_blackboard_no_reserve mas_debate mas_debate_self_review; do \
		$(REPO_PY) repo-smoke --docker --solver "$$solver" || exit; \
	done
	$(DC) python scripts/export_repo_trace_examples.py $(ARGS)

repo-dev:
	$(REPO_PY) repo-dev --config $(REPO_CONFIG) $(ARGS)

repo-fetch:
	$(PY) repo-fetch $(ARGS)

repo-select:
	$(PY) repo-select $(ARGS)

deepseek-dev:
	$(MAKE) repo-dev PROFILE=openrouter REPO_CONFIG=$(DEEPSEEK_CONFIG) \
		ARGS="--manifest data/repo-controls/deepseek-dev.json --live --repeats 1 --run-tag deepseek-dev-small --max-usd 0.40 --solvers $(DEEPSEEK_SOLVERS)"

deepseek-final:
	$(MAKE) final BACKEND=repository PROFILE=openrouter REPO_CONFIG=$(DEEPSEEK_CONFIG) RUN_TAG=deepseek-final-small \
		ARGS="--manifest data/repo-controls/deepseek-final.json --live --repeats 1 --max-usd 1.85"

run:
	$(PY) run --config $(CONFIG) --split $(SPLIT) $(ARGS)

final:
ifeq ($(BACKEND),repository)
	$(REPO_PY) repo-final --config $(REPO_CONFIG) --run-tag "$(RUN_TAG)" $(ARGS)
else
	$(PY) final --config $(CONFIG) --run-tag $(RUN_TAG)
endif

report:
	$(PY) report $(RUNS)

case:
	$(PY) case --run $(RUN) --task $(TASK)
