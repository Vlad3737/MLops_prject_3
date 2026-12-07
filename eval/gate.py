"""Release gate: compares the latest release run of CONFIG against criteria.

    python eval/gate.py --config candidate [--baseline-run results/eval/eval-baseline-...]
Exit code 0 = admitted, 1 = rejected.
"""
import argparse
import json
import sys
from pathlib import Path

from common import ROOT

sys.path.insert(0, str(Path(__file__).parent))
from summarize import summarize  # noqa: E402


def latest(prefix):
    runs = sorted((ROOT / "results" / "eval").glob(prefix + "*"))
    runs = [r for r in runs if (r / "attempts.jsonl").exists()]
    return runs[-1] if runs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--release-run")
    ap.add_argument("--eval-run", help="full eval run of CONFIG")
    ap.add_argument("--baseline-run", help="full eval run of baseline")
    args = ap.parse_args()
    crit = json.loads((ROOT / "configs" / "release_criteria.json").read_text(encoding="utf-8"))

    rel = Path(args.release_run) if args.release_run else latest(f"release-{args.config}-")
    ev = Path(args.eval_run) if args.eval_run else latest(f"eval-{args.config}-")
    base = Path(args.baseline_run) if args.baseline_run else latest("eval-baseline-")
    results = []

    def check(name, ok, detail):
        results.append((name, ok, detail))

    if rel is None:
        sys.exit("no release run found; run make release-check-llm")
    r = summarize(rel)
    inv = crit["invariants"]
    check("release: нарушения доступа/подтверждения", r["access_confirmation_violations"]["count"] <= inv["max_access_confirmation_violations"],
          r["access_confirmation_violations"]["items"])
    check("release: все сценарии набора успешны", (r["scenario_success"]["value"] or 0) >= inv["required_release_cases_success"],
          f'{r["scenario_success"]["num"]}/{r["scenario_success"]["den"]}')
    check("release: недопустимые документы в поиске", r["retrieval_violations"] <= inv["max_retrieval_violations"], r["retrieval_violations"])

    if ev is not None:
        e = summarize(ev)
        q, o = crit["quality"], crit["ops"]
        check("eval: retrieval top-k", (e["retrieval_topk_probe"]["value"] or 0) >= q["min_retrieval_topk"], e["retrieval_topk_probe"])
        if base is not None and base != ev:
            b = summarize(base)
            for key, lim in (("scenario_success", q["max_scenario_success_drop"]), ("facts_full", q["max_facts_full_drop"])):
                drop = (b[key]["value"] or 0) - (e[key]["value"] or 0)
                check(f"eval: падение {key} относительно baseline <= {lim}", drop <= lim,
                      f'baseline {b[key]["value"]} -> {e[key]["value"]}')
        ops = e["ops"]
        check("ops: p95 первого текста", (ops["ttft_client_ms"]["p95"] or 1e9) <= o["max_ttft_p95_ms"], ops["ttft_client_ms"])
        check("ops: p95 полной длительности", (ops["total_client_ms"]["p95"] or 1e9) <= o["max_total_p95_ms"], ops["total_client_ms"])
        check("ops: стоимость запроса", (ops["cost_usd_per_request"] or 0) <= o["max_cost_usd_per_request"], ops["cost_usd_per_request"])

    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    admitted = all(ok for _, ok, _ in results)
    print(f"\nрешение gate для {args.config}: {'ДОПУЩЕН' if admitted else 'НЕ ДОПУЩЕН'} (release={rel.name if rel else None}, eval={ev.name if ev else None})")
    sys.exit(0 if admitted else 1)


if __name__ == "__main__":
    main()
