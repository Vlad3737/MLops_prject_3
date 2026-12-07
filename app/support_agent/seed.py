"""`make seed`: load supplied data. Safe to run repeatedly.

- knowledge.jsonl -> kb_documents (PostgreSQL) + chunks in Qdrant; unchanged
  versions are skipped, point ids are deterministic, so no duplicates;
- service_state.json -> domain API (`/admin/seed`, ON CONFLICT DO NOTHING:
  tickets created later are kept).
"""
import argparse
import asyncio
import json
from pathlib import Path

import httpx


def read_knowledge(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


async def seed_knowledge(settings, cfg, knowledge_path: Path, collection: str = None) -> dict:
    from qdrant_client import AsyncQdrantClient

    from .db import connect
    from .retrieval import Embedder, corpus_version, index_corpus

    docs = read_knowledge(knowledge_path)
    rcfg = cfg["retrieval"]
    pool = await connect(settings.database_url)
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, timeout=30)
    try:
        embedder = Embedder(rcfg["embedding_model"])
        stats = await index_corpus(pool, qdrant, embedder, docs, collection or settings.collection_prefix + rcfg["collection"],
                                   rcfg["index_version"], rcfg["chunk_max_chars"])
        stats["corpus_version"] = corpus_version(docs)
        return stats
    finally:
        await qdrant.close()
        await pool.close()


def seed_domain(settings) -> dict:
    r = httpx.post(f"{settings.domain_url}/admin/seed", headers={"Authorization": f"Bearer {settings.admin_token}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def main():
    from .config import AgentConfig, Settings

    ap = argparse.ArgumentParser()
    ap.add_argument("--knowledge", default=None, help="path to knowledge.jsonl (default: data/knowledge.jsonl)")
    ap.add_argument("--collection", default=None, help="Qdrant collection (default: from config)")
    ap.add_argument("--skip-domain", action="store_true")
    args = ap.parse_args()

    settings = Settings()
    cfg = AgentConfig.load(settings.agent_config)
    path = Path(args.knowledge) if args.knowledge else settings.data_dir / "knowledge.jsonl"
    kb = asyncio.run(seed_knowledge(settings, cfg, path, args.collection))
    print("knowledge:", json.dumps(kb, ensure_ascii=False))
    if not args.skip_domain:
        print("domain:", json.dumps(seed_domain(settings), ensure_ascii=False))


if __name__ == "__main__":
    main()
