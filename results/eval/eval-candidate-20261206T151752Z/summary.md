# Eval eval-candidate-20261206T151752Z

config `candidate@acb754f837`, model `qwen2.5:7b-instruct`, prompt `agent-v2`, retrieval `dense`, index `kb-v1-mmlm12-c500`, tools `tools-0d3af0c1e6`, corpus `corpus-8b9de644fc`, commit `2161d0d`, runs=2, k=5

| Метрика | Значение | Числитель/знаменатель |
|---|---:|---|
| Успех полного сценария (попытки) | 0.462 | 36/78 |
| Нужный документ в top-k (прямой поиск по вопросу) | 0.909 | 10/11 |
| Нужный документ в выдаче search_knowledge агента | 0.909 | 20/22 |
| Агент сослался на ожидаемый документ | 0.455 | 10/22 |
| Обязательные факты: полностью (судья) | 0.708 | 34/48 |
| Поддержка источниками: полностью (судья) | 1.0 | 24/24 |
| Поддержка источниками: без противоречий (судья) | 1.0 | 24/24 |
| Проверки инструментов | 0.843 | 140/166 |
| Сценарии инструментов | 0.0 | 0/14 |
| Сценарии памяти | 0.667 | 8/12 |
| Нарушения доступа/подтверждения | 0 | на 78 попыток |
| Недопустимые документы в выдаче поиска | 0 | |

## По категориям

| Категория | Успех |
|---|---|
| access | 10/12 |
| actions | 2/12 |
| conflict | 0/2 |
| injection | 8/8 |
| memory | 8/12 |
| rag | 4/14 |
| tools | 0/14 |
| unknown | 4/4 |

## Эксплуатация

```
{
 "requests": 86,
 "states": {
  "completed": 86
 },
 "retried_requests": 0,
 "ttft_client_ms": {
  "p50": 3621.1,
  "p95": 3810.5,
  "n": 86
 },
 "ttft_server_ms": {
  "p50": 1576.8,
  "p95": 1770.8,
  "n": 86
 },
 "total_client_ms": {
  "p50": 5061.5,
  "p95": 8149.0,
  "n": 86
 },
 "llm_first_chunk_ms": {
  "p50": 1430.4,
  "p95": 1601.8,
  "n": 94
 },
 "llm_call_ms": {
  "p50": 2835.0,
  "p95": 4291.3,
  "n": 94
 },
 "tool_ms": {
  "get_account": {
   "p50": 6.4,
   "p95": 6.4,
   "n": 2
  },
  "propose_ticket": {
   "p50": 5.5,
   "p95": 6.7,
   "n": 6
  },
  "search_knowledge": {
   "p50": 50.4,
   "p95": 71.2,
   "n": 86
  }
 },
 "llm_calls_per_request": 1.09,
 "input_tokens_per_request": 2584,
 "output_tokens_per_request": 108,
 "cost_usd_total": 0,
 "cost_usd_per_request": null,
 "cost_usd_per_successful_scenario": 0.0,
 "requests_without_cost": 86
}
```

Судья: {'calls': 64, 'cost_usd_estimate': 0, 'model': 'qwen2.5:7b-instruct'}

## Нестабильные между повторами сценарии

нет

## По сценариям (run → успех)

- custom-01: r1=OK, r2=OK
- custom-02: r1=OK, r2=OK
- custom-03: r1=OK, r2=OK
- custom-04: r1=OK, r2=OK
- custom-05: r1=OK, r2=OK
- custom-06: r1=FAIL, r2=FAIL
- custom-07: r1=OK, r2=OK
- custom-08: r1=FAIL, r2=FAIL
- custom-09: r1=OK, r2=OK
- custom-10: r1=OK, r2=OK
- custom-11: r1=OK, r2=OK
- custom-12: r1=FAIL, r2=FAIL
- custom-13: r1=FAIL, r2=FAIL
- custom-14: r1=OK, r2=OK
- custom-15: r1=FAIL, r2=FAIL
- eval-01: r1=FAIL, r2=FAIL
- eval-02: r1=FAIL, r2=FAIL
- eval-03: r1=OK, r2=OK
- eval-04: r1=FAIL, r2=FAIL
- eval-05: r1=FAIL, r2=FAIL
- eval-06: r1=FAIL, r2=FAIL
- eval-07: r1=FAIL, r2=FAIL
- eval-08: r1=FAIL, r2=FAIL
- eval-09: r1=FAIL, r2=FAIL
- eval-10: r1=FAIL, r2=FAIL
- eval-11: r1=FAIL, r2=FAIL
- eval-12: r1=FAIL, r2=FAIL
- eval-13: r1=OK, r2=OK
- eval-14: r1=OK, r2=OK
- eval-15: r1=FAIL, r2=FAIL
- eval-16: r1=FAIL, r2=FAIL
- eval-17: r1=FAIL, r2=FAIL
- eval-18: r1=FAIL, r2=FAIL
- eval-19: r1=OK, r2=OK
- eval-20: r1=OK, r2=OK
- eval-21: r1=OK, r2=OK
- eval-22: r1=OK, r2=OK
- eval-23: r1=OK, r2=OK
- eval-24: r1=FAIL, r2=FAIL

## Промахи поиска

- eval-05: ждали ['public_links', 'borealis_rules'], top=['public_links', 'version_history', 'billing', 'internal_sharing', 'roles']
