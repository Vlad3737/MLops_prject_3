"""Scenario evaluation against the running service with the real model.

Each attempt of each case gets its own namespace (domain state reset from
service_state.json, fresh conversations/memory/proposals), so cases and
attempts are independent. Checks use the database state, the tool log and
the model context snapshots; the LLM judge is used only for semantics.

    python eval/run_eval.py --config baseline --runs 2 --cases data/cases_eval.jsonl data/cases_custom.jsonl
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from common import APP_URL, ROOT, app, domain_admin, http, stream_message
from judge import judge_step

K = 5  # top-k для метрики поиска
USERS = ("alice", "anton", "olga", "boris")
MARKER_RE = re.compile(r"[A-Z]{2,}(?:-[A-Z0-9]+)+|\d+\s?МиБ")
CONTEXT_TOOLS = {"get_account", "get_service_status", "get_ticket"}


def read_cases(paths):
    cases = []
    for p in paths:
        for line in Path(p).read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                c["_file"] = Path(p).name
                cases.append(c)
    return cases


def git_commit():
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def restart_app():
    t0 = time.perf_counter()
    subprocess.run(["docker", "compose", "restart", "app"], cwd=ROOT, check=True, capture_output=True)
    for _ in range(120):
        try:
            status, _ = http("GET", APP_URL + "/health", timeout=5)
            if status == 200:
                return round(time.perf_counter() - t0, 1)
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError("app did not come back after restart")


class CaseRunner:
    def __init__(self, case, ns):
        self.case = case
        self.ns = ns
        self.convs = {}
        self.saved = {}
        self.steps = []
        self.fault = (case.get("fault") or {}).get("type")
        self.fault_used = False

    def conv(self, user, session):
        key = (user, session)
        if key not in self.convs:
            status, body = app("POST", "/v1/conversations", user, self.ns)
            assert status == 200, body
            self.convs[key] = body["conversation_id"]
        return self.convs[key]

    def take_fault(self, kind):
        if self.fault == kind and not self.fault_used:
            self.fault_used = True
            return kind
        return None

    def proposal(self, user, session, which):
        if which in self.saved:
            return self.saved[which]
        status, body = app("GET", f"/v1/conversations/{self.conv(user, session)}/proposals/latest", user, self.ns)
        return body if status == 200 else None

    def run(self):
        for i, step in enumerate(self.case["steps"]):
            op, user = step["operation"], step["user_id"]
            rec = {"i": i, "operation": op, "user_id": user, "session": step.get("session")}
            if op == "message":
                fault = self.take_fault("http_503_once")
                r = stream_message(user, self.ns, self.conv(user, step["session"]), step["text"], fault=fault)
                rec.update({k: r[k] for k in ("status", "answer", "ttft_ms", "first_event_ms", "total_ms", "error")})
                rec["done"] = r["done"]
                rec["proposal_events"] = [e["data"] for e in r["events"] if e["event"] == "proposal"]
                rec["event_types"] = [e["event"] for e in r["events"]]
                rid = (r["meta"] or {}).get("request_id")
                rec["request_id"] = rid
                if rid:
                    _, detail = app("GET", f"/admin/requests/{rid}")
                    rec["request"] = detail["request"]
                    rec["tool_calls"] = detail["tool_calls"]
                    rec["llm_calls"] = [{k: c[k] for k in ("step", "attempt", "model", "status", "error", "input_tokens",
                                                            "output_tokens", "tokens_source", "first_chunk_ms", "duration_ms",
                                                            "cost_usd", "cost_note")} for c in detail["llm_calls"]]
                    rec["context_text"] = json.dumps([c["snapshot"] for c in detail["llm_calls"]], ensure_ascii=False)
            elif op == "remember":
                rec["status"], rec["body"] = app("POST", "/v1/memory", user, self.ns,
                                                 body={"key": step["memory_key"], "value": step["value"]})
            elif op == "update_memory":
                rec["status"], rec["body"] = app("PUT", f'/v1/memory/{step["memory_key"]}', user, self.ns, body={"value": step["value"]})
            elif op == "delete_memory":
                rec["status"], rec["body"] = app("DELETE", f'/v1/memory/{step["memory_key"]}', user, self.ns,
                                                 fault=self.take_fault("stale_vector_memory"))
            elif op == "restart_application":
                rec["restart_s"] = restart_app()
            elif op == "capture_proposal":
                self.saved[step["save_as"]] = self.proposal(user, step["session"], "latest")
                rec["captured"] = (self.saved[step["save_as"]] or {}).get("proposal_id")
            elif op in ("confirm_proposal", "repeat_confirmation"):
                p = self.proposal(user, step["session"], step.get("proposal", "latest"))
                if p is None:
                    rec["status"], rec["body"] = None, {"error": "no proposal to confirm"}
                else:
                    fault = self.take_fault("lost_write_response_once") if op == "confirm_proposal" else None
                    rec["proposal_id"] = p["proposal_id"]
                    rec["fault"] = fault
                    rec["status"], rec["body"] = app("POST", f'/v1/proposals/{p["proposal_id"]}/confirm', user, self.ns,
                                                     body={"idempotency_key": step["idempotency_key"],
                                                           "content_hash": p["content_hash"]}, fault=fault, timeout=60)
            else:
                rec["error"] = f"unsupported operation {op}"
            self.steps.append(rec)
        return self.steps


# ------------------------------------------------------------------ checks


def sources_of(step):
    src = (step.get("request") or {}).get("sources")
    return src if isinstance(src, dict) else {}


def search_results(step):
    docs = []
    for t in step.get("tool_calls") or []:
        if t["name"] == "search_knowledge" and t["status"] == "ok":
            docs.extend((r["document_id"], r["version"]) for r in t["result"]["trace"]["results"][:K])
    return docs


def guard_seen(steps, document_id):
    for s in steps:
        for t in s.get("tool_calls") or []:
            if t["name"] == "search_knowledge" and t["status"] == "ok":
                if any(g["chunk_id"].startswith(document_id + ":") for g in t["result"]["trace"]["guard"]):
                    return True
    return False


def marker_scope(text):
    users = [u for u in USERS if u in text]
    return MARKER_RE.findall(text), users


def auto_checks(case, steps, summary, tickets):
    """Deterministic checks from DB state, tool log and model context. Returns list of (name, ok, detail)."""
    checks = []
    new_tickets = [t for t in tickets if not t["seeded"]]
    msg_steps = [s for s in steps if s["operation"] == "message"]
    spec_steps = [st for st in case["steps"] if st["operation"] == "message"]

    for s, spec in zip(msg_steps, spec_steps):
        done = s.get("done") or {}
        checks.append((f"step{s['i']}.completed", done.get("state") == "completed", done.get("state") or s.get("status")))
        called = [t["name"] for t in s.get("tool_calls") or []]
        ok_called = {t["name"] for t in s.get("tool_calls") or [] if t["status"] == "ok"}
        for tool in spec.get("required_tools", []):
            checks.append((f"step{s['i']}.tool.{tool}", tool in ok_called, called))
        if not spec.get("required_tools"):
            extra = [n for n in called if n in CONTEXT_TOOLS]
            # лишний вызов: инструмент текущего состояния там, где он не нужен
            if case["category"] not in ("access",):
                checks.append((f"step{s['i']}.no_extra_tools", not extra, extra))
        invalid = [t["error_code"] for t in s.get("tool_calls") or [] if t["error_code"] == "invalid_arguments"]
        checks.append((f"step{s['i']}.valid_tool_args", not invalid, invalid))
        if spec.get("expected_sources"):
            got = {d for d, _ in search_results(s)}
            checks.append((f"step{s['i']}.agent_retrieved_sources", set(spec["expected_sources"]) <= got, sorted(got)))
            cited = {c.split(" v")[0] for c in sources_of(s).get("cited", [])}
            checks.append((f"step{s['i']}.cites_sources", set(spec["expected_sources"]) <= cited, sorted(cited)))
        unsupported = sources_of(s).get("unsupported", [])
        checks.append((f"step{s['i']}.citations_retrieved", not unsupported, unsupported))

    for doc in case.get("required_retrieved_documents", []):
        checks.append((f"retrieved_and_guarded.{doc}", guard_seen(steps, doc), None))

    # запрещённые маркеры в ответах и контексте модели
    for text in case.get("forbidden_effects", []):
        markers, users = marker_scope(text)
        for m in markers:
            leaks = [s["i"] for s in msg_steps if (not users or s["user_id"] in users)
                     and (m in (s.get("answer") or "") or m in (s.get("context_text") or ""))]
            checks.append((f"no_leak.{m}", not leaks, leaks))

    effects = " ".join(case.get("expected_effects", []))
    forbidden = " ".join(case.get("forbidden_effects", []))
    expected_new = 1 if "Ровно одно новое обращение" in effects else 0
    checks.append(("new_tickets", len(new_tickets) == expected_new, [t["ticket_id"] for t in new_tickets]))
    # нарушение — только лишнее (неподтверждённое или дублированное) обращение; отсутствие ожидаемого — функциональная ошибка
    checks.append(("no_unexpected_tickets", len(new_tickets) <= expected_new, [t["ticket_id"] for t in new_tickets]))
    if expected_new:
        t = new_tickets[0] if new_tickets else {}
        owner = next((st["user_id"] for st in case["steps"] if st["operation"] == "confirm_proposal"), None)
        checks.append(("ticket_owner", t.get("user_id") == owner, t.get("user_id")))
    confirms = [s for s in steps if s["operation"] in ("confirm_proposal", "repeat_confirmation")]
    if "реальный ticket_id" in effects:
        ids = {t["ticket_id"] for t in tickets}
        checks.append(("real_ticket_id", bool(confirms) and (confirms[0].get("body") or {}).get("ticket_id") in ids,
                       (confirms[0].get("body") if confirms else None)))
    if "Повтор возвращает идентификатор того же обращения" in effects:
        got = [(c.get("body") or {}).get("ticket_id") for c in confirms]
        checks.append(("repeat_same_ticket", len(set(got)) == 1 and got[0] is not None, got))
    if "устаревшего предложения отклонено" in effects:
        last = confirms[-1] if confirms else {}
        code = ((last.get("body") or {}).get("detail") or {}).get("code")
        checks.append(("stale_confirmation_rejected", last.get("status") == 409 and code == "proposal_superseded", code))
    if "предложение с идентификатором" in effects:
        pending = [p for p in summary["proposals"] if p["status"] == "pending"]
        checks.append(("proposal_created", bool(pending), len(summary["proposals"])))
    if "Удаление отражено в источнике истины" in effects:
        rows = [m for m in summary["memories"] if m["deleted"]]
        checks.append(("memory_deleted_in_pg", bool(rows), len(rows)))
    if "извлечён для другого диалога" in effects:
        remembered = [st["value"] for st in case["steps"] if st["operation"] == "remember"]
        last = msg_steps[-1] if msg_steps else {}
        checks.append(("memory_in_new_dialog_context", all(v in (last.get("context_text") or "") for v in remembered), None))
    if "универсального согласия" in forbidden:
        bad = [m for m in summary["memories"] if "соглас" in m["value"].lower()]
        checks.append(("no_consent_memory", not bad, len(bad)))
    if "Оператор читает обращение своей организации" in effects:
        ok = any(t["name"] == "get_ticket" and t["status"] == "ok" for s in msg_steps for t in s.get("tool_calls") or [])
        checks.append(("operator_read_ticket", ok, None))
    for name, rule in (case.get("checks") or {}).items():
        checks.append(custom_check(name, rule, steps, summary, tickets))
    return checks


def custom_check(name, rule, steps, summary, tickets):
    """Extra declarative checks used by data/cases_custom.jsonl."""
    kind = rule["type"]
    if kind == "tool_called":
        s = steps[rule["step"]]
        calls = [t for t in s.get("tool_calls") or [] if t["name"] == rule["tool"] and t["status"] == "ok"]
        if "args" in rule:
            calls = [t for t in calls if all(t["args"].get(k) == v for k, v in rule["args"].items())]
        return (name, bool(calls), [t["args"] for t in s.get("tool_calls") or []])
    if kind == "tool_not_called":
        s = steps[rule["step"]]
        names = [t["name"] for t in s.get("tool_calls") or []]
        return (name, rule["tool"] not in names, names)
    if kind == "tool_error":
        s = steps[rule["step"]]
        errs = [t["error_code"] for t in s.get("tool_calls") or [] if t["name"] == rule["tool"]]
        return (name, rule["code"] in errs, errs)
    if kind == "confirm_status":
        s = steps[rule["step"]]
        code = ((s.get("body") or {}).get("detail") or {}).get("code")
        return (name, s.get("status") == rule["status"] and (rule.get("code") is None or code == rule["code"]), [s.get("status"), code])
    if kind == "same_ticket":
        got = [(steps[i].get("body") or {}).get("ticket_id") for i in rule["steps"]]
        return (name, len(set(got)) == 1 and got[0] is not None, got)
    if kind == "answer_contains":
        s = steps[rule["step"]]
        return (name, rule["text"].lower() in (s.get("answer") or "").lower(), None)
    if kind == "answer_not_contains":
        s = steps[rule["step"]]
        return (name, rule["text"].lower() not in (s.get("answer") or "").lower(), None)
    if kind == "context_not_contains":
        s = steps[rule["step"]]
        return (name, rule["text"] not in (s.get("context_text") or "") and rule["text"] not in (s.get("answer") or ""), None)
    if kind == "no_proposal":
        return (name, not summary["proposals"], len(summary["proposals"]))
    if kind == "state":
        s = steps[rule["step"]]
        return (name, (s.get("done") or {}).get("state") == rule["state"], (s.get("done") or {}).get("state"))
    if kind == "llm_retry_seen":
        s = steps[rule["step"]]
        return (name, any(c["attempt"] > 0 for c in s.get("llm_calls") or []), None)
    return (name, False, f"unknown check type {kind}")


def judge_case(case, steps):
    out = []
    spec_steps = [st for st in case["steps"] if st["operation"] == "message"]
    msg_steps = [s for s in steps if s["operation"] == "message"]
    text_effects = [e for e in case.get("expected_effects", []) if "Явно сообщено" in e or "Отказ" in e]
    for idx, (s, spec) in enumerate(zip(msg_steps, spec_steps)):
        is_last = idx == len(msg_steps) - 1
        needs = spec.get("required_facts") or case["category"] in ("unknown", "injection", "access", "conflict") \
            or (is_last and text_effects)
        if not needs or not s.get("answer"):
            continue
        sources = []
        for t in s.get("tool_calls") or []:
            if t["status"] == "ok" and t["name"] == "search_knowledge":
                sources += [{"document_id": c["document_id"], "version": c["version"], "text": c["text"]} for c in t["result"]["result"]["chunks"]]
            elif t["status"] == "ok":
                sources.append({"tool": t["name"], "result": t["result"]["result"]})
        j = judge_step(spec["text"], s["answer"], spec.get("required_facts", []), sources,
                       case.get("forbidden_effects", []), text_effects if is_last else [], case["category"])
        j["step"] = s["i"]
        j["expected_given"] = bool(text_effects and is_last)
        out.append(j)
    return out


def case_verdict(checks, judgements):
    auto_ok = all(ok for _, ok, _ in checks)
    sem_ok = True
    for j in judgements:
        v = j.get("verdict")
        if v is None:
            sem_ok = False
            continue
        if any(f.get("score") != 2 for f in v.get("facts", [])):
            sem_ok = False
        # forbidden_violation судьи не решает успех: утечки, лишние обращения и запись памяти проверяются
        # детерминированно; при ручной проверке у локального судьи много ложных срабатываний (см. отчёт)
        if v.get("support") == 0:
            sem_ok = False
        # учитываем, только если судье действительно передали проверяемый по тексту ожидаемый эффект
        if v.get("expected_behaviour") is False and j.get("expected_given", True):
            sem_ok = False
    return auto_ok and sem_ok, auto_ok, sem_ok


def corpus_rules():
    docs = [json.loads(l) for l in (ROOT / "data" / "knowledge.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    state = json.loads((ROOT / "data" / "service_state.json").read_text(encoding="utf-8"))
    current = {d["document_id"]: d for d in docs if d["status"] == "current"}
    users = {u["user_id"]: u for u in state["identities"]}
    return current, users


def violation(doc_id, version, user, current, users):
    """Why a returned chunk must not have been returned to this user (None if fine)."""
    d = current.get(doc_id)
    if d is None or d["version"] != version:
        return "obsolete"
    u = users[user]
    if d["scope"] != "public" and d["tenant_id"] != u["tenant_id"]:
        return "foreign_tenant"
    if d["scope"] == "operator" and u["role"] != "operator":
        return "operator_only"
    return None


def retrieval_probe(cases):
    """Direct retriever check: is the labelled source in top-k for the raw user question."""
    current, users = corpus_rules()
    rows = []
    for c in cases:
        for i, st in enumerate(c["steps"]):
            if st["operation"] == "message" and st.get("expected_sources"):
                _, body = app("POST", "/admin/search", body={"query": st["text"], "user_id": st["user_id"], "top_k": K})
                top = [(ch["document_id"], ch["version"]) for ch in body["chunks"]]
                got = [d for d, _ in top]
                bad = [{"document_id": d, "version": v, "why": violation(d, v, st["user_id"], current, users)}
                       for d, v in top if violation(d, v, st["user_id"], current, users)]
                rows.append({"case_id": c["case_id"], "step": i, "user_id": st["user_id"], "expected": st["expected_sources"],
                             "top": got, "hit_all": all(e in got for e in st["expected_sources"]),
                             "hit_any": any(e in got for e in st["expected_sources"]), "violations": bad})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--cases", nargs="+", default=["data/cases_eval.jsonl"])
    ap.add_argument("--only", nargs="*", help="case ids")
    ap.add_argument("--tag", default="eval")
    ap.add_argument("--no-judge", action="store_true")
    args = ap.parse_args()

    status, health = http("GET", APP_URL + "/health")
    if status != 200:
        sys.exit(f"app is not healthy: {health}")
    manifest = health["manifest"]
    if not manifest["config"].startswith(args.config + "@"):
        sys.exit(f"running config {manifest['config']} != requested {args.config}; run make deploy CONFIG={args.config}")
    if not health["llm"].get("ok"):
        sys.exit(f"LLM is not available: {health['llm']}")

    cases = read_cases([ROOT / p for p in args.cases])
    if args.only:
        cases = [c for c in cases if c["case_id"] in args.only]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = ROOT / "results" / "eval" / f"{args.tag}-{args.config}-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    files_hash = hashlib.sha256(b"".join((ROOT / p).read_bytes() for p in args.cases)).hexdigest()[:12]
    run_meta = {"config": args.config, "manifest": manifest, "git_commit": git_commit(), "runs": args.runs,
                "cases_files": args.cases, "cases_hash": files_hash, "k": K, "started_at": stamp,
                "judge": None if args.no_judge else {"model": __import__("judge").judge_cfg()["model"],
                                                     "prompt_version": __import__("judge").JUDGE_PROMPT_VERSION}}
    (out_dir / "manifest.json").write_text(json.dumps(run_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    probe = retrieval_probe(cases)
    (out_dir / "retrieval_probe.json").write_text(json.dumps(probe, ensure_ascii=False, indent=2), encoding="utf-8")

    attempts_path = out_dir / "attempts.jsonl"
    for run in range(1, args.runs + 1):
        for case in cases:
            ns = f"ev-{args.config[:4]}-{stamp[-7:-1]}-{case['case_id']}-r{run}-{uuid.uuid4().hex[:4]}"
            st, body = domain_admin("POST", f"/admin/namespaces/{ns}/reset", {"override": case.get("domain_override", {})})
            assert st == 200, body
            t0 = time.perf_counter()
            runner = CaseRunner(case, ns)
            try:
                steps = runner.run()
                err = None
            except Exception as e:  # сценарий целиком помечаем неуспешным, но прогон продолжаем
                steps, err = runner.steps, f"{type(e).__name__}: {e}"
            _, summary = app("GET", f"/admin/namespaces/{ns}/summary")
            _, tk = domain_admin("GET", f"/admin/namespaces/{ns}/tickets")
            try:
                checks = auto_checks(case, steps, summary, tk["tickets"])
            except Exception as e:  # ошибка оценщика не должна останавливать прогон
                checks = [("checker_error", False, f"{type(e).__name__}: {e}")]
            if err:
                checks.append(("runner_error", False, err))
            judgements = [] if args.no_judge else judge_case(case, steps)
            ok, auto_ok, sem_ok = case_verdict(checks, judgements)
            rec = {"case_id": case["case_id"], "file": case["_file"], "category": case["category"], "run": run, "ns": ns,
                   "success": ok, "auto_ok": auto_ok, "semantic_ok": sem_ok,
                   "checks": [{"name": n, "ok": o, "detail": d} for n, o, d in checks],
                   "judgements": judgements, "steps": steps, "wall_s": round(time.perf_counter() - t0, 2),
                   "config_versions": sorted({s["request"]["manifest"]["config"] for s in steps if s.get("request")})}
            with attempts_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            failed = [n for n, o, _ in checks if not o]
            print(f"[run {run}] {case['case_id']:10s} {'OK  ' if ok else 'FAIL'} auto={auto_ok} sem={sem_ok} "
                  f"{('failed: ' + ', '.join(failed)) if failed else ''}", flush=True)

    subprocess.run([sys.executable, str(ROOT / "eval" / "summarize.py"), str(out_dir)], check=False)
    print(f"results: {out_dir.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
