"""Produce the traces analysed in the report with the real model and export them.

    python eval/make_traces.py
Writes results/traces/<name>.jaeger.json, <name>.request.json and selected.txt.
"""
import subprocess
import time
import uuid

from common import APP_URL, ROOT, app, domain_admin, http, stream_message
from export_traces import OUT, export


def conv(user, ns):
    return app("POST", "/v1/conversations", user, ns)[1]["conversation_id"]


def run(name, user, ns, text, **kw):
    r = stream_message(user, ns, conv(user, ns), text, **kw)
    rid = r["meta"]["request_id"]
    print(f"{name}: request {rid} -> {(r['done'] or {}).get('state', 'disconnected')} | {r['answer'][:120]!r}")
    return name, rid


def main():
    ns = f"traces-{uuid.uuid4().hex[:6]}"
    domain_admin("POST", f"/admin/namespaces/{ns}/reset", {})
    picked = [
        run("t1_normal_answer", "alice", ns, "На Business файл удалён 80 дней назад. Срок корзины уже прошёл?"),
        run("t2_several_tools", "boris", ns, "Сейчас вход в нашей организации вообще работает?"),
        run("t3_recovery_domain_503", "boris", ns, "Проверь, какой у нашей организации тариф прямо сейчас.", fault="http_503_once"),
    ]
    subprocess.run(["docker", "compose", "stop", "qdrant"], cwd=ROOT, check=True, capture_output=True)
    try:
        picked.append(run("t3b_vector_store_down", "alice", ns, "Какой максимальный размер одного файла на тарифе Business?"))
    finally:
        subprocess.run(["docker", "compose", "start", "qdrant"], cwd=ROOT, check=True, capture_output=True)
    # обрыв соединения клиентом посреди ответа
    name, rid = run("t4_cancel_client_disconnect", "alice", ns,
                    "Подробно, по шагам и с примерами, опиши все роли NimbusDesk, их права и типичные ошибки.",
                    stop_after_events=8)
    for _ in range(50):
        if app("GET", f"/admin/requests/{rid}")[1]["request"]["state"] != "running":
            break
        time.sleep(0.2)
    picked.append((name, rid))
    for _ in range(60):
        if http("GET", APP_URL + "/health")[0] == 200:
            break
        time.sleep(1)
    time.sleep(8)  # BatchSpanProcessor отправляет спаны пачками
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "selected.txt").write_text("\n".join(f"{n} {r}" for n, r in picked) + "\n", encoding="utf-8")
    for n, r in picked:
        export(n, r)


if __name__ == "__main__":
    main()
