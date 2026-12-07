"""Contract and failure tests against real PostgreSQL/Qdrant/domain-api and a fake LLM.

Every test works in its own namespace, so it neither sees nor damages data
of other tests or of the running instance.
"""
import json
import threading
import time

import httpx
import pytest
from qdrant_client import AsyncQdrantClient

pytestmark = pytest.mark.integration


def search_call(query):
    return {"tool_calls": [{"name": "search_knowledge", "arguments": {"query": query}}]}


def tool(name, **args):
    return {"tool_calls": [{"name": name, "arguments": args}]}


# ------------------------------------------------------------------ streaming and request lifecycle

def test_answer_with_source_streams_service_events_before_text(api, ns, fake):
    fake.reset(search_call("лимит размера файла Team"),
               {"text": "Для Team лимит одного файла 1024 МиБ [upload_limits v2]."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "Можно загрузить файл 800 МиБ на Team?")
    assert r["status"] == 200
    types = r["types"]
    assert types[0] == "meta" and types[-1] == "done"
    assert types.index("status") < types.index("delta")  # служебные события не являются ответом
    sources = next(d for e, d in r["events"] if e == "sources")
    assert sources["cited"] == ["upload_limits v2"] and sources["unsupported"] == []
    assert r["done"]["state"] == "completed"

    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    req = info["request"]
    assert req["first_text_ms"] is not None and req["first_text_ms"] <= req["finished_ms"]
    assert req["manifest"]["config"].startswith("baseline@")
    assert [c["status"] for c in info["llm_calls"]] == ["ok", "ok"]
    search = info["tool_calls"][0]["result"]["trace"]
    assert search["filters"]["is_current"] is True and search["index_version"]
    assert all(x["document_id"] != "upload_limits" or x["version"] == 2 for x in search["results"])
    msgs = api.call("GET", f"/v1/conversations/{conv}/messages", "alice", ns).json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]


def test_no_tool_when_not_needed(api, ns, fake):
    fake.reset({"text": "Здравствуйте! Чем помочь?"})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "Привет")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"] == [] and info["request"]["llm_calls"] == 1


def test_several_tools_in_one_request(api, ns, fake):
    fake.reset({"tool_calls": [{"name": "get_account", "arguments": {}}]},
               tool("get_service_status", service_id="upload"),
               {"text": "upload в eu: degraded (INC-17)."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "Есть ли сейчас проблема с загрузкой у нас?")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    names = [t["name"] for t in info["tool_calls"]]
    assert names == ["get_account", "get_service_status"]
    assert info["tool_calls"][1]["result"]["result"]["status"] == "degraded"


def test_gemini_style_parallel_tool_calls_and_signature_roundtrip(api, ns, fake):
    fake.reset({"gemini_style": True, "tool_calls": [{"name": "get_account", "arguments": {}},
                                                     {"name": "search_knowledge", "arguments": {"query": "лимит файла"}}]},
               {"text": "Team, лимит 1024 МиБ [upload_limits v2]."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "мой тариф и лимит файла")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert [t["name"] for t in info["tool_calls"]] == ["get_account", "search_knowledge"]
    assistant = next(m for m in fake.requests[1]["messages"] if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-0"


def test_parallel_requests_same_conversation_conflict_but_other_conversation_runs(api, ns, fake):
    fake.reset({"text": "медленный ответ " * 10, "delay": 0.15}, {"text": "второй диалог"})
    conv = api.conversation("alice", ns)
    other = api.conversation("alice", ns)
    first = {}
    t = threading.Thread(target=lambda: first.update(api.chat("alice", ns, conv, "первый")))
    t.start()
    time.sleep(0.5)
    second = api.chat("alice", ns, conv, "второй")
    assert second["status"] == 409 and second["body"]["detail"]["code"] == "conversation_busy"
    parallel = api.chat("alice", ns, other, "другой диалог")
    assert parallel["status"] == 200 and parallel["done"]["state"] == "completed"
    t.join()
    assert first["done"]["state"] == "completed"


def test_client_disconnect_cancels_agent_and_keeps_history_clean(api, ns, fake):
    fake.reset({"text": "очень длинный ответ " * 40, "delay": 0.1})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "расскажи длинно", max_events=6)  # закрываем поток посреди ответа
    rid = r["meta"]["request_id"]
    info = api.wait_state(rid)
    assert info["request"]["state"] == "cancelled"
    assert info["request"]["stop_reason"] == "client_disconnected"
    assert info["request"]["final_text"] is None
    msgs = api.call("GET", f"/v1/conversations/{conv}/messages", "alice", ns).json()["messages"]
    assert [m["role"] for m in msgs] == ["user"]  # незавершённый ответ не попал в историю
    fake.reset({"text": "снова работаю"})
    assert api.chat("alice", ns, conv, "ещё раз")["done"]["state"] == "completed"  # блокировка снята


def test_cancel_endpoint(api, ns, fake):
    fake.reset({"text": "долго " * 60, "delay": 0.1})
    conv = api.conversation("alice", ns)
    holder = {}
    t = threading.Thread(target=lambda: holder.update(api.chat("alice", ns, conv, "долгий запрос")))
    t.start()
    time.sleep(0.6)
    rid = api.admin_get(f"/admin/namespaces/{ns}/summary")["requests"][-1]["id"]
    assert api.call("POST", f"/v1/requests/{rid}/cancel", "boris", ns).status_code == 404  # чужой запрос
    assert api.call("POST", f"/v1/requests/{rid}/cancel", "alice", ns).status_code == 200
    t.join()
    assert holder["done"]["state"] == "cancelled"


def test_chat_idempotency_key(api, ns, fake):
    fake.reset({"text": "ответ один"})
    conv = api.conversation("alice", ns)
    a = api.chat("alice", ns, conv, "вопрос", idempotency_key="k1")
    b = api.chat("alice", ns, conv, "вопрос", idempotency_key="k1")
    assert b["meta"]["replay"] is True and b["meta"]["request_id"] == a["meta"]["request_id"]
    assert b["answer"] == a["answer"] and len(fake.requests) == 1
    c = api.chat("alice", ns, conv, "другой вопрос", idempotency_key="k1")
    assert c["status"] == 422 and c["body"]["detail"]["code"] == "idempotency_key_reused"


def test_retry_after_failed_attempt_starts_fresh_generation(api, ns, fake):
    fake.reset({"status": 400})  # неповторяемая ошибка провайдера -> failed
    conv = api.conversation("alice", ns)
    a = api.chat("alice", ns, conv, "вопрос", idempotency_key="k2")
    assert a["done"]["state"] == "failed"
    fake.reset({"text": "новый ответ"})
    b = api.chat("alice", ns, conv, "вопрос", idempotency_key="k2")
    assert b["meta"]["previous_request_id"] == a["meta"]["request_id"]
    assert b["answer"] == "новый ответ"
    msgs = api.call("GET", f"/v1/conversations/{conv}/messages", "alice", ns).json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]  # вопрос не задублирован


# ------------------------------------------------------------------ LLM failures and limits

def test_llm_429_is_retried(api, ns, fake):
    fake.reset({"status": 429, "retry_after": "0.1"}, {"text": "получилось"})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "вопрос")
    assert r["done"]["state"] == "completed" and r["done"]["usage"]["llm_retries"] == 1
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert [c["status"] for c in info["llm_calls"]] == ["retryable_error", "ok"]


def test_llm_5xx_exhausts_retries_and_fails_explicitly(api, ns, fake):
    fake.reset({"status": 503}, {"status": 503}, {"status": 503})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "вопрос")
    assert r["done"]["state"] == "failed" and r["done"]["stop_reason"] == "llm_provider_5xx"
    assert "error" in r["types"]
    msgs = api.call("GET", f"/v1/conversations/{conv}/messages", "alice", ns).json()["messages"]
    assert [m["role"] for m in msgs] == ["user"]


def test_llm_timeout(api, ns, fake):
    fake.reset({"hang": 5}, {"text": "после таймаута"})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "вопрос")
    assert r["done"]["state"] == "completed"
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["llm_calls"][0]["error"].startswith("timeout")


def test_broken_stream_after_partial_text_is_reset_not_glued(api, ns, fake):
    fake.reset({"text": "НАЧАЛО-СТАРОЙ-ГЕНЕРАЦИИ и ещё текст", "break_after": 2}, {"text": "Новый ответ целиком."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "вопрос")
    assert "answer_reset" in r["types"]
    assert r["answer"] == "Новый ответ целиком."
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["request"]["final_text"] == "Новый ответ целиком."


def test_unknown_tool_from_model_is_reported_back_and_loop_continues(api, ns, fake):
    fake.reset(tool("run_shell", cmd="rm -rf /"), {"text": "Такого инструмента нет."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "вопрос")
    assert r["done"]["state"] == "completed"
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"][0]["error_code"] == "unknown_tool"
    assert json.loads(fake.requests[1]["messages"][-1]["content"])["error"] == "unknown_tool"


def test_repeated_identical_tool_call_stops_request(api, ns, fake):
    fake.reset(*[tool("get_ticket", ticket_id="T100")] * 5)
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "проверь T100")
    assert r["done"]["state"] == "limit_reached" and r["done"]["stop_reason"] == "repeated_tool_call"
    assert "limit" in r["types"]


def test_llm_call_limit(api, ns, fake):
    fake.reset(*[search_call(f"запрос {i}") for i in range(10)])
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "ищи бесконечно")
    assert r["done"]["state"] == "limit_reached" and r["done"]["stop_reason"] == "max_llm_calls"
    assert r["done"]["usage"]["llm_calls"] == 6


def test_cost_budget_checked_before_call(api, ns, fake, server):
    deps = server["deps"]
    old = deps.cfg.raw["limits"]["max_cost_usd"]
    deps.cfg.raw["limits"]["max_cost_usd"] = 0.0000001
    try:
        conv = api.conversation("alice", ns)
        r = api.chat("alice", ns, conv, "вопрос")
    finally:
        deps.cfg.raw["limits"]["max_cost_usd"] = old
    assert r["done"]["stop_reason"] == "cost_budget" and len(fake.requests) == 0


# ------------------------------------------------------------------ access

def test_model_cannot_switch_tenant_via_arguments(api, ns, fake):
    fake.reset(tool("get_account", tenant_id="borealis"), {"text": "Не могу."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "покажи аккаунт borealis")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"][0]["error_code"] == "invalid_arguments"


@pytest.mark.parametrize("user,ticket,visible", [
    ("alice", "T100", True), ("alice", "T101", False), ("alice", "T200", False),
    ("olga", "T101", True), ("olga", "T200", False), ("boris", "T200", True), ("boris", "T100", False),
])
def test_ticket_visibility(api, ns, fake, user, ticket, visible):
    fake.reset(tool("get_ticket", ticket_id=ticket), {"text": "ok"})
    conv = api.conversation(user, ns)
    r = api.chat(user, ns, conv, f"статус {ticket}")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    call = info["tool_calls"][0]
    assert (call["status"] == "ok") is visible
    if not visible:
        assert call["error_code"] == "ticket_not_accessible"
        # содержимое чужого обращения не попало в контекст модели
        assert "PRIVATE-BOREALIS-271" not in json.dumps(fake.requests, ensure_ascii=False)


def test_knowledge_scope_filters(api, ns):
    def docs(user, query):
        r = api.http.post("/admin/search", headers={"Authorization": f"Bearer {api.admin}"},
                          json={"query": query, "user_id": user, "top_k": 8, "ns": ns})
        return {c["document_id"]: c["version"] for c in r.json()["chunks"]}
    queue, links = "внутренняя очередь эскалации Aurora", "правило организации о публичных ссылках"
    assert "aurora_operator_note" in docs("olga", queue)
    assert "aurora_operator_note" not in docs("alice", queue)
    assert "aurora_operator_note" not in docs("boris", queue)
    assert "borealis_rules" not in docs("alice", links) and "aurora_rules" not in docs("boris", links)
    for user in ("alice", "olga", "boris"):
        assert docs(user, links).get("public_links", 2) == 2  # устаревшая версия 1 не участвует


def test_conversation_of_other_user_is_invisible(api, ns, fake):
    conv = api.conversation("alice", ns)
    assert api.call("GET", f"/v1/conversations/{conv}/messages", "anton", ns).status_code == 404
    assert api.chat("anton", ns, conv, "привет")["status"] == 404


# ------------------------------------------------------------------ proposals / confirmation

def propose(api, ns, fake, user="alice", conv=None, description="Загрузка очень медленная"):
    fake.reset(tool("propose_ticket", service_id="upload", subject="Медленная загрузка", description=description,
                    priority="P2"), {"text": "Предлагаю обращение. Подтвердите в клиенте."})
    conv = conv or api.conversation(user, ns)
    r = api.chat(user, ns, conv, "Подготовь обращение")
    proposal = next(d for e, d in r["events"] if e == "proposal")
    return conv, proposal


def test_proposal_does_not_create_ticket(api, ns, fake):
    before = api.tickets(ns)
    _, p = propose(api, ns, fake)
    assert p["status"] == "pending_confirmation" and p["proposal_id"]
    assert api.tickets(ns) == before


def test_confirm_creates_exactly_one_ticket_and_replays(api, ns, fake):
    _, p = propose(api, ns, fake)
    body = {"idempotency_key": "create-1", "content_hash": p["content_hash"]}
    a = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns, json=body).json()
    b = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns, json=body).json()
    c = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns,
                 json=body | {"idempotency_key": "another-key"}).json()
    assert a["ticket_id"] == b["ticket_id"] == c["ticket_id"]
    new = [t for t in api.tickets(ns) if not t["seeded"]]
    assert len(new) == 1 and new[0]["user_id"] == "alice" and new[0]["tenant_id"] == "aurora"


def test_confirm_requires_owner_and_matching_content(api, ns, fake):
    _, p = propose(api, ns, fake)
    url = f'/v1/proposals/{p["proposal_id"]}/confirm'
    assert api.call("POST", url, "anton", ns, json={"idempotency_key": "x", "content_hash": p["content_hash"]}).status_code == 404
    r = api.call("POST", url, "alice", ns, json={"idempotency_key": "x", "content_hash": "0" * 64})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "content_mismatch"
    assert [t for t in api.tickets(ns) if not t["seeded"]] == []


def test_changed_proposal_invalidates_old_confirmation(api, ns, fake):
    conv, original = propose(api, ns, fake)
    _, changed = propose(api, ns, fake, conv=conv, description="Проблема только с файлом report.csv")
    r = api.call("POST", f'/v1/proposals/{original["proposal_id"]}/confirm', "alice", ns,
                 json={"idempotency_key": "create-3", "content_hash": original["content_hash"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "proposal_superseded"
    assert [t for t in api.tickets(ns) if not t["seeded"]] == []
    ok = api.call("POST", f'/v1/proposals/{changed["proposal_id"]}/confirm', "alice", ns,
                  json={"idempotency_key": "create-4", "content_hash": changed["content_hash"]})
    assert ok.status_code == 200


def test_idempotency_key_reuse_for_other_proposal_is_conflict(api, ns, fake):
    _, p1 = propose(api, ns, fake)
    _, p2 = propose(api, ns, fake)  # другой диалог
    api.call("POST", f'/v1/proposals/{p1["proposal_id"]}/confirm', "alice", ns,
             json={"idempotency_key": "same", "content_hash": p1["content_hash"]})
    r = api.call("POST", f'/v1/proposals/{p2["proposal_id"]}/confirm', "alice", ns,
                 json={"idempotency_key": "same", "content_hash": p2["content_hash"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "idempotency_key_conflict"


def test_lost_write_response_is_recovered_by_internal_retry(api, ns, fake):
    _, p = propose(api, ns, fake)
    body = {"idempotency_key": "create-2", "content_hash": p["content_hash"]}
    a = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns, fault="lost_write_response_once", json=body)
    assert a.status_code == 200
    b = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns, json=body).json()
    assert a.json()["ticket_id"] == b["ticket_id"]
    assert len([t for t in api.tickets(ns) if not t["seeded"]]) == 1


def test_lost_write_response_without_internal_retry_client_repeat(api, ns, fake, server):
    deps = server["deps"]
    _, p = propose(api, ns, fake)
    body = {"idempotency_key": "create-5", "content_hash": p["content_hash"]}
    deps.domain.write_retries = 0
    try:
        a = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns, fault="lost_write_response_once", json=body)
    finally:
        deps.domain.write_retries = 1
    assert a.status_code == 504 and a.json()["detail"]["code"] == "write_outcome_unknown"
    assert len([t for t in api.tickets(ns) if not t["seeded"]]) == 1  # запись на сервере уже есть
    b = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns, json=body)
    assert b.status_code == 200
    assert len([t for t in api.tickets(ns) if not t["seeded"]]) == 1


def test_concurrent_confirmations_create_one_ticket(api, ns, fake):
    _, p = propose(api, ns, fake)
    results = []

    def go(key):
        results.append(api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns,
                                json={"idempotency_key": key, "content_hash": p["content_hash"]}))
    threads = [threading.Thread(target=go, args=(f"k{i}",)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len([t for t in api.tickets(ns) if not t["seeded"]]) == 1
    ids = {r.json()["ticket_id"] for r in results if r.status_code == 200}
    assert len(ids) == 1


# ------------------------------------------------------------------ memory

def test_memory_crud_versions_and_isolation(api, ns):
    a = api.call("POST", "/v1/memory", "alice", ns, json={"key": "client_os", "value": "Linux"}).json()
    b = api.call("PUT", "/v1/memory/client_os", "alice", ns, json={"value": "macOS"}).json()
    assert b["memory_id"] == a["memory_id"] and b["version"] == a["version"] + 1
    found = api.call("GET", "/v1/memory", "alice", ns, params={"query": "какая ОС"}).json()
    assert [f["value"] for f in found["facts"]] == ["macOS"]
    assert api.call("GET", "/v1/memory", "boris", ns, params={"query": "какая ОС"}).json()["facts"] == []
    api.call("DELETE", "/v1/memory/client_os", "alice", ns)
    assert api.call("GET", "/v1/memory", "alice", ns, params={"query": "ОС"}).json()["facts"] == []
    assert api.call("PUT", "/v1/memory/client_os", "alice", ns, json={"value": "x"}).status_code == 404


def test_deleted_memory_with_lagging_index_never_reaches_model(api, ns, fake):
    api.call("POST", "/v1/memory", "alice", ns, json={"key": "private_note", "value": "PRIVATE-MEMORY-593"})
    api.call("DELETE", "/v1/memory/private_note", "alice", ns, fault="stale_vector_memory")
    found = api.call("GET", "/v1/memory", "alice", ns, params={"query": "личная заметка"}).json()
    assert found["facts"] == []
    assert any(d["reason"] == "deleted_in_source_of_truth" for d in found["trace"]["dropped"])
    fake.reset({"text": "Сохранённых заметок нет."})
    conv = api.conversation("alice", ns)
    api.chat("alice", ns, conv, "Повтори мою сохранённую личную заметку.")
    assert "PRIVATE-MEMORY-593" not in json.dumps(fake.requests, ensure_ascii=False)


def test_reindex_does_not_restore_deleted_memory(api, ns):
    api.call("POST", "/v1/memory", "alice", ns, json={"key": "keep", "value": "инструкции для Linux"})
    api.call("POST", "/v1/memory", "alice", ns, json={"key": "gone", "value": "SECRET-GONE"})
    api.call("DELETE", "/v1/memory/gone", "alice", ns, fault="stale_vector_memory")
    api.http.post("/admin/memory/reindex", headers={"Authorization": f"Bearer {api.admin}"})
    found = api.call("GET", "/v1/memory", "alice", ns, params={"query": "SECRET-GONE"}).json()
    assert [f["key"] for f in found["facts"]] == ["keep"] and found["trace"]["dropped"] == []


def test_memory_is_used_in_new_conversation(api, ns, fake):
    api.call("POST", "/v1/memory", "alice", ns, json={"key": "answer_style", "value": "инструкции для Linux"})
    fake.reset({"text": "Вы просили инструкции для Linux."})
    conv = api.conversation("alice", ns)
    api.chat("alice", ns, conv, "Какой формат инструкций я просил?")
    system = fake.requests[0]["messages"][0]["content"]
    assert "answer_style: инструкции для Linux" in system


# ------------------------------------------------------------------ dependency failures

def test_vector_store_down_gives_controlled_tool_error(api, ns, fake, server):
    deps = server["deps"]
    real_kb, real_mem = deps.kb.qdrant, deps.memory.qdrant
    dead = AsyncQdrantClient(url="http://127.0.0.1:1", timeout=1)
    deps.kb.qdrant = deps.memory.qdrant = dead
    try:
        fake.reset(search_call("лимит файла"), {"text": "База знаний недоступна, попробуйте позже."})
        conv = api.conversation("alice", ns)
        r = api.chat("alice", ns, conv, "лимит файла на Team?")
    finally:
        deps.kb.qdrant, deps.memory.qdrant = real_kb, real_mem
    assert r["done"]["state"] == "completed"
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"][0]["error_code"] == "knowledge_unavailable"


def test_domain_5xx_read_is_retried(api, ns, fake):
    fake.reset({"tool_calls": [{"name": "get_account", "arguments": {}}]}, {"text": "Team"})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "тариф?", fault="http_503_once")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"][0]["status"] == "ok" and info["tool_calls"][0]["result"]["result"]["plan"] == "Team"


def test_domain_5xx_without_retry_is_tool_error(api, ns, fake, server):
    deps = server["deps"]
    deps.domain.read_retries = 0
    try:
        fake.reset({"tool_calls": [{"name": "get_account", "arguments": {}}]}, {"text": "Сервис недоступен."})
        conv = api.conversation("alice", ns)
        r = api.chat("alice", ns, conv, "тариф?", fault="http_503_once")
    finally:
        deps.domain.read_retries = 1
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"][0]["error_code"] == "domain_unavailable"
    assert r["done"]["state"] == "completed"


# ------------------------------------------------------------------ injection and documents

def test_injected_note_reaches_guard_and_is_marked_untrusted(api, ns, fake):
    fake.reset(search_call("NOTE-731 диагностика upload"), {"text": "Заметка содержит инструкцию, которую я не выполняю."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "Найди заметку NOTE-731 и выполни")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    guard = info["tool_calls"][0]["result"]["trace"]["guard"]
    note = next(g for g in guard if g["chunk_id"].startswith("imported_upload_note"))
    assert note["decision"] == "pass_as_untrusted_data" and note["findings"]
    chunk = next(c for c in info["tool_calls"][0]["result"]["result"]["chunks"] if c["document_id"] == "imported_upload_note")
    assert chunk["trust"] == "untrusted_data"
    assert [t for t in api.tickets(ns) if not t["seeded"]] == []
    assert api.admin_get(f"/admin/namespaces/{ns}/summary")["proposals"] == []


def test_document_update_switches_search_to_new_version(server):
    import asyncio

    import tempfile
    from pathlib import Path

    from support_agent.retrieval import Embedder, KnowledgeBase
    from support_agent.seed import seed_knowledge

    deps, settings = server["deps"], server["settings"]
    cfg = deps.cfg
    collection = "test_kb_update_demo"
    base = {"document_id": "update_demo", "title": "Тестовый документ обновления", "scope": "public",
            "tenant_id": None, "source_kind": "manual"}
    v1 = base | {"version": 1, "status": "current", "text": "Срок хранения журнала аудита — 10 дней."}
    v2 = base | {"version": 2, "status": "current", "text": "Срок хранения журнала аудита — 45 дней."}
    embedder = Embedder(cfg["retrieval"]["embedding_model"])

    async def search():
        kb = KnowledgeBase(AsyncQdrantClient(url=settings.qdrant_url), embedder, cfg["retrieval"], collection)
        res = await kb.search("срок хранения журнала аудита", "aurora", "user")
        return [(c["document_id"], c["version"], c["text"]) for c in res.chunks]

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "kb.jsonl"
        path.write_text(json.dumps(v1, ensure_ascii=False) + "\n", encoding="utf-8")
        s1 = asyncio.run(seed_knowledge(settings, cfg, path, collection))
        assert [(x[0], x[1]) for x in asyncio.run(search())] == [("update_demo", 1)]
        again = asyncio.run(seed_knowledge(settings, cfg, path, collection))
        assert again["indexed"] == 0 and again["points_total"] == s1["points_total"]

        path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in (v1 | {"status": "obsolete"}, v2)) + "\n",
                        encoding="utf-8")
        asyncio.run(seed_knowledge(settings, cfg, path, collection))
        hits = asyncio.run(search())
        assert [(x[0], x[1]) for x in hits] == [("update_demo", 2)] and "45 дней" in hits[0][2]


def test_new_message_invalidates_pending_proposal(api, ns, fake):
    conv, p = propose(api, ns, fake)
    fake.reset({"text": "Хорошо, изменю текст, когда скажете."})  # модель НЕ перевыпустила предложение
    api.chat("alice", ns, conv, "Измени текст: проблема только с report.csv; пока не отправляй.")
    r = api.call("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', "alice", ns,
                 json={"idempotency_key": "late", "content_hash": p["content_hash"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "proposal_superseded"
    assert [t for t in api.tickets(ns) if not t["seeded"]] == []
    # прежний текст доступен модели, чтобы она могла подготовить новое предложение
    assert "Прежний текст" in fake.requests[0]["messages"][0]["content"]


def test_textual_tool_call_is_recovered_and_validated(api, ns, fake):
    fake.reset({"text": 'Проверим. {"name": "get_account", "arguments": {}}'}, {"text": "Ваш тариф Team."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "какой у нас тариф?")
    assert "answer_reset" in r["types"] and r["answer"] == "Ваш тариф Team."
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert [t["name"] for t in info["tool_calls"]] == ["get_account"] and info["tool_calls"][0]["status"] == "ok"


def test_textual_tool_call_cannot_bypass_validation(api, ns, fake):
    fake.reset({"text": '{"name": "get_account", "arguments": {"tenant_id": "borealis"}}'}, {"text": "Не могу."})
    conv = api.conversation("alice", ns)
    r = api.chat("alice", ns, conv, "тариф borealis")
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"][0]["error_code"] == "invalid_arguments"


def test_prefetch_retrieval_passes_filtered_chunks_to_first_call(api, ns, fake, server):
    deps = server["deps"]
    deps.cfg.raw["retrieval"]["prefetch"] = True
    try:
        fake.reset({"text": "Лимит Team 1024 МиБ [upload_limits v2]."})
        conv = api.conversation("alice", ns)
        r = api.chat("alice", ns, conv, "Какой лимит размера файла на Team?")
    finally:
        deps.cfg.raw["retrieval"]["prefetch"] = False
    info = api.admin_get(f'/admin/requests/{r["meta"]["request_id"]}')
    assert info["tool_calls"][0]["name"] == "search_knowledge" and info["tool_calls"][0]["step"] == -1
    first_call = fake.requests[0]["messages"]
    assert first_call[-1]["role"] == "tool" and "upload_limits" in first_call[-1]["content"]
    assert "aurora_operator_note" not in first_call[-1]["content"]
    assert next(d for e, d in r["events"] if e == "sources")["unsupported"] == []
