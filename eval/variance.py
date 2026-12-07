"""Run-to-run variance of eval runs (any number of repeats).

    python eval/variance.py results/eval/<baseline-run> results/eval/<candidate-run> [--out file.md]

For every run directory: success per repeat, spread across repeats, scenarios whose outcome flips between
repeats, and a bootstrap interval of the success share that resamples scenarios (all repeats of a scenario
stay together, because repeats of one scenario are not independent). For two runs it also reports the
difference with the same paired scenario bootstrap.
"""
import argparse
import json
import random
import statistics
from collections import defaultdict
from pathlib import Path


def load(d):
    d = Path(d)
    att = [json.loads(l) for l in (d / "attempts.jsonl").open(encoding="utf-8")]
    man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    by_case = defaultdict(dict)
    for a in att:
        by_case[a["case_id"]][a["run"]] = bool(a["success"])
    cats = {a["case_id"]: a["category"] for a in att}
    return d.name, man, by_case, cats


def boot(cases, fn, n=5000, seed=1):
    rnd = random.Random(seed)
    vals = sorted(fn([rnd.choice(cases) for _ in cases]) for _ in range(n))
    return vals[int(.025 * n)], vals[int(.975 * n)]


def share(by_case, cases):
    s = [v for c in cases for v in by_case[c].values()]
    return sum(s) / len(s)


def describe(name, man, by_case, cats):
    runs = sorted({r for v in by_case.values() for r in v})
    cases = sorted(by_case)
    per_run = [sum(by_case[c].get(r, False) for c in cases) for r in runs]
    flips = {c: by_case[c] for c in cases if len(set(by_case[c].values())) > 1}
    lo, hi = boot(cases, lambda cs: share(by_case, cs))
    lines = [f"### {name} ({man['manifest']['config']}, temperature/seed — см. конфигурацию)", "",
             f"- повторов: {len(runs)}, сценариев: {len(cases)}, попыток: {sum(len(v) for v in by_case.values())}",
             f"- успешных сценариев по повторам: " + ", ".join(f"r{r}: {k}/{len(cases)}" for r, k in zip(runs, per_run)),
             f"- среднее {statistics.mean(per_run):.1f}, размах {min(per_run)}–{max(per_run)}"
             + (f", ст. откл. {statistics.stdev(per_run):.2f}" if len(per_run) > 1 else ""),
             f"- доля успеха по всем попыткам: {share(by_case, cases):.3f}, 95% бутстреп-интервал по сценариям: [{lo:.3f}; {hi:.3f}]",
             f"- сценариев с разным исходом в повторах: **{len(flips)}/{len(cases)}**"
             + (": " + ", ".join(f"{c} ({''.join('✓' if flips[c][r] else '✗' for r in sorted(flips[c]))})" for c in flips) if flips else ""),
             ""]
    by_cat = defaultdict(list)
    for c in cases:
        by_cat[cats[c]].append(c)
    lines += ["| Категория | " + " | ".join(f"r{r}" for r in runs) + " | сценариев с разным исходом |",
              "|---|" + "---|" * len(runs) + "---|"]
    for cat, cs in sorted(by_cat.items()):
        lines.append(f"| {cat} | " + " | ".join(f"{sum(by_case[c].get(r, False) for c in cs)}/{len(cs)}" for r in runs)
                     + f" | {sum(1 for c in cs if c in flips)} |")
    return lines + [""]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out")
    a = ap.parse_args()
    data = [load(d) for d in a.dirs]
    lines = ["# Разброс между повторными прогонами", ""]
    for d in data:
        lines += describe(*d)
    if len(data) == 2:
        (na, _, A, _), (nb, _, B, _) = data
        common = sorted(set(A) & set(B))
        diff = share(B, common) - share(A, common)
        lo, hi = boot(common, lambda cs: share(B, cs) - share(A, cs))
        lines += [f"### Разность {nb} − {na}", "",
                  f"- {diff:+.3f} (в п.п.: {diff * 100:+.1f}); 95% парный бутстреп-интервал по сценариям: [{lo:+.3f}; {hi:+.3f}]",
                  "- интервал, не содержащий 0, означает, что разница устойчива к разбросу повторов и выбору сценариев", ""]
    text = "\n".join(lines)
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
