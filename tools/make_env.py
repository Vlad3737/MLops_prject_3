"""Create .env from .env.example with random opaque tokens. Existing .env is left untouched."""
import json
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    env = ROOT / ".env"
    if env.exists():
        print(".env already exists, nothing to do")
        return
    users = [i["user_id"] for i in json.loads((ROOT / "data" / "service_state.json").read_text(encoding="utf-8"))["identities"]]
    tokens = ",".join(f"{u}:tok_{u}_{secrets.token_urlsafe(18)}" for u in users)
    lines = []
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.startswith("AUTH_TOKENS="):
            line = f"AUTH_TOKENS={tokens}"
        elif line.startswith("ADMIN_TOKEN="):
            line = f"ADMIN_TOKEN=adm_{secrets.token_urlsafe(24)}"
        lines.append(line)
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"created {env}; put LLM_API_KEY there", file=sys.stderr)


if __name__ == "__main__":
    main()
