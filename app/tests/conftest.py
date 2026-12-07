import asyncio
import json
import os
import socket
import threading
import time
import uuid

import httpx
import pytest
import uvicorn

from support_agent.config import AgentConfig, Settings

from . import fake_llm


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ServerThread:
    def __init__(self, app, port: int):
        self.port = port
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(300):
            if self.server.started:
                return self
            time.sleep(0.1)
        raise RuntimeError("server did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


def services_available() -> bool:
    try:
        return httpx.get(os.environ.get("DOMAIN_API_URL", "") + "/health", timeout=2).status_code == 200
    except (httpx.HTTPError, ValueError):
        return False


def pytest_collection_modifyitems(config, items):
    if services_available():
        return
    skip = pytest.mark.skip(reason="docker compose services are not available")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def fake():
    srv = ServerThread(fake_llm.app, free_port()).start()
    os.environ["LLM_BASE_URL"] = f"http://127.0.0.1:{srv.port}/v1"
    os.environ["LLM_MODEL"] = "fake-model"
    yield fake_llm.fake
    srv.stop()


@pytest.fixture(scope="session")
def test_cfg():
    cfg = AgentConfig.load("baseline")
    # короткие таймауты, чтобы тесты сбоев шли секунды, а не минуты
    cfg.raw["llm"].update({"call_timeout_s": 2, "read_timeout_s": 2, "backoff_base_s": 0.05, "backoff_max_s": 0.2})
    cfg.raw["limits"].update({"request_deadline_s": 15})
    return cfg


@pytest.fixture(scope="session")
def server(fake, test_cfg):
    from support_agent.main import create_app, deps
    from support_agent.seed import seed_knowledge

    settings = Settings()
    stats = asyncio.run(seed_knowledge(settings, test_cfg, settings.data_dir / "knowledge.jsonl"))
    assert stats["documents"] == 27
    srv = ServerThread(create_app(settings, test_cfg), free_port()).start()
    deps.pricing.setdefault("models", {})["fake-model"] = {"input_per_1m": 1.0, "output_per_1m": 2.0}
    yield {"url": f"http://127.0.0.1:{srv.port}", "deps": deps, "settings": settings}
    srv.stop()


@pytest.fixture()
def api(server, fake):
    fake.reset()
    return Api(server["url"], server["settings"])


@pytest.fixture()
def ns(api):
    name = f"t-{uuid.uuid4().hex[:10]}"
    r = httpx.post(f'{os.environ["DOMAIN_API_URL"]}/admin/namespaces/{name}/reset',
                   headers={"Authorization": f'Bearer {os.environ["ADMIN_TOKEN"]}'}, json={})
    assert r.status_code == 200
    return name


class Api:
    def __init__(self, url: str, settings: Settings):
        self.url = url
        self.tokens = {u: t for t, u in settings.tokens.items()}
        self.admin = settings.admin_token
        self.http = httpx.Client(base_url=url, timeout=30)

    def h(self, user, ns, fault=None):
        h = {"Authorization": f"Bearer {self.tokens[user]}", "X-Namespace": ns}
        if fault:
            h["X-Fault"] = fault
        return h

    def call(self, method, path, user, ns, fault=None, **kw):
        return self.http.request(method, path, headers=self.h(user, ns, fault), **kw)

    def admin_get(self, path):
        return self.http.get(path, headers={"Authorization": f"Bearer {self.admin}"}).json()

    def conversation(self, user, ns) -> str:
        return self.call("POST", "/v1/conversations", user, ns).json()["conversation_id"]

    def chat(self, user, ns, conv, text, idempotency_key=None, max_events=None, fault=None):
        body = {"text": text}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        out = {"events": [], "answer": "", "status": None, "body": None}
        with self.http.stream("POST", f"/v1/conversations/{conv}/messages", json=body,
                              headers=self.h(user, ns, fault)) as r:
            out["status"] = r.status_code
            if r.status_code != 200:
                r.read()
                out["body"] = r.json()
                return out
            event = None
            for line in r.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:])
                    out["events"].append((event, data))
                    if event == "delta":
                        out["answer"] += data["text"]
                    elif event == "answer_reset":
                        out["answer"] = out["answer"][:len(out["answer"]) - data["discard_chars"]]
                    if event == "done" or (max_events and len(out["events"]) >= max_events):
                        break
        out["types"] = [e for e, _ in out["events"]]
        out["done"] = next((d for e, d in out["events"] if e == "done"), None)
        out["meta"] = next((d for e, d in out["events"] if e == "meta"), None)
        return out

    def wait_state(self, request_id, states=("completed", "cancelled", "failed", "limit_reached"), timeout=10):
        for _ in range(int(timeout * 10)):
            r = self.admin_get(f"/admin/requests/{request_id}")
            if r["request"]["state"] in states:
                return r
            time.sleep(0.1)
        raise AssertionError(f"request {request_id} stuck: {r['request']['state']}")

    def tickets(self, ns):
        r = httpx.get(f'{os.environ["DOMAIN_API_URL"]}/admin/namespaces/{ns}/tickets',
                      headers={"Authorization": f'Bearer {os.environ["ADMIN_TOKEN"]}'})
        return r.json()["tickets"]
