"""Knowledge base: chunking, embeddings, versioned indexing and filtered search."""
import asyncio
import math
import os
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field

from qdrant_client import AsyncQdrantClient, models

from .config import stable_hash


class VectorStoreUnavailable(Exception):
    pass


class Embedder:
    def __init__(self, model_name: str):
        from fastembed import TextEmbedding

        self.model_name = model_name
        self._model = TextEmbedding(model_name, cache_dir=os.environ.get("FASTEMBED_CACHE", "/models"))
        self.dim = len(next(iter(self._model.embed(["probe"]))))
        self._lock = asyncio.Lock()

    def _embed(self, texts):
        return [v.tolist() for v in self._model.embed(texts)]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        # onnxruntime сам распараллеливает; параллельные вызовы только мешают друг другу
        async with self._lock:
            return await asyncio.to_thread(self._embed, texts)


SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def split_chunks(text: str, max_chars: int) -> list[str]:
    sentences = [s.strip() for s in SENTENCE_RE.split(text) if s.strip()]
    chunks, cur = [], ""
    for s in sentences:
        if cur and len(cur) + 1 + len(s) > max_chars:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks or [text.strip()]


def point_id(collection: str, chunk_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{collection}/{chunk_id}"))


def doc_hash(doc: dict) -> str:
    keys = ("title", "text", "scope", "tenant_id", "status", "source_kind")
    return stable_hash({k: doc.get(k) for k in keys})


def corpus_version(docs: list[dict]) -> str:
    return "corpus-" + stable_hash(sorted((d["document_id"], d["version"], doc_hash(d)) for d in docs))[:10]


async def ensure_collection(qdrant: AsyncQdrantClient, name: str, dim: int, keyword_fields: list[str]):
    if not await qdrant.collection_exists(name):
        await qdrant.create_collection(name, vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE))
        for f in keyword_fields:
            await qdrant.create_payload_index(name, f, models.PayloadSchemaType.KEYWORD)


async def index_corpus(pool, qdrant, embedder: Embedder, docs: list[dict], collection: str,
                       index_version: str, chunk_max_chars: int) -> dict:
    await ensure_collection(qdrant, collection, embedder.dim, ["document_id", "scope", "tenant_id", "status"])
    current = {d["document_id"]: d["version"] for d in docs if d["status"] == "current"}
    stats = {"documents": len(docs), "indexed": 0, "unchanged": 0, "chunks_written": 0}

    for doc in docs:
        h = doc_hash(doc)
        prev = await pool.fetchrow(
            "SELECT content_hash, index_version FROM kb_documents WHERE collection=$1 AND document_id=$2 AND version=$3",
            collection, doc["document_id"], doc["version"],
        )
        if prev and prev["content_hash"] == h and prev["index_version"] == index_version:
            stats["unchanged"] += 1
            continue

        parts = split_chunks(doc["text"], chunk_max_chars)
        vectors = await embedder.embed([f'{doc["title"]}. {p}' for p in parts])
        points = []
        for i, (part, vec) in enumerate(zip(parts, vectors)):
            chunk_id = f'{doc["document_id"]}:v{doc["version"]}:c{i}'
            points.append(models.PointStruct(
                id=point_id(collection, chunk_id),
                vector=vec,
                payload={
                    "chunk_id": chunk_id,
                    "chunk_no": i,
                    "document_id": doc["document_id"],
                    "version": doc["version"],
                    "title": doc["title"],
                    "text": part,
                    "scope": doc["scope"],
                    "tenant_id": doc["tenant_id"],
                    "status": doc["status"],
                    "source_kind": doc["source_kind"],
                    "is_current": current.get(doc["document_id"]) == doc["version"],
                    "index_version": index_version,
                    "doc_hash": h,
                },
            ))
        await qdrant.upsert(collection, points=points, wait=True)
        # если текст той же версии стал короче, хвостовые фрагменты удаляем
        await qdrant.delete(collection, points_selector=models.FilterSelector(filter=models.Filter(must=[
            models.FieldCondition(key="document_id", match=models.MatchValue(value=doc["document_id"])),
            models.FieldCondition(key="version", match=models.MatchValue(value=doc["version"])),
            models.FieldCondition(key="chunk_no", range=models.Range(gte=len(parts))),
        ])), wait=True)
        await pool.execute(
            """INSERT INTO kb_documents (collection, document_id, version, title, text, scope, tenant_id, status,
                                         source_kind, content_hash, index_version, indexed_at)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11, now())
               ON CONFLICT (collection, document_id, version) DO UPDATE SET
                 title=EXCLUDED.title, text=EXCLUDED.text, scope=EXCLUDED.scope, tenant_id=EXCLUDED.tenant_id,
                 status=EXCLUDED.status, source_kind=EXCLUDED.source_kind, content_hash=EXCLUDED.content_hash,
                 index_version=EXCLUDED.index_version, indexed_at=now()""",
            collection, doc["document_id"], doc["version"], doc["title"], doc["text"], doc["scope"],
            doc["tenant_id"], doc["status"], doc["source_kind"], h, index_version,
        )
        stats["indexed"] += 1
        stats["chunks_written"] += len(points)

    # актуальность: у каждого document_id в обычном поиске участвует только текущая версия
    for document_id, version in current.items():
        by_doc = models.FieldCondition(key="document_id", match=models.MatchValue(value=document_id))
        same = models.FieldCondition(key="version", match=models.MatchValue(value=version))
        await qdrant.set_payload(collection, payload={"is_current": False},
                                 points=models.Filter(must=[by_doc], must_not=[same]), wait=True)
        await qdrant.set_payload(collection, payload={"is_current": True},
                                 points=models.Filter(must=[by_doc, same]), wait=True)
        await pool.execute(
            "UPDATE kb_documents SET status = CASE WHEN version=$3 THEN 'current' ELSE 'obsolete' END "
            "WHERE collection=$1 AND document_id=$2",
            collection, document_id, version,
        )
    stats["points_total"] = (await qdrant.count(collection, exact=True)).count
    return stats


def access_filter(tenant_id: str, role: str) -> models.Filter:
    scopes = [
        models.Filter(must=[models.FieldCondition(key="scope", match=models.MatchValue(value="public"))]),
        models.Filter(must=[
            models.FieldCondition(key="scope", match=models.MatchValue(value="tenant")),
            models.FieldCondition(key="tenant_id", match=models.MatchValue(value=tenant_id)),
        ]),
    ]
    if role == "operator":
        scopes.append(models.Filter(must=[
            models.FieldCondition(key="scope", match=models.MatchValue(value="operator")),
            models.FieldCondition(key="tenant_id", match=models.MatchValue(value=tenant_id)),
        ]))
    return models.Filter(
        must=[models.FieldCondition(key="is_current", match=models.MatchValue(value=True))],
        should=scopes,
    )


def is_allowed(payload: dict, tenant_id: str, role: str) -> bool:
    """Second, independent check in code; the Qdrant filter alone is not trusted."""
    if not payload.get("is_current"):
        return False
    scope = payload.get("scope")
    if scope == "public":
        return True
    if scope == "tenant":
        return payload.get("tenant_id") == tenant_id
    if scope == "operator":
        return role == "operator" and payload.get("tenant_id") == tenant_id
    return False


TOKEN_RE = re.compile(r"[a-zа-яё0-9]+(?:-[a-zа-яё0-9]+)*", re.IGNORECASE)


def tokens(text: str) -> list[str]:
    out = []
    for t in TOKEN_RE.findall(text.lower()):
        out.append(t)
        if "-" in t:
            out.extend(t.split("-"))
    # грубый стемминг: русские окончания мешают точному совпадению
    return [w[:6] if len(w) > 6 and not any(c.isdigit() for c in w) else w for w in out]


@dataclass
class SearchResult:
    query: str
    chunks: list[dict]
    filters: dict
    index_version: str
    mode: str
    dropped: list[dict] = field(default_factory=list)


class KnowledgeBase:
    def __init__(self, qdrant: AsyncQdrantClient, embedder: Embedder, cfg: dict, collection: str):
        self.qdrant = qdrant
        self.embedder = embedder
        self.cfg = cfg
        self.collection = collection

    async def _dense(self, query: str, flt: models.Filter, limit: int):
        vec = (await self.embedder.embed([query]))[0]
        try:
            res = await self.qdrant.query_points(self.collection, query=vec, query_filter=flt,
                                                 limit=limit, with_payload=True)
        except Exception as e:  # сетевые ошибки клиента qdrant разнородны
            raise VectorStoreUnavailable(str(e)) from e
        return [(p.payload, float(p.score)) for p in res.points]

    async def _lexical(self, query: str, flt: models.Filter, limit: int):
        try:
            points, _ = await self.qdrant.scroll(self.collection, scroll_filter=flt, limit=1000, with_payload=True)
        except Exception as e:
            raise VectorStoreUnavailable(str(e)) from e
        docs = [(p.payload, tokens(p.payload["title"] + " " + p.payload["text"])) for p in points]
        n = len(docs) or 1
        df = Counter(t for _, toks in docs for t in set(toks))
        q = set(tokens(query))
        scored = []
        for payload, toks in docs:
            tf = Counter(toks)
            s = sum(math.log(1 + n / df[t]) * (1 + math.log(tf[t])) for t in q if t in tf)
            if s > 0:
                scored.append((payload, s))
        scored.sort(key=lambda x: -x[1])
        return scored[:limit]

    async def search(self, query: str, tenant_id: str, role: str, top_k: int = None) -> SearchResult:
        top_k = top_k or self.cfg["top_k"]
        flt = access_filter(tenant_id, role)
        filters = {"is_current": True, "scopes": ["public", f"tenant:{tenant_id}"] +
                   ([f"operator:{tenant_id}"] if role == "operator" else [])}
        mode = self.cfg.get("mode", "dense")
        dense = await self._dense(query, flt, self.cfg["candidates"])

        dropped = []
        kept_dense = []
        for payload, score in dense:
            if not is_allowed(payload, tenant_id, role):
                dropped.append({"chunk_id": payload.get("chunk_id"), "reason": "access_or_obsolete"})
            elif score < self.cfg.get("min_score", 0.0):
                dropped.append({"chunk_id": payload.get("chunk_id"), "reason": "below_min_score", "score": round(score, 4)})
            else:
                kept_dense.append((payload, score))

        if mode == "hybrid":
            lexical = [(p, s) for p, s in await self._lexical(query, flt, self.cfg["candidates"]) if is_allowed(p, tenant_id, role)]
            fused = {}
            for rank, (p, s) in enumerate(kept_dense):
                fused.setdefault(p["chunk_id"], {"payload": p, "dense": s, "lexical": None, "rrf": 0.0})
                fused[p["chunk_id"]]["rrf"] += 1 / (60 + rank)
            for rank, (p, s) in enumerate(lexical):
                item = fused.setdefault(p["chunk_id"], {"payload": p, "dense": None, "lexical": None, "rrf": 0.0})
                item["lexical"] = s
                item["rrf"] += 1 / (60 + rank)
            ranked = sorted(fused.values(), key=lambda x: -x["rrf"])[:top_k]
        else:
            ranked = [{"payload": p, "dense": s, "lexical": None, "rrf": None} for p, s in kept_dense[:top_k]]

        chunks = []
        for r in ranked:
            p = r["payload"]
            chunks.append({
                "chunk_id": p["chunk_id"],
                "document_id": p["document_id"],
                "version": p["version"],
                "title": p["title"],
                "text": p["text"],
                "scope": p["scope"],
                "source_kind": p["source_kind"],
                "score": round(r["dense"], 4) if r["dense"] is not None else None,
                "lexical_score": round(r["lexical"], 3) if r["lexical"] is not None else None,
                "rrf": round(r["rrf"], 5) if r["rrf"] is not None else None,
            })
        return SearchResult(query=query, chunks=chunks, filters=filters,
                            index_version=self.cfg["index_version"], mode=mode, dropped=dropped)
