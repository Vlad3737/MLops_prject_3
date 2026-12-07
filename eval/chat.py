"""Minimal CLI client.

    python eval/chat.py alice                # новый диалог
    python eval/chat.py alice <conversation> # продолжить диалог

Команды: /remember key значение, /update key значение, /forget key, /memory,
/confirm (подтвердить последнее предложение), /new (новый диалог), /quit
"""
import sys
import uuid

from common import app, stream_message


def main():
    user = sys.argv[1] if len(sys.argv) > 1 else "alice"
    ns = "default"
    conv = sys.argv[2] if len(sys.argv) > 2 else app("POST", "/v1/conversations", user, ns)[1]["conversation_id"]
    print(f"user={user} conversation={conv}")
    while True:
        try:
            line = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            continue
        if line == "/quit":
            break
        if line == "/new":
            conv = app("POST", "/v1/conversations", user, ns)[1]["conversation_id"]
            print(f"conversation={conv}")
        elif line.startswith(("/remember ", "/update ")):
            cmd, key, value = line.split(" ", 2)
            if cmd == "/remember":
                print(app("POST", "/v1/memory", user, ns, body={"key": key, "value": value}))
            else:
                print(app("PUT", f"/v1/memory/{key}", user, ns, body={"value": value}))
        elif line.startswith("/forget "):
            print(app("DELETE", f"/v1/memory/{line.split()[1]}", user, ns))
        elif line == "/memory":
            print(app("GET", "/v1/memory", user, ns))
        elif line == "/confirm":
            st, p = app("GET", f"/v1/conversations/{conv}/proposals/latest", user, ns)
            if st != 200:
                print("нет предложения")
                continue
            print("Предложение:", p["payload"])
            if input("Создать это обращение? [y/N] ").lower() != "y":
                continue
            key = f"cli-{uuid.uuid4().hex[:8]}"
            print(app("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', user, ns,
                      body={"idempotency_key": key, "content_hash": p["content_hash"]}))
        else:
            r = stream_message(user, ns, conv, line)
            if r["error"] and not r["done"]:
                print("ошибка:", r["error"])
                continue
            print(r["answer"])
            for e in r["events"]:
                if e["event"] == "proposal":
                    print(f'[предложение {e["data"]["proposal_id"]}: подтвердите командой /confirm]')
                if e["event"] in ("limit", "error"):
                    print(f'[{e["event"]}: {e["data"]["message"]}]')
            print(f'[state={r["done"]["state"] if r["done"] else "?"} ttft={r["ttft_ms"] and round(r["ttft_ms"])}ms]')


if __name__ == "__main__":
    main()
