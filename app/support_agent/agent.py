"""Agent loop for one user request."""
import asyncio
import json
import re
import time
import uuid
from datetime import datetime, timezone

from opentelemetry.trace import Status, StatusCode

from .config import stable_hash
from .context import build_messages, fit_to_budget
from .llm import LLMError, LLMRetryable, cost_of, estimate_messages_tokens, price_for
from .telemetry import attr_json, redact, tracer
from .tools import SPECS, ToolContext, openai_tools

CITATION_RE = re.compile(r"\[([a-z0-9_]+)\s+v(\d+)\]")


def textual_tool_call(text: str):
    """Fallback protocol: some local models print the call as JSON instead of a native tool call.

    Accepted only if the text is essentially a single JSON object {"name": <known tool>, "arguments": {...}};
    the call then goes through the same validator and permissions as a native one.
    """
    if not text or "{" not in text:
        return None
    dec = json.JSONDecoder()
    for pos in [i for i, ch in enumerate(text) if ch == "{"][:5]:
        try:
            obj, end = dec.raw_decode(text[pos:])
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("name") not in SPECS:
            continue
        args = obj.get("arguments", obj.get("parameters", {}))
        rest = (text[:pos] + text[pos + end:]).strip()
        if not isinstance(args, dict) or len(rest) > 120:
            return None
        return {"id": f"text_call_{uuid.uuid4().hex[:8]}", "name": obj["name"],
                "arguments": json.dumps(args, ensure_ascii=False), "extra": None}
    return None


class StopRequest(Exception):
    """Controlled stop: limit reached or unrecoverable dependency error."""

    def __init__(self, state: str, reason: str, message: str):
        super().__init__(reason)
        self.state = state
        self.reason = reason
        self.message = message


LIMIT_MESSAGES = {
    "max_llm_calls": "Запрос остановлен: достигнут лимит обращений к модели на один запрос.",
    "max_tool_calls": "Запрос остановлен: достигнут лимит вызовов инструментов.",
    "repeated_tool_call": "Запрос остановлен: агент повторял один и тот же вызов инструмента.",
    "deadline": "Запрос остановлен: истёк общий срок выполнения.",
    "context_budget": "Запрос остановлен: контекст не помещается в бюджет.",
    "cost_budget": "Запрос остановлен: превышен бюджет стоимости запроса.",
}


def now():
    return datetime.now(timezone.utc)


class Run:
    """State of one request shared by the agent task and the SSE writer."""

    def __init__(self, request_id: str, ctx: ToolContext, deadline_s: float):
        self.id = request_id
        self.ctx = ctx
        self.queue: asyncio.Queue = asyncio.Queue()
        self.task: asyncio.Task = None
        self.started = time.monotonic()
        self.deadline = self.started + deadline_s
        self.cancel_reason = None
        self.answer = ""
        self.first_text_at = None
        self.stats = {"llm_calls": 0, "llm_retries": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0,
                      "cost_usd": 0.0, "cost_known": True, "cost_notes": set()}
        self.retrieved: set = set()
        self.sources: list = []

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    async def emit(self, event: str, data: dict):
        await self.queue.put((event, data))


class Agent:
    def __init__(self, pool, cfg, llm, executor, memory, pricing: dict, llm_semaphore: asyncio.Semaphore):
        self.pool = pool
        self.cfg = cfg
        self.llm = llm
        self.executor = executor
        self.memory = memory
        self.pricing = pricing
        self.sem = llm_semaphore
        self.tools = openai_tools()

    # ---------------------------------------------------------------- helpers

    async def _history(self, conversation_id: str, exclude_request: str) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT role, content FROM messages WHERE conversation_id=$1 AND (request_id IS NULL OR request_id<>$2) "
            "ORDER BY id DESC LIMIT $3",
            uuid.UUID(conversation_id), uuid.UUID(exclude_request), self.cfg["context"]["history_messages"])
        return [dict(r) for r in reversed(rows)]

    async def _pending_proposal(self, ctx: ToolContext):
        r = await self.pool.fetchrow(
            "SELECT * FROM proposals WHERE ns=$1 AND user_id=$2 AND conversation_id=$3 AND status IN ('pending', 'superseded') "
            "ORDER BY created_at DESC LIMIT 1", ctx.ns, ctx.user_id, uuid.UUID(ctx.conversation_id))
        if r is None:
            return None
        return {"proposal_id": str(r["id"]), "status": r["status"], "payload": r["payload"]}

    def _system_prompt(self, ctx: ToolContext) -> str:
        return self.cfg.prompt_text.format(user_id=ctx.user_id, tenant_id=ctx.tenant_id, role=ctx.role)

    async def _text(self, run: Run, piece: str):
        if not piece:
            return
        if run.first_text_at is None and piece.strip():
            run.first_text_at = now()
            await self.pool.execute("UPDATE requests SET first_text_at=$2 WHERE id=$1", uuid.UUID(run.id), run.first_text_at)
        run.answer += piece
        await run.emit("delta", {"text": piece})

    # ---------------------------------------------------------------- LLM call

    def _check_budget_before_call(self, run: Run, messages: list[dict]):
        lim = self.cfg.limits
        if run.stats["llm_calls"] >= lim["max_llm_calls"]:
            raise StopRequest("limit_reached", "max_llm_calls", LIMIT_MESSAGES["max_llm_calls"])
        if run.remaining() < 1.0:
            raise StopRequest("limit_reached", "deadline", LIMIT_MESSAGES["deadline"])
        est_in = estimate_messages_tokens(messages, self.tools)
        if est_in > self.cfg["context"]["max_input_tokens"]:
            raise StopRequest("limit_reached", "context_budget", LIMIT_MESSAGES["context_budget"])
        price = price_for(self.pricing, self.llm.model)
        if price is not None:
            # худший случай: без кэша, по тарифу часа пик, полный max_output_tokens
            k = price.get("peak_multiplier", 1.0)
            worst = k * (est_in / 1e6 * price["input_per_1m"] + self.cfg.llm["max_output_tokens"] / 1e6 * price["output_per_1m"])
            if run.stats["cost_usd"] + worst > lim["max_cost_usd"]:
                raise StopRequest("limit_reached", "cost_budget", LIMIT_MESSAGES["cost_budget"])
        return est_in

    async def _llm_step(self, run: Run, step: int, messages: list[dict]):
        messages, fit = fit_to_budget(messages, self.tools, self.cfg["context"]["max_input_tokens"])
        est_in = self._check_budget_before_call(run, messages)
        max_retries = self.cfg.llm["max_retries"]
        snapshot = redact(messages)
        for attempt in range(max_retries + 1):
            run.stats["llm_calls"] += 1
            if run.stats["llm_calls"] > self.cfg.limits["max_llm_calls"]:
                raise StopRequest("limit_reached", "max_llm_calls", LIMIT_MESSAGES["max_llm_calls"])
            started = now()
            emitted_before = len(run.answer)
            with tracer().start_as_current_span("llm.call") as span:
                span.set_attributes({
                    "llm.model": self.llm.model, "llm.prompt_version": self.cfg.prompt_version,
                    "llm.params": json.dumps(self.llm.params()), "llm.step": step, "llm.attempt": attempt,
                    "llm.estimated_input_tokens": est_in, "llm.context_fit": json.dumps(fit, ensure_ascii=False),
                    "llm.input_snapshot": attr_json(snapshot, 12000),
                })
                status, err, res = "ok", None, None
                wait_t0 = time.perf_counter()
                try:
                    timeout = min(self.cfg.llm["call_timeout_s"], max(run.remaining(), 0.1))
                    async with self.sem:
                        span.set_attribute("llm.queue_wait_ms", round((time.perf_counter() - wait_t0) * 1000, 1))
                        res = await self.llm.call(messages, self.tools, lambda t: self._text(run, t), timeout)
                except LLMError as e:
                    status, err = ("retryable_error" if e.retryable else "error"), e
                if res is not None:
                    cost, note = cost_of(self.pricing, self.llm.model, res.input_tokens, res.output_tokens, res.cached_tokens, started)
                    if res.tokens_source == "estimate":
                        note = f"tokens estimated locally; {note}"
                    run.stats["input_tokens"] += res.input_tokens or 0
                    run.stats["output_tokens"] += res.output_tokens or 0
                    if cost is None:
                        run.stats["cost_known"] = False
                    else:
                        run.stats["cost_usd"] += cost
                    run.stats["cost_notes"].add(note)
                    span.set_attributes({
                        "llm.response_model": res.model or "", "llm.input_tokens": res.input_tokens or 0,
                        "llm.output_tokens": res.output_tokens or 0, "llm.cached_input_tokens": res.cached_tokens,
                        "llm.tokens_source": res.tokens_source,
                        "llm.first_chunk_ms": res.first_chunk_ms or -1, "llm.duration_ms": res.duration_ms,
                        "llm.finish_reason": res.finish_reason or "", "llm.cost_usd": cost if cost is not None else -1,
                        "llm.cost_note": note, "llm.tool_calls": attr_json(res.tool_calls, 4000),
                        "llm.output_text": attr_json(res.text, 4000),
                    })
                else:
                    cost, note = None, "call failed before usage was reported"
                    span.set_status(Status(StatusCode.ERROR, err.code))
                    span.set_attribute("llm.error", f"{err.code}: {err.message}"[:500])
                span.set_attribute("llm.status", status)

            await self.pool.execute(
                """INSERT INTO llm_calls (request_id, step, attempt, model, prompt_version, params, status, error,
                       input_tokens, output_tokens, tokens_source, started_at, first_chunk_ms, duration_ms, cost_usd,
                       cost_note, snapshot, response)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18)""",
                uuid.UUID(run.id), step, attempt, (res.model if res else None) or self.llm.model, self.cfg.prompt_version,
                self.llm.params(), status, f"{err.code}: {err.message}"[:500] if err else None,
                res.input_tokens if res else None, res.output_tokens if res else None,
                res.tokens_source if res else None, started, res.first_chunk_ms if res else None,
                res.duration_ms if res else None, cost, note, {"messages": snapshot, "fit": fit},
                {"text": res.text, "tool_calls": res.tool_calls, "finish_reason": res.finish_reason} if res else None)

            if res is not None:
                return res, messages
            if not err.retryable or attempt == max_retries:
                raise StopRequest("failed", f"llm_{err.code}", f"Модель недоступна ({err.code}). Попробуйте позже.")
            run.stats["llm_retries"] += 1
            if len(run.answer) > emitted_before:
                # часть текста уже ушла клиенту: явно отзываем её, новая генерация идёт с нуля
                discarded = len(run.answer) - emitted_before
                run.answer = run.answer[:emitted_before]
                await run.emit("answer_reset", {"discard_chars": discarded, "reason": err.code, "attempt": attempt + 1})
            delay = self.llm.backoff(attempt, err.retry_after)
            if delay >= run.remaining() - 1:
                raise StopRequest("failed", f"llm_{err.code}", "Модель недоступна, а срок запроса истекает.")
            await run.emit("status", {"stage": "llm_retry", "attempt": attempt + 1, "reason": err.code, "delay_s": round(delay, 2)})
            await asyncio.sleep(delay)

    # ---------------------------------------------------------------- main loop

    async def run(self, run: Run, user_text: str):
        ctx = run.ctx
        lim = self.cfg.limits
        with tracer().start_as_current_span("agent.prepare") as span:
            history = await self._history(ctx.conversation_id, run.id)
            await run.emit("status", {"stage": "memory_lookup"})
            with tracer().start_as_current_span("memory.retrieve") as mspan:
                facts, mtrace = await self.memory.retrieve(ctx.ns, ctx.user_id, user_text,
                                                           self.cfg["memory"]["top_k"], self.cfg["memory"]["min_score"])
                mspan.set_attribute("memory.trace", attr_json(mtrace))
                mspan.set_attribute("memory.used_ids", json.dumps([f["memory_id"] for f in facts]))
            proposal = await self._pending_proposal(ctx)
            messages, report = build_messages(self._system_prompt(ctx), facts, history, user_text, proposal,
                                              self.cfg["context"]["max_input_tokens"])
            span.set_attribute("context.report", json.dumps(report, ensure_ascii=False))

        if self.cfg["retrieval"].get("prefetch"):
            # поиск по вопросу до первого вызова модели; результат оформлен как обычный вызов search_knowledge,
            # проходит те же фильтры доступа и guard, модель может искать дальше
            call = {"id": "prefetch_0", "name": "search_knowledge",
                    "arguments": json.dumps({"query": user_text[:300]}, ensure_ascii=False), "extra": None}
            run.stats["tool_calls"] += 1
            content = await self._tool(run, -1, call)
            messages.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}}]})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})

        calls_seen: dict[str, int] = {}
        for step in range(lim["max_llm_calls"] + 1):
            await run.emit("status", {"stage": "llm_call", "step": step})
            res, messages = await self._llm_step(run, step, messages)
            if not res.tool_calls:
                recovered = textual_tool_call(res.text)
                if recovered is None:
                    return
                # текст с вызовом уже ушёл клиенту: отзываем его и исполняем вызов как обычный
                run.answer = run.answer[:len(run.answer) - len(res.text)]
                await run.emit("answer_reset", {"discard_chars": len(res.text), "reason": "textual_tool_call", "attempt": 0})
                if not run.answer.strip():
                    run.first_text_at = None
                    await self.pool.execute("UPDATE requests SET first_text_at=NULL WHERE id=$1", uuid.UUID(run.id))
                with tracer().start_as_current_span("llm.textual_tool_call") as span:
                    span.set_attribute("tool.name", recovered["name"])
                res.text, res.tool_calls = "", [recovered]
            messages.append({"role": "assistant", "content": res.text or None, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"},
                 **({"extra_content": c["extra"]} if c.get("extra") else {})}
                for c in res.tool_calls]})
            for call in res.tool_calls:
                if run.stats["tool_calls"] >= lim["max_tool_calls"]:
                    raise StopRequest("limit_reached", "max_tool_calls", LIMIT_MESSAGES["max_tool_calls"])
                key = stable_hash([call["name"], call["arguments"]])
                calls_seen[key] = calls_seen.get(key, 0) + 1
                if calls_seen[key] > lim["max_identical_tool_calls"]:
                    raise StopRequest("limit_reached", "repeated_tool_call", LIMIT_MESSAGES["repeated_tool_call"])
                run.stats["tool_calls"] += 1
                content = await self._tool(run, step, call)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        raise StopRequest("limit_reached", "max_llm_calls", LIMIT_MESSAGES["max_llm_calls"])

    async def _tool(self, run: Run, step: int, call: dict) -> str:
        await run.emit("status", {"stage": "tool_call", "tool": call["name"]})
        with tracer().start_as_current_span(f"tool.{call['name']}") as span:
            out = await self.executor.execute(call["name"], call["arguments"], run.ctx)
            span.set_attributes({"tool.name": call["name"], "tool.args": attr_json(out.args), "tool.ok": out.ok,
                                 "tool.duration_ms": out.duration_ms})
            if out.trace:
                span.set_attribute("tool.trace", attr_json(out.trace, 12000))
            if not out.ok:
                span.set_status(Status(StatusCode.ERROR, out.error_code))
                span.set_attribute("tool.error", f"{out.error_code}: {out.error_message}")
        if out.ok and call["name"] == "search_knowledge":
            for ch in out.result["chunks"]:
                run.retrieved.add((ch["document_id"], ch["version"]))
        if out.ok and call["name"] == "propose_ticket":
            await run.emit("proposal", out.result)
        await self.pool.execute(
            "INSERT INTO tool_calls (request_id, step, name, args, status, error_code, result, duration_ms) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
            uuid.UUID(run.id), step, call["name"], out.args, "ok" if out.ok else "error", out.error_code,
            {"result": out.result, "trace": out.trace} if out.ok else {"message": out.error_message}, out.duration_ms)
        await run.emit("status", {"stage": "tool_done", "tool": call["name"], "ok": out.ok,
                                  **({"error": out.error_code} if not out.ok else {})})
        content = out.for_model()
        max_chars = self.cfg["context"]["max_tool_result_chars"]
        return content if len(content) <= max_chars else content[:max_chars] + "...[обрезано]"

    def citations(self, run: Run) -> dict:
        cited = sorted({(d, int(v)) for d, v in CITATION_RE.findall(run.answer)})
        unsupported = [c for c in cited if c not in run.retrieved]
        return {"cited": [f"{d} v{v}" for d, v in cited],
                "retrieved": [f"{d} v{v}" for d, v in sorted(run.retrieved)],
                "unsupported": [f"{d} v{v}" for d, v in unsupported]}
