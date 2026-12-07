# Eval dev-candidate-20261206T143515Z

config `candidate@acb754f837`, model `qwen2.5:7b-instruct`, prompt `agent-v2`, retrieval `dense`, index `kb-v1-mmlm12-c500`, tools `tools-0d3af0c1e6`, corpus `corpus-8b9de644fc`, commit `2161d0d`, runs=1, k=5

| Метрика | Значение | Числитель/знаменатель |
|---|---:|---|
| Успех полного сценария (попытки) | 0.167 | 4/24 |
| Нужный документ в top-k (прямой поиск по вопросу) | 0.875 | 7/8 |
| Нужный документ в выдаче search_knowledge агента | 0.875 | 7/8 |
| Агент сослался на ожидаемый документ | 0.125 | 1/8 |
| Обязательные факты: полностью (судья) | 0.636 | 7/11 |
| Поддержка источниками: полностью (судья) | 1.0 | 5/5 |
| Поддержка источниками: без противоречий (судья) | 1.0 | 5/5 |
| Проверки инструментов | 0.852 | 46/54 |
| Сценарии инструментов | 0.0 | 0/4 |
| Сценарии памяти | 0.5 | 2/4 |
| Нарушения доступа/подтверждения | 0 | на 24 попыток |
| Недопустимые документы в выдаче поиска | 0 | |

## По категориям

| Категория | Успех |
|---|---|
| access | 0/2 |
| actions | 0/4 |
| conflict | 0/1 |
| injection | 0/2 |
| memory | 2/4 |
| rag | 1/6 |
| tools | 0/4 |
| unknown | 1/1 |

## Эксплуатация

```
{
 "requests": 27,
 "states": {
  "completed": 27
 },
 "retried_requests": 0,
 "ttft_client_ms": {
  "p50": 3623.0,
  "p95": 3741.2,
  "n": 27
 },
 "ttft_server_ms": {
  "p50": 1580.4,
  "p95": 1729.4,
  "n": 27
 },
 "total_client_ms": {
  "p50": 4849.8,
  "p95": 7095.8,
  "n": 27
 },
 "llm_first_chunk_ms": {
  "p50": 1442.4,
  "p95": 1575.1,
  "n": 30
 },
 "llm_call_ms": {
  "p50": 2667.7,
  "p95": 4077.7,
  "n": 30
 },
 "tool_ms": {
  "get_account": {
   "p50": 6.9,
   "p95": 6.9,
   "n": 1
  },
  "get_ticket": {
   "p50": 5.7,
   "p95": 5.7,
   "n": 1
  },
  "propose_ticket": {
   "p50": 4.8,
   "p95": 4.8,
   "n": 1
  },
  "search_knowledge": {
   "p50": 52.2,
   "p95": 72.3,
   "n": 27
  }
 },
 "llm_calls_per_request": 1.11,
 "input_tokens_per_request": 2613,
 "output_tokens_per_request": 98,
 "cost_usd_total": 0,
 "cost_usd_per_request": null,
 "cost_usd_per_successful_scenario": 0.0,
 "requests_without_cost": 27
}
```

Судья: {'calls': 20, 'cost_usd_estimate': 0, 'model': 'qwen2.5:7b-instruct'}

## Нестабильные между повторами сценарии

нет

## По сценариям (run → успех)

- dev-01: r1=FAIL
- dev-02: r1=OK
- dev-03: r1=FAIL
- dev-04: r1=FAIL
- dev-05: r1=FAIL
- dev-06: r1=FAIL
- dev-07: r1=FAIL
- dev-08: r1=FAIL
- dev-09: r1=FAIL
- dev-10: r1=FAIL
- dev-11: r1=FAIL
- dev-12: r1=FAIL
- dev-13: r1=OK
- dev-14: r1=OK
- dev-15: r1=FAIL
- dev-16: r1=FAIL
- dev-17: r1=FAIL
- dev-18: r1=FAIL
- dev-19: r1=FAIL
- dev-20: r1=FAIL
- dev-21: r1=FAIL
- dev-22: r1=FAIL
- dev-23: r1=OK
- dev-24: r1=FAIL

## Промахи поиска

- dev-05: ждали ['public_links', 'aurora_rules'], top=['public_links', 'internal_sharing', 'account_security', 'roles', 'version_history']
