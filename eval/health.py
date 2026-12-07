"""`make health`: required dependencies and, separately, the LLM provider."""
import sys

from common import APP_URL, http


def main():
    try:
        status, body = http("GET", APP_URL + "/health", timeout=15)
    except OSError as e:
        print(f"app: DOWN ({e})")
        sys.exit(1)
    print(f"app: HTTP {status}, status={body.get('status')}, active_requests={body.get('active_requests')}")
    for name, c in body["required"].items():
        flag = "ok  " if c["ok"] else "FAIL"
        extra = {k: v for k, v in c.items() if k != "ok"}
        print(f"  [{flag}] {name} {extra}")
    llm = body["llm"]
    print(f"llm (не входит в обязательные): {'ok' if llm.get('ok') else 'UNAVAILABLE'} {llm}")
    m = body["manifest"]
    print("manifest: " + ", ".join(f"{k}={v}" for k, v in m.items()))
    sys.exit(0 if status == 200 else 1)


if __name__ == "__main__":
    main()
