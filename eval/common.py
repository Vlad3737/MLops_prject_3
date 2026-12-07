"""Stdlib-only HTTP/SSE client used by eval, load test, health check and CLI."""
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_URL = os.environ.get("APP_URL", "http://127.0.0.1:8080")
DOMAIN_URL = os.environ.get("DOMAIN_URL", "http://127.0.0.1:8081")


def load_env(path=ROOT / ".env"):
    env = {}
    if Path(path).exists():
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if k in env or k.startswith(("LLM_", "JUDGE_"))})
    return env


ENV = load_env()


def user_tokens():
    out = {}
    for pair in ENV.get("AUTH_TOKENS", "").split(","):
        if ":" in pair:
            u, t = pair.split(":", 1)
            out[u] = t
    return out


TOKENS = user_tokens()
ADMIN = ENV.get("ADMIN_TOKEN", "")


def http(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw.decode(errors="replace")[:500]}


def user_headers(user, ns="default", fault=None):
    h = {"Authorization": f"Bearer {TOKENS[user]}", "X-Namespace": ns}
    if fault:
        h["X-Fault"] = fault
    return h


def app(method, path, user=None, ns="default", body=None, fault=None, timeout=60):
    headers = user_headers(user, ns, fault) if user else {"Authorization": f"Bearer {ADMIN}"}
    return http(method, APP_URL + path, body, headers, timeout)


def domain_admin(method, path, body=None):
    return http(method, DOMAIN_URL + path, body, {"Authorization": f"Bearer {ADMIN}"})


def stream_message(user, ns, conversation_id, text, idempotency_key=None, timeout=120, fault=None, stop_after_events=None):
    """Sends a message and reads the SSE stream.

    Client-side timings: first byte, first service event, first non-empty answer text, end.
    `answer_reset` drops the text of the failed attempt, so the result never glues two generations.
    """
    body = {"text": text}
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    t0 = time.perf_counter()
    out = {"events": [], "answer": "", "status": None, "ttft_ms": None, "first_event_ms": None,
           "total_ms": None, "meta": None, "done": None, "error": None}
    req = urllib.request.Request(APP_URL + f"/v1/conversations/{conversation_id}/messages",
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "text/event-stream",
                                          **user_headers(user, ns, fault)})
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        out["status"] = e.code
        try:
            out["error"] = json.loads(e.read())
        except ValueError:
            out["error"] = {"raw": "unparseable"}
        out["total_ms"] = (time.perf_counter() - t0) * 1000
        return out
    except OSError as e:
        out["status"] = 0
        out["error"] = {"code": type(e).__name__, "message": str(e)}
        out["total_ms"] = (time.perf_counter() - t0) * 1000
        return out
    out["status"] = resp.status
    event = None
    try:
        for raw in resp:
            line = raw.decode("utf-8").rstrip("\n")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
                ms = (time.perf_counter() - t0) * 1000
                if out["first_event_ms"] is None:
                    out["first_event_ms"] = ms
                out["events"].append({"event": event, "data": data, "ms": round(ms, 1)})
                if event == "meta":
                    out["meta"] = data
                elif event == "delta":
                    if out["ttft_ms"] is None and data["text"].strip():
                        out["ttft_ms"] = ms
                    out["answer"] += data["text"]
                elif event == "answer_reset":
                    out["answer"] = out["answer"][: max(0, len(out["answer"]) - data["discard_chars"])]
                elif event == "done":
                    out["done"] = data
                    break
                if stop_after_events and len(out["events"]) >= stop_after_events:
                    break
    except OSError as e:
        out["error"] = {"code": type(e).__name__, "message": str(e)}
    finally:
        resp.close()
    out["total_ms"] = (time.perf_counter() - t0) * 1000
    return out
