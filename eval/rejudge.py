"""Re-run the judge on saved attempts (agent is NOT re-run) and rebuild the summary.

    python eval/rejudge.py results/eval/eval-baseline-... [more dirs]
    python eval/rejudge.py --verdict-only DIR ...   # без вызовов судьи: только пересчёт вердикта
The previous attempts file is kept as attempts.judge-v1.0.jsonl.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

from run_eval import case_verdict, judge_case, read_cases
from common import ROOT


def expected_given(case, step_i):
    msg_steps = [i for i, st in enumerate(case["steps"]) if st["operation"] == "message"]
    text_effects = [e for e in case.get("expected_effects", []) if "Явно сообщено" in e or "Отказ" in e]
    return bool(text_effects) and msg_steps and step_i == msg_steps[-1]


def main():
    verdict_only = "--verdict-only" in sys.argv
    for d in map(Path, [a for a in sys.argv[1:] if not a.startswith("--")]):
        manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        cases = {c["case_id"]: c for c in read_cases([ROOT / p for p in manifest["cases_files"]])}
        backup = d / "attempts.judge-v1.0.jsonl"
        if not backup.exists():
            shutil.copy(d / "attempts.jsonl", backup)
        out = []
        for line in backup.read_text(encoding="utf-8").splitlines():
            a = json.loads(line)
            checks = [(c["name"], c["ok"], c["detail"]) for c in a["checks"]]
            if verdict_only:
                a = json.loads((d / "attempts.jsonl").read_text(encoding="utf-8").splitlines()[len(out)])
                for j in a["judgements"]:
                    j["expected_given"] = expected_given(cases[a["case_id"]], j["step"])
            else:
                a["judgements"] = judge_case(cases[a["case_id"]], a["steps"])
            a["success"], a["auto_ok"], a["semantic_ok"] = case_verdict(checks, a["judgements"])
            out.append(json.dumps(a, ensure_ascii=False, default=str))
            print(d.name, a["run"], a["case_id"], "OK" if a["success"] else "FAIL", flush=True)
        (d / "attempts.jsonl").write_text("\n".join(out) + "\n", encoding="utf-8")
        manifest["rejudged"] = {"judge": "judge-v1 prompt, normalize_verdict v1.1", "agent_rerun": False}
        (d / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        subprocess.run([sys.executable, str(Path(__file__).parent / "summarize.py"), str(d)], check=False)


if __name__ == "__main__":
    main()
