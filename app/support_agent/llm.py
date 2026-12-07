"""OpenAI-compatible streaming chat client (chat/completions + tools)."""
import asyncio
import json
import random
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

import httpx


class LLMError(Exception):
    retryable = False

    def __init__(self, code: str, message: str = "", retry_after: float = None, status: int = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.status = status


class LLMRetryable(LLMError):
    retryable = True


@dataclass
class LLMResult:
    text: str = ""
    tool_calls: list = field(default_factory=list)
    finish_reason: str = None
    input_tokens: Optional[int] = None
    cached_tokens: int = 0
    output_tokens: Optional[int] = None
    tokens_source: str = "provider"
    first_chunk_ms: Optional[float] = None
    duration_ms: float = 0.0
    model: str = None


def estimate_tokens(text: str) -> int:
    # грубая локальная оценка: ~3 символа на токен для смешанного русского текста
    return max(1, len(text) // 3)


def estimate_messages_tokens(messages: list[dict], tools: list[dict] = None) -> int:
    total = sum(estimate_tokens(json.dumps(m, ensure_ascii=False)) + 4 for m in messages)
    if tools:
        total += estimate_tokens(json.dumps(tools, ensure_ascii=False))
    return total


def price_for(pricing: dict, model: str):
    models = (pricing or {}).get("models", {})
    if model in models:
        return models[model]
    # провайдер может вернуть датированное имя модели (gpt-x-2025-..)
    for name, p in models.items():
        if model.startswith(name):
            return p
    return None


def is_peak(pricing: dict, when: datetime) -> bool:
    win = (pricing or {}).get("peak_windows_utc")
    if not win:
        return False
    when = when.astimezone(timezone.utc)
    return when.weekday() in win["weekdays"] and any(lo <= when.hour < hi for lo, hi in win["hours"])


def cost_of(pricing: dict, model: str, input_tokens, output_tokens, cached_tokens: int = 0, when: datetime = None):
    p = price_for(pricing, model)
    if p is None:
        return None, f"no price for model {model!r} in configs/pricing.yaml"
    if input_tokens is None or output_tokens is None:
        return None, "provider did not report usage"
    cached = min(cached_tokens or 0, input_tokens)
    k = p.get("peak_multiplier", 1.0) if is_peak(pricing, when or datetime.now(timezone.utc)) else 1.0
    usd = k * ((input_tokens - cached) / 1e6 * p["input_per_1m"]
               + cached / 1e6 * p.get("cached_input_per_1m", p["input_per_1m"])
               + output_tokens / 1e6 * p["output_per_1m"])
    period = "peak" if k != 1.0 else "off-peak"
    return usd, f'{pricing.get("currency", "USD")}, {pricing.get("source", "?")} ({pricing.get("date", "?")}), {period}'


class LLMClient:
    def __init__(self, base_url: str, api_key: str, cfg: dict, model: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.cfg = cfg
        self.model = model
        timeout = httpx.Timeout(connect=cfg["connect_timeout_s"], read=cfg["read_timeout_s"], write=10, pool=10)
        self.http = httpx.AsyncClient(timeout=timeout)

    async def close(self):
        await self.http.aclose()

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def params(self) -> dict:
        p = {"temperature": self.cfg["temperature"], "top_p": self.cfg["top_p"],
             self.cfg.get("max_tokens_param", "max_tokens"): self.cfg["max_output_tokens"]}
        if self.cfg.get("seed") is not None:
            p["seed"] = self.cfg["seed"]
        p.update(self.cfg.get("extra_body") or {})
        return p

    async def health(self) -> dict:
        if not self.api_key:
            return {"ok": False, "error": "LLM_API_KEY is not set", "model": self.model}
        t0 = time.perf_counter()
        try:
            r = await self.http.get(f"{self.base_url}/models", headers=self._auth(), timeout=5)
            ok = r.status_code == 200
            return {"ok": ok, "status": r.status_code, "model": self.model, "latency_ms": round((time.perf_counter() - t0) * 1000)}
        except httpx.HTTPError as e:
            return {"ok": False, "error": type(e).__name__, "model": self.model}

    async def stream_once(self, messages: list[dict], tools: list[dict],
                          on_text: Callable[[str], Awaitable[None]]) -> LLMResult:
        body = {"model": self.model, "messages": messages, "stream": True,
                "stream_options": {"include_usage": True}, **self.params()}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        res = LLMResult(model=self.model)
        t0 = time.perf_counter()
        calls: dict[int, dict] = {}
        by_id: dict[str, int] = {}
        try:
            async with self.http.stream("POST", f"{self.base_url}/chat/completions", json=body,
                                        headers=self._auth()) as resp:
                if resp.status_code == 429:
                    ra = resp.headers.get("retry-after")
                    raise LLMRetryable("rate_limited", "429 from provider", float(ra) if ra and ra.replace(".", "").isdigit() else None, 429)
                if resp.status_code >= 500:
                    raise LLMRetryable("provider_5xx", f"HTTP {resp.status_code}", status=resp.status_code)
                if resp.status_code >= 400:
                    text = (await resp.aread()).decode(errors="replace")[:300]
                    raise LLMError("provider_4xx", text, status=resp.status_code)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    if chunk.get("model"):
                        res.model = chunk["model"]
                    if chunk.get("usage"):
                        res.input_tokens = chunk["usage"].get("prompt_tokens")
                        res.output_tokens = chunk["usage"].get("completion_tokens")
                        # кэшированный вход: prompt_tokens_details.cached_tokens (OpenAI/Gemini) или prompt_cache_hit_tokens
                        res.cached_tokens = (chunk["usage"].get("prompt_cache_hit_tokens")
                                             or (chunk["usage"].get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if res.first_chunk_ms is None and (delta.get("content") or delta.get("tool_calls")):
                            res.first_chunk_ms = (time.perf_counter() - t0) * 1000
                        if delta.get("content"):
                            res.text += delta["content"]
                            await on_text(delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            # OpenAI шлёт index и дробит аргументы; Gemini шлёт каждый вызов целиком, без index
                            if "index" in tc:
                                key = tc["index"]
                            elif tc.get("id") and tc["id"] not in by_id:
                                key = len(calls)
                            else:
                                key = by_id.get(tc.get("id"), max(calls) if calls else 0)
                            slot = calls.setdefault(key, {"id": None, "name": "", "arguments": "", "extra": None})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                                by_id[tc["id"]] = key
                            if tc.get("extra_content"):
                                slot["extra"] = tc["extra_content"]  # thought_signature Gemini нужно вернуть в истории
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"]
                        if choice.get("finish_reason"):
                            res.finish_reason = choice["finish_reason"]
        except httpx.TimeoutException as e:
            raise LLMRetryable("timeout", type(e).__name__)
        except httpx.TransportError as e:
            raise LLMRetryable("transport_error", type(e).__name__)
        except json.JSONDecodeError as e:
            raise LLMRetryable("bad_stream", str(e)[:100])
        res.tool_calls = [{"id": c["id"] or f"call_{i}", "name": c["name"], "arguments": c["arguments"], "extra": c["extra"]}
                          for i, c in sorted(calls.items())]
        res.duration_ms = (time.perf_counter() - t0) * 1000
        if res.input_tokens is None:
            res.tokens_source = "estimate"
            res.input_tokens = estimate_messages_tokens(messages, tools)
            res.output_tokens = estimate_tokens(res.text + json.dumps(res.tool_calls, ensure_ascii=False))
        return res

    def backoff(self, attempt: int, retry_after: float = None) -> float:
        if retry_after is not None:
            return min(retry_after, self.cfg["backoff_max_s"])
        base = self.cfg["backoff_base_s"] * (2 ** attempt)
        return min(self.cfg["backoff_max_s"], base) * (0.75 + random.random() * 0.5)

    async def call(self, messages, tools, on_text, timeout_s: float) -> LLMResult:
        try:
            return await asyncio.wait_for(self.stream_once(messages, tools, on_text), timeout=timeout_s)
        except asyncio.TimeoutError:
            raise LLMRetryable("timeout", f"call exceeded {timeout_s:.1f}s")
