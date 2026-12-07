"""Restart / re-seed persistence check (section 1 of the assignment).

    python eval/persistence_check.py before      # write: dialogue, memory fact, new ticket
    make down && make up && make seed            # restart the stack and seed again
    python eval/persistence_check.py after       # verify all of it survived

Works in the `default` namespace (the one `make seed` fills), so it checks exactly what a user of the
running stand would see. State written by `before` is kept in results/persistence/state.json.
"""
import json
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

from common import ROOT, DOMAIN_URL, TOKENS, app, domain_admin, http, stream_message

NS = "default"
STATE = ROOT / "results" / "persistence" / "state.json"


def before():
    _, conv = app("POST", "/v1/conversations", "alice", NS)
    cid = conv["conversation_id"]
    r = stream_message("alice", NS, cid, "Какой максимальный размер файла на тарифе Team?")
    assert (r["done"] or {}).get("state") == "completed", r
    key = f"persist_check_{uuid.uuid4().hex[:8]}"
    st, mem = app("POST", "/v1/memory", "alice", NS, body={"key": key, "value": "Команда предпочитает инструкции для Linux"})
    assert st == 200, (st, mem)
    st, ticket = http("POST", DOMAIN_URL + "/api/v1/tickets",
                      {"service_id": "upload", "subject": "persistence check", "description": "ticket created before restart",
                       "priority": "P3"},
                      {"Authorization": f"Bearer {TOKENS['alice']}", "X-Namespace": NS, "Idempotency-Key": key})
    assert st in (200, 201), (st, ticket)
    _, msgs = app("GET", f"/v1/conversations/{cid}/messages", "alice", NS)
    state = {"conversation_id": cid, "messages": len(msgs["messages"]), "memory_key": key,
             "ticket_id": ticket.get("ticket_id"), "request_id": r["done"]["request_id"], "written_at": time.time()}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print("written:", json.dumps(state, ensure_ascii=False))


def after():
    s = json.loads(STATE.read_text(encoding="utf-8"))
    ok = True

    def check(name, cond, detail):
        nonlocal ok
        ok &= bool(cond)
        print(f"[{'PASS' if cond else 'FAIL'}] {name}: {detail}")

    _, msgs = app("GET", f"/v1/conversations/{s['conversation_id']}/messages", "alice", NS)
    n = len(msgs.get("messages", []))
    check("диалог сохранился", n == s["messages"] and n >= 2, f"{n} сообщений (было {s['messages']})")
    _, mem = app("GET", "/v1/memory", "alice", NS)
    keys = [m.get("key") for m in mem.get("facts", [])]
    check("факт памяти сохранился", s["memory_key"] in keys, s["memory_key"])
    _, found = app("GET", "/v1/memory?query=" + urllib.parse.quote("инструкции для какой ОС"), "alice", NS)
    check("факт находится поиском по смыслу (индекс Qdrant пережил перезапуск)",
          s["memory_key"] in [m.get("key") for m in found.get("facts", [])], (found.get("trace") or {}).get("source", ""))
    st, req = app("GET", f"/v1/requests/{s['request_id']}", "alice", NS)
    check("запрос и его версия конфигурации сохранились", st == 200 and req.get("state") == "completed",
          f"state={req.get('state')}, config={(req.get('manifest') or {}).get('config')}")
    _, t = domain_admin("GET", f"/admin/namespaces/{NS}/tickets")
    ids = [x["ticket_id"] for x in t["tickets"]]
    check("новое обращение не удалено повторным seed", s["ticket_id"] in ids, f"{s['ticket_id']}; всего {len(ids)}")
    check("повторный seed не создал дубликатов", len(ids) == len(set(ids)), f"{len(ids)} id, уникальных {len(set(ids))}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    {"before": before, "after": after}[sys.argv[1]]()
