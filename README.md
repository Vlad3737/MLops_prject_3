# NimbusDesk: LLM-агент поддержки (ДЗ 3, ML Ops)

Агент поддержки вымышленного сервиса NimbusDesk: отвечает по документации (RAG), получает текущее состояние
через HTTP API, помнит предпочтения пользователя между диалогами и создаёт обращение только после отдельного
подтверждения. Ответ выдаётся потоком (SSE).

Условие задания — [ASSIGNMENT.md](ASSIGNMENT.md), отчёт — [reports/REPORT.md](reports/REPORT.md), сценарий демонстрации — [reports/DEMO.md](reports/DEMO.md).

## Состав

| Сервис | Образ | Назначение |
|---|---|---|
| `app` | `app/Dockerfile` (python:3.12.8-slim) | FastAPI: SSE-чат, агент, инструменты, память, подтверждения, админ-эндпоинты для оценки |
| `domain-api` | `domain_api/Dockerfile` | учебный HTTP-сервис NimbusDesk поверх `data/service_state.json`: тариф, статусы, обращения, идемпотентное создание |
| `postgres` | postgres:16.6-alpine | базы `agent` (диалоги, запросы, память — источник истины, предложения, журнал LLM/инструментов), `domain` (состояние NimbusDesk), `agent_test` (тесты) |
| `ollama` (профиль `local-llm`) | ollama/ollama:0.12.6 | собственный сервер LLM на GPU |
| `qdrant` | qdrant/qdrant:v1.12.4 | коллекции `kb_chunks_v1` (фрагменты документов) и `user_memory_v1` (индекс памяти) |
| `jaeger` | jaegertracing/all-in-one:1.62.0 | просмотр трасс OpenTelemetry, http://localhost:16686, хранилище badger на volume |

Эмбеддинги считаются локально (`fastembed`, `paraphrase-multilingual-MiniLM-L12-v2`, ONNX); модель скачивается
при сборке образа, поэтому для поиска и тестов внешний API не нужен.

## Модель

По умолчанию — **собственный сервер LLM**: Ollama 0.12.6 в профиле compose `local-llm`, модель
`qwen2.5:7b-instruct` (Q4_K_M, 4,7 ГБ). `make up` поднимает её и скачивает модель.

- **Требования к оборудованию:** NVIDIA GPU от 6 ГБ VRAM (проверено на RTX 3060 Laptop 6 ГБ: модель целиком на GPU,
  5,1–5,7 ГБ), драйвер с CUDA в WSL2/Linux и NVIDIA Container Toolkit, ~6 ГБ диска. Без GPU работает на CPU,
  но в разы медленнее.
- **Настройки:** контекст 8192, один слот (`OLLAMA_NUM_PARALLEL=1`), KV-кэш q8_0. Холодная загрузка ~65 с.
- **Нужные возможности модели:** потоковый ответ с `stream_options.include_usage`, вызов инструментов (в том числе
  несколько за шаг), контекст от 8K (бюджет входа агента — 6000 оценочных токенов).

Внешний провайдер подключается теми же переменными (`LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`) и
`make up LOCAL_LLM=0`. Клиент проверен на Gemini: у него параллельные вызовы инструментов приходят без `index`,
а `extra_content.google.thought_signature` нужно вернуть в истории; thinking отключается
`llm.extra_body.reasoning_effort: none`. Итоговые измерения сделаны на локальной модели: бесплатный тариф Gemini
даёт 20 запросов в день на модель, а протоколу оценки нужно ~1500 (подробно в отчёте). Ключи передаются только
через `.env`, в репозитории их нет.

## Запуск из чистого клона

Нужны Docker Compose v2, GNU make и Python 3.9+ на хосте (клиентские скрипты используют только стандартную библиотеку). На Windows make ставится, например, через `winget install ezwinports.make`; без него те же команды можно выполнить по Makefile вручную.

```bash
git clone https://github.com/Vlad3737/MLops_prject_3.git && cd MLops_prject_3
make env          # создаёт .env со случайными токенами тестовых пользователей и администратора
# для внешнего провайдера: вписать LLM_* в .env и запускать make up LOCAL_LLM=0
make up           # сборка и запуск + скачивание LLM; первая сборка ~5 минут, модель ~5 ГБ
make seed         # загрузить документы и состояние NimbusDesk
make health       # обязательные зависимости + отдельно доступность LLM
make test         # 77 тестов: юнит + интеграционные на имитаторе LLM, без вызовов модели
```

Клиент: `python eval/chat.py alice` (команды `/remember key значение`, `/update`, `/forget`, `/memory`,
`/confirm`, `/new`). Пользователи: `alice`, `anton` (Aurora, user), `olga` (Aurora, operator), `boris` (Borealis, user).

### Команды

| Команда | Что делает |
|---|---|
| `make up` | `docker compose up -d --build --wait`, скачивание и **прогрев** локальной модели (холодная загрузка дольше таймаута первого запроса); данные в именованных volume сохраняются |
| `make health` | `/health`: postgres, qdrant, domain-api, наличие индекса — обязательные; LLM показывается отдельно и не влияет на код ответа |
| `make seed` | индексирует `data/knowledge.jsonl` (неизменённые версии пропускаются, id точек детерминированы) и загружает `service_state.json` через `ON CONFLICT DO NOTHING` — новые обращения не трогаются |
| `make test` | `pytest` в контейнере `tests`: база `agent_test`, коллекции с префиксом `test_`, отдельный namespace на тест |
| `make eval CONFIG=baseline` | переключает приложение на конфигурацию, прогоняет `cases_eval` + `cases_custom` (по умолчанию 2 раза) с настоящей моделью и судьёй, пишет `results/eval/...` |
| `make load CONFIG=baseline CONCURRENCY=4` | нагрузочный прогон одного уровня; все уровни: `python eval/load.py --config baseline --levels 1 4 8` |
| `make deploy CONFIG=candidate` / `make rollback` | переключение активной конфигурации контролируемым перезапуском `app` |
| `make release-check` | проверка без секретов (тесты на имитаторе) |
| `make release-check-llm CONFIG=...` | ручной этап с настоящей LLM: компактный набор `data/cases_release.jsonl` + `eval/gate.py` |
| `make traces` | выгрузка трасс из Jaeger и записей из PostgreSQL в `results/traces/` (`python eval/make_traces.py` — снять трассы для отчёта заново) |
| `make demo` | минимальная демонстрация: источник, текущее состояние, память, подтверждение, повтор после потери ответа, чужие данные, обновление документа, переключение и откат |
| `make demo-update` | эксперимент с обновлением документа на копии корпуса в отдельной коллекции |
| `make persistence-before` → `make down && make up && make seed` → `make persistence-after` | проверка, что диалог, память и новое обращение переживают перезапуск и повторный seed |
| `make ops-mix CONFIG=baseline` | доли ошибок, отмен, повторов и завершений по лимиту на управляемой смеси сбоев с настоящей моделью (`results/ops/`) |
| `make eval CONFIG=baseline-t07 RUNS=3` / `CONFIG=candidate-t07 RUNS=3` | те же версии с temperature 0.7 и без seed — замер разброса между повторами; анализ `python eval/variance.py A B` |
| `python eval/compare.py A B` | сравнение двух прогонов по повторам и категориям |
| `python eval/rejudge.py DIR` | повторная оценка сохранённых ответов судьёй (агент не перезапускается) |
| `make down` | остановить сервисы (включая Ollama), данные сохраняются |
| `make clean` | `docker compose down -v` для проекта `nimbus-hw3` |

**Последствия `make clean`:** удаляются контейнеры и volume **только этого проекта** (`nimbus-hw3_pgdata`,
`nimbus-hw3_qdrant_data`, `nimbus-hw3_jaeger_data`, `nimbus-hw3_ollama_models`): все диалоги, память, созданные
обращения, индекс, трассы и скачанная LLM (при следующем `make up` она скачается заново, ~5 ГБ).
Файлы в репозитории (`results/`, конфигурации, `.env`) и образы не удаляются. После `make clean` нужно снова
выполнить `make up && make seed`.

## Контракты (кратко; подробно — в отчёте)

- **Доступ.** Пользователь определяется по непрозрачному токену (`AUTH_TOKENS` в `.env`); организация и роль —
  по ответу domain-api `/api/v1/me`. Аргументы модели не могут содержать `user_id`/`tenant_id` (схемы с
  `extra=forbid`). Пользователь видит свои диалоги и обращения, оператор — обращения своей организации, чужая
  организация недоступна (единый ответ 404, существование не раскрывается).
- **RAG.** Фрагмент хранит `document_id`, `version`, `chunk_id`, `scope`, `tenant_id`, `is_current`,
  `index_version`, текст и хеш документа. Фильтр актуальности и доступа применяется в запросе к Qdrant и повторно в
  коде до передачи модели. Документы `imported_note` и тексты с признаками инструкций помечаются
  `trust=untrusted_data`, решение фильтра пишется в трассу.
- **Подтверждение.** Модель вызывает только `propose_ticket`; предложение неизменяемо (изменение = новое
  предложение, старое `superseded`). Создание — `POST /v1/proposals/{id}/confirm` с `content_hash` и
  `idempotency_key`. В domain-api уходит `Idempotency-Key: proposal:<id>`, поэтому одно предложение даёт не больше
  одного обращения.
- **Идемпотентность чата.** `idempotency_key` уникален в рамках (namespace, пользователь, диалог). Повтор после
  успеха возвращает сохранённый ответ; тот же ключ с другим текстом — 422; повтор после сбоя — новая генерация с
  новым `request_id` и ссылкой на предыдущую попытку, без склейки.
- **Параллельные сообщения одного диалога** — второе получает 409 `conversation_busy`; разные диалоги идут параллельно.
- **Состояния запроса:** `running`, `completed`, `cancelled`, `failed`, `limit_reached`. В историю попадает
  только `completed`.
- **SSE-события:** `meta`, `status` (служебные этапы), `delta` (текст ответа), `answer_reset` (отзыв частично
  выданного текста перед повтором), `proposal`, `sources`, `limit`, `error`, `done`.
- **Изоляция сценариев:** заголовок `X-Namespace` (учебный стенд) — у каждой попытки eval свой namespace со
  свежим состоянием NimbusDesk, памятью и диалогами. Управляемые сбои — заголовок `X-Fault` при `FAULTS_ENABLED=1`.

## Версии

Каждый запрос и каждый результат оценки хранит манифест: конфигурация (`имя@sha256` файла конфигурации и
подсказки), версия подсказки, модель, режим поиска, версия индекса, хеш схем инструментов, хеш корпуса, commit.

## Структура

```
app/support_agent/   приложение (agent, tools, retrieval, memory, proposals, llm, telemetry, main)
app/tests/           юнит- и интеграционные тесты, имитатор LLM
domain_api/          учебный HTTP-сервис NimbusDesk
configs/             baseline.yaml, candidate.yaml, pricing.yaml, release_criteria.json
prompts/             подсказки агента и судьи
data/                выданные данные + cases_custom.jsonl (свои сценарии) + cases_release.jsonl
eval/                оценка, судья, нагрузка, gate, экспорт трасс, CLI (только stdlib)
results/             сохранённые результаты прогонов, нагрузки и трассы
reports/REPORT.md    отчёт
```
