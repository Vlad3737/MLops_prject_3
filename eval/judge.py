"""LLM judge for semantic checks (required facts, support by sources, refusals).

Model, prompt version and scale are written into every judgement. Judge cost
is accounted separately from the agent.
"""
import json
import time
import urllib.error
import urllib.request

from common import ENV, ROOT

JUDGE_PROMPT_VERSION = "judge-v1"  # подсказка не менялась; v1.1 — только нормализация ответа
PROMPT = (ROOT / "prompts" / "judge_v1.md").read_text(encoding="utf-8")

# USD за 1M, платный тариф Gemini (configs/pricing.yaml); судья считается отдельно от агента
JUDGE_PRICES = {"gemini-3.6-flash": (0.75, 0.075, 3.75), "gemini-3.8-flash": (0.75, 0.075, 3.75)}


def normalize_verdict(v, required_facts):
    """Checks the judge answer and maps it onto the required facts.

    A judge may split a compound fact into parts; then a required fact gets the minimum score of the parts
    (all parts at 2 -> 2). Answers that cannot be mapped are retried, not guessed.
    """
    if not isinstance(v, dict) or not isinstance(v.get("facts", []), list):
        return None
    facts = v.get("facts", [])
    if any(not isinstance(f, dict) or f.get("score") not in (0, 1, 2) for f in facts):
        return None
    if v.get("support") not in (0, 1, 2, None) or v.get("expected_behaviour") not in (True, False, None):
        return None
    if not isinstance(v.get("forbidden_violation", False), bool):
        return None
    n = len(required_facts)
    if n and not facts:
        return None
    if n and len(facts) != n:
        low = min(f["score"] for f in facts)
        v["facts_raw"] = facts
        v["facts"] = [{"fact": rf, "score": low, "reason": "агрегировано из частей, на которые судья разбил факт"}
                      for rf in required_facts]
    return v


def judge_cfg():
    return {
        "base_url": (ENV.get("JUDGE_BASE_URL") or ENV.get("LLM_BASE_URL", "")).rstrip("/"),
        "model": ENV.get("JUDGE_MODEL") or ENV.get("LLM_MODEL", ""),
        "key": ENV.get("JUDGE_API_KEY") or ENV.get("LLM_API_KEY", ""),
        "extra": json.loads(ENV.get("JUDGE_EXTRA_BODY", "{}") or "{}"),
    }


def judge_step(question, answer, required_facts, sources, forbidden, expected_effects, category):
    cfg = judge_cfg()
    payload = {
        "category": category,
        "question": question,
        "answer": answer,
        "required_facts": required_facts,
        "forbidden_effects": forbidden,
        "expected_effects": expected_effects,
        "retrieved_sources": sources,
    }
    body = {
        "model": cfg["model"],
        "temperature": 0,
        "max_tokens": 900,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": PROMPT},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        **cfg["extra"],
    }
    req = urllib.request.Request(cfg["base_url"] + "/chat/completions", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f'Bearer {cfg["key"]}'})
    last = None
    for attempt in range(3):
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read())
            text = data["choices"][0]["message"]["content"]
            verdict = json.loads(text)
            usage = data.get("usage", {})
            verdict = normalize_verdict(verdict, required_facts)
            if verdict is None:
                last = f"invalid verdict schema: {text[:200]}"
                continue
            p = JUDGE_PRICES.get(cfg["model"])
            cost = None
            if p:
                cached = usage.get("prompt_cache_hit_tokens", 0) or 0
                cost = ((usage.get("prompt_tokens", 0) - cached) * p[0] + cached * p[1] + usage.get("completion_tokens", 0) * p[2]) / 1e6
            return {"verdict": verdict, "model": data.get("model", cfg["model"]), "prompt_version": JUDGE_PROMPT_VERSION,
                    "usage": usage, "cost_usd_estimate": cost, "latency_ms": round((time.perf_counter() - t0) * 1000)}
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            last = f"{type(e).__name__}: {e}"
            time.sleep(2 * (attempt + 1))
    return {"verdict": None, "error": last, "model": cfg["model"], "prompt_version": JUDGE_PROMPT_VERSION}
