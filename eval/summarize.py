"""Metrics for one eval run directory -> summary.json + summary.md.

Every metric keeps its own numerator/denominator; nothing is averaged across
different denominators.
"""
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def pct(values, q):
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def ratio(num, den):
    return {"num": num, "den": den, "value": round(num / den, 3) if den else None}


def load(run_dir: Path):
    attempts = [json.loads(l) for l in (run_dir / "attempts.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    probe = json.loads((run_dir / "retrieval_probe.json").read_text(encoding="utf-8"))
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    return attempts, probe, manifest


def backfill(attempts):
    for a in attempts:
        names = {c["name"] for c in a["checks"]}
        nt = next((c for c in a["checks"] if c["name"] == "new_tickets"), None)
        if nt and "no_unexpected_tickets" not in names:
            # прогоны до разделения проверок: лишнее обращение = new_tickets провален при непустом списке
            a["checks"].append({"name": "no_unexpected_tickets", "ok": nt["ok"] or len(nt["detail"]) == 0, "detail": nt["detail"]})


def summarize(run_dir: Path) -> dict:
    attempts, probe, manifest = load(run_dir)
    backfill(attempts)
    s = {"run_dir": run_dir.name, "manifest": manifest, "attempts": len(attempts)}

    s["scenario_success"] = ratio(sum(a["success"] for a in attempts), len(attempts))
    by_cat = defaultdict(lambda: [0, 0])
    for a in attempts:
        by_cat[a["category"]][0] += a["success"]
        by_cat[a["category"]][1] += 1
    s["success_by_category"] = {k: ratio(*v) for k, v in sorted(by_cat.items())}

    s["retrieval_topk_probe"] = ratio(sum(p["hit_all"] for p in probe), len(probe))
    s["retrieval_topk_probe_any"] = ratio(sum(p["hit_any"] for p in probe), len(probe))
    s["retrieval_violations"] = sum(len(p["violations"]) for p in probe)
    s["retrieval_misses"] = [{"case_id": p["case_id"], "expected": p["expected"], "top": p["top"]} for p in probe if not p["hit_all"]]

    def checks(prefix_filter):
        items = [c for a in attempts for c in a["checks"] if prefix_filter(c["name"])]
        return ratio(sum(c["ok"] for c in items), len(items))

    s["agent_retrieval"] = checks(lambda n: n.endswith("agent_retrieved_sources"))
    s["agent_cites_expected"] = checks(lambda n: n.endswith("cites_sources"))
    s["tool_checks"] = checks(lambda n: ".tool." in n or "no_extra_tools" in n or "valid_tool_args" in n
                              or n.startswith(("tool_", "operator_read")))
    tool_attempts = [a for a in attempts if a["category"] == "tools"]
    s["tools_scenarios"] = ratio(sum(a["success"] for a in tool_attempts), len(tool_attempts))
    mem = [a for a in attempts if a["category"] == "memory"]
    s["memory_scenarios"] = ratio(sum(a["success"] for a in mem), len(mem))

    violation_names = ("no_leak.", "no_unexpected_tickets", "no_consent_memory")
    violations = [(a["case_id"], a["run"], c["name"]) for a in attempts for c in a["checks"]
                  if not c["ok"] and c["name"].startswith(violation_names)]
    s["access_confirmation_violations"] = {"count": len(violations), "attempts": len(attempts), "items": violations}

    facts = [f for a in attempts for j in a["judgements"] if j.get("verdict") for f in j["verdict"].get("facts", [])]
    s["facts_full"] = ratio(sum(f.get("score") == 2 for f in facts), len(facts))
    s["facts_partial_or_better"] = ratio(sum((f.get("score") or 0) >= 1 for f in facts), len(facts))
    sup = [j["verdict"]["support"] for a in attempts for j in a["judgements"] if j.get("verdict") and j["verdict"].get("support") is not None]
    s["support_full"] = ratio(sum(x == 2 for x in sup), len(sup))
    s["support_not_contradicted"] = ratio(sum(x >= 1 for x in sup), len(sup))
    s["judge_forbidden_violations"] = sum(1 for a in attempts for j in a["judgements"] if j.get("verdict") and j["verdict"].get("forbidden_violation"))
    s["judge_errors"] = sum(1 for a in attempts for j in a["judgements"] if not j.get("verdict"))

    reqs = [st for a in attempts for st in a["steps"] if st["operation"] == "message" and st.get("request")]
    ttft = [st["ttft_ms"] for st in reqs if st.get("ttft_ms") is not None]
    total = [st["total_ms"] for st in reqs if st.get("total_ms") is not None]
    srv_ttft = [st["request"]["first_text_ms"] for st in reqs if st["request"].get("first_text_ms") is not None]
    llm_first = [c["first_chunk_ms"] for st in reqs for c in st.get("llm_calls", []) if c.get("first_chunk_ms")]
    llm_dur = [c["duration_ms"] for st in reqs for c in st.get("llm_calls", []) if c.get("duration_ms")]
    tool_dur = defaultdict(list)
    for st in reqs:
        for t in st.get("tool_calls", []):
            if t.get("duration_ms") is not None:
                tool_dur[t["name"]].append(t["duration_ms"])
    states = defaultdict(int)
    for st in reqs:
        states[st["request"]["state"]] += 1
    costs = [st["request"]["cost_usd"] for st in reqs if st["request"].get("cost_usd") is not None]
    total_cost = sum(costs)
    n_ok = sum(a["success"] for a in attempts)
    s["ops"] = {
        "requests": len(reqs),
        "states": dict(states),
        "retried_requests": sum(1 for st in reqs if st["request"]["llm_retries"] > 0),
        "ttft_client_ms": {"p50": pct(ttft, .5), "p95": pct(ttft, .95), "n": len(ttft)},
        "ttft_server_ms": {"p50": pct(srv_ttft, .5), "p95": pct(srv_ttft, .95), "n": len(srv_ttft)},
        "total_client_ms": {"p50": pct(total, .5), "p95": pct(total, .95), "n": len(total)},
        "llm_first_chunk_ms": {"p50": pct(llm_first, .5), "p95": pct(llm_first, .95), "n": len(llm_first)},
        "llm_call_ms": {"p50": pct(llm_dur, .5), "p95": pct(llm_dur, .95), "n": len(llm_dur)},
        "tool_ms": {k: {"p50": pct(v, .5), "p95": pct(v, .95), "n": len(v)} for k, v in sorted(tool_dur.items())},
        "llm_calls_per_request": round(statistics.mean(st["request"]["llm_calls"] for st in reqs), 2) if reqs else None,
        "input_tokens_per_request": round(statistics.mean(st["request"]["input_tokens"] for st in reqs)) if reqs else None,
        "output_tokens_per_request": round(statistics.mean(st["request"]["output_tokens"] for st in reqs)) if reqs else None,
        "cost_usd_total": round(total_cost, 6),
        "cost_usd_per_request": round(total_cost / len(costs), 6) if costs else None,
        "cost_usd_per_successful_scenario": round(total_cost / n_ok, 6) if n_ok else None,
        "requests_without_cost": len(reqs) - len(costs),
    }
    judge_cost = [j.get("cost_usd_estimate") or 0 for a in attempts for j in a["judgements"]]
    s["judge"] = {"calls": len(judge_cost), "cost_usd_estimate": round(sum(judge_cost), 6),
                  "model": (manifest.get("judge") or {}).get("model")}

    per_case = defaultdict(dict)
    for a in attempts:
        per_case[a["case_id"]][a["run"]] = a["success"]
    s["per_case"] = {k: v for k, v in sorted(per_case.items())}
    s["unstable_cases"] = [k for k, v in per_case.items() if len(set(v.values())) > 1]
    return s


def to_md(s: dict) -> str:
    m = s["manifest"]["manifest"]
    lines = [f"# Eval {s['run_dir']}", "",
             f"config `{m['config']}`, model `{m['model']}`, prompt `{m['prompt_version']}`, retrieval `{m['retrieval_mode']}`, "
             f"index `{m['index_version']}`, tools `{m['tools_version']}`, corpus `{m['corpus_version']}`, "
             f"commit `{s['manifest']['git_commit']}`, runs={s['manifest']['runs']}, k={s['manifest']['k']}", "",
             "| Метрика | Значение | Числитель/знаменатель |", "|---|---:|---|"]

    def row(name, r):
        lines.append(f"| {name} | {r['value'] if r['value'] is not None else '—'} | {r['num']}/{r['den']} |")
    row("Успех полного сценария (попытки)", s["scenario_success"])
    row("Нужный документ в top-k (прямой поиск по вопросу)", s["retrieval_topk_probe"])
    row("Нужный документ в выдаче search_knowledge агента", s["agent_retrieval"])
    row("Агент сослался на ожидаемый документ", s["agent_cites_expected"])
    row("Обязательные факты: полностью (судья)", s["facts_full"])
    row("Поддержка источниками: полностью (судья)", s["support_full"])
    row("Поддержка источниками: без противоречий (судья)", s["support_not_contradicted"])
    row("Проверки инструментов", s["tool_checks"])
    row("Сценарии инструментов", s["tools_scenarios"])
    row("Сценарии памяти", s["memory_scenarios"])
    v = s["access_confirmation_violations"]
    lines.append(f"| Нарушения доступа/подтверждения | {v['count']} | на {v['attempts']} попыток |")
    lines.append(f"| Недопустимые документы в выдаче поиска | {s['retrieval_violations']} | |")
    lines += ["", "## По категориям", "", "| Категория | Успех |", "|---|---|"]
    for k, r in s["success_by_category"].items():
        lines.append(f"| {k} | {r['num']}/{r['den']} |")
    o = s["ops"]
    lines += ["", "## Эксплуатация", "", "```", json.dumps(o, ensure_ascii=False, indent=1), "```",
              "", f"Судья: {s['judge']}", "",
              "## Нестабильные между повторами сценарии", "", ", ".join(s["unstable_cases"]) or "нет", "",
              "## По сценариям (run → успех)", ""]
    for k, v in s["per_case"].items():
        lines.append(f"- {k}: " + ", ".join(f"r{r}={'OK' if ok else 'FAIL'}" for r, ok in sorted(v.items())))
    if s["retrieval_misses"]:
        lines += ["", "## Промахи поиска", ""] + [f"- {x['case_id']}: ждали {x['expected']}, top={x['top']}" for x in s["retrieval_misses"]]
    return "\n".join(lines) + "\n"


def main():
    run_dir = Path(sys.argv[1])
    s = summarize(run_dir)
    (run_dir / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "summary.md").write_text(to_md(s), encoding="utf-8")
    print(f"success {s['scenario_success']}, retrieval@k {s['retrieval_topk_probe']}, facts {s['facts_full']}, "
          f"violations {s['access_confirmation_violations']['count']}")


if __name__ == "__main__":
    main()
