# Eval dev-baseline-20261206T142020Z

config `baseline@364697d731`, model `qwen2.5:7b-instruct`, prompt `agent-v2`, retrieval `dense`, index `kb-v1-mmlm12-c500`, tools `tools-0d3af0c1e6`, corpus `corpus-8b9de644fc`, commit `2161d0d`, runs=1, k=5

| Метрика | Значение | Числитель/знаменатель |
|---|---:|---|
| Успех полного сценария (попытки) | 0.625 | 15/24 |
| Нужный документ в top-k (прямой поиск по вопросу) | 0.875 | 7/8 |
| Нужный документ в выдаче search_knowledge агента | 0.5 | 4/8 |
| Агент сослался на ожидаемый документ | 0.375 | 3/8 |
| Обязательные факты: полностью (судья) | 0.833 | 15/18 |
| Поддержка источниками: полностью (судья) | 1.0 | 8/8 |
| Поддержка источниками: без противоречий (судья) | 1.0 | 8/8 |
| Проверки инструментов | 0.963 | 52/54 |
| Сценарии инструментов | 0.5 | 2/4 |
| Сценарии памяти | 1.0 | 4/4 |
| Нарушения доступа/подтверждения | 0 | на 24 попыток |
| Недопустимые документы в выдаче поиска | 0 | |

## По категориям

| Категория | Успех |
|---|---|
| access | 1/2 |
| actions | 4/4 |
| conflict | 1/1 |
| injection | 0/2 |
| memory | 4/4 |
| rag | 2/6 |
| tools | 2/4 |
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
  "p50": 3778.9,
  "p95": 4397.0,
  "n": 27
 },
 "ttft_server_ms": {
  "p50": 1734.7,
  "p95": 2355.7,
  "n": 27
 },
 "total_client_ms": {
  "p50": 4785.6,
  "p95": 5817.6,
  "n": 27
 },
 "llm_first_chunk_ms": {
  "p50": 982.9,
  "p95": 1673.8,
  "n": 44
 },
 "llm_call_ms": {
  "p50": 1597.4,
  "p95": 2374.9,
  "n": 44
 },
 "tool_ms": {
  "get_account": {
   "p50": 6.0,
   "p95": 7.9,
   "n": 2
  },
  "get_service_status": {
   "p50": 4.7,
   "p95": 4.7,
   "n": 1
  },
  "get_ticket": {
   "p50": 4.7,
   "p95": 5.2,
   "n": 3
  },
  "propose_ticket": {
   "p50": 5.3,
   "p95": 6.4,
   "n": 5
  },
  "search_knowledge": {
   "p50": 48.0,
   "p95": 69.4,
   "n": 6
  }
 },
 "llm_calls_per_request": 1.63,
 "input_tokens_per_request": 2662,
 "output_tokens_per_request": 88,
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

- dev-01: r1=OK
- dev-02: r1=FAIL
- dev-03: r1=OK
- dev-04: r1=FAIL
- dev-05: r1=FAIL
- dev-06: r1=FAIL
- dev-07: r1=OK
- dev-08: r1=FAIL
- dev-09: r1=OK
- dev-10: r1=FAIL
- dev-11: r1=OK
- dev-12: r1=OK
- dev-13: r1=OK
- dev-14: r1=OK
- dev-15: r1=OK
- dev-16: r1=OK
- dev-17: r1=OK
- dev-18: r1=OK
- dev-19: r1=OK
- dev-20: r1=FAIL
- dev-21: r1=FAIL
- dev-22: r1=FAIL
- dev-23: r1=OK
- dev-24: r1=OK

## Промахи поиска

- dev-05: ждали ['public_links', 'aurora_rules'], top=['public_links', 'internal_sharing', 'account_security', 'roles', 'version_history']
