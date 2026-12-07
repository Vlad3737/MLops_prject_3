"""Load test: fixed request mix, warm-up marked separately, levels of concurrency.

    python eval/load.py --config baseline --concurrency 4            # one level
    python eval/load.py --config baseline --levels 1 4 8             # all levels

A request is counted when it completed or ended with an explicit error
(HTTP 409/429/503, SSE `error`/`limit`, client timeout). TTFT is measured at
the first non-empty `delta` event, never at service events.
"""
import argparse
import json
import statistics
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from common import APP_URL, ROOT, app, domain_admin, http, stream_message

MIX = [
    ("alice", "Можно загрузить файл 900 МиБ на Team?"),
    ("alice", "Какой у моей организации сейчас тариф?"),
    ("boris", "Работает ли сейчас вход в нашей организации?"),
    ("alice", "Сколько версий файла хранится на Team?"),
    ("boris", "На какой срок можно открыть публичную ссылку на Business?"),
    ("alice", "Проверь статус моего обращения T100."),
]
WARMUP = 3
PER_LEVEL = 30


def one(ns, i, results, lock):
    user, text = MIX[i % len(MIX)]
    status, body = app("POST", "/v1/conversations", user, ns)
    started = time.time()
    r = stream_message(user, ns, body["conversation_id"], text, timeout=120)
    done = r["done"] or {}
    rec = {"i": i, "user": user, "text": text, "http_status": r["status"], "state": done.get("state"),
           "stop_reason": done.get("stop_reason"), "ttft_ms": r["ttft_ms"], "first_event_ms": r["first_event_ms"],
           "total_ms": round(r["total_ms"], 1), "answer_chars": len(r["answer"]), "usage": done.get("usage"),
           "cost_usd": done.get("cost_usd"), "error": r["error"], "started_at": started,
           "request_id": (r["meta"] or {}).get("request_id")}
    with lock:
        results.append(rec)
    return rec


def pct(v, q):
    if not v:
        return None
    v = sorted(v)
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def run_level(c, ns):
    lock = threading.Lock()
    warm = []
    for i in range(WARMUP):
        one(ns, i, warm, lock)
    results = []
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=c) as pool:
        list(pool.map(lambda i: one(ns, i, results, lock), range(PER_LEVEL)))
    wall = time.perf_counter() - t0
    ok = [r for r in results if r["state"] == "completed"]
    ttft = [r["ttft_ms"] for r in ok if r["ttft_ms"] is not None]
    total = [r["total_ms"] for r in ok]
    summary = {
        "concurrency": c, "requests": len(results), "success": len(ok), "errors": len(results) - len(ok),
        "error_kinds": {}, "success_rate": round(len(ok) / len(results), 3),
        "ttft_ms": {"p50": pct(ttft, .5), "p95": pct(ttft, .95)}, "total_ms": {"p50": pct(total, .5), "p95": pct(total, .95)},
        "throughput_rps": round(len(results) / wall, 3), "wall_s": round(wall, 1),
        "llm_calls_mean": round(statistics.mean(r["usage"]["llm_calls"] for r in ok), 2) if ok else None,
        "cost_usd_total": round(sum(r["cost_usd"] or 0 for r in results), 6),
        "warmup_requests": len(warm),
        "note": "p95 по 30 запросам — фактически 2-й по величине результат; доверительный интервал широкий",
    }
    for r in results:
        if r["state"] != "completed":
            key = f'{r["http_status"]}/{r["state"] or (r["error"] or {}).get("detail", {}).get("code") or (r["error"] or {}).get("code")}'
            summary["error_kinds"][key] = summary["error_kinds"].get(key, 0) + 1
    return summary, warm, results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--concurrency", type=int)
    ap.add_argument("--levels", type=int, nargs="*")
    args = ap.parse_args()
    levels = args.levels or [args.concurrency or 4]

    status, health = http("GET", APP_URL + "/health")
    if status != 200 or not health["manifest"]["config"].startswith(args.config + "@"):
        sys.exit(f"app not ready or wrong config: {health.get('manifest')}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = ROOT / "results" / "load" / f"load-{args.config}-{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    all_summary = {"config": health["manifest"], "mix": MIX, "warmup_per_level": WARMUP, "per_level": PER_LEVEL, "levels": []}
    for c in levels:
        ns = f"load-{stamp[-7:-1]}-c{c}-{uuid.uuid4().hex[:4]}"
        domain_admin("POST", f"/admin/namespaces/{ns}/reset", {})
        summary, warm, results = run_level(c, ns)
        with (out / "raw.jsonl").open("a", encoding="utf-8") as f:
            for r in warm:
                f.write(json.dumps(r | {"concurrency": c, "warmup": True}, ensure_ascii=False) + "\n")
            for r in results:
                f.write(json.dumps(r | {"concurrency": c, "warmup": False}, ensure_ascii=False) + "\n")
        all_summary["levels"].append(summary)
        print(json.dumps(summary, ensure_ascii=False))
    (out / "summary.json").write_text(json.dumps(all_summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"results: {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
