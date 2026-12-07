# Все команды выполняются из корня репозитория. Нужны Docker Compose v2 и Python 3.9+ (только stdlib) на хосте.
SHELL := /bin/bash
PY ?= python3
COMPOSE := docker compose
CONFIG ?= baseline
CONCURRENCY ?= 4
RUNS ?= 2
CASES ?= data/cases_eval.jsonl data/cases_custom.jsonl
LOCAL_LLM ?= 1
LLM_PROFILE := $(if $(filter 1,$(LOCAL_LLM)),--profile local-llm,)
LOCAL_MODEL ?= qwen2.5:7b-instruct
CODE_VERSION := $(shell git rev-parse --short HEAD 2>/dev/null || echo dev)
export CODE_VERSION

.PHONY: demo demo-update env up health seed test eval load down clean deploy rollback release-check release-check-llm traces validate logs persistence-before persistence-after ops-mix

env:            ## создать .env со случайными токенами (если его нет)
	$(PY) tools/make_env.py

up: env         ## собрать и запустить окружение; данные в volume сохраняются (LOCAL_LLM=0 — без локальной модели)
	$(COMPOSE) $(LLM_PROFILE) up -d --build --wait
	$(if $(filter 1,$(LOCAL_LLM)),$(COMPOSE) exec -T ollama ollama pull $(LOCAL_MODEL),)
	# прогрев: холодная загрузка модели в GPU (~65-115 с) дольше read_timeout агента (30 с); без прогрева
	# первый запрос после make up завершается limit_reached/deadline (results/repro/clean-clone-check.txt)
	$(if $(filter 1,$(LOCAL_LLM)),$(COMPOSE) exec -T ollama ollama run $(LOCAL_MODEL) "ok" >/dev/null 2>&1 && echo "LLM loaded into memory" || echo "WARNING: LLM warm-up failed; the first request may hit the deadline",)

health:         ## приложение + обязательные зависимости, отдельно LLM
	$(PY) eval/health.py

seed:           ## загрузить выданные данные; повтор не создаёт дубликатов
	$(COMPOSE) exec app python -m support_agent.seed

test:           ## тесты приложения и обработки ошибок; модель — локальный имитатор, без платных вызовов
	$(COMPOSE) --profile test run --rm --build tests

deploy:         ## переключить активную конфигурацию агента: make deploy CONFIG=candidate
	AGENT_CONFIG=$(CONFIG) $(COMPOSE) $(LLM_PROFILE) up -d --no-deps --wait app
	$(PY) eval/health.py

rollback:       ## откат на baseline
	$(MAKE) deploy CONFIG=baseline

eval: deploy    ## оценка с настоящей моделью: make eval CONFIG=baseline [RUNS=2]
	$(PY) eval/run_eval.py --config $(CONFIG) --runs $(RUNS) --cases $(CASES)

load: deploy    ## нагрузка: make load CONFIG=baseline CONCURRENCY=4
	$(PY) eval/load.py --config $(CONFIG) --concurrency $(CONCURRENCY)

release-check: test  ## без секретов: юнит-тесты + сценарии доступа/подтверждения/памяти/повтора на имитаторе (tests/test_integration.py)

release-check-llm: deploy  ## ручной этап с настоящей LLM: компактный набор + критерии допуска
	$(PY) eval/run_eval.py --config $(CONFIG) --runs 1 --cases data/cases_release.jsonl --tag release
	$(PY) eval/gate.py --config $(CONFIG)

traces:         ## выгрузить трассы из Jaeger по request_id из results/traces/selected.txt
	$(PY) eval/export_traces.py

demo:           ## живая демонстрация минимального сценария, включая переключение конфигурации и откат
	$(PY) eval/demo.py --switch

demo-update:    ## эксперимент с обновлением документа на копии корпуса
	$(COMPOSE) exec -T app python -m support_agent.update_demo

validate:
	$(PY) tools/validate_data.py

persistence-before:  ## записать диалог, факт памяти и обращение; затем make down && make up && make seed
	$(PY) eval/persistence_check.py before

persistence-after:   ## проверить, что всё записанное пережило перезапуск и повторный seed
	$(PY) eval/persistence_check.py after

ops-mix:        ## доли ошибок/отмен/повторов/лимитов на управляемой смеси сбоев с настоящей моделью
	$(PY) eval/ops_mix.py --config $(CONFIG)

logs:
	$(COMPOSE) logs -f app

down:           ## остановить, сохранив данные
	$(COMPOSE) --profile local-llm down

clean:          ## удалить контейнеры и volume ТОЛЬКО проекта nimbus-hw3 (БД, Qdrant, трассы)
	$(COMPOSE) --profile test --profile local-llm down -v --remove-orphans
