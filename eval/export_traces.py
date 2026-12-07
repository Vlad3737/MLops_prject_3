"""Export selected traces: Jaeger span tree + the request record from PostgreSQL.

    python eval/export_traces.py name=request_id [name=request_id ...]
    python eval/export_traces.py            # reads results/traces/selected.txt (lines "name request_id")
"""
import json
import sys
import urllib.request

from common import ROOT, app

JAEGER = "http://127.0.0.1:16686"
OUT = ROOT / "results" / "traces"


def export(name, request_id):
    _, detail = app("GET", f"/admin/requests/{request_id}")
    trace_id = detail["request"]["trace_id"]
    with urllib.request.urlopen(f"{JAEGER}/api/traces/{trace_id}", timeout=10) as r:
        jaeger = json.loads(r.read())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.jaeger.json").write_text(json.dumps(jaeger, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT / f"{name}.request.json").write_text(json.dumps(detail, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    spans = jaeger["data"][0]["spans"]
    print(f"{name}: trace {trace_id}, {len(spans)} spans: " + ", ".join(sorted({s['operationName'] for s in spans})))


def main():
    pairs = [a.split("=", 1) for a in sys.argv[1:]]
    if not pairs:
        sel = OUT / "selected.txt"
        pairs = [l.split() for l in sel.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
    for name, rid in pairs:
        export(name, rid)


if __name__ == "__main__":
    main()
