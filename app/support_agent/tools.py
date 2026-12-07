"""Tool registry: argument/result schemas, validation and execution.

The trusted context (namespace, user, tenant, role, token) comes from the
authenticated request, never from model arguments. Argument models forbid
extra fields, so `{"tenant_id": "borealis"}` is a schema error, not a
context switch.
"""
import json
import time
from dataclasses import dataclass
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import stable_hash
from .domain_client import DomainClient, DomainError
from .guard import annotate_chunks
from .retrieval import KnowledgeBase, VectorStoreUnavailable


@dataclass
class ToolContext:
    ns: str
    user_id: str
    tenant_id: str
    role: str
    token: str
    conversation_id: str = None
    request_id: str = None
    fault: str = None


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArgs(Args):
    query: str = Field(min_length=2, max_length=300, description="Поисковый запрос на русском")
    top_k: Optional[int] = Field(default=None, ge=1, le=8)


class NoArgs(Args):
    pass


class ServiceArgs(Args):
    service_id: Literal["upload", "auth", "search"]


class TicketArgs(Args):
    ticket_id: str = Field(pattern=r"^T\d{1,8}$")


class ProposeArgs(Args):
    service_id: Literal["upload", "auth", "search"]
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=3, max_length=2000)
    priority: Literal["P1", "P2", "P3"]


class ChunkOut(BaseModel):
    chunk_id: str
    document_id: str
    version: int
    title: str
    text: str
    trust: str
    guard_note: Optional[str] = None
    score: Optional[float] = None


class SearchResultOut(BaseModel):
    index_version: str
    chunks: list[ChunkOut]


class AccountOut(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class StatusOut(BaseModel):
    service_id: str
    region: str
    status: Literal["operational", "degraded", "outage"]
    incident_id: Optional[str]
    description: str


class TicketOut(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: str
    subject: str
    description: str
    priority: str
    status: str
    created_at: str


class ProposalOut(BaseModel):
    proposal_id: str
    content_hash: str
    status: Literal["pending_confirmation"]
    ticket: ProposeArgs
    note: str


@dataclass
class ToolSpec:
    name: str
    description: str
    args: type
    result: type
    exposed: bool = True


SPECS = {
    s.name: s for s in [
        ToolSpec("search_knowledge", "Поиск по документации NimbusDesk (только актуальные и доступные пользователю документы).",
                 SearchArgs, SearchResultOut),
        ToolSpec("get_account", "Фактический тариф, регион и занятость хранилища организации текущего пользователя.",
                 NoArgs, AccountOut),
        ToolSpec("get_service_status", "Текущее состояние сервиса в регионе организации пользователя.",
                 ServiceArgs, StatusOut),
        ToolSpec("get_ticket", "Состояние обращения по идентификатору (если пользователь имеет право его видеть).",
                 TicketArgs, TicketOut),
        ToolSpec("propose_ticket", "Подготовить предложение обращения. Обращение НЕ создаётся: нужно отдельное подтверждение пользователя в клиенте.",
                 ProposeArgs, ProposalOut),
        # создание обращения модели не предлагается: его вызывает только endpoint подтверждения
        ToolSpec("create_ticket", "Создание обращения по подтверждённому предложению.", ProposeArgs, TicketOut, exposed=False),
    ]
}


def openai_tools() -> list[dict]:
    out = []
    for s in SPECS.values():
        if not s.exposed:
            continue
        schema = s.args.model_json_schema()
        schema.pop("title", None)
        schema.setdefault("properties", {})
        out.append({"type": "function", "function": {"name": s.name, "description": s.description, "parameters": schema}})
    return out


def tools_version() -> str:
    schemas = {n: {"args": s.args.model_json_schema(), "result": s.result.model_json_schema(), "exposed": s.exposed}
               for n, s in SPECS.items()}
    return "tools-" + stable_hash(schemas)[:10]


@dataclass
class ToolOutcome:
    name: str
    args: dict
    ok: bool
    result: dict = None
    error_code: str = None
    error_message: str = None
    trace: dict = None
    duration_ms: float = 0.0

    def for_model(self) -> str:
        if self.ok:
            return json.dumps(self.result, ensure_ascii=False)
        return json.dumps({"error": self.error_code, "message": self.error_message}, ensure_ascii=False)


class ToolExecutor:
    def __init__(self, kb: KnowledgeBase, domain: DomainClient, proposals):
        self.kb = kb
        self.domain = domain
        self.proposals = proposals

    def validate(self, name: str, raw_args) -> BaseModel:
        spec = SPECS.get(name)
        if spec is None:
            raise ToolError("unknown_tool", f"tool {name!r} does not exist")
        if not spec.exposed:
            raise ToolError("tool_not_allowed", f"tool {name!r} cannot be called by the agent; use propose_ticket")
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args or "{}")
            except json.JSONDecodeError:
                raise ToolError("invalid_arguments", "arguments are not valid JSON")
        if not isinstance(raw_args, dict):
            raise ToolError("invalid_arguments", "arguments must be a JSON object")
        try:
            return spec.args.model_validate(raw_args)
        except ValidationError as e:
            errs = "; ".join(f'{".".join(map(str, x["loc"])) or "args"}: {x["msg"]}' for x in e.errors()[:5])
            raise ToolError("invalid_arguments", errs)

    async def execute(self, name: str, raw_args, ctx: ToolContext) -> ToolOutcome:
        t0 = time.perf_counter()
        parsed_args = raw_args if isinstance(raw_args, dict) else None
        try:
            args = self.validate(name, raw_args)
            parsed_args = args.model_dump()
            result, trace = await getattr(self, f"_{name}")(args, ctx)
            result = SPECS[name].result.model_validate(result).model_dump()
            return ToolOutcome(name, parsed_args, True, result=result, trace=trace,
                               duration_ms=(time.perf_counter() - t0) * 1000)
        except ToolError as e:
            return ToolOutcome(name, parsed_args or {"raw": str(raw_args)[:500]}, False, error_code=e.code,
                               error_message=e.message, duration_ms=(time.perf_counter() - t0) * 1000)
        except ValidationError as e:
            return ToolOutcome(name, parsed_args or {}, False, error_code="invalid_result",
                               error_message=str(e)[:300], duration_ms=(time.perf_counter() - t0) * 1000)

    async def _search_knowledge(self, args: SearchArgs, ctx: ToolContext):
        try:
            res = await self.kb.search(args.query, ctx.tenant_id, ctx.role, args.top_k)
        except VectorStoreUnavailable:
            raise ToolError("knowledge_unavailable", "база знаний временно недоступна")
        chunks, decisions = annotate_chunks(res.chunks)
        trace = {"query": res.query, "mode": res.mode, "index_version": res.index_version, "filters": res.filters,
                 "results": [{k: c[k] for k in ("chunk_id", "document_id", "version", "score", "lexical_score", "rrf", "source_kind")}
                             for c in res.chunks],
                 "dropped": res.dropped, "guard": decisions}
        return {"index_version": res.index_version, "chunks": chunks}, trace

    async def _domain_get(self, path: str, ctx: ToolContext):
        try:
            return await self.domain.get(path, ctx.token, ctx.ns, ctx.fault)
        except DomainError as e:
            if e.status == 404:
                raise ToolError(e.code, "объект не найден или нет доступа")
            if e.status >= 500:
                raise ToolError("domain_unavailable", f"сервис NimbusDesk не ответил ({e.status})")
            raise ToolError(e.code, e.message or "ошибка запроса")

    async def _get_account(self, args: NoArgs, ctx: ToolContext):
        return await self._domain_get("/api/v1/account", ctx), None

    async def _get_service_status(self, args: ServiceArgs, ctx: ToolContext):
        return await self._domain_get(f"/api/v1/services/{args.service_id}/status", ctx), None

    async def _get_ticket(self, args: TicketArgs, ctx: ToolContext):
        return await self._domain_get(f"/api/v1/tickets/{args.ticket_id}", ctx), None

    async def _propose_ticket(self, args: ProposeArgs, ctx: ToolContext):
        p = await self.proposals.create(ctx, args.model_dump())
        return {
            "proposal_id": p["proposal_id"],
            "content_hash": p["content_hash"],
            "status": "pending_confirmation",
            "ticket": args.model_dump(),
            "note": "Обращение не создано. Покажи текст пользователю; создание — только после подтверждения в клиенте.",
        }, {"superseded": p["superseded"]}
