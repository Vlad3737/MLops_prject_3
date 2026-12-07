"""Operational rates on a controlled fault mix with the real model (section 6: errors, cancels, retries, limits).

    python eval/ops_mix.py --config baseline        # make ops-mix CONFIG=baseline

The final eval runs had no faults (86/86 completed), so the error/cancel/retry/limit shares there are all 0.
This script produces a fixed, reproducible mix in which every kind of ending actually happens, and measures
them from the server's own records (requests, llm_calls) and Jaeger spans (domain_retry events):

  normal       10  RAG question, no faults                          -> completed
  domain_503   10  tariff question, X-Fault http_503_once           -> completed after one domain GET retry
  cancel       10  client closes the SSE stream at the first delta  -> cancelled / client_disconnected
  limit        10  configs/ops-limits.yaml (= active config, max_llm_calls 1) -> limit_reached / max_llm_calls
  llm_down      5  Ollama container stopped                         -> failed / llm_* after bounded retries

Requests run one at a time, each in a fresh conversation of one namespace with a freshly reset domain state.
`limit` and `llm_down` change the stand (config switch, stopped Ollama) and restore it afterwards.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from common import APP_URL, ROOT, app, domain_admin, http, stream_message

JAEGER = os.environ.get("JAEGER_URL", "http://127.0.0.1:16686")
COMPOSE = ["docker", "compose", "--profile", "local-llm"]
Q_RAG = ("alice", "Можно загрузить файл 900 МиБ на Team?")
Q_PLAN = ("boris", "Какой у нашей организации сейчас тариф?")


def deploy(config):
    subprocess.run(COMPOSE + ["up", "-d", "--no-deps", "--wait", "app"], cwd=ROOT, check=True, capture_output=True,
                   env=os.environ | {"AGENT_CONFIG": config})
    _, h = http("GET", APP_URL + "/health")
    assert h["manifest"]["config"].startswith(config + "@"), h["manifest"]
    return h["manifest"]


def write_limits_config(base):
    """ops-limits = the active config with one change: max_llm_calls 1 (a tool call then needs a 2nd LLM call)."""
    src = (ROOT / "configs" / f"{base}.yaml").read_text(encoding="utf-8")
    assert "max_llm_calls: 6" in src
    dst = src.replace(f"name: {base}", "name: ops-limits", 1).replace("max_llm_calls: 6", "max_llm_calls: 1", 1)
    with (ROOT / "configs" / "ops-limits.yaml").open("w", encoding="utf-8", newline="\n") as f:
        f.write(f"# Сгенерировано eval/ops_mix.py из {base}.yaml: единственное отличие — max_llm_calls: 1 "
                "(для замера завершений по лимиту)\n" + dst.replace("\r\n", "\n"))


def domain_retries(trace_id):
    if not trace_id:
        return None
    for _ in range(6):  # spans arrive in Jaeger asynchronously (batch exporter)
        st, body = http("GET", f"{JAEGER}/api/traces/{trace_id}", timeout=10)
        if st == 200 and any(s["operationName"] == "persist.result" for t in body.get("data", []) for s in t["spans"]):
            break
        time.sleep(1.0)
    else:
        return None
    return sum(1 for t in body.get("data", []) for s in t["spans"] for lg in s.get("logs", [])
               for f in lg.get("fields", []) if f.get("key") == "event" and f.get("value") == "domain_retry")


def one(kind, ns, user, text, fault=None, stop_at_first_delta=False):
    _, conv = app("POST", "/v1/conversations", user, ns)
    r = stream_message(user, ns, conv["conversation_id"], text, fault=fault, timeout=150,
                       ) if not stop_at_first_delta else _stream_until_delta(user, ns, conv["conversation_id"], text)
    rid = (r.get("meta") or {}).get("request_id")
    rec = None
    for _ in range(20):  # cancelled requests are finalised by the server shortly after the disconnect
        st, rec = app("GET", f"/admin/requests/{rid}") if rid else (0, None)
        if rec and rec["request"]["state"] != "running":
            break
        time.sleep(0.5)
    req = (rec or {}).get("request", {})
    calls = (rec or {}).get("llm_calls", [])
    time.sleep(1.0)  # let the span exporter flush before asking Jaeger
    return {
        "kind": kind, "user": user, "text": text, "fault": fault, "request_id": rid, "http_status": r["status"],
        "client_ttft_ms": r["ttft_ms"], "client_total_ms": round(r["total_ms"], 1) if r["total_ms"] else None,
        "state": req.get("state"), "stop_reason": req.get("stop_reason"), "error_code": req.get("error_code"),
        "server_ttft_ms": req.get("first_text_ms"), "server_total_ms": req.get("finished_ms"),
        "llm_calls": len(calls), "llm_retries": sum(1 for c in calls if c["attempt"] > 0),
        "llm_errors": [c["error"] for c in calls if c["status"] != "ok"],
        "input_tokens": req.get("input_tokens"), "output_tokens": req.get("output_tokens"),
        "domain_retries": domain_retries(req.get("trace_id")), "config": (req.get("manifest") or {}).get("config"),
        "partial_text_chars": len(req.get("partial_text") or ""), "answer_chars": len(r["answer"]),
    }


def _stream_until_delta(user, ns, cid, text):
    """Reads the stream and closes the connection at the first non-empty answer delta (client disconnect)."""
    import urllib.request
    from common import user_headers
    t0 = time.perf_counter()
    out = {"status": None, "meta": None, "answer": "", "ttft_ms": None, "total_ms": None}
    req = urllib.request.Request(APP_URL + f"/v1/conversations/{cid}/messages", data=json.dumps({"text": text}).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "Accept": "text/event-stream",
                                                         **user_headers(user, ns)})
    resp = urllib.request.urlopen(req, timeout=150)
    out["status"] = resp.status
    event = None
    for raw in resp:
        line = raw.decode("utf-8").rstrip("\n")
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data = json.loads(line[5:].strip())
            if event == "meta":
                out["meta"] = data
            elif event == "delta" and data["text"].strip():
                out["ttft_ms"] = (time.perf_counter() - t0) * 1000
                out["answer"] = data["text"]
                break
            elif event == "done":
                break
    resp.close()
    out["total_ms"] = (time.perf_counter() - t0) * 1000
    return out


def share(n, d):
    return {"num": n, "den": d, "value": round(n / d, 3) if d else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--n", type=int, default=10)
    args = ap.parse_args()
    n = args.n
    manifest = deploy(args.config)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ns = f"ops-{stamp[-7:-1]}-{uuid.uuid4().hex[:4]}"
    domain_admin("POST", f"/admin/namespaces/{ns}/reset", {})
    out = ROOT / "results" / "ops" / f"ops-{args.config}-{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    recs = []

    def run(kind, ns, *a, **kw):
        if kw.get("fault"):  # faults fire once per (namespace, fault, scope): give each such request its own namespace
            ns = f"{ns}-f{len(recs)}"
            domain_admin("POST", f"/admin/namespaces/{ns}/reset", {})
        rec = one(kind, ns, *a, **kw)
        recs.append(rec)
        with (out / "raw.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"{rec['kind']:10} {rec['state']}/{rec['stop_reason'] or rec['error_code'] or '-'} "
              f"llm={rec['llm_calls']} llm_retry={rec['llm_retries']} domain_retry={rec['domain_retries']} "
              f"ttft={rec['server_ttft_ms']} total={rec['server_total_ms']}", flush=True)

    one("warmup", ns, *Q_RAG)  # not recorded
    for i in range(n):  # interleaved so that GPU state is comparable across kinds
        run("normal", ns, *Q_RAG)
        run("domain_503", ns, *Q_PLAN, fault="http_503_once")
        run("cancel", ns, *Q_RAG, stop_at_first_delta=True)

    write_limits_config(args.config)
    try:
        lim_manifest = deploy("ops-limits")
        for i in range(n):
            run("limit", ns, *Q_PLAN)
    finally:
        deploy(args.config)

    subprocess.run(COMPOSE + ["stop", "ollama"], cwd=ROOT, check=True, capture_output=True)
    try:
        for i in range(max(3, n // 2)):
            run("llm_down", ns, *Q_RAG)
    finally:
        subprocess.run(COMPOSE + ["up", "-d", "--wait", "ollama"], cwd=ROOT, check=True, capture_output=True)
        subprocess.run(COMPOSE + ["exec", "-T", "ollama", "ollama", "run", os.environ.get("LOCAL_MODEL", "qwen2.5:7b-instruct"), "ok"],
                       cwd=ROOT, capture_output=True)

    total = len(recs)
    states = Counter(r["state"] for r in recs)
    by_kind = {}
    for k in dict.fromkeys(r["kind"] for r in recs):
        rs = [r for r in recs if r["kind"] == k]
        by_kind[k] = {"requests": len(rs), "endings": dict(Counter(f"{r['state']}/{r['stop_reason'] or r['error_code'] or '-'}" for r in rs)),
                      "llm_retries": sum(r["llm_retries"] for r in rs),
                      "domain_retries": sum(r["domain_retries"] or 0 for r in rs),
                      "with_server_ttft": sum(1 for r in rs if r["server_ttft_ms"] is not None),
                      "llm_calls_mean": round(sum(r["llm_calls"] for r in rs) / len(rs), 2)}
    summary = {
        "config": manifest, "limit_config": lim_manifest, "namespace": ns, "started_at": stamp, "requests": total,
        "rates": {
            "completed": share(states["completed"], total),
            "failed (ошибки)": share(states["failed"], total),
            "cancelled (отмены)": share(states["cancelled"], total),
            "limit_reached (лимит)": share(states["limit_reached"], total),
            "requests with LLM retry": share(sum(1 for r in recs if r["llm_retries"]), total),
            "requests with domain GET retry": share(sum(1 for r in recs if r["domain_retries"]), total),
        },
        "by_kind": by_kind,
        "metric_rules": "TTFT считается только при наличии непустого delta; у отменённых до текста и у failed TTFT нет. "
                        "Полная длительность у отмен и ошибок — до фиксации финального состояния сервером. "
                        "Доли в eval-прогонах (без сбоев) — 0; здесь смесь управляемая, поэтому доли описывают смесь, а не трафик.",
    }
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary["rates"], ensure_ascii=False, indent=1))
    print("saved", out)


if __name__ == "__main__":
    main()
