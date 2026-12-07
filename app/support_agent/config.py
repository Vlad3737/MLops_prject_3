import hashlib
import json
import os
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import yaml

ROOT = Path(os.environ.get("PROJECT_ROOT", Path(__file__).resolve().parents[2]))


@dataclass
class Settings:
    """Process-level settings from the environment (secrets, URLs)."""

    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", "postgresql://nimbus:nimbus@postgres:5432/agent"))
    qdrant_url: str = field(default_factory=lambda: os.environ.get("QDRANT_URL", "http://qdrant:6333"))
    domain_url: str = field(default_factory=lambda: os.environ.get("DOMAIN_API_URL", "http://domain-api:8081"))
    otlp_endpoint: str = field(default_factory=lambda: os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", ""))
    jaeger_query_url: str = field(default_factory=lambda: os.environ.get("JAEGER_QUERY_URL", "http://jaeger:16686"))
    llm_api_key: str = field(default_factory=lambda: os.environ.get("LLM_API_KEY", ""), repr=False)
    admin_token: str = field(default_factory=lambda: os.environ.get("ADMIN_TOKEN", ""), repr=False)
    auth_tokens_raw: str = field(default_factory=lambda: os.environ.get("AUTH_TOKENS", ""), repr=False)
    agent_config: str = field(default_factory=lambda: os.environ.get("AGENT_CONFIG", "baseline"))
    faults_enabled: bool = field(default_factory=lambda: os.environ.get("FAULTS_ENABLED", "0") == "1")
    collection_prefix: str = field(default_factory=lambda: os.environ.get("COLLECTION_PREFIX", ""))
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", ROOT / "data")))

    @cached_property
    def tokens(self) -> dict:
        out = {}
        for pair in self.auth_tokens_raw.split(","):
            if ":" in pair:
                user, token = pair.split(":", 1)
                out[token.strip()] = user.strip()
        return out


class AgentConfig:
    """Versioned agent configuration (configs/<name>.yaml + prompt file)."""

    def __init__(self, name: str, raw: dict, prompt_text: str, source_hash: str):
        self.name = name
        self.raw = raw
        self.prompt_text = prompt_text
        self.version = f"{name}@{source_hash[:10]}"

    @classmethod
    def load(cls, name: str, root: Path = ROOT) -> "AgentConfig":
        path = root / "configs" / f"{name}.yaml"
        text = path.read_text(encoding="utf-8")
        raw = yaml.safe_load(text)
        prompt_path = root / raw["prompt"]["system"]
        prompt_text = prompt_path.read_text(encoding="utf-8")
        digest = hashlib.sha256((text + "\n" + prompt_text).encode()).hexdigest()
        return cls(name, raw, prompt_text, digest)

    def __getitem__(self, key):
        return self.raw[key]

    @property
    def llm(self) -> dict:
        return self.raw["llm"]

    @property
    def limits(self) -> dict:
        return self.raw["limits"]

    @property
    def prompt_version(self) -> str:
        return self.raw["prompt"]["version"]

    @property
    def model(self) -> str:
        return os.environ.get(self.llm.get("model_env", "LLM_MODEL"), "")

    @property
    def base_url(self) -> str:
        return os.environ.get(self.llm.get("base_url_env", "LLM_BASE_URL"), "https://api.openai.com/v1")

    def manifest(self, tools_version: str, corpus_version: str) -> dict:
        """What produced a given result: stored with every request and eval run."""
        return {
            "config": self.version,
            "prompt_version": self.prompt_version,
            "model": self.model,
            "retrieval_mode": self.raw["retrieval"]["mode"],
            "index_version": self.raw["retrieval"]["index_version"],
            "tools_version": tools_version,
            "corpus_version": corpus_version,
            "code_version": os.environ.get("CODE_VERSION", "dev"),
        }


def load_pricing(root: Path = ROOT) -> dict:
    path = root / "configs" / "pricing.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def stable_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
