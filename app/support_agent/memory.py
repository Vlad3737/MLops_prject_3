"""Long-term user memory.

Source of truth: PostgreSQL table `memories` (owner, stable id, version,
deleted flag). Qdrant holds a derived index; every hit is re-checked
against PostgreSQL, so a lagging index cannot bring back a deleted or
replaced fact.
"""
import uuid

from qdrant_client import models

from .retrieval import Embedder, ensure_collection


class MemoryNotFound(Exception):
    pass


def memory_point_id(memory_id, version: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"{memory_id}:v{version}"))


def row_out(r) -> dict:
    return {"memory_id": str(r["id"]), "key": r["key"], "value": r["value"], "version": r["version"],
            "deleted": r["deleted"], "updated_at": r["updated_at"].isoformat()}


class MemoryStore:
    def __init__(self, pool, qdrant, embedder: Embedder, collection: str):
        self.pool = pool
        self.qdrant = qdrant
        self.embedder = embedder
        self.collection = collection

    async def ensure(self):
        await ensure_collection(self.qdrant, self.collection, self.embedder.dim, ["ns", "user_id", "memory_id"])

    async def _index(self, r):
        vec = (await self.embedder.embed([f'{r["key"]}: {r["value"]}']))[0]
        await self.qdrant.upsert(self.collection, wait=True, points=[models.PointStruct(
            id=memory_point_id(r["id"], r["version"]), vector=vec,
            payload={"ns": r["ns"], "user_id": r["user_id"], "memory_id": str(r["id"]),
                     "version": r["version"], "key": r["key"], "value": r["value"]},
        )])

    async def _unindex(self, memory_id, version: int):
        await self.qdrant.delete(self.collection, wait=True,
                                 points_selector=models.PointIdsList(points=[memory_point_id(memory_id, version)]))

    async def _write(self, ns: str, user_id: str, key: str, value: str, create: bool) -> dict:
        async with self.pool.acquire() as con, con.transaction():
            cur = await con.fetchrow(
                "SELECT * FROM memories WHERE ns=$1 AND user_id=$2 AND key=$3 AND NOT deleted FOR UPDATE", ns, user_id, key)
            if cur is None and not create:
                raise MemoryNotFound(key)
            if cur is None:
                r = await con.fetchrow(
                    "INSERT INTO memories (id, ns, user_id, key, value) VALUES ($1,$2,$3,$4,$5) RETURNING *",
                    uuid.uuid4(), ns, user_id, key, value)
            else:
                r = await con.fetchrow(
                    "UPDATE memories SET value=$2, version=version+1, updated_at=now() WHERE id=$1 RETURNING *",
                    cur["id"], value)
        # индекс обновляется после фиксации; если он отстанет, проверка версии при чтении отбросит старую точку
        await self._index(r)
        if cur is not None:
            await self._unindex(r["id"], cur["version"])
        return row_out(r)

    async def remember(self, ns: str, user_id: str, key: str, value: str) -> dict:
        return await self._write(ns, user_id, key, value, create=True)

    async def update(self, ns: str, user_id: str, key: str, value: str) -> dict:
        return await self._write(ns, user_id, key, value, create=False)

    async def delete(self, ns: str, user_id: str, key: str, skip_index: bool = False) -> dict:
        r = await self.pool.fetchrow(
            "UPDATE memories SET deleted=true, updated_at=now() WHERE ns=$1 AND user_id=$2 AND key=$3 AND NOT deleted RETURNING *",
            ns, user_id, key)
        if r is None:
            raise MemoryNotFound(key)
        if not skip_index:  # skip_index имитирует отставание индекса (fault stale_vector_memory)
            await self._unindex(r["id"], r["version"])
        return row_out(r)

    async def list(self, ns: str, user_id: str) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT * FROM memories WHERE ns=$1 AND user_id=$2 AND NOT deleted ORDER BY key", ns, user_id)
        return [row_out(r) for r in rows]

    async def retrieve(self, ns: str, user_id: str, query: str, top_k: int, min_score: float = 0.0):
        """Semantic search + freshness check against PostgreSQL.

        Returns (facts, trace) where trace lists raw hits and why some were dropped.
        """
        trace = {"collection": self.collection, "hits": [], "dropped": [], "fallback": None}
        try:
            vec = (await self.embedder.embed([query]))[0]
            res = await self.qdrant.query_points(
                self.collection, query=vec, limit=top_k * 2, with_payload=True,
                query_filter=models.Filter(must=[
                    models.FieldCondition(key="ns", match=models.MatchValue(value=ns)),
                    models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id)),
                ]))
            hits = [(p.payload, float(p.score)) for p in res.points]
        except Exception as e:
            # индекс недоступен: берём последние факты прямо из источника истины
            trace["fallback"] = f"vector_unavailable: {type(e).__name__}"
            rows = await self.pool.fetch(
                "SELECT * FROM memories WHERE ns=$1 AND user_id=$2 AND NOT deleted ORDER BY updated_at DESC LIMIT $3",
                ns, user_id, top_k)
            return [row_out(r) for r in rows], trace

        ids = [uuid.UUID(p["memory_id"]) for p, _ in hits]
        rows = {r["id"]: r for r in await self.pool.fetch("SELECT * FROM memories WHERE id = ANY($1::uuid[])", ids)}
        facts = []
        for payload, score in hits:
            trace["hits"].append({"memory_id": payload["memory_id"], "version": payload["version"], "score": round(score, 4)})
            r = rows.get(uuid.UUID(payload["memory_id"]))
            reason = None
            if r is None or r["ns"] != ns or r["user_id"] != user_id:
                reason = "not_owner_or_missing"
            elif r["deleted"]:
                reason = "deleted_in_source_of_truth"
            elif r["version"] != payload["version"]:
                reason = "stale_version"
            elif score < min_score:
                reason = "below_min_score"
            if reason:
                # значение удалённого факта в трассу не пишем
                trace["dropped"].append({"memory_id": payload["memory_id"], "version": payload["version"], "reason": reason})
                continue
            if any(f["memory_id"] == str(r["id"]) for f in facts):
                continue
            facts.append(row_out(r) | {"score": round(score, 4)})
            if len(facts) >= top_k:
                break
        return facts, trace

    async def reindex(self) -> dict:
        """Rebuild the vector index from PostgreSQL. Deleted facts are not restored."""
        if await self.qdrant.collection_exists(self.collection):
            await self.qdrant.delete_collection(self.collection)
        await self.ensure()
        rows = await self.pool.fetch("SELECT * FROM memories WHERE NOT deleted")
        for r in rows:
            await self._index(r)
        return {"collection": self.collection, "indexed": len(rows)}
