"""Document update experiment on a COPY of the corpus in a separate collection.

    docker compose exec app python -m support_agent.update_demo

The original data/knowledge.jsonl and the main collection are not touched, so
the baseline/candidate comparison corpus stays fixed.
"""
import asyncio
import json
import tempfile
from pathlib import Path

from qdrant_client import AsyncQdrantClient

from .config import AgentConfig, Settings
from .retrieval import Embedder, KnowledgeBase
from .seed import read_knowledge, seed_knowledge

COLLECTION = "demo_update_kb"
DOC = "linux_client"
QUERY = "Есть ли официальный настольный клиент NimbusDesk для Linux?"
NEW_TEXT = ("В Linux доступен веб-интерфейс NimbusDesk и официальный AppImage-клиент (бета, версия 0.9). "
            "Для API-примеров можно использовать curl. Запуск от root и отключение проверки TLS не требуются.")


async def search(settings, cfg, embedder):
    kb = KnowledgeBase(AsyncQdrantClient(url=settings.qdrant_url), embedder, cfg["retrieval"], COLLECTION)
    res = await kb.search(QUERY, "aurora", "user", top_k=3)
    return [(c["document_id"], c["version"], c["text"][:90]) for c in res.chunks]


async def main():
    settings = Settings()
    cfg = AgentConfig.load(settings.agent_config)
    docs = read_knowledge(settings.data_dir / "knowledge.jsonl")
    embedder = Embedder(cfg["retrieval"]["embedding_model"])
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "knowledge_copy.jsonl"
        path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in docs) + "\n", encoding="utf-8")
        print("1) индексируем копию корпуса:", await seed_knowledge(settings, cfg, path, COLLECTION))
        print("   поиск:", await search(settings, cfg, embedder))
        print("2) повторная индексация той же версии:", await seed_knowledge(settings, cfg, path, COLLECTION))

        updated = []
        for x in docs:
            if x["document_id"] == DOC:
                updated.append(x | {"status": "obsolete"})
                updated.append(x | {"version": x["version"] + 1, "status": "current", "text": NEW_TEXT})
            else:
                updated.append(x)
        path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in updated) + "\n", encoding="utf-8")
        print(f"3) {DOC}: v1 -> obsolete, добавлена v2:", await seed_knowledge(settings, cfg, path, COLLECTION))
        hits = await search(settings, cfg, embedder)
        print("   поиск:", hits)
        versions = {v for doc_id, v, _ in hits if doc_id == DOC}
        print("   результат:", "OK — в выдаче только v2" if versions == {2} else f"ОШИБКА: версии {versions}")


if __name__ == "__main__":
    asyncio.run(main())
