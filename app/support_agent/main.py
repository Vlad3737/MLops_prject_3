import asyncio
import json
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from qdrant_client import AsyncQdrantClient

from . import telemetry
from .agent import Agent, Run, StopRequest, now
from .config import AgentConfig, Settings, load_pricing, stable_hash
from .domain_client import DomainClient, DomainError
from .llm import LLMClient
from .memory import MemoryNotFound, MemoryStore
from .proposals import ConfirmError, Proposals
from .retrieval import Embedder, KnowledgeBase, corpus_version
from .seed import read_knowledge
from .tools import ToolContext, ToolExecutor, tools_version

NS_HEADER_RE = r"^[a-zA-Z0-9_.-]{1,80}$"


class Deps:
    """Everything the request handlers need; built once per process."""

    async def start(self, settings: Settings, cfg: AgentConfig, llm_transport=None):
        self.settings = settings
        self.cfg = cfg
        from .db import connect

        self.pool = await connect(settings.database_url)
        self.qdrant = AsyncQdrantClient(url=settings.qdrant_url, timeout=5)
        self.embedder = Embedder(cfg["retrieval"]["embedding_model"])
        prefix = settings.collection_prefix
        self.kb = KnowledgeBase(self.qdrant, self.embedder, cfg["retrieval"], prefix + cfg["retrieval"]["collection"])
        self.memory = MemoryStore(self.pool, self.qdrant, self.embedder, prefix + cfg["memory"]["collection"])
        try:
            await self.memory.ensure()
        except Exception:
            pass  # qdrant может подняться позже; health это покажет
        t = cfg["tools"]
        self.domain = DomainClient(settings.domain_url, t["domain_timeout_s"], t["domain_read_retries"], t["domain_write_retries"])
        self.proposals = Proposals(self.pool, self.domain)
        self.executor = ToolExecutor(self.kb, self.domain, self.proposals)
        self.llm = LLMClient(cfg.base_url, settings.llm_api_key, cfg.llm, cfg.model)
        if llm_transport is not None:
            self.llm.http = httpx.AsyncClient(transport=llm_transport, timeout=self.llm.http.timeout)
        self.pricing = load_pricing()
        self.agent = Agent(self.pool, cfg, self.llm, self.executor, self.memory, self.pricing,
                           asyncio.Semaphore(cfg.limits["llm_concurrency"]))
        self.runs: dict[str, Run] = {}
        self.identity_cache: dict = {}
        self.manifest = cfg.manifest(tools_version(), corpus_version(read_knowledge(settings.data_dir / "knowledge.jsonl")))
        # запросы, оборванные прошлым перезапуском, не должны висеть в состоянии running
        await self.pool.execute(
            "UPDATE requests SET state='failed', error_code='interrupted_by_restart', finished_at=now() WHERE state='running'")
        await self.pool.execute("UPDATE conversations SET active_request_id=NULL, lock_until=NULL WHERE active_request_id IS NOT NULL")

    async def stop(self):
        for run in list(self.runs.values()):
            if run.task and not run.task.done():
                run.cancel_reason = "shutdown"
                run.task.cancel()
        await self.llm.close()
        await self.domain.close()
        await self.qdrant.close()
        await self.pool.close()


deps = Deps()


def create_app(settings: Settings = None, cfg: AgentConfig = None, llm_transport=None) -> FastAPI:
    settings = settings or Settings()
    cfg = cfg or AgentConfig.load(settings.agent_config)

    @asynccontextmanager
    async def lifespan(app):
        telemetry.setup(settings.otlp_endpoint)
        await deps.start(settings, cfg, llm_transport)
        yield
        await deps.stop()

    app = FastAPI(title="NimbusDesk support agent", version="1.0.0", lifespan=lifespan)
    register(app)
    return app


def err(status: int, code: str, message: str, headers: dict = None, **extra):
    raise HTTPException(status_code=status, detail={"code": code, "message": message, **extra}, headers=headers)


async def identity(authorization: str = Header(default=""), x_namespace: str = Header(default="default"),
                   x_fault: Optional[str] = Header(default=None)) -> ToolContext:
    token = authorization.removeprefix("Bearer ").strip()
    user_id = deps.settings.tokens.get(token)
    if not token or user_id is None:
        err(401, "unauthorized", "unknown or missing token")
    if not re.match(NS_HEADER_RE, x_namespace):
        err(400, "bad_namespace", "invalid X-Namespace")
    key = (x_namespace, user_id)
    who = deps.identity_cache.get(key)
    if who is None:
        try:
            who = await deps.domain.get("/api/v1/me", token, x_namespace)
        except DomainError as e:
            err(503 if e.status >= 500 else 403, "identity_unavailable", e.code)
        deps.identity_cache[key] = who
    fault = x_fault if deps.settings.faults_enabled else None
    return ToolContext(ns=x_namespace, user_id=user_id, tenant_id=who["tenant_id"], role=who["role"], token=token, fault=fault)


def admin(authorization: str = Header(default="")):
    if not deps.settings.admin_token or authorization.removeprefix("Bearer ").strip() != deps.settings.admin_token:
        err(401, "unauthorized", "admin token required")


def sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n".encode()


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=200)


class MemoryIn(BaseModel):
    key: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_.-]+$")
    value: str = Field(min_length=1, max_length=1000)


class MemoryValue(BaseModel):
    value: str = Field(min_length=1, max_length=1000)


class ConfirmIn(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=200)
    content_hash: str = Field(min_length=10, max_length=128)


class SearchIn(BaseModel):
    query: str
    user_id: str
    ns: str = "default"
    top_k: Optional[int] = None


async def own_conversation(ctx: ToolContext, conversation_id: str):
    try:
        cid = uuid.UUID(conversation_id)
    except ValueError:
        err(404, "conversation_not_found", "conversation not found")
    row = await deps.pool.fetchrow("SELECT * FROM conversations WHERE id=$1", cid)
    if row is None or row["ns"] != ctx.ns or row["user_id"] != ctx.user_id:
        err(404, "conversation_not_found", "conversation not found")
    return row


async def finish(run: Run, state: str, reason: str = None, error_code: str = None, detail: str = None):
    st = run.stats
    cost = st["cost_usd"] if st["cost_known"] else None
    notes = "; ".join(sorted(st["cost_notes"])) or None
    async with deps.pool.acquire() as con, con.transaction():
        await con.execute(
            """UPDATE requests SET state=$2, stop_reason=$3, error_code=$4, error_detail=$5, finished_at=now(),
                   partial_text=$6, final_text=$7, llm_calls=$8, llm_retries=$9, tool_calls=$10, input_tokens=$11,
                   output_tokens=$12, cost_usd=$13, cost_note=$14, sources=$15
               WHERE id=$1""",
            uuid.UUID(run.id), state, reason, error_code, detail,
            run.answer if state != "completed" else "", run.answer if state == "completed" else None,
            st["llm_calls"], st["llm_retries"], st["tool_calls"], st["input_tokens"], st["output_tokens"],
            cost, notes, run.sources)
        if state == "completed":
            await con.execute("INSERT INTO messages (conversation_id, role, content, request_id) VALUES ($1,'assistant',$2,$3)",
                              uuid.UUID(run.ctx.conversation_id), run.answer, uuid.UUID(run.id))
        await con.execute("UPDATE conversations SET active_request_id=NULL, lock_until=NULL WHERE id=$1 AND active_request_id=$2",
                          uuid.UUID(run.ctx.conversation_id), uuid.UUID(run.id))


async def run_agent(run: Run, text: str):
    state, reason, code, detail = "completed", None, None, None
    with telemetry.tracer().start_as_current_span("chat.request") as span:
        span.set_attributes({"request.id": run.id, "conversation.id": run.ctx.conversation_id, "ns": run.ctx.ns,
                             "user.id": run.ctx.user_id, "tenant.id": run.ctx.tenant_id,
                             "config.version": deps.cfg.version, "prompt.version": deps.cfg.prompt_version})
        try:
            await deps.pool.execute("UPDATE requests SET trace_id=$2 WHERE id=$1", uuid.UUID(run.id),
                                    telemetry.current_trace_id())
            try:
                await asyncio.wait_for(deps.agent.run(run, text), timeout=max(run.remaining(), 0.1))
            except asyncio.TimeoutError:
                raise StopRequest("limit_reached", "deadline", "Запрос остановлен: истёк общий срок выполнения.")
            run.sources = deps.agent.citations(run)
            await run.emit("sources", run.sources)
        except StopRequest as e:
            state, reason, detail = e.state, e.reason, e.message
            code = e.reason if e.state == "failed" else None
            await run.emit("error" if e.state == "failed" else "limit", {"reason": e.reason, "message": e.message})
        except asyncio.CancelledError:
            state, reason = "cancelled", run.cancel_reason or "cancelled"
        except Exception as e:  # неожиданная ошибка не должна оставить запрос в running
            state, reason, code, detail = "failed", "internal_error", "internal_error", f"{type(e).__name__}: {e}"[:500]
            await run.emit("error", {"reason": "internal_error", "message": "Внутренняя ошибка сервиса."})
        span.set_attributes({"request.state": state, "request.stop_reason": reason or "",
                             "request.llm_calls": run.stats["llm_calls"], "request.tool_calls": run.stats["tool_calls"],
                             "request.input_tokens": run.stats["input_tokens"],
                             "request.output_tokens": run.stats["output_tokens"],
                             "request.cost_usd": run.stats["cost_usd"] if run.stats["cost_known"] else -1})
        with telemetry.tracer().start_as_current_span("persist.result"):
            await asyncio.shield(finish(run, state, reason, code, detail))
    deps.runs.pop(run.id, None)
    await run.queue.put(("done", {"request_id": run.id, "state": state, "stop_reason": reason,
                                  "usage": {k: run.stats[k] for k in ("llm_calls", "llm_retries", "tool_calls",
                                                                      "input_tokens", "output_tokens")},
                                  "cost_usd": round(run.stats["cost_usd"], 6) if run.stats["cost_known"] else None}))


def register(app: FastAPI):
    @app.get("/livez")
    async def livez():
        # для healthcheck контейнера: процесс жив и принимает запросы
        return {"status": "alive", "config": deps.cfg.version}

    @app.get("/health")
    async def health():
        checks = {}

        async def check(name, coro):
            t0 = time.perf_counter()
            try:
                await asyncio.wait_for(coro, 3)
                checks[name] = {"ok": True, "ms": round((time.perf_counter() - t0) * 1000)}
            except Exception as e:
                checks[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}

        async def domain_ok():
            r = await deps.domain.http.get("/health")
            r.raise_for_status()

        async def qdrant_ok():
            await deps.qdrant.get_collections()

        await check("postgres", deps.pool.fetchval("SELECT 1"))
        await check("qdrant", qdrant_ok())
        await check("domain_api", domain_ok())
        kb = await deps.pool.fetchval("SELECT count(*) FROM kb_documents WHERE collection=$1", deps.kb.collection)
        checks["knowledge_index"] = {"ok": kb > 0, "documents": kb}
        required_ok = all(c["ok"] for c in checks.values())
        llm = await deps.llm.health()
        return JSONResponse({"status": "ok" if required_ok else "degraded", "required": checks, "llm": llm,
                             "manifest": deps.manifest, "active_requests": len(deps.runs)},
                            status_code=200 if required_ok else 503)

    @app.post("/v1/conversations")
    async def create_conversation(ctx: ToolContext = Depends(identity)):
        cid = uuid.uuid4()
        await deps.pool.execute("INSERT INTO conversations (id, ns, user_id, tenant_id) VALUES ($1,$2,$3,$4)",
                                cid, ctx.ns, ctx.user_id, ctx.tenant_id)
        return {"conversation_id": str(cid)}

    @app.get("/v1/conversations")
    async def list_conversations(ctx: ToolContext = Depends(identity)):
        rows = await deps.pool.fetch("SELECT id, created_at FROM conversations WHERE ns=$1 AND user_id=$2 ORDER BY created_at",
                                     ctx.ns, ctx.user_id)
        return {"conversations": [{"conversation_id": str(r["id"]), "created_at": r["created_at"].isoformat()} for r in rows]}

    @app.get("/v1/conversations/{conversation_id}/messages")
    async def list_messages(conversation_id: str, ctx: ToolContext = Depends(identity)):
        await own_conversation(ctx, conversation_id)
        rows = await deps.pool.fetch("SELECT role, content, request_id, created_at FROM messages WHERE conversation_id=$1 ORDER BY id",
                                     uuid.UUID(conversation_id))
        return {"messages": [{"role": r["role"], "content": r["content"], "request_id": str(r["request_id"]) if r["request_id"] else None,
                              "created_at": r["created_at"].isoformat()} for r in rows]}

    @app.post("/v1/conversations/{conversation_id}/messages")
    async def post_message(conversation_id: str, body: MessageIn, request: Request, ctx: ToolContext = Depends(identity)):
        conv = await own_conversation(ctx, conversation_id)
        if len(deps.runs) >= deps.cfg.limits["max_active_requests"]:
            err(503, "overloaded", "too many active requests", headers={"Retry-After": "2"})
        msg_hash = stable_hash(body.text)
        request_id = uuid.uuid4()
        previous = None

        async with deps.pool.acquire() as con, con.transaction():
            if body.idempotency_key:
                idem = await con.fetchrow(
                    "SELECT * FROM chat_idempotency WHERE ns=$1 AND user_id=$2 AND conversation_id=$3 AND key=$4 FOR UPDATE",
                    ctx.ns, ctx.user_id, conv["id"], body.idempotency_key)
                if idem is not None:
                    if idem["message_hash"] != msg_hash:
                        err(422, "idempotency_key_reused", "idempotency_key was used with a different message")
                    prev = await con.fetchrow("SELECT * FROM requests WHERE id=$1", idem["latest_request_id"])
                    if prev["state"] == "running":
                        err(409, "request_in_progress", "the same request is still running", request_id=str(prev["id"]))
                    if prev["state"] == "completed":
                        return replay(prev)
                    previous = prev  # прошлая попытка не завершилась: генерируем заново, без склейки
            lock = await con.fetchval(
                "UPDATE conversations SET active_request_id=$2, lock_until=now() + make_interval(secs => $3) "
                "WHERE id=$1 AND (active_request_id IS NULL OR lock_until < now()) RETURNING id",
                conv["id"], request_id, float(deps.cfg.limits["request_deadline_s"] + 30))
            if lock is None:
                err(409, "conversation_busy", "another request in this conversation is in progress")
            await con.execute(
                "INSERT INTO requests (id, ns, user_id, conversation_id, idempotency_key, message_hash, state, manifest) "
                "VALUES ($1,$2,$3,$4,$5,$6,'running',$7)",
                request_id, ctx.ns, ctx.user_id, conv["id"], body.idempotency_key, msg_hash, deps.manifest)
            if body.idempotency_key:
                await con.execute(
                    "INSERT INTO chat_idempotency (ns, user_id, conversation_id, key, message_hash, latest_request_id) "
                    "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (ns, user_id, conversation_id, key) "
                    "DO UPDATE SET latest_request_id=EXCLUDED.latest_request_id, attempts=chat_idempotency.attempts+1",
                    ctx.ns, ctx.user_id, conv["id"], body.idempotency_key, msg_hash, request_id)
            if previous is None:
                await con.execute("INSERT INTO messages (conversation_id, role, content, request_id) VALUES ($1,'user',$2,$3)",
                                  conv["id"], body.text, request_id)
                # предложение действует до следующего сообщения пользователя: изменение диалога = новое подтверждение
                await con.execute("UPDATE proposals SET status='superseded', updated_at=now() "
                                  "WHERE conversation_id=$1 AND status='pending'", conv["id"])

        ctx.conversation_id = str(conv["id"])
        ctx.request_id = str(request_id)
        run = Run(str(request_id), ctx, deps.cfg.limits["request_deadline_s"])
        deps.runs[run.id] = run
        meta = {"request_id": run.id, "conversation_id": ctx.conversation_id, "config_version": deps.cfg.version,
                "replay": False, "previous_request_id": str(previous["id"]) if previous else None}
        run.task = asyncio.create_task(run_agent(run, body.text))

        async def stream():
            yield sse("meta", meta)
            try:
                while True:
                    event, data = await run.queue.get()
                    yield sse(event, data)
                    if event == "done":
                        break
            finally:
                # обрыв соединения клиентом: останавливаем цикл агента, а не оставляем его работать
                if not run.task.done():
                    run.cancel_reason = "client_disconnected"
                    run.task.cancel()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Request-Id": run.id})

    def replay(prev):
        async def stream():
            yield sse("meta", {"request_id": str(prev["id"]), "conversation_id": str(prev["conversation_id"]),
                               "config_version": prev["manifest"]["config"], "replay": True})
            yield sse("delta", {"text": prev["final_text"]})
            yield sse("sources", prev["sources"])
            yield sse("done", {"request_id": str(prev["id"]), "state": "completed", "replay": True})

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/v1/requests/{request_id}")
    async def get_request(request_id: str, ctx: ToolContext = Depends(identity)):
        r = await deps.pool.fetchrow("SELECT * FROM requests WHERE id=$1 AND ns=$2 AND user_id=$3", uuid.UUID(request_id), ctx.ns, ctx.user_id)
        if r is None:
            err(404, "request_not_found", "request not found")
        return request_out(r)

    @app.post("/v1/requests/{request_id}/cancel")
    async def cancel_request(request_id: str, ctx: ToolContext = Depends(identity)):
        run = deps.runs.get(request_id)
        if run is None or run.ctx.user_id != ctx.user_id or run.ctx.ns != ctx.ns:
            err(404, "request_not_running", "request is not running")
        run.cancel_reason = "cancelled_by_user"
        run.task.cancel()
        return {"request_id": request_id, "state": "cancelling"}

    # -------------------------------------------------------------- memory

    @app.get("/v1/memory")
    async def list_memory(query: Optional[str] = None, ctx: ToolContext = Depends(identity)):
        if query:
            facts, trace = await deps.memory.retrieve(ctx.ns, ctx.user_id, query, deps.cfg["memory"]["top_k"])
            return {"facts": facts, "trace": trace}
        return {"facts": await deps.memory.list(ctx.ns, ctx.user_id)}

    @app.post("/v1/memory")
    async def remember(body: MemoryIn, ctx: ToolContext = Depends(identity)):
        return await deps.memory.remember(ctx.ns, ctx.user_id, body.key, body.value)

    @app.put("/v1/memory/{key}")
    async def update_memory(key: str, body: MemoryValue, ctx: ToolContext = Depends(identity)):
        try:
            return await deps.memory.update(ctx.ns, ctx.user_id, key, body.value)
        except MemoryNotFound:
            err(404, "memory_not_found", "no active fact with this key")

    @app.delete("/v1/memory/{key}")
    async def delete_memory(key: str, ctx: ToolContext = Depends(identity)):
        try:
            return await deps.memory.delete(ctx.ns, ctx.user_id, key, skip_index=ctx.fault == "stale_vector_memory")
        except MemoryNotFound:
            err(404, "memory_not_found", "no active fact with this key")

    # -------------------------------------------------------------- proposals

    @app.get("/v1/conversations/{conversation_id}/proposals/latest")
    async def latest_proposal(conversation_id: str, ctx: ToolContext = Depends(identity)):
        await own_conversation(ctx, conversation_id)
        p = await deps.proposals.latest(ctx.ns, ctx.user_id, conversation_id)
        if p is None:
            err(404, "proposal_not_found", "no proposals in this conversation")
        return p

    @app.get("/v1/proposals/{proposal_id}")
    async def get_proposal(proposal_id: str, ctx: ToolContext = Depends(identity)):
        try:
            p = await deps.proposals.get(ctx.ns, ctx.user_id, proposal_id)
        except ValueError:
            p = None
        if p is None:
            err(404, "proposal_not_found", "proposal not found")
        return p

    @app.post("/v1/proposals/{proposal_id}/confirm")
    async def confirm_proposal(proposal_id: str, body: ConfirmIn, ctx: ToolContext = Depends(identity)):
        with telemetry.tracer().start_as_current_span("proposal.confirm") as span:
            span.set_attributes({"proposal.id": proposal_id, "ns": ctx.ns, "user.id": ctx.user_id})
            try:
                res = await deps.proposals.confirm(ctx, proposal_id, body.content_hash, body.idempotency_key)
            except ConfirmError as e:
                span.set_attribute("confirm.error", e.code)
                err(e.status, e.code, e.message, **e.extra)
            span.set_attributes({"ticket.id": res["ticket_id"], "confirm.replayed": res["replayed"]})
            return res

    # -------------------------------------------------------------- admin (eval/ops)

    @app.get("/admin/requests/{request_id}", dependencies=[Depends(admin)])
    async def admin_request(request_id: str):
        rid = uuid.UUID(request_id)
        r = await deps.pool.fetchrow("SELECT * FROM requests WHERE id=$1", rid)
        if r is None:
            err(404, "request_not_found", "request not found")
        llm_calls = await deps.pool.fetch("SELECT * FROM llm_calls WHERE request_id=$1 ORDER BY id", rid)
        tools = await deps.pool.fetch("SELECT * FROM tool_calls WHERE request_id=$1 ORDER BY id", rid)
        return {"request": request_out(r),
                "llm_calls": [jsonable(dict(x)) for x in llm_calls],
                "tool_calls": [jsonable(dict(x)) for x in tools]}

    @app.get("/admin/namespaces/{ns}/summary", dependencies=[Depends(admin)])
    async def admin_ns(ns: str):
        reqs = await deps.pool.fetch("SELECT * FROM requests WHERE ns=$1 ORDER BY received_at", ns)
        proposals = await deps.pool.fetch("SELECT * FROM proposals WHERE ns=$1 ORDER BY created_at", ns)
        memories = await deps.pool.fetch("SELECT * FROM memories WHERE ns=$1 ORDER BY created_at", ns)
        confirms = await deps.pool.fetch(
            "SELECT * FROM tool_calls WHERE name='create_ticket' AND args->>'ns'=$1 ORDER BY id", ns)
        snaps = await deps.pool.fetch(
            "SELECT l.request_id, l.snapshot FROM llm_calls l JOIN requests r ON r.id=l.request_id WHERE r.ns=$1", ns)
        return {"requests": [request_out(r) for r in reqs],
                "proposals": [jsonable(dict(p)) for p in proposals],
                "memories": [jsonable(dict(m)) for m in memories],
                "create_ticket_calls": [jsonable(dict(c)) for c in confirms],
                "llm_inputs": [{"request_id": str(s["request_id"]), "text": json.dumps(s["snapshot"], ensure_ascii=False)} for s in snaps]}

    @app.post("/admin/search", dependencies=[Depends(admin)])
    async def admin_search(body: SearchIn):
        # роль/организация берутся у domain API по токену пользователя, как в обычном запросе
        token = next((t for t, u in deps.settings.tokens.items() if u == body.user_id), None)
        if token is None:
            err(404, "unknown_user", "no token for user")
        me = await deps.domain.get("/api/v1/me", token, body.ns)
        res = await deps.kb.search(body.query, me["tenant_id"], me["role"], body.top_k)
        return {"index_version": res.index_version, "mode": res.mode, "filters": res.filters,
                "chunks": [{k: c[k] for k in ("chunk_id", "document_id", "version", "score", "lexical_score", "rrf")} for c in res.chunks],
                "dropped": res.dropped}

    @app.post("/admin/memory/reindex", dependencies=[Depends(admin)])
    async def admin_reindex():
        return await deps.memory.reindex()


def jsonable(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, uuid.UUID):
            v = str(v)
        elif hasattr(v, "isoformat"):
            v = v.isoformat()
        out[k] = v
    return out


def request_out(r) -> dict:
    d = jsonable(dict(r))
    for a, b in (("first_text_at", "received_at"), ("finished_at", "received_at")):
        if r[a] and r[b]:
            d[f"{a.replace('_at', '')}_ms"] = round((r[a] - r[b]).total_seconds() * 1000, 1)
    return d

