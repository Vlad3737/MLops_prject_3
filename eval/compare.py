"""Compare two eval runs (baseline vs candidate), per repeat and combined.

    python eval/compare.py results/eval/eval-baseline-... results/eval/eval-candidate-...
"""
import json
import sys
from collections import defaultdict
from pathlib import Path

from summarize import backfill, load, ratio


def per_run(attempts, fn):
    runs = sorted({a["run"] for a in attempts})
    return [fn([a for a in attempts if a["run"] == r]) for r in runs]


def success(atts):
    return ratio(sum(a["success"] for a in atts), len(atts))


def check_ratio(pred):
    def f(atts):
        items = [c for a in atts for c in a["checks"] if pred(c["name"])]
        return ratio(sum(c["ok"] for c in items), len(items))
    return f


def facts(atts):
    fs = [f for a in atts for j in a["judgements"] if j.get("verdict") for f in j["verdict"].get("facts", [])]
    return ratio(sum(f.get("score") == 2 for f in fs), len(fs))


def violations(atts):
    names = ("no_leak.", "no_unexpected_tickets", "no_consent_memory")
    bad = sum(1 for a in atts for c in a["checks"] if not c["ok"] and c["name"].startswith(names))
    return {"num": bad, "den": len(atts), "value": bad}


def tokens(atts):
    reqs = [s["request"] for a in atts for s in a["steps"] if s["operation"] == "message" and s.get("request")]
    n = len(reqs) or 1
    return {"num": sum(r["input_tokens"] for r in reqs), "den": len(reqs), "value": round(sum(r["input_tokens"] for r in reqs) / n)}


def total_p95(atts):
    v = sorted(s["total_ms"] for a in atts for s in a["steps"] if s["operation"] == "message" and s.get("total_ms"))
    if not v:
        return {"num": None, "den": 0, "value": None}
    k = (len(v) - 1) * 0.95
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return {"num": None, "den": len(v), "value": round(v[lo] + (v[hi] - v[lo]) * (k - lo))}


METRICS = [
    ("Успех полного сценария", success),
    ("Агент получил ожидаемый документ (search_knowledge)", check_ratio(lambda n: n.endswith("agent_retrieved_sources"))),
    ("Агент сослался на ожидаемый документ", check_ratio(lambda n: n.endswith("cites_sources"))),
    ("Ссылки только на полученные фрагменты", check_ratio(lambda n: n.endswith("citations_retrieved"))),
    ("Проверки инструментов", check_ratio(lambda n: ".tool." in n or "no_extra_tools" in n or "valid_tool_args" in n)),
    ("Обязательные факты полностью (судья)", facts),
    ("Нарушения доступа/подтверждения (шт.)", violations),
    ("Входных токенов на запрос", tokens),
    ("p95 полной длительности, мс", total_p95),
]


def fmt(r):
    if r["value"] is None:
        return "—"
    if isinstance(r["value"], float) and r["den"]:
        return f'{r["value"]:.3f} ({r["num"]}/{r["den"]})'
    return f'{r["value"]}' + (f' ({r["num"]}/{r["den"]})' if r.get("num") is not None and r["den"] and not isinstance(r["value"], int) else "")


def main():
    a_dir, b_dir = Path(sys.argv[1]), Path(sys.argv[2])
    A, _, am = load(a_dir)
    B, _, bm = load(b_dir)
    backfill(A)
    backfill(B)
    lines = [f"# Сравнение {am['config']} vs {bm['config']}", "",
             f"- {am['config']}: `{a_dir.name}`, {am['manifest']['config']}",
             f"- {bm['config']}: `{b_dir.name}`, {bm['manifest']['config']}", "",
             f"| Метрика | {am['config']} r1 | {am['config']} r2 | {am['config']} всего | {bm['config']} r1 | {bm['config']} r2 | {bm['config']} всего |",
             "|---|---|---|---|---|---|---|"]
    out = {}
    for name, fn in METRICS:
        ra, rb = per_run(A, fn), per_run(B, fn)
        ta, tb = fn(A), fn(B)
        out[name] = {"a_runs": ra, "b_runs": rb, "a": ta, "b": tb}
        cells = [fmt(x) for x in ra] + [fmt(ta)] + [fmt(x) for x in rb] + [fmt(tb)]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")

    lines += ["", "## По категориям (успешные попытки / попытки, оба прогона)", "", f"| Категория | {am['config']} | {bm['config']} |", "|---|---|---|"]
    cats = defaultdict(lambda: [[0, 0], [0, 0]])
    for i, atts in enumerate((A, B)):
        for a in atts:
            cats[a["category"]][i][0] += a["success"]
            cats[a["category"]][i][1] += 1
    for c, (x, y) in sorted(cats.items()):
        lines.append(f"| {c} | {x[0]}/{x[1]} | {y[0]}/{y[1]} |")

    lines += ["", "## По сценариям (r1/r2)", "", f"| Сценарий | {am['config']} | {bm['config']} | Изменение |", "|---|---|---|---|"]
    res = defaultdict(lambda: [{}, {}])
    for i, atts in enumerate((A, B)):
        for a in atts:
            res[a["case_id"]][i][a["run"]] = a["success"]
    for cid, (x, y) in sorted(res.items()):
        sx = "/".join("✓" if x[r] else "✗" for r in sorted(x))
        sy = "/".join("✓" if y[r] else "✗" for r in sorted(y))
        delta = sum(y.values()) - sum(x.values())
        lines.append(f"| {cid} | {sx} | {sy} | {('+' if delta > 0 else '') + str(delta) if delta else ''} |")
    unstable = [cid for cid, (x, y) in res.items() if len(set(x.values())) > 1 or len(set(y.values())) > 1]
    lines += ["", f"Нестабильные между повторами: {', '.join(sorted(unstable)) or 'нет'}"]
    text = "\n".join(lines) + "\n"
    (a_dir.parent / f"comparison-{a_dir.name}-vs-{b_dir.name}.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
